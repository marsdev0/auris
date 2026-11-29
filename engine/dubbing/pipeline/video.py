import asyncio
import json
import shutil
import numpy as np
from loguru import logger
from engine.asr.audio import load_audio
from engine.asr.long_audio.scheduler import Scheduler
from engine.asr.long_audio.segmenter import Segmenter
from engine.asr.service import get_asr_service
from engine.byok.schemas import ByokContext
from engine.config import ASR, DUB
from engine.dubbing import align, tasks
from engine.dubbing import checkpoint as ckp
from engine.dubbing import translate as tsl
from engine.dubbing import timeline as tl
from engine.dubbing.mux import mux
from engine.dubbing.tasks import DubStatus
from engine.dubbing.types import Seg, VStage
from engine.telemetry.tracing import active_task, get_client, observe, propagate_attributes
from engine.tts.service import get_tts_service
from engine.storage import s3 as storage
from engine.dubbing.pipeline.common import (
    _asr_whole,
    _byok_asr_provider,
    _byok_llm_endpoint,
    _byok_tts_provider,
    _fail,
    _resumed_meta,
    _synth_with_retry,
    _trace_tags,
)


async def _transcribe_seg(audio: bytes, task_id: str, asr_provider=None) -> list[Seg]:
    """Seg variant of _transcribe: audio bytes -> sentence-level timestamped segments"""
    provider = asr_provider or get_asr_service().get(None)
    y = await asyncio.to_thread(load_audio, audio)
    # 总采样数 / （16000点/秒） = 秒数
    duration = len(y) / ASR.SAMPLE_RATE
    if duration > ASR.LONG_MAX_DURATION_S:
        raise ValueError(f"audio {duration / 3600:.1f}h exceeds the limit")
    threshold = getattr(provider, "max_segment_s", None) or ASR.LONG_THRESHOLD_S
    if duration < threshold:
        # 浮点波形 -> 16bit PCM字节
        pcm = (np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        res = await _asr_whole(provider, task_id, pcm, duration)
        get_client().update_current_span(metadata={"path": "whole", "provider": provider.name})
        if res.segments:
            return [
                Seg(text=s.text.strip(), start=s.start, end=s.end)
                for s in res.segments
                if s.text.strip()
            ]
        if not res.text.strip():  # empty-transcript fail-fast: no empty Seg, no wasted run to the artifact (lesson 2026-10-25)
            raise RuntimeError("ASR returned empty text (unsupported audio format or no speech)")
        return [
            Seg(text=res.text.strip(), start=0.0, end=round(duration, 3))
        ]  # degraded: single window
    del y
    segs, _ = await asyncio.to_thread(Segmenter().segment, audio)
    results = await Scheduler().transcribe_all(segs, provider, task_id=task_id)

    empty_ok = sum(1 for r in results if r.ok and not r.text.strip())
    lf = get_client()
    lf.update_current_span(
        metadata={"path": "vad", "provider": provider.name, "segments": len(results),
                  "asr_failed": sum(1 for r in results if not r.ok), "asr_empty_ok": empty_ok})
    if empty_ok:
        lf.update_current_span(level="WARNING", status_message=f"{empty_ok} segment(s) returned empty text")

    out: list[Seg] = []
    for r in sorted(results, key=lambda r: r.start):
        # VAD segment start offset (16k sample position → seconds)
        off = r.start / ASR.SAMPLE_RATE
        if r.seg_detail:
            # in-segment sentence level (relative seconds) + offset = global
            for st, en, text in r.seg_detail:
                if text.strip():
                    out.append(
                        Seg(
                            text=text.strip(),
                            start=round(off + st, 3),
                            end=round(off + en, 3),
                        )
                    )
        elif r.text.strip():
            # segment-level degraded: whole segment as one window
            out.append(
                Seg(
                    text=r.text.strip(),
                    start=round(off, 3),
                    end=round(r.end / ASR.SAMPLE_RATE, 3),
                )
            )
    return out

async def _run_video(task_id: str, url: str, start_stage: VStage = VStage.DOWNLOAD, byok: ByokContext | None = None) -> None:
    resumed = ckp.load_checkpoint(task_id) is not None
    active_task.set(task_id)  # tracing
    try:
        with propagate_attributes(session_id=task_id,
                                  user_id=str(byok.user_id) if byok else None,
                                  tags=_trace_tags("video", byok), trace_name="dubbing.video"):
            await _video_root(task_id, url, start_stage, byok, resumed, langfuse_trace_id=task_id)
    finally:
        active_task.set(None)

@observe(name="dubbing.video", as_type="chain", capture_input=False, capture_output=False)
async def _video_root(task_id: str, url: str, start_stage: VStage, byok: ByokContext | None, resumed: bool) -> None:
    """Video stage 体:每个 stage 是一次函数调用,observe 自动 end;根的 input / output 在这里写。"""
    lf = get_client()
    prev = ckp.load_checkpoint(task_id)
    title = prev.get("title") if prev else None
    tdir = ckp.task_dir(task_id)
    tdir.mkdir(parents=True, exist_ok=True)
    tasks.set(task_id, DubStatus.RUNNING, stage_index=int(start_stage), title=title)
    lf.update_current_span(input={"start_stage": start_stage.name.lower(), "resumed": resumed})
    try:
        # 1. download video → src.mp4
        if start_stage <= VStage.DOWNLOAD:
            title = await _video_download(task_id, url, tdir, resumed=resumed and start_stage is VStage.DOWNLOAD)
            lf.update_current_span(metadata={"title": title})  # tracing:trace 级元数据落在根上

        # 2. extract audio → audio.mp3 (ASR-friendly; m4a rejected by qwen3 in testing, returned empty transcription)
        if start_stage <= VStage.DEMUX:
            await _video_demux(task_id, url, tdir, title, resumed=resumed and start_stage is VStage.DEMUX)

        if start_stage <= VStage.TRANSCRIBE:
            segs = await _video_transcribe(task_id, url, tdir, title, byok, resumed=resumed and start_stage is VStage.TRANSCRIBE)
        else:
            segs = ckp.read_segs(task_id, "transcript.json")

        if start_stage <= VStage.TRANSLATE:
            segs = await _video_translate(task_id, url, tdir, title, segs, byok, resumed=resumed and start_stage is VStage.TRANSLATE)
        else:
            segs = ckp.read_segs(task_id, "translation.json")

        if start_stage <= VStage.RESPLIT:
            units = await _video_resplit(task_id, url, tdir, title, segs, resumed=resumed and start_stage is VStage.RESPLIT)
        else:
            units = ckp.read_segs(task_id, "units.json")

        if start_stage <= VStage.SYNTH:
            await _video_synth(task_id, url, tdir, title, units, byok, resumed=resumed and start_stage is VStage.SYNTH)

        mp3s = [tdir / "chunks" / f"{i:04d}.mp3" for i in range(len(units))]
        if start_stage <= VStage.ALIGN:
            await _video_align(task_id, url, tdir, title, units, mp3s, resumed=resumed and start_stage is VStage.ALIGN)

        await _video_mux(task_id, url, tdir, title, units, mp3s)
    except Exception as e:
        _fail(task_id, url, title, e, kind="video")
        logger.error(f"dubbing task {task_id} failed: {e}")
    finally:
        # tracing:成败从任务注册表读回,写到根上
        t = tasks.get_task(task_id)
        status = t.status.name if t else "UNKNOWN"
        error = t.error if t else None
        lf.update_current_span(output={"status": status, "stage": t.stage_index if t else None, "error": error},
                               level=None if status == "COMPLETED" else "ERROR", status_message=error)
        logger.info(f"tracing: task {task_id} {status} | {lf.get_trace_url(trace_id=task_id) or ''}")


@observe(name="stage.download", as_type="span", capture_input=False, capture_output=False)
async def _video_download(task_id: str, url: str, tdir, *, resumed: bool = False) -> str:
    from engine.sources import fetch_source
    src = await fetch_source(url)
    title = src.title
    tasks.set(task_id, title=title)
    shutil.copyfile(src.video_path, tdir / "src.mp4")  # pyright: ignore[reportArgumentType]
    src.video_path.unlink(missing_ok=True)  # pyright: ignore[reportOptionalMemberAccess]
    ckp.save_checkpoint(
        task_id,
        url=url,
        stage_index=int(VStage.DEMUX),
        title=title,
        kind="video",
    )
    get_client().update_current_span(metadata={"src_bytes": (tdir / "src.mp4").stat().st_size, **_resumed_meta(resumed)})
    return title


@observe(name="stage.demux", as_type="span", capture_input=False, capture_output=False)
async def _video_demux(task_id: str, url: str, tdir, title, *, resumed: bool = False) -> None:
    tasks.set(task_id, stage_index=int(VStage.DEMUX))
    await align.extract_audio(tdir / "src.mp4", tdir / "audio.mp3")
    ckp.save_checkpoint(
        task_id,
        url=url,
        stage_index=int(VStage.TRANSCRIBE),
        title=title,
        kind="video",
    )
    get_client().update_current_span(metadata={"audio_bytes": (tdir / "audio.mp3").stat().st_size, **_resumed_meta(resumed)})


@observe(name="stage.transcribe", as_type="span", capture_input=False, capture_output=False)
async def _video_transcribe(task_id: str, url: str, tdir, title, byok, *, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, stage_index=int(VStage.TRANSCRIBE))
    segs = await _transcribe_seg((tdir / "audio.mp3").read_bytes(), task_id, await _byok_asr_provider(byok))
    ckp.write_segs(task_id, "transcript.json", segs)
    ckp.save_checkpoint(
        task_id,
        url=url,
        stage_index=int(VStage.TRANSLATE),
        title=title,
        kind="video",
    )
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))  # path / segments / asr_empty_ok 由 _transcribe_seg 写
    return segs


