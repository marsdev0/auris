"""任务状态回流
"""
import asyncio

import httpx
from loguru import logger

from engine.dubbing import tasks
from engine.dubbing.types import DubStatus

_RETRY = 4
_BACKOFF_S = (1, 2, 4, 8)
_TIMEOUT = httpx.Timeout(5.0, connect=2.0)

# 持有在途任务引用:event loop 对 task 只持弱引用,不持有的话 fire-and-forget 的任务可能中途被 GC
_inflight: set[asyncio.Task] = set()


def _event_of(status: DubStatus) -> str:
    return {DubStatus.COMPLETED: "done", DubStatus.FAILED: "failed"}.get(status, "progress")


def fire(task_id: str) -> None:
    t = tasks.get_task(task_id)
    if t is None or not t.callback_url:
        return
    # 快照必须在 fire 这一刻取:相邻两个 step 可能是纯 CPU、不让出 loop(RESPLIT→SYNTH),
    # 放到 _push 里再取会把两次都拍成后一个状态
    body = {"event": _event_of(t.status), "task": t.to_public()}
    task = asyncio.create_task(_push(task_id, t.callback_url, body))
    # 不要让后台任务跑到一半被垃圾回收
    # 先持有强引用，跑完自动撤掉引用
    _inflight.add(task)
    task.add_done_callback(_inflight.discard)


async def _push(task_id: str, url: str, body: dict) -> None:
    for attempt in range(1, _RETRY + 1):
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as c:  # 同 instance.py:回调是发往控制面的,不经代理
                r = await c.post(url, json=body)
                if r.status_code < 300:
                    return
                if r.status_code < 500:
                    logger.warning(f"callback {task_id}: HTTP {r.status_code}, not retrying")
                    return
                raise RuntimeError(f"HTTP {r.status_code}")
        except Exception as e:   # 连接拒绝 / 超时 / 5xx:退避重试
            logger.warning(f"callback {task_id} attempt {attempt}/{_RETRY} failed: {e!r}")
            if attempt < _RETRY:
                await asyncio.sleep(_BACKOFF_S[attempt - 1])
    logger.error(f"callback {task_id} gave up after {_RETRY} attempts; frontend poll will repair")
