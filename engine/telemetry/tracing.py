import asyncio
from contextvars import ContextVar
from functools import wraps
from typing import Any

from langfuse import get_client as _sdk_client
from langfuse import observe, propagate_attributes  # noqa: F401  observe / propagate_attributes 原样转出 SDK 的
from loguru import logger

# "活动任务":配音管线在跑时为 task_id,纯转写路径为 None
active_task: ContextVar[str | None] = ContextVar("auris_tracing_active_task", default=None)


class _NoClient:
    def __getattr__(self, _: str) -> Any:
        return lambda *a, **k: None


_NO_CLIENT = _NoClient()


def get_client() -> Any:
    """只给被追踪函数的函数体用。有活动任务 → SDK 客户端;没有 → 空对象。"""
    return _sdk_client() if active_task.get() is not None else _NO_CLIENT

def traced_generation(name: str):
    """generation 专用装饰器:没有活动任务就直接调原函数——observe 本身做不到这一点。"""
    def deco(f):
        traced = observe(name=name, as_type="generation", capture_input=False, capture_output=False)(f)
        if asyncio.iscoroutinefunction(f):
            @wraps(f)
            async def aw(*a, **k):
                return await (traced(*a, **k) if active_task.get() is not None else f(*a, **k))
            return aw

        @wraps(f)
        def w(*a, **k):
            return traced(*a, **k) if active_task.get() is not None else f(*a, **k)
        return w

    return deco

async def init() -> None:
    """lifespan 启动:auth_check 一次(不可达时抛异常、key 错时返回 False,都只告警不拦启动),顺带把 project id 缓存住。"""
    def _check() -> None:
        c = _sdk_client()
        try:
            ok = bool(c.auth_check())
        except Exception as e:
            logger.warning(f"tracing: Langfuse 不可达({e!r});span 会在后台重试导出。检查 LANGFUSE_BASE_URL / NO_PROXY")
            return
        if not ok:
            logger.warning("tracing: auth check failed; 检查 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY")
            return
        try:
            c.get_trace_url(trace_id="0" * 32)  # 同步网络调用,启动时做一次
        except Exception:
            pass
        logger.info("tracing: enabled")

    await asyncio.to_thread(_check)


async def shutdown() -> None:
    """lifespan 关闭:限时 flush,绝不拖住退出。kill -9 不经过这里。"""
    try:
        await asyncio.wait_for(asyncio.to_thread(_sdk_client().shutdown), timeout=3)
        logger.info("tracing: flushed on shutdown")
    except Exception as e:
        logger.warning(f"tracing: flush on shutdown timed out or failed ({e!r}); continuing")