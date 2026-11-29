import asyncio

from loguru import logger

from engine.asr import gate
from engine.asr.audio import pcm_to_wav
from engine.byok.cache import get_user_provider_cache
from engine.byok.factory import build_asr_provider, build_tts_provider, build_llm_client
from engine.byok.schemas import ByokContext
from engine.dubbing import tasks
from engine.llm.client import LlmEndpoint
from engine.dubbing.tasks import DubStatus
from engine.dubbing import checkpoint as ckp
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


def _fail(task_id: str, url: str, title: str | None, e: Exception, kind: str = "audio") -> None:
    tasks.set(task_id, DubStatus.FAILED, error=str(e))
    t = tasks.get_task(task_id)
    try:
        ckp.save_checkpoint(
            task_id,
            url=url,
            title=title,
            stage_index=t.stage_index if t else 0,
            status=DubStatus.FAILED,
            kind=kind,
        )
    except Exception:
        pass  # persist failure must not mask the original error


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

async def _synth_with_retry(provider, text: str):
    """返回 (result, 重试次数)。observe 版 metadata 只能合并不能累加,重试数由调用方累加后一次写。"""
    last: Exception | None = None
    for attempt in range(1, _TTS_RETRY + 1):
        try:
            return await provider.synthesize(text), attempt - 1
        except Exception as e:  # edge-tts transient failures (rate limit/disconnect), backoff retry
            last = e
            logger.warning(f"tts segment failed, attempt {attempt}/{_TTS_RETRY}: {e}")
            await asyncio.sleep(attempt)  # 1s/2s linear backoff, no exponential needed for the free channel
    raise RuntimeError(f"TTS retries exhausted: {last}")