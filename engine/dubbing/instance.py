"""实例注册与心跳(P13-D2 步骤 3、5)。

启动即注册,之后每 HEARTBEAT_S 上报 running / slots_free;心跳 404 = 控制面没有本实例的行(engine_instance 在 MySQL、ai 侧 InstanceRegistry 无缓存,ai 重启不会丢行;404 只在行被删 / 库重建时出现)→ 下一轮重注册把行建回来;ai 不可达只 warning——
engine 照跑,只是不被派新单。CONTROL_BASE_URL 由 main.py 检查:没配是配置错误,报错、不起这个循环。
任务心跳走 capability URL(callback_url 把 /event 换成 /heartbeat),token 即鉴权。engine 不决定谁跑什么:
那是控制面的事(engine_instance 表);这里只有 HTTP 客户端,没有 DB、没有消息队列。
"""

import asyncio

import httpx
from loguru import logger

from engine.config import APP, DUB
from engine.dubbing import manifest, tasks  # manifest:task_heartbeat_loop 里算当前 step 名

_TIMEOUT = httpx.Timeout(5.0, connect=2.0)


def _headers() -> dict:
    return {"X-Internal-Token": DUB.INTERNAL_TOKEN} if DUB.INTERNAL_TOKEN else {}


async def _post(path: str, body: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as c:  # 不走系统 / 环境变量代理:控制面是本机或内网,经代理一圈轻则多一跳、重则 502
        return await c.post(f"{DUB.CONTROL_BASE_URL.rstrip('/')}{path}", json=body, headers=_headers())


def instance_id() -> str:
    return f"{DUB.ADVERTISE_HOST or APP.HOST}:{APP.PORT}"


def public_info() -> dict:
    """GET /v1/dubbing/instance 的返回,也是实例心跳的负载。"""
    cap = DUB.MAX_CONCURRENT_TASKS
    running = tasks.running_count()
    return {"instance_id": instance_id(), "capacity": cap, "running": running, "slots_free": max(cap - running, 0)}


async def register_loop() -> None:
    registered = False
    while True:
        try:
            if not registered:
                r = await _post("/internal/dubbing/instance/register",
                                {
                                    "instance_id": instance_id(),
                                    "host": DUB.ADVERTISE_HOST or APP.HOST,
                                    "port": APP.PORT,
                                    "capacity": DUB.MAX_CONCURRENT_TASKS,
                                    "version": APP.VERSION})
                registered = r.status_code < 300
                if not registered:
                    logger.warning(f"instance register failed: HTTP {r.status_code}")
                await asyncio.sleep(5 if not registered else 0)
                continue
            running = tasks.running_count()
            r = await _post("/internal/dubbing/instance/heartbeat",
                            {
                                "instance_id": instance_id(),
                                "running": running,
                                "slots_free": max(DUB.MAX_CONCURRENT_TASKS - running, 0)})
            if r.status_code == 404:
                # 控制面没有本实例的行(行被删 / 库重建;ai 重启不会丢行——表在 MySQL、ai 侧无缓存)
                # 下一轮重注册, 把行建回来
                registered = False
        except Exception as e:
            logger.warning(f"instance heartbeat failed: {e!r}")
        await asyncio.sleep(DUB.HEARTBEAT_S)


async def _post_absolute(url: str, body: dict) -> httpx.Response:
    """任务心跳 URL 带 token,不能拼在 CONTROL_BASE_URL 后面。"""
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False) as c:  # 不走系统 / 环境变量代理:控制面是本机或内网,经代理一圈轻则多一跳、重则 502
        return await c.post(url, json=body, headers=_headers())


class LeaseLost(Exception):
    """租约已被别的派代次拿走(心跳 409):停手,不写终态。"""


async def task_heartbeat_loop(task, progress, pipeline: asyncio.Task | None) -> None:
    """每 HEARTBEAT_S 续租一次:把派代次和进度报给控制面,换回新的租约到期时间。

    409 = 租约已被别的派代次拿走(我们是被换掉的那一代):让位——先 cancel 管线协程(它对 CancelledError 不写 terminal),
    再把注册表条目撤掉(后续轮询 404),最后抛 LeaseLost。LeaseLost 在本协程里抛,穿不到管线协程;
    run_video / run_audio 的 finally 会 gather 本协程,收下这个异常并打日志。
    其他失败(网络 / 4xx / 5xx)只 warning,下一轮再试:90 s 租约 / 30 s 心跳 = 2 次余量。
    这里不写任何状态:心跳只续租、报进度,不推进度(进度在管线里,记录在 S3)。"""
    url = task.callback_url.replace("/event?", "/heartbeat?")  # capability URL:和回调同一个 token
    while True:
        try:
            r = await _post_absolute(url, {
                "task_id": task.task_id,
                "epoch": task.epoch,
                **progress.counters(manifest.step_name(task.kind, task.step_index), task.units_total),
            })
            if r.status_code == 409:
                if pipeline:
                    pipeline.cancel()                             # 让位 = 取消管线;CancelledError 不是 Exception,不会被 _fail 接住
                tasks.forget(task.task_id)
                raise LeaseLost(f"{task.task_id} epoch {task.epoch}")
            if r.status_code == 404:
                logger.warning(f"task heartbeat {task.task_id}: unknown token (task deleted on the control plane?)")
            elif r.status_code >= 400:
                logger.warning(f"task heartbeat {task.task_id} rejected: HTTP {r.status_code}")
        except LeaseLost:
            raise
        except Exception as e:  # 网络错误 / 超时:租约还有余量,下一轮再试
            logger.warning(f"task heartbeat {task.task_id} failed: {e!r}")
        await asyncio.sleep(DUB.HEARTBEAT_S)
