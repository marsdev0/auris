"""callbacks.fire/_push 的纪律(P13-D3 推模式):无 callback_url 不发;2xx 一次成功;5xx 退避重试 4 次后放弃且不抛;
404 不重试;set() 只在状态/阶段变化时触发。不碰网络(httpx.MockTransport)。

跑法(仓库根目录):uv run pytest tests/engine/test_callbacks.py -v
"""
import asyncio
import json

import httpx
import pytest

import engine.dubbing.callbacks as cb
import engine.dubbing.tasks as tasks
from engine.dubbing.types import DubStatus

URL = "http://ai:8081/internal/dubbing/event?token=" + "a" * 32


@pytest.fixture(autouse=True)
def _clean_registry():
    tasks._tasks.clear()
    cb._inflight.clear()
    yield
    tasks._tasks.clear()


def _install(monkeypatch, status):
    """httpx.AsyncClient → MockTransport(固定返回 status);退避清零,否则 5xx 用例要真等 15 s。"""
    monkeypatch.setattr(cb, "_BACKOFF_S", (0, 0, 0, 0))
    seen = []
    real = httpx.AsyncClient
    monkeypatch.setattr(cb.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda req: (seen.append(req), httpx.Response(status))[1]), **kw))
    return seen


def _task(task_id="t1", callback_url=URL, **kw):
    tasks._tasks[task_id] = tasks.DubbingTask(task_id=task_id, created_at=0.0, updated_at=0.0,
                                              callback_url=callback_url, **kw)
    return task_id


async def _fire_and_wait(task_id):
    cb.fire(task_id)
    await asyncio.gather(*cb._inflight)      # 在途任务全部落地再断言


def test_no_callback_url_sends_nothing(monkeypatch):
    seen = _install(monkeypatch, 200)
    asyncio.run(_fire_and_wait(_task(callback_url=None)))   # 旧任务 / 本机排障提交
    assert seen == []


def test_ok_pushes_public_snapshot_once(monkeypatch):
    seen = _install(monkeypatch, 200)
    asyncio.run(_fire_and_wait(_task(status=DubStatus.RUNNING, stage_index=3)))

    assert len(seen) == 1
    assert str(seen[0].url) == URL
    body = json.loads(seen[0].content)
    assert body["event"] == "stage"
    assert body["task"]["stage_index"] == 3
    assert "callback_url" not in body["task"]   # 含 token,绝不外泄


def test_server_error_retries_four_times_then_gives_up_without_raising(monkeypatch):
    seen = _install(monkeypatch, 500)
    asyncio.run(_fire_and_wait(_task(status=DubStatus.COMPLETED)))   # 不抛 = 回写永不影响任务成败
    assert len(seen) == cb._RETRY


def test_404_is_not_retried(monkeypatch):
    seen = _install(monkeypatch, 404)
    asyncio.run(_fire_and_wait(_task()))
    assert len(seen) == 1


def test_set_fires_only_on_status_or_stage_change(monkeypatch):
    fired = []
    monkeypatch.setattr(cb, "fire", lambda tid: fired.append(tid))
    tid = _task()
    tasks.set(tid, title="下载完成只改标题")     # 不推
    tasks.set(tid, stage_index=2)               # 推
    tasks.set(tid, DubStatus.FAILED, error="x")  # 推
    assert fired == [tid, tid]


def test_consecutive_sets_without_yield_push_each_state(monkeypatch):
    """相邻 stage 纯 CPU 不让出 loop(RESPLIT→SYNTH):快照必须在 fire 那一刻取,否则两次都推后一个状态(e2e 实测)。"""
    seen = _install(monkeypatch, 200)
    tid = _task(status=DubStatus.RUNNING, stage_index=3)

    async def run():
        tasks.set(tid, stage_index=4)       # 同步,不让出 loop
        tasks.set(tid, stage_index=5)
        await asyncio.gather(*cb._inflight)

    asyncio.run(run())
    assert sorted(json.loads(r.content)["task"]["stage_index"] for r in seen) == [4, 5]
