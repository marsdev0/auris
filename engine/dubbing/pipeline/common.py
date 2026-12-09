import asyncio

from loguru import logger

from engine.asr import gate
from engine.asr.audio import pcm_to_wav
from engine.byok.cache import get_user_provider_cache
from engine.byok.factory import build_asr_provider, build_tts_provider, build_llm_client
from engine.byok.schemas import ByokContext
from engine.config import DUB
from engine.dubbing import tasks, manifest
from engine.llm.client import LlmEndpoint
from engine.dubbing.tasks import DubStatus
from engine.telemetry.tracing import get_client, traced_generation

_TTS_RETRY = 3


async def _byok_asr_provider(byok: ByokContext | None):
    if not (byok and byok.asr):
        return None
    cfg = byok.asr
    return await get_user_provider_cache().get_or_build(
        byok.user_id,
        "asr",
        cfg.config_hash,
        lambda: build_asr_provider(cfg))


async def _byok_tts_provider(byok: ByokContext | None):
    if not (byok and byok.tts):
        return None
    cfg = byok.tts
    return await get_user_provider_cache().get_or_build(
        byok.user_id,
        "tts",
        cfg.config_hash,
        lambda: build_tts_provider(cfg))


async def _byok_llm_endpoint(byok: ByokContext | None) -> LlmEndpoint | None:
    if not (byok and byok.llm):
        return None
    cfg = byok.llm
    return await get_user_provider_cache().get_or_build(
        byok.user_id,
        "llm",
        cfg.config_hash,
        lambda: LlmEndpoint(client=build_llm_client(cfg, probe=False), model=cfg.model))


async def _fail(task_id: str, e: Exception, kind: str = "audio", epoch: int = 1) -> None:
    tasks.set(task_id, DubStatus.FAILED, error=str(e))
    t = tasks.get_task(task_id)
    try:
        await manifest.record_terminal(task_id, epoch, "failed", manifest.step_name(kind, t.step_index if t else 0), error=str(e)[:512], title=registry_title(task_id))
        await manifest.drop_intermediates(task_id)
    except Exception:
        logger.error("persist failure must not mask the original error")


def registry_title(task_id: str) -> str | None:
    """title 只住在注册表里(download 时 tasks.set 进去),管线各处要用时从这里取,不再层层传参。"""
    t = tasks.get_task(task_id)
    return t.title if t else None


def _trace_tags(kind: str, byok: ByokContext | None) -> list[str]:
    return [kind] + [f"byok:{k}" for k in ("llm", "tts", "asr") if getattr(byok, k, None)]


def _resumed_meta(resumed: bool) -> dict:
    return {"resumed": True} if resumed else {}


@traced_generation("asr.whole")
async def _asr_whole(provider, task_id: str | None, pcm: bytes, duration: float):
    """整段直传路径的一次 provider.transcribe; traced_generation 保证纯转写路径不产生孤儿"""
    lf = get_client()
    lf.update_current_generation(model=provider.name, input={"duration_s": round(duration, 3)})
    async with gate.short_lease(task_id):
        res = await provider.transcribe(pcm_to_wav(pcm))
    lf.update_current_generation(output={"text": res.text.strip(), "sentences": len(res.segments)},
                                 metadata={"attempts": 1})
    return res

async def _tts_backoff(attempt: int) -> None:
    await asyncio.sleep(attempt)  # 1s/2s linear backoff, no exponential needed for the free channel


async def _tts_retry(e: Exception, attempt: int) -> Exception:
    logger.warning(f"tts segment failed, attempt {attempt}/{_TTS_RETRY}: {e}")
    await _tts_backoff(attempt)
    return e


async def _synth_with_retry(provider, text: str):
    """返回 (result, 重试次数)。observe 版 metadata 只能合并不能累加,重试数由调用方累加后一次写。
    每次调用限时 DUB.TTS_TIMEOUT_S:这里只接得住"抛异常"的失败,接不住"永远不返回"的调用——edge-tts 的
    音频流中途停了就是后者(2026-12-09 e2e:第 32 个单元挂了 13 min,心跳照常续租,没人来救)。"""
    last: Exception | None = None
    for attempt in range(1, _TTS_RETRY + 1):
        try:
            return await asyncio.wait_for(provider.synthesize(text), timeout=DUB.TTS_TIMEOUT_S), attempt - 1
        except asyncio.TimeoutError:
            last = await _tts_retry(RuntimeError(f"TTS timed out after {DUB.TTS_TIMEOUT_S}s"), attempt)
        except Exception as e:  # edge-tts transient failures (rate limit/disconnect), backoff retry
            last = await _tts_retry(e, attempt)
    raise RuntimeError(f"TTS retries exhausted: {last}")


async def run(task_id: str, url: str, kind: str, *, byok: ByokContext | None = None, epoch: int = 1) -> None:
    """tasks.accept 的唯一入口:按形态分派。放模块末尾——video / audio 反向 import 本模块。"""
    if kind == "video":
        from engine.dubbing.pipeline.video import run_video
        await run_video(task_id, url, byok=byok, epoch=epoch)
    else:
        from engine.dubbing.pipeline.audio import run_audio
        await run_audio(task_id, url, byok=byok, epoch=epoch)
