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
from engine.dubbing import align, instance, tasks, manifest
from engine.dubbing import translate as tsl
from engine.dubbing import timeline as tl
from engine.dubbing.mux import mux
from engine.dubbing.tasks import DubStatus
from engine.dubbing.types import Seg, VStep
from engine.telemetry.tracing import active_task, get_client, observe, propagate_attributes
from engine.tts.service import get_tts_service
from engine.storage import s3 as storage
from engine.dubbing.pipeline.common import (
    _asr_whole,
    _byok_asr_provider,
    _byok_llm_endpoint,
    _byok_tts_provider,
    _fail,
    registry_title,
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


async def run_video(task_id: str, url: str, byok: ByokContext | None = None, epoch: int = 1) -> None:
    progress = await manifest.load_task_progress(task_id)  # 从哪续、哪些 unit 做了,全由记录归约决定;只加载这一次,传给 _video_root(心跳盯的也是它)
    resumed = bool(progress.done_steps)
    active_task.set(task_id)  # tracing
    t = tasks.get_task(task_id)
    # 心跳是独立协程(管线卡在 TTS 重试里心跳也照发)。让位 = 心跳协程 cancel 管线协程:
    # CancelledError 不走 _video_root 的 except Exception,不写 terminal;原因(LeaseLost)在 finally 里收
    hb = (asyncio.create_task(instance.task_heartbeat_loop(t, progress, asyncio.current_task()))
          if t and t.callback_url else None)
    try:
        with propagate_attributes(session_id=task_id,
                                  user_id=str(byok.user_id) if byok else None,
                                  tags=_trace_tags("video", byok), trace_name="dubbing.video"):
            # langfuse_trace_id 是 observe 唯一指定 trace_id 的方式:trace_id = task_id,续跑 / 重派落同一条 trace
            await _video_root(task_id, url, byok, progress, resumed, epoch, langfuse_trace_id=task_id)
    finally:
        active_task.set(None)
        if hb:
            hb.cancel()
            outcome = (await asyncio.gather(hb, return_exceptions=True))[0]  # 收摊:吃掉 LeaseLost / CancelledError
            if isinstance(outcome, instance.LeaseLost):
                logger.warning(f"lease lost, yielding: {outcome}")


@observe(name="dubbing.video", as_type="chain", capture_input=False, capture_output=False)
async def _video_root(task_id: str, url: str, byok: ByokContext | None, progress: manifest.TaskProgress,
                      resumed: bool, epoch: int) -> None:
    """Video step 体:每个 step 是一次函数调用,observe 自动 end;根的 input / output 在这里写。"""
    lf = get_client()
    tdir = tasks.task_dir(task_id)
    tdir.mkdir(parents=True, exist_ok=True)
    # progress 由 run_video 加载一次后传进来:心跳协程和管线必须盯同一个对象——以前这里又加载一份,
    # 心跳报的 units_done 恒为启动时的快照(2026-12-09 e2e 发现)
    tasks.set(task_id, DubStatus.RUNNING, title=progress.meta.get("title"))  # 续跑 / 重派时 title 从记录里来
    if progress.terminal:
        # 终态回调丢过:重派到这 → 只补发(tasks.set 触发回调),不重跑
        term = progress.terminal
        tasks.set(task_id, DubStatus[term["status"].upper()], error=term.get("error"),
                  step_index=len(VStep) if term["status"] == "completed" else None,
                  title=term.get("title"), audio_bytes=term.get("audio_bytes"))
        return
    start_step = VStep(progress.next_step(manifest.VIDEO_STEPS) + 2)
    # download 和 demux 不外置，本机没有产物就重跑
    redo_local = not ((tdir / "src.mp4").is_file() and (tdir / "audio.mp3").is_file())
    lf.update_current_span(input={"start_step": start_step.name.lower(), "resumed": resumed})
    try:
        # 1. download video → src.mp4
        if redo_local:
            await _video_download(task_id, url, tdir)
            lf.update_current_span(metadata={"title": registry_title(task_id)})  # tracing:trace 级元数据落在根上

        # 2. extract audio → audio.mp3 (ASR-friendly; m4a rejected by qwen3 in testing, returned empty transcription)
        if redo_local:
            await _video_demux(task_id, tdir)

        if start_step <= VStep.TRANSCRIBE:
            segs = await _video_transcribe(task_id, url, tdir, byok, epoch=epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "transcribe", "transcript.json", tdir / "transcript.json")
            segs = manifest.read_segs(path)

        if start_step <= VStep.TRANSLATE:
            segs = await _video_translate(task_id, tdir, segs, byok, epoch=epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "translate", "translation.json", tdir / "translation.json")
            segs = manifest.read_segs(path)

        if start_step <= VStep.RESPLIT:
            units = await _video_resplit(task_id, tdir, segs, epoch = epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "resplit", "units.json", tdir / "units.json")
            units = manifest.read_segs(path)

        if start_step <= VStep.SYNTH:
            await _video_synth(task_id, tdir, units, byok, progress, epoch = epoch, resumed=resumed)

        mp3s = [tdir / "chunks" / f"{i:04d}.mp3" for i in range(len(units))]
        if start_step <= VStep.ALIGN:
            await _video_align(task_id, tdir, units, mp3s, epoch = epoch, resumed=resumed)

        await _video_mux(task_id, tdir, units, mp3s, epoch=epoch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        await _fail(task_id, e, kind="video", epoch=epoch)
        logger.error(f"dubbing task {task_id} failed: {e}")
    finally:
        # tracing:成败从任务注册表读回,写到根上
        t = tasks.get_task(task_id)
        status = t.status.name if t else "UNKNOWN"
        error = t.error if t else None
        lf.update_current_span(output={"status": status, "step": t.step_index if t else None, "error": error},
                               level=None if status == "COMPLETED" else "ERROR", status_message=error)
        logger.info(f"tracing: task {task_id} {status} | {lf.get_trace_url(trace_id=task_id) or ''}")


@observe(name="step.download", as_type="span", capture_input=False, capture_output=False)
async def _video_download(task_id: str, url: str, tdir) -> str:
    from engine.sources import fetch_source
    src = await fetch_source(url)
    title = src.title
    tasks.set(task_id, title=title)
    shutil.copyfile(src.video_path, tdir / "src.mp4")
    src.video_path.unlink(missing_ok=True)
    get_client().update_current_span(metadata={"src_bytes": (tdir / "src.mp4").stat().st_size})
    return title


@observe(name="step.demux", as_type="span", capture_input=False, capture_output=False)
async def _video_demux(task_id: str, tdir) -> None:
    tasks.set(task_id, step_index=int(VStep.DEMUX))
    await align.extract_audio(tdir / "src.mp4", tdir / "audio.mp3")
    get_client().update_current_span(metadata={"audio_bytes": (tdir / "audio.mp3").stat().st_size})

@observe(name="step.transcribe", as_type="span", capture_input=False, capture_output=False)
async def _video_transcribe(task_id: str, url: str, tdir, byok, *, epoch: int = 1, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, step_index=int(VStep.TRANSCRIBE))
    segs = await _transcribe_seg((tdir / "audio.mp3").read_bytes(), task_id, await _byok_asr_provider(byok))
    path = tdir / "transcript.json"
    manifest.write_segs(path, segs)
    await manifest.commit_step(task_id, epoch, "transcribe", {"transcript.json": path}, url=url, task_kind="video", title=registry_title(task_id))
    if resumed:
        get_client().update_current_span(
            metadata=_resumed_meta(resumed))  # path / segments / asr_empty_ok 由 _transcribe_seg 写
    return segs


@observe(name="step.translate", as_type="span", capture_input=False, capture_output=False)
async def _video_translate(task_id: str, tdir, segs: list[Seg], byok, *, epoch: int = 1, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, step_index=int(VStep.TRANSLATE))
    segs = await tsl.translate_segs(segs, endpoint=await _byok_llm_endpoint(byok))
    path = tdir / "translation.json"
    manifest.write_segs(path, segs)
    await manifest.commit_step(task_id, epoch, "translate", {"translation.json": path})
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))
    return segs