@observe(name="stage.translate", as_type="span", capture_input=False, capture_output=False)
async def _video_translate(task_id: str, url: str, tdir, title, segs: list[Seg], byok, *, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, stage_index=int(VStage.TRANSLATE))
    segs = await tsl.translate_segs(segs, endpoint=await _byok_llm_endpoint(byok))
    ckp.write_segs(task_id, "translation.json", segs)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(VStage.RESPLIT),
                        title=title, kind="video")
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))  # cjk_passthrough / segs / batches / chars 由 translate 写
    return segs


@observe(name="stage.resplit", as_type="span", capture_input=False, capture_output=False)
async def _video_resplit(task_id: str, url: str, tdir, title, segs: list[Seg], *, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, stage_index=int(VStage.RESPLIT))
    units = tl.resplit(segs)
    if not units:
        raise ValueError("empty translation result, nothing to synthesize")
    ckp.write_segs(task_id, "units.json", units)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(VStage.SYNTH), title=title, kind="video")
    fit = tl.window_fit_ratio(segs)  # tracing:L1 契合率(估算口径)
    lf = get_client()
    lf.update_current_span(metadata={"segs_in": len(segs), "units_out": len(units), "l1_window_fit_ratio": fit,
                                     **_resumed_meta(resumed)})
    lf.create_score(name="l1_window_fit_ratio", value=fit, trace_id=task_id, data_type="NUMERIC")
    return units


