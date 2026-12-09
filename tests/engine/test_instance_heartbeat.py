"""任务心跳循环(P13-D2 步骤 5)的纪律:capability URL(/event → /heartbeat)+ 派代次和进度;409 = 让位
(cancel 管线、撤注册表条目、LeaseLost);网络失败 / 5xx / 404 不弃疗,下一轮照跳。
不碰网络(httpx.MockTransport),心跳周期调成 10 ms。
跑法(仓库根目录):uv run pytest tests/engine/test_instance_heartbeat.py -v
"""
import asyncio
import json

import httpx
import pytest

import engine.dubbing.instance as inst
import engine.dubbing.tasks as tasks
from engine.config import DUB
from engine.dubbing import manifest
from engine.dubbing.types import DubStatus, VStep

TOKEN_URL = "http://ai:8081/internal/dubbing/event?token=" + "b" * 32


@pytest.fixture(autouse=True)
def _fast_and_clean(monkeypatch):
    monkeypatch.setattr(DUB, "HEARTBEAT_S", 0.01)
    tasks._tasks.clear()
    yield
    tasks._tasks.clear()


def _install(monkeypatch, respond):
    """httpx.AsyncClient → MockTransport;respond(request) 返回 Response 或抛异常(模拟网络错误)。seen 记录 (url, body)。"""
    seen = []
    real = httpx.AsyncClient

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return respond(request)

    monkeypatch.setattr(inst.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def _task(**kw):
    kw.setdefault("task_id", "hb1")
    kw.setdefault("callback_url", TOKEN_URL)
    kw.setdefault("epoch", 1)
    tasks._tasks[kw["task_id"]] = tasks.DubbingTask(status=DubStatus.RUNNING, kind="video", created_at=0.0, updated_at=0.0, **kw)
    return tasks._tasks[kw["task_id"]]


def test_beats_capability_url_with_epoch_and_progress(monkeypatch):
    seen = _install(monkeypatch, lambda req: httpx.Response(200))

    async def go():
        t = _task(epoch=3, step_index=int(VStep.SYNTH), units_total=9)   # 心跳里报 step 名,不是下标
        p = manifest.TaskProgress()
        p.done_units[("synth", 0)] = {}
        p.done_units[("synth", 1)] = {}
        hb = asyncio.create_task(inst.task_heartbeat_loop(t, p, None))
        await asyncio.sleep(0.08)
        p.done_units[("synth", 2)] = {}                       # 管线做完了一个新单元:心跳必须跟着涨(盯的是同一个对象)
        await asyncio.sleep(0.08)
        hb.cancel()                                           # 管线结束时的收摊方式
        with pytest.raises(asyncio.CancelledError):
            await hb

    asyncio.run(go())
    assert len(seen) >= 6                                     # 没有失败就一直跳
    url, body = seen[0]
    assert url == TOKEN_URL.replace("/event?", "/heartbeat?")
    assert body == {"task_id": "hb1", "epoch": 3, "step": "synth", "units_done": 2, "units_total": 9}
    assert seen[-1][1]["units_done"] == 3                     # 2026-12-09 回归:以前心跳盯的是另一份 progress,这个数永远不变


def test_409_yields_cancels_pipeline_and_forgets_task(monkeypatch):
    _install(monkeypatch, lambda req: httpx.Response(409))

    async def go():
        t = _task(epoch=1)
        pipe = asyncio.create_task(asyncio.sleep(60))         # 管线协程的替身:被 cancel 就结束
        hb = asyncio.create_task(inst.task_heartbeat_loop(t, manifest.TaskProgress(), pipe))
        with pytest.raises(inst.LeaseLost):
            await hb
        with pytest.raises(asyncio.CancelledError):           # 让位 = 管线被取消(它对 CancelledError 不写 terminal)
            await pipe
        assert tasks.get_task("hb1") is None                  # 注册表条目已撤,后续轮询 404

    asyncio.run(go())


def test_network_error_5xx_404_keep_beating(monkeypatch):
    n = []

    def respond(request):
        n.append(1)
        if len(n) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(503) if len(n) == 2 else httpx.Response(404) if len(n) == 3 else httpx.Response(200)

    seen = _install(monkeypatch, respond)

    async def go():
        t = _task(epoch=1)
        hb = asyncio.create_task(inst.task_heartbeat_loop(t, manifest.TaskProgress(), None))
        await asyncio.sleep(0.08)
        hb.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hb

    asyncio.run(go())
    assert len(seen) >= 5 and len(n) >= 4                     # 三次失败都没停手
    assert tasks.get_task("hb1") is not None                  # 只有 409 才撤条目