@observe(name="step.resplit", as_type="span", capture_input=False, capture_output=False)
async def _video_resplit(task_id: str, tdir, segs: list[Seg], *, epoch:int = 1, resumed: bool = False) -> list[Seg]:
    tasks.set(task_id, step_index=int(VStep.RESPLIT))
    units = tl.resplit(segs)
    if not units:
        raise ValueError("empty translation result, nothing to synthesize")
    path = tdir / "units.json"
    manifest.write_segs(path, units)
    await manifest.commit_step(task_id, epoch, "resplit", {"units.json": path})
    fit = tl.window_fit_ratio(segs)  # tracing:L1 契合率(估算口径)
    lf = get_client()
    lf.update_current_span(metadata={"segs_in": len(segs), "units_out": len(units), "l1_window_fit_ratio": fit,
                                     **_resumed_meta(resumed)})
    lf.create_score(name="l1_window_fit_ratio", value=fit, trace_id=task_id, data_type="NUMERIC")
    return units


@observe(name="step.synth", as_type="span", capture_input=False, capture_output=False)
async def _video_synth(task_id: str, tdir, units: list[Seg], byok, progress: manifest.TaskProgress, *, epoch: int = 1, resumed: bool = False) -> None:
    tasks.set(task_id, step_index=int(VStep.SYNTH), units_total=len(units))
    out_dir = tdir / "chunks"
    out_dir.mkdir(parents=True, exist_ok=True)
    provider = (await _byok_tts_provider(byok)) or get_tts_service().get()
    tts_retries = 0
    reused = 0
    for i, u in enumerate(units):
        dst = out_dir / f"{i:04d}.mp3"
        # 从具体的某个单元出发，而不是重新从synth这一阶段开始，即不是从单元0开始
        if progress.unit_done("synth", i):
            if not dst.is_file():
                await manifest.fetch_unit(task_id, progress, "synth", i, dst)
            reused += 1
            continue
        result, retries = await _synth_with_retry(provider, tl.clean_for_tts(u.text))
        tts_retries += retries
        dst.write_bytes(result.audio)
        key = await manifest.put_unit(task_id, epoch, "synth", i, dst, "mp3")
        progress.done_units[("synth", i)] = {"key": key}
    if reused:  # 验收演练 grep 这一行(resume synth from unit N)
        logger.info(f"task {task_id}: resume synth from unit {reused}, {len(units) - reused} to synthesize")
    await manifest.commit_step(task_id, epoch, "synth", {})
    get_client().update_current_span(metadata={"provider": provider.name, "units": len(units),  # tracing:阶段级汇总,TTS 不逐句
                                               "chars": sum(len(u.text) for u in units), "tts_retries": tts_retries,
                                               "units_reused": reused,
                                               **_resumed_meta(resumed)})


