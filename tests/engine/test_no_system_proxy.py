"""发往控制面的请求不走系统代理 / 环境变量代理:控制面地址是本机或内网,经代理一圈轻则多一跳,重则被代理拦成 502
(2026-12-09 验收演练:ai 停掉时 engine 的回调报的是 HTTP 502 而不是连接拒绝——macOS 系统代理把 localhost 也接管了)。
注册 / 实例心跳 / 任务心跳(instance.py)和回调(callbacks.py)三处客户端都要 trust_env=False。
不碰网络:httpx.AsyncClient 换成记录构造参数的替身。跑法(仓库根目录):uv run pytest tests/engine/test_no_system_proxy.py -v
"""
import asyncio

import httpx
import pytest

import engine.dubbing.callbacks as cb
import engine.dubbing.instance as inst


@pytest.fixture
def ctor(monkeypatch):
    """替身:记下构造参数,返回一个走 MockTransport 的真客户端。callbacks 和 instance 用的是同一个 httpx 模块对象。"""
    seen, real = [], inst.httpx.AsyncClient                           # 先存真身:替换的是同一个模块对象

    def make(**kw):
        seen.append(kw)
        return real(transport=httpx.MockTransport(lambda r: httpx.Response(200)), **kw)

    monkeypatch.setattr(inst.httpx, "AsyncClient", make)
    return seen


def test_control_plane_clients_ignore_env_proxies(ctor):
    async def go():
        await inst._post("/internal/dubbing/instance/register", {})
        await inst._post_absolute("http://ai:8081/internal/dubbing/heartbeat?token=x", {})
        await cb._push("t1", "http://ai:8081/internal/dubbing/event?token=x", {"event": "progress", "task": {}})

    asyncio.run(go())
    assert len(ctor) == 3                                   # 注册 / 心跳一处处、任务心跳一处、回调一处
    assert all(kw.get("trust_env") is False for kw in ctor)
