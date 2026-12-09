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
from engine.dubbing import instance, manifest, tasks
from engine.dubbing import translate as tsl
from engine.dubbing.chunker import chunk
from engine.dubbing.concat import concat_mp3
from engine.dubbing.tasks import DubStatus
from engine.dubbing.types import Step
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


async def run_audio(task_id: str, url: str, byok: ByokContext | None = None, epoch: int = 1) -> None:
    progress = await manifest.load_task_progress(task_id)  # 从哪续、哪些 unit 做了,全由记录归约决定;只加载这一次,传给 _audio_root(心跳盯的也是它)
    resumed = bool(progress.done_steps)
    active_task.set(task_id)  # tracing
    t = tasks.get_task(task_id)
    # 心跳是独立协程(管线卡在 TTS 重试里心跳也照发)。让位 = 心跳协程 cancel 管线协程:
    # CancelledError 不走 _audio_root 的 except Exception,不写 terminal;原因(LeaseLost)在 finally 里收
    hb = (asyncio.create_task(instance.task_heartbeat_loop(t, progress, asyncio.current_task()))
          if t and t.callback_url else None)
    try:
        with propagate_attributes(session_id=task_id,
                                  user_id=str(byok.user_id) if byok else None,
                                  tags=_trace_tags("audio", byok), trace_name="dubbing.audio"):
            # langfuse_trace_id 是 observe 唯一指定 trace_id 的方式:trace_id = task_id,续跑 / 重派落同一条 trace
            await _audio_root(task_id, url, byok, progress, resumed, epoch, langfuse_trace_id=task_id)
    finally:
        active_task.set(None)
        if hb:
            hb.cancel()
            outcome = (await asyncio.gather(hb, return_exceptions=True))[0]  # 收摊:吃掉 LeaseLost / CancelledError
            if isinstance(outcome, instance.LeaseLost):
                logger.warning(f"lease lost, yielding: {outcome}")


@observe(name="dubbing.audio", as_type="chain", capture_input=False, capture_output=False)
async def _audio_root(task_id: str, url: str, byok: ByokContext | None, progress: manifest.TaskProgress,
                      resumed: bool, epoch: int) -> None:
    """Task runner; any step exception -> failed"""
    lf = get_client()
    tdir = tasks.task_dir(task_id)
    tdir.mkdir(parents=True, exist_ok=True)
    # progress 由 run_audio 加载一次后传进来:心跳协程和管线必须盯同一个对象——以前这里又加载一份,
    # 心跳报的 units_done 恒为启动时的快照(2026-12-09 e2e 发现)
    tasks.set(task_id, DubStatus.RUNNING, title=progress.meta.get("title"))  # 续跑 / 重派时 title 从记录里来
    if progress.terminal:
        # 终态回调丢过:重派到这 → 只补发(tasks.set 触发回调),不重跑
        term = progress.terminal
        tasks.set(task_id, DubStatus[term["status"].upper()], error=term.get("error"),
                  step_index=len(Step) if term["status"] == "completed" else None,
                  title=term.get("title"), audio_bytes=term.get("audio_bytes"))
        return
    start_step = progress.next_step(manifest.AUDIO_STEPS) + 1  # 0..5 → 1..6(TRANSCRIBE..CONCAT);全做完 = 6 → 只重跑 concat
    lf.update_current_span(input={"start_step": Step(min(start_step, len(Step) - 1)).name.lower(), "resumed": resumed})
    try:
        # 1. download → src.bin (local scratch, not externalized: new instance re-downloads, ~10 s)
        if start_step <= Step.TRANSCRIBE:
            await _audio_download(task_id, url, tdir)
            lf.update_current_span(metadata={"title": registry_title(task_id)})  # tracing:trace 级元数据要落在根上
        # 2. transcribe → transcript.json (English segments)
        if start_step <= Step.TRANSCRIBE:
            units = await _audio_transcribe(task_id, url, tdir, byok, epoch=epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "transcribe", "transcript.json", tdir / "transcript.json")
            units = manifest.read_json(path)
        # 3. translate → translation.json (Chinese segments; Chinese sources pass through internally)
        if start_step <= Step.TRANSLATE:
            units = await _audio_translate(task_id, tdir, units, byok, epoch=epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "translate", "translation.json", tdir / "translation.json")
            units = manifest.read_json(path)
        # 4. chunk → units.json (narration units)
        if start_step <= Step.CHUNK:
            units_out = await _audio_chunk(task_id, tdir, units, epoch=epoch, resumed=resumed)
        else:
            path = await manifest.fetch_output(task_id, progress, "chunk", "units.json", tdir / "units.json")
            units_out = manifest.read_json(path)
        # 5. synth → chunks/*.mp3 (unit level: done units are fetched back / reused, never re-synthesized)
        if start_step <= Step.SYNTH:
            await _audio_synth(task_id, tdir, units_out, byok, progress, epoch=epoch, resumed=resumed)
        # 6. concat → narration.mp3 (terminal record first, cleanup last)
        await _audio_concat(task_id, tdir, units_out, epoch=epoch)
    except asyncio.CancelledError:
        raise  # 让位(心跳 409)或进程停机:不写 terminal,租约归控制面
    except Exception as e:
        await _fail(task_id, e, epoch=epoch)
        logger.error(f"narration task {task_id} failed: {e}")
    finally:
        # tracing:成败从任务注册表读回,写到根上(异常在上面接住,observe 看不到)
        t = tasks.get_task(task_id)
        status = t.status.name if t else "UNKNOWN"
        error = t.error if t else None
        lf.update_current_span(output={"status": status, "step": t.step_index if t else None, "error": error},
                               level=None if status == "COMPLETED" else "ERROR", status_message=error)
        logger.info(f"tracing: task {task_id} {status} | {lf.get_trace_url(trace_id=task_id) or ''}")