@observe(name="step.align", as_type="span", capture_input=False, capture_output=False)
async def _video_align(task_id: str, tdir, units: list[Seg], mp3s, *, epoch: int = 1, resumed: bool = False) -> None:
    tasks.set(task_id, step_index=int(VStep.ALIGN))
    new_times, speed_log = await align.align_all(units, mp3s, tdir / "aligned")
    report = tdir / "align_report.json"
    report.write_text(json.dumps(speed_log, ensure_ascii=False))
    tl.write_srt(new_times, [u.text for u in units], tdir / "dub.srt")
    align.rebuild_track([tdir / "aligned" / f"{i:04d}.wav" for i in range(len(units))],
                        new_times, tdir / "dub_track.wav")
    await manifest.commit_step(task_id, epoch, "align",
                               {
                                   "align_report.json": report,
                                   "dub.srt": tdir / "dub.srt",
                                   "dub_track.wav": tdir / "dub_track.wav"})
    st = tl.align_stats(speed_log, len(units))  # tracing:真实口径
    lf = get_client()
    lf.update_current_span(metadata={"units": len(units), "chunks": len(speed_log), **st, **_resumed_meta(resumed)})
    lf.create_score(name="align_zero_speed_ratio", value=st["zero_speed_ratio"], trace_id=task_id, data_type="NUMERIC")
    lf.create_score(name="align_truncated_chunks", value=st["trimmed_chunks"], trace_id=task_id, data_type="NUMERIC")


@observe(name="step.mux", as_type="span", capture_input=False, capture_output=False)
async def _video_mux(task_id, tdir, units: list[Seg], mp3s, *, epoch: int = 1) -> None:
    tasks.set(task_id, step_index=int(VStep.MUX))
    out = tdir / "output.mp4"
    await align.loudnorm(tdir / "dub_track.wav", tdir / "dub.m4a")
    await mux(tdir / "src.mp4", tdir / "dub.m4a", out)
    await storage.upload_artifacts(task_id, "video")
    # 终态记录带上 title / 产物大小:重启自扫还原只读条目、回调丢失后重派补发,都靠这一条
    await manifest.record_terminal(task_id, epoch, "completed", "mux",
                                   title=registry_title(task_id), audio_bytes=out.stat().st_size)
    await manifest.drop_intermediates(task_id)
    if not DUB.KEEP_ARTIFACTS:
        for p in (tdir / "aligned").glob("*.wav"):
            p.unlink(missing_ok=True)
        for p in mp3s:
            p.unlink(missing_ok=True)
    else:
        logger.info(f"keeping artifacts: {tdir}/{{chunks,aligned}} ({len(units)} segments)")
    tasks.set(task_id, DubStatus.COMPLETED, step_index=len(VStep),
              video_path=str(out), audio_bytes=out.stat().st_size)
    get_client().update_current_span(metadata={"output_bytes": out.stat().st_size})
    logger.info(f"dubbing task {task_id} completed: {out.stat().st_size}B")