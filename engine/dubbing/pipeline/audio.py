import asyncio
import shutil
import numpy as np
from loguru import logger

from engine.asr.audio import load_audio
from engine.asr.long_audio.assembler import Assembler
from engine.asr.long_audio.scheduler import Scheduler
from engine.asr.long_audio.segmenter import Segmenter
from engine.asr.service import get_asr_service
from engine.byok.schemas import ByokContext
from engine.config import ASR, DUB
from engine.dubbing import tasks
from engine.dubbing import checkpoint as ckp
from engine.dubbing import translate as tsl
from engine.dubbing.chunker import chunk
from engine.dubbing.concat import concat_mp3
from engine.dubbing.tasks import DubStatus
from engine.dubbing.types import Stage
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


async def run_audio(task_id: str, url: str, start_stage: Stage = Stage.DOWNLOAD, byok: ByokContext | None = None) -> None:
    resumed = ckp.load_checkpoint(task_id) is not None
    active_task.set(task_id)  # tracing:供 traced_generation 短路
    try:
        with propagate_attributes(session_id=task_id,
                                  user_id=str(byok.user_id) if byok else None,
                                  tags=_trace_tags("audio", byok),
                                  trace_name="dubbing.audio"):
            # langfuse_trace_id 是 observe 唯一指定 trace_id 的方式:trace_id = task_id,续跑落同一条 trace
            await _audio_root(task_id, url, start_stage, byok, resumed, langfuse_trace_id=task_id)
    finally:
        active_task.set(None)


@observe(name="dubbing.audio", as_type="chain", capture_input=False, capture_output=False)
async def _audio_root(task_id: str, url: str, start_stage: Stage, byok: ByokContext | None, resumed: bool) -> None:
    """Task runner; any stage exception -> failed"""
    from engine.sources import fetch_source
    from engine.sources.base import SourceError

    lf = get_client()
    prev = ckp.load_checkpoint(task_id)
    title = prev.get("title") if prev else None
    tdir = ckp.task_dir(task_id)
    tdir.mkdir(parents=True, exist_ok=True)
    tasks.set(task_id, DubStatus.RUNNING, stage_index=int(start_stage), title=title)
    lf.update_current_span(input={"start_stage": start_stage.name.lower(), "resumed": resumed})
    try:
        # 1. download → src.bin (persisted in task dir, cleaned at terminal state + TTL)
        if start_stage <= Stage.DOWNLOAD:
            title = await _audio_download(task_id, url, tdir, resumed=resumed and start_stage is Stage.DOWNLOAD)
            lf.update_current_span(metadata={"title": title})  # tracing:trace 级元数据要落在根上

        # 2. transcribe → transcript.json (English segments)
        if start_stage <= Stage.TRANSCRIBE:
            units = await _audio_transcribe(task_id, url, tdir, title, byok,
                                            resumed=resumed and start_stage is Stage.TRANSCRIBE)
        else:
            # already transcribed
            units = ckp.read_stage_data(task_id, Stage.TRANSLATE)
        # 3. translate → translation.json (Chinese segments; Chinese sources pass through internally)
        if start_stage <= Stage.TRANSLATE:
            units = await _audio_translate(task_id, url, tdir, title, units, byok,
                                           resumed=resumed and start_stage is Stage.TRANSLATE)
        else:
            units = ckp.read_stage_data(task_id, Stage.CHUNK)
        # 4. chunk → units.json (narration units)
        if start_stage <= Stage.CHUNK:
            units_out = await _audio_chunk(task_id, url, tdir, title, units,
                                           resumed=resumed and start_stage is Stage.CHUNK)
        else:
            units_out = ckp.read_stage_data(task_id, Stage.SYNTH)
        # 5. synth → chunks/*.mp3 (stage granularity: resume reruns the whole stage, overwrite)
        if start_stage <= Stage.SYNTH:
            await _audio_synth(task_id, url, tdir, title, units_out, byok,
                               resumed=resumed and start_stage is Stage.SYNTH)
        # 6. concat → narration.mp3 (terminal state persisted first, cleanup last)
        await _audio_concat(task_id, url, tdir, title)
    except SourceError as e:
        _fail(task_id, url, title, e)
    except Exception as e:
        _fail(task_id, url, title, e)
        logger.error(f"narration task {task_id} failed: {e}")
    finally:
        # tracing:成败从任务注册表读回,写到根上(异常在上面接住,observe 看不到)
        t = tasks.get_task(task_id)
        status = t.status.name if t else "UNKNOWN"
        error = t.error if t else None
        lf.update_current_span(output={"status": status, "stage": t.stage_index if t else None, "error": error},
                               level=None if status == "COMPLETED" else "ERROR", status_message=error)
        logger.info(f"tracing: task {task_id} {status} | {lf.get_trace_url(trace_id=task_id) or ''}")


@observe(name="stage.download", as_type="span", capture_input=False, capture_output=False)
async def _audio_download(task_id: str, url: str, tdir, *, resumed: bool = False) -> str:
    from engine.sources import fetch_source
    src = await fetch_source(url)
    title = src.title
    tasks.set(task_id, title=title)
    shutil.copyfile(src.audio_path, tdir / "src.bin")
    src.audio_path.unlink(missing_ok=True)  # temp file deleted after use
    ckp.save_checkpoint(task_id, url=url, stage_index=int(Stage.TRANSCRIBE), title=title)
    get_client().update_current_span(
        metadata={"src_bytes": (tdir / "src.bin").stat().st_size, **_resumed_meta(resumed)})
    return title


@observe(name="stage.transcribe", as_type="span", capture_input=False, capture_output=False)
async def _audio_transcribe(task_id: str, url: str, tdir, title, byok, *, resumed: bool = False) -> list[str]:
    tasks.set(task_id, stage_index=int(Stage.TRANSCRIBE))
    audio = (tdir / "src.bin").read_bytes()
    units = await _transcribe(audio, task_id, await _byok_asr_provider(byok))
    ckp.write_stage_data(task_id, Stage.TRANSLATE, units)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(Stage.TRANSLATE), title=title)
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))  # path / segments 由 _transcribe 写
    return units


@observe(name="stage.translate", as_type="span", capture_input=False, capture_output=False)
async def _audio_translate(task_id: str, url: str, tdir, title, units: list[str], byok, *, resumed: bool = False) -> \
        list[str]:
    tasks.set(task_id, stage_index=int(Stage.TRANSLATE))
    units = await tsl.translate(units, endpoint=await _byok_llm_endpoint(byok))
    ckp.write_stage_data(task_id, Stage.CHUNK, units)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(Stage.CHUNK), title=title)
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))
    return units


@observe(name="stage.chunk", as_type="span", capture_input=False, capture_output=False)
async def _audio_chunk(task_id: str, url: str, tdir, title, units: list[str], *, resumed: bool = False) -> list[str]:
    tasks.set(task_id, stage_index=int(Stage.CHUNK))
    units_out = chunk(units, DUB.CHUNK_MAX)
    if not units_out:
        raise ValueError("empty transcription result, nothing to synthesize")
    ckp.write_stage_data(task_id, Stage.SYNTH, units_out)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(Stage.SYNTH), title=title)
    get_client().update_current_span(
        metadata={"segs_in": len(units), "units_out": len(units_out), **_resumed_meta(resumed)})
    return units_out


@observe(name="stage.synth", as_type="span", capture_input=False, capture_output=False)
async def _audio_synth(task_id: str, url: str, tdir, title, units_out: list[str], byok, *,
                       resumed: bool = False) -> None:
    tasks.set(task_id, stage_index=int(Stage.SYNTH))
    out_dir = tdir / "chunks"
    out_dir.mkdir(parents=True, exist_ok=True)
    provider = (await _byok_tts_provider(byok)) or get_tts_service().get()
    tts_retries = 0
    for i, text in enumerate(units_out):
        result, retries = await _synth_with_retry(provider, text)
        tts_retries += retries
        (out_dir / f"{i:04d}.mp3").write_bytes(result.audio)
    ckp.save_checkpoint(task_id, url=url, stage_index=int(Stage.CONCAT), title=title)
    get_client().update_current_span(metadata={"provider": provider.name, "units": len(units_out),
                                               "chars": sum(len(u) for u in units_out), "tts_retries": tts_retries,
                                               **_resumed_meta(resumed)})


@observe(name="stage.concat", as_type="span", capture_input=False, capture_output=False)
async def _audio_concat(task_id: str, url: str, tdir, title) -> None:
    tasks.set(task_id, stage_index=int(Stage.CONCAT))
    parts = sorted((tdir / "chunks").glob("*.mp3"))  # take from disk, do not depend on earlier branch vars
    final = tdir / "narration.mp3"
    await concat_mp3(parts, final)
    await storage.upload_artifacts(task_id, "audio")
    ckp.save_checkpoint(
        task_id,
        url=url,
        stage_index=len(Stage),
        status=DubStatus.COMPLETED,
        title=title)
    if not DUB.KEEP_ARTIFACTS:
        for p in parts:
            p.unlink(missing_ok=True)
        cd = tdir / "chunks"
        if cd.exists():
            cd.rmdir()
    else:
        logger.info(f"keeping artifacts: {tdir}/chunks ({len(parts)} TTS chunks)")
    tasks.set(
        task_id,
        DubStatus.COMPLETED,
        stage_index=len(Stage),
        audio_path=str(final),
        audio_bytes=final.stat().st_size)
    get_client().update_current_span(metadata={"output_bytes": final.stat().st_size})
    logger.info(f"narration task {task_id} completed: {final.stat().st_size}B")


async def _transcribe(audio: bytes, task_id: str, asr_provider=None) -> list[str]:
    """Audio bytes -> narration segment text list. Dual path reuses the asr domain (isomorphic to long_audio/tasks.py::_run)."""
    provider = asr_provider or get_asr_service().get(None)

    y = await asyncio.to_thread(load_audio, audio)
    duration = len(y) / ASR.SAMPLE_RATE
    if duration > ASR.LONG_MAX_DURATION_S:
        raise ValueError(
            f"audio {duration / 3600:.1f}h exceeds limit {ASR.LONG_MAX_DURATION_S / 3600:.0f}h"
        )
    threshold = getattr(provider, "max_segment_s", None) or ASR.LONG_THRESHOLD_S
    if duration < threshold:
        # Short-circuit whole audio: single element with full text (no pause boundaries, chunker as backstop)
        pcm = (np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        res = await _asr_whole(provider, task_id, pcm, duration)
        get_client().update_current_span(metadata={"path": "whole", "provider": provider.name})  # tracing
        return [res.text.strip()]
    del y

    segs, _ = await asyncio.to_thread(Segmenter().segment, audio)
    results = await Scheduler().transcribe_all(segs, provider, task_id=task_id)
    assembled = Assembler.assemble(results)
    get_client().update_current_span(  # tracing:分段事实写到当前 stage
        metadata={"path": "vad", "provider": provider.name, "segments": len(results),
                  "asr_failed": sum(1 for r in results if not r.ok)})
    # Failed segments ([transcription failed] placeholder) removed — never read placeholders aloud; all-failed falls into the post-chunk empty check
    return [s.text.strip() for s in assembled.segments if s.ok and s.text.strip()]