@observe(name="stage.synth", as_type="span", capture_input=False, capture_output=False)
async def _video_synth(task_id: str, url: str, tdir, title, units: list[Seg], byok, *, resumed: bool = False) -> None:
    tasks.set(task_id, stage_index=int(VStage.SYNTH))
    out_dir = tdir / "chunks"
    out_dir.mkdir(parents=True, exist_ok=True)
    provider = (await _byok_tts_provider(byok)) or get_tts_service().get()
    tts_retries = 0
    for i, u in enumerate(units):
        result, retries = await _synth_with_retry(provider, tl.clean_for_tts(u.text))
        tts_retries += retries
        (out_dir / f"{i:04d}.mp3").write_bytes(result.audio)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(VStage.ALIGN), title=title, kind="video")
    get_client().update_current_span(metadata={"provider": provider.name, "units": len(units),  # tracing:阶段级汇总,TTS 不逐句
                                               "chars": sum(len(u.text) for u in units), "tts_retries": tts_retries,
                                               **_resumed_meta(resumed)})


@observe(name="stage.align", as_type="span", capture_input=False, capture_output=False)
async def _video_align(task_id: str, url: str, tdir, title, units: list[Seg], mp3s, *, resumed: bool = False) -> None:
    tasks.set(task_id, stage_index=int(VStage.ALIGN))
    new_times, speed_log = await align.align_all(units, mp3s, tdir / "aligned")
    (tdir / "align_report.json").write_text(json.dumps(speed_log, ensure_ascii=False))
    tl.write_srt(new_times, [u.text for u in units], tdir / "dub.srt")
    align.rebuild_track([tdir / "aligned" / f"{i:04d}.wav" for i in range(len(units))],
                        new_times, tdir / "dub_track.wav")
    ckp.save_checkpoint(task_id, url=url, stage_index=int(VStage.MUX),
                        title=title, kind="video")
    st = tl.align_stats(speed_log, len(units))  # tracing:真实口径
    lf = get_client()
    lf.update_current_span(metadata={"units": len(units), "chunks": len(speed_log), **st, **_resumed_meta(resumed)})
    lf.create_score(name="align_zero_speed_ratio", value=st["zero_speed_ratio"], trace_id=task_id, data_type="NUMERIC")
    lf.create_score(name="align_truncated_chunks", value=st["trimmed_chunks"], trace_id=task_id, data_type="NUMERIC")


@observe(name="stage.mux", as_type="span", capture_input=False, capture_output=False)
async def _video_mux(task_id: str, url: str, tdir, title, units: list[Seg], mp3s) -> None:
    tasks.set(task_id, stage_index=int(VStage.MUX))
    out = tdir / "output.mp4"
    await align.loudnorm(tdir / "dub_track.wav", tdir / "dub.m4a")
    await mux(tdir / "src.mp4", tdir / "dub.m4a", out)
    await storage.upload_artifacts(task_id, "video")
    ckp.save_checkpoint(task_id, url=url, stage_index=len(VStage), status=DubStatus.COMPLETED,
                        title=title, kind="video")
    if not DUB.KEEP_ARTIFACTS:
        for p in (tdir / "aligned").glob("*.wav"):
            p.unlink(missing_ok=True)
        for p in mp3s:
            p.unlink(missing_ok=True)
    else:
        logger.info(f"keeping artifacts: {tdir}/{{chunks,aligned}} ({len(units)} segments)")
    tasks.set(task_id, DubStatus.COMPLETED, stage_index=len(VStage),
              video_path=str(out), audio_bytes=out.stat().st_size)
    get_client().update_current_span(metadata={"output_bytes": out.stat().st_size})
    logger.info(f"dubbing task {task_id} completed: {out.stat().st_size}B")