"""重派落回原实例(验收场景 7 的另一半,2026-12-09 演练发现):注册表里已经终态的任务被重派到这,
只补发终态回调(带新派代次)、不重跑;还在跑的只采纳新派代次;旧派代次照旧拒绝。
以前 accept 对终态任务只采纳派代次、什么都不做——终态回调丢过一次的任务就再也补不回来,租约反复过期,
最后被标成 FAILED(redispatch limit),而产物其实早在 S3 上。不碰网络:callbacks._push 换成记录器。
跑法(仓库根目录):uv run pytest tests/engine/test_redispatch_terminal.py -v
"""
import asyncio

import pytest

import engine.dubbing.callbacks as cb
import engine.dubbing.tasks as tasks
from engine.dubbing.types import DubStatus

URL = "http://ai:8081/internal/dubbing/event?token=" + "c" * 32


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    tasks._tasks.clear()

    async def no_run(task_id, byok):
        raise AssertionError("重派不该重跑")

    monkeypatch.setattr(tasks, "_run", no_run)
    yield
    tasks._tasks.clear()


@pytest.fixture
def sent(monkeypatch):
    """callbacks._push 的替身:记下 (task_id, body)。"""
    got = []

    async def record(task_id, url, body):
        got.append((task_id, body))

    monkeypatch.setattr(cb, "_push", record)
    return got


def _live(status, epoch=1):
    tasks._tasks["t1"] = tasks.DubbingTask(task_id="t1", status=status, kind="audio", epoch=epoch,
                                           created_at=0.0, updated_at=0.0, callback_url=URL)
    return tasks._tasks["t1"]


def test_redispatch_of_completed_task_only_resends_terminal(sent):
    done = _live(DubStatus.COMPLETED, epoch=1)

    async def go():
        back = tasks.accept("t1", "http://x/a.mp3", "audio", 2, None, URL)
        await asyncio.sleep(0)                                        # fire() 创建的补发协程跑完
        return back

    back = asyncio.run(go())
    assert back is done and done.epoch == 2                           # 采纳新派代次
    assert [(i, b["event"], b["task"]["epoch"]) for i, b in sent] == [("t1", "done", 2)]   # 终态带着新派代次补发了一次


def test_redispatch_of_failed_task_resends_failed(sent):
    _live(DubStatus.FAILED, epoch=3)

    async def go():
        tasks.accept("t1", "http://x/a.mp3", "audio", 4, None, URL)
        await asyncio.sleep(0)

    asyncio.run(go())
    assert [b["event"] for _, b in sent] == ["failed"] and sent[0][1]["task"]["epoch"] == 4


def test_redispatch_of_running_task_adopts_epoch_silently(sent):
    run = _live(DubStatus.RUNNING, epoch=1)

    async def go():
        back = tasks.accept("t1", "http://x/a.mp3", "audio", 2, None, URL)
        await asyncio.sleep(0)
        return back

    assert asyncio.run(go()) is run and run.epoch == 2 and sent == []   # 还在跑:不补发、不重跑


def test_stale_epoch_is_rejected(sent):
    _live(DubStatus.RUNNING, epoch=2)
    with pytest.raises(ValueError):
        tasks.accept("t1", "http://x/a.mp3", "audio", 1, None, URL)
    assert sent == []
