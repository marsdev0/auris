"""Task registry (in-memory, single-process authoritative for runtime).

This is the read model for polling / callbacks / heartbeats, not the checkpoint: everything needed for resume lives in
object storage (dubbing/manifest.py). Registry loss on restart is harmless — the control plane re-dispatches from the
step records to any instance.
Nothing here may grow into "who runs what across the cluster": that is the control plane's table (engine_instance).
"""

import asyncio
import os
import shutil
import time

from engine.byok.schemas import ByokContext
from engine.config import DUB
from engine.dubbing import manifest
from engine.dubbing.types import DubStatus, DubbingTask, Step, VStep
from loguru import logger

_tasks: dict[str, DubbingTask] = {}


class BusyError(Exception):
    """Capacity full (MAX_CONCURRENT_TASKS). The control plane reads 503 and tries another instance."""


def task_dir(task_id: str):
    return DUB.DIR / task_id


def get_task(task_id: str) -> DubbingTask | None:
    return _tasks.get(task_id)


def set(task_id: str, status: DubStatus | None = None, step_index: int | None = None, **kw) -> None:
    t = _tasks.get(task_id)
    if t is None:
        return
    if status is not None:
        t.status = status
    if step_index is not None:
        t.step_index = step_index
    for k, v in kw.items():
        if v is not None:  # None 不覆盖:续跑时 title 还不知道,别把注册表里的擦掉
            setattr(t, k, v)
    t.updated_at = time.time()
    if status is not None or step_index is not None:
        from engine.dubbing import callbacks
        callbacks.fire(task_id)


def forget(task_id: str) -> None:
    """让位(租约丢了):注册表条目撤掉,后续轮询 404——这个任务现在归控制面重新安排。"""
    _tasks.pop(task_id, None)


def running_count() -> int:
    return sum(1 for t in _tasks.values() if t.status == DubStatus.RUNNING)


def _guess_kind(url: str) -> str:
    """URL-based task kind guess: bilibili/video extension → video, otherwise audio.
    Wrong guess backstop: after download a None video_path errors at copyfile into FAILED, visible."""
    from engine.sources import bilibili, direct
    if bilibili.match(url) or direct.is_video_url(url):
        return "video"
    return "audio"


def accept(task_id: str, url: str, kind: str, epoch: int, byok, callback_url: str | None) -> DubbingTask:
    """控制面派单入口,task_id 由控制面分配,engine 不再生成 uuid。
    准入的最终权威在这里:只有 engine 知道自己满不满(路由层的 503 只是提前挡一道)。"""
    from engine.dubbing import pipeline
    if running_count() >= DUB.MAX_CONCURRENT_TASKS:
        raise BusyError()
    if task_id in _tasks:
        live = _tasks[task_id]
        if epoch >= live.epoch:
            live.epoch = epoch  # 重派落到正在跑它的实例:采纳新派代次,已做的工作不重来
            if live.status in (DubStatus.COMPLETED, DubStatus.FAILED):
                # 已经终态了还被重派到这 = 终态回调没送达,控制面还以为它在跑(2026-12-09 验收场景 7):
                # 只补发终态(带新派代次),不重跑。以前这里什么都不做,租约反复过期,任务最后被标成 FAILED
                from engine.dubbing import callbacks  # callbacks 反向依赖 tasks,循环导入只能放在函数里
                callbacks.fire(task_id)
            return live
        raise ValueError(f"stale dispatch epoch {epoch} for live task {task_id} (running {live.epoch})")
    now = time.time()
    kind = kind or _guess_kind(url)
    task = DubbingTask(
        task_id=task_id,
        status=DubStatus.RUNNING,
        kind=kind,
        epoch=epoch,
        step_total=len(VStep) if kind == "video" else len(Step),
        url=url,
        callback_url=callback_url,
        created_at=now,
        updated_at=now)
    _tasks[task_id] = task
    logger.info(f"dubbing task {task_id} accepted: kind={kind} epoch={epoch} running={running_count()}")
    asyncio.create_task(_run(task_id, byok))
    return task


async def _run(task_id: str, byok: ByokContext | None) -> None:
    from engine.dubbing import pipeline
    t = _tasks.get(task_id)
    if t is None:
        return
    try:
        await pipeline.run(task_id, t.url or "", t.kind, byok=byok, epoch=t.epoch)
    except asyncio.CancelledError:
        raise  # 让位(心跳 409)或进程停机:管线不写 terminal,租约归控制面
    except Exception as e:  # 管线自己写终态;这里只兜住漏出来的(编程错误)
        logger.exception(f"dubbing task {task_id} crashed outside pipeline: {e}")


async def _acquire_janitor_lock() -> bool:
    """S3 弱锁(步骤 7):10 min 内没人持锁就写一个带时间戳的锁对象,再 list 一次确认自己最小。
    弱锁语义:最坏重复清一次,幂等无害——共享存储只让一个实例来扫,但正确性不靠它。"""
    store = manifest.store()
    prefix, now = "_janitor/", time.time()
    if any(now - ts < 600 for _, ts in store.list_markers(prefix)):
        return False
    key = f"{prefix}lock-{int(now)}-{os.getpid()}"
    store.put_marker(key)
    again = store.list_markers(prefix)
    win = min(again, key=lambda m: (m[1], m[0]))[0] == key  # 同秒写入靠 key 决胜
    if win:
        for k, ts in again:  # 顺手清过期的锁,不然一轮一个越积越多
            if now - ts >= 600:
                store.drop_marker(k)
    return win


async def _drop_stale_records(cutoff: float) -> None:
    """S3 上记录久未更新的任务 → drop manifest + data。按记录年龄判,不看自己的注册表:
    任何实例上在跑的任务记录都是新的,永远不会成为候选。"""
    for task_id in await asyncio.to_thread(manifest.store().list_tasks):
        p = await manifest.load_task_progress(task_id)
        if p.last_ts and p.last_ts < cutoff:
            await manifest.drop_task(task_id)
            logger.info(f"dropped stale records of dubbing task {task_id}")


async def cleanup_expired() -> None:
    """TTL 清理(启动一轮 + 每小时)。两段:
    ① 自己注册表里过期的任务 → 删本机 scratch 目录(各管各的);
    ② S3 上记录久未更新的任务 → drop manifest + data(共享存储:拿到弱锁的那一个来扫)。
    KEEP_ARTIFACTS=true 是本机调试:什么都不清。"""
    if DUB.KEEP_ARTIFACTS:
        logger.info("debug mode (KEEP_ARTIFACTS): TTL cleanup paused, task dirs managed manually")
        return
    while True:
        try:
            now = time.time()
            ttl = DUB.TASK_TTL_H * 3600
            expired = [tid for tid, t in _tasks.items() if now - t.updated_at > ttl]
            for tid in expired:
                _tasks.pop(tid)
                shutil.rmtree(task_dir(tid), ignore_errors=True)
            if expired:
                logger.info(f"cleaned {len(expired)} expired dubbing tasks")
            if await asyncio.to_thread(_acquire_janitor_lock):
                await _drop_stale_records(now - ttl)
        except Exception:
            logger.exception("cleanup round failed")
        await asyncio.sleep(3600)
