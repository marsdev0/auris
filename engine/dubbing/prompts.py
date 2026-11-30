"""prompt 解析：Langfuse production 标签优先，代码文本兜底。

与 tracing 门面（engine.telemetry.tracing.get_client）解耦：取 prompt 不是 tracing，不受"有没有活动任务"控制。
"""
import asyncio
from dataclasses import dataclass

# 不走 tracing 门面：门面在无活动任务时返回空对象（get_prompt→None），而取 prompt 不是 tracing，
# tests/test_translate.py 直接调 translate() 时也要能取；不要"统一"成门面
from langfuse import get_client as _langfuse_client
from langfuse import propagate_attributes
from langfuse.model import TextPromptClient
from loguru import logger

# 三个 prompt 的 Langfuse name;与 scripts/seed_prompts.py 共用
PROMPT_AUDIO_BATCH = "dub/translate/audio-batch"
PROMPT_SINGLE = "dub/translate/single"
PROMPT_VIDEO_BATCH = "dub/translate/video-batch"

PRODUCTION = "production"
_TTL_S = 60  # SDK 默认值,显式写出:过期后第一次调用仍返回旧值,第二次才换


@dataclass(frozen=True)
class ResolvedPrompt:
    text: str
    client: TextPromptClient | None  # None = 用了代码兜底，不建 trace 关联


async def resolve(name: str, fallback: str, *, label: str = PRODUCTION) -> ResolvedPrompt:
    """按 label 取 prompt；Langfuse 不可达 / label 缺失 / 未配置 → 代码文本。

    get_prompt 是同步网络调用（60s 内存缓存），放 to_thread 不卡事件循环。
    is_fallback 为 True 的两种情形：冷启动不可达，或 label 缺失（404 被 fallback 吞掉）。
    """
    try:
        p = await asyncio.to_thread(_langfuse_client().get_prompt, name,
                                    type="text", label=label, fallback=fallback, cache_ttl_seconds=_TTL_S)
    except Exception as e:  # 未配 key / SDK 被禁用 / 任何意外
        logger.warning(f"prompt '{name}' -> code fallback: {e!r}")
        return ResolvedPrompt(fallback, None)
    if p is None or p.is_fallback:
        logger.warning(f"prompt '{name}' -> code fallback (Langfuse unreachable or label '{label}' missing)")
        return ResolvedPrompt(fallback, None)
    return ResolvedPrompt(p.compile(), p)


def link(p: ResolvedPrompt):
    """把 prompt 版本关联到作用域内所有 generation；兜底时 prompt=None 即空操作。"""
    return propagate_attributes(prompt=p.client)


def ref(name: str, p: ResolvedPrompt) -> str:
    """给 span metadata 用的版本标识:"name@v3" / "name@fallback"。"""
    return f"{name}@v{p.client.version}" if p.client else f"{name}@fallback"


async def keep_warm(names: list[str], *, every_s: float = 30.0) -> None:
    """后台保温：定时get_prompt，让'过期后第一次返回旧值'发生在这里"""
    while True:
        for n in names:
            try:
                await asyncio.to_thread(_langfuse_client().get_prompt, n, type="text", label=PRODUCTION, cache_ttl_seconds=_TTL_S)
            except Exception:
                pass
        await asyncio.sleep(every_s)