@observe(name="step.download", as_type="span", capture_input=False, capture_output=False)
async def _audio_download(task_id: str, url: str, tdir) -> None:
    from engine.sources import fetch_source
    src = await fetch_source(url)
    tasks.set(task_id, title=src.title)
    shutil.copyfile(src.audio_path, tdir / "src.bin")
    src.audio_path.unlink(missing_ok=True)  # temp file deleted after use
    get_client().update_current_span(metadata={"src_bytes": (tdir / "src.bin").stat().st_size})


@observe(name="step.transcribe", as_type="span", capture_input=False, capture_output=False)
async def _audio_transcribe(task_id: str, url: str, tdir, byok, *, epoch: int = 1, resumed: bool = False) -> list[str]:
    tasks.set(task_id, step_index=int(Step.TRANSCRIBE))
    units = await _transcribe((tdir / "src.bin").read_bytes(), task_id, await _byok_asr_provider(byok))
    path = tdir / "transcript.json"
    manifest.write_json(path, units)
    # 第一条带 url / task_kind / title 的记录:url / task_kind 是审计信息,title 给续跑的实例还原到注册表
    await manifest.commit_step(task_id, epoch, "transcribe", {"transcript.json": path},
                               url=url, task_kind="audio", title=registry_title(task_id))
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))  # path / segments 由 _transcribe 写
    return units


@observe(name="step.translate", as_type="span", capture_input=False, capture_output=False)
async def _audio_translate(task_id, tdir, units: list[str], byok, *, epoch: int = 1, resumed: bool = False) -> list[str]:
    tasks.set(task_id, step_index=int(Step.TRANSLATE))
    units = await tsl.translate(units, endpoint=await _byok_llm_endpoint(byok))
    path = tdir / "translation.json"
    manifest.write_json(path, units)
    await manifest.commit_step(task_id, epoch, "translate", {"translation.json": path})
    if resumed:
        get_client().update_current_span(metadata=_resumed_meta(resumed))
    return units


@observe(name="step.chunk", as_type="span", capture_input=False, capture_output=False)
async def _audio_chunk(task_id, tdir, units: list[str], *, epoch: int = 1, resumed: bool = False) -> list[str]:
    tasks.set(task_id, step_index=int(Step.CHUNK))
    units_out = chunk(units, DUB.CHUNK_MAX)
    if not units_out:
        raise ValueError("empty transcription result, nothing to synthesize")
    path = tdir / "units.json"
    manifest.write_json(path, units_out)
    await manifest.commit_step(task_id, epoch, "chunk", {"units.json": path})
    get_client().update_current_span(
        metadata={"segs_in": len(units), "units_out": len(units_out), **_resumed_meta(resumed)})
    return units_out


@observe(name="step.synth", as_type="span", capture_input=False, capture_output=False)
async def _audio_synth(task_id, tdir, units_out: list[str], byok, progress: manifest.TaskProgress,
                       *, epoch: int = 1, resumed: bool = False) -> None:
    """唯一的单元级 step:每个 unit 先产物后 unit-done 记录;重派到这,做了的 unit 直接拉回(新实例)或复用(同机)。"""
    tasks.set(task_id, step_index=int(Step.SYNTH), units_total=len(units_out))
    out_dir = tdir / "chunks"
    out_dir.mkdir(parents=True, exist_ok=True)
    provider = (await _byok_tts_provider(byok)) or get_tts_service().get()
    tts_retries = 0
    reused = 0
    for i, text in enumerate(units_out):
        dst = out_dir / f"{i:04d}.mp3"
        if progress.unit_done("synth", i):
            if not dst.is_file():
                await manifest.fetch_unit(task_id, progress, "synth", i, dst)
            reused += 1
            continue
        result, retries = await _synth_with_retry(provider, text)
        tts_retries += retries
        dst.write_bytes(result.audio)
        key = await manifest.put_unit(task_id, epoch, "synth", i, dst, "mp3")
        progress.done_units[("synth", i)] = {"key": key}  # 就地更新:心跳计数立刻对
    if reused:  # 验收演练 grep 这一行(resume synth from unit N)
        logger.info(f"task {task_id}: resume synth from unit {reused}, {len(units_out) - reused} to synthesize")
    await manifest.commit_step(task_id, epoch, "synth", {})
    get_client().update_current_span(metadata={"provider": provider.name, "units": len(units_out),
                                               "chars": sum(len(u) for u in units_out), "tts_retries": tts_retries,
                                               "units_reused": reused, **_resumed_meta(resumed)})


@observe(name="step.concat", as_type="span", capture_input=False, capture_output=False)
async def _audio_concat(task_id, tdir, units_out: list[str], *, epoch: int = 1) -> None:
    tasks.set(task_id, step_index=int(Step.CONCAT))
    parts = sorted((tdir / "chunks").glob("*.mp3"))  # take from disk, do not depend on earlier branch vars
    final = tdir / "narration.mp3"
    await concat_mp3(parts, final)
    await storage.upload_artifacts(task_id, "audio")
    # 终态记录带上 title / 产物大小:重启自扫还原只读条目、回调丢失后重派补发,都靠这一条
    await manifest.record_terminal(task_id, epoch, "completed", "concat",
                                   title=registry_title(task_id), audio_bytes=final.stat().st_size)
    await manifest.drop_intermediates(task_id)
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
        step_index=len(Step),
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
    get_client().update_current_span(  # tracing:分段事实写到当前 step
        metadata={"path": "vad", "provider": provider.name, "segments": len(results),
                  "asr_failed": sum(1 for r in results if not r.ok)})
    # Failed segments ([transcription failed] placeholder) removed — never read placeholders aloud; all-failed falls into the post-chunk empty check
    return [s.text.strip() for s in assembled.segments if s.ok and s.text.strip()]
