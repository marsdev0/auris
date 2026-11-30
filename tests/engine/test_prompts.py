"""prompts.resolve 的三条路径：正常取到 / is_fallback / client 异常；link 兜底空操作。不碰网络。

跑法（仓库根目录）：uv run pytest tests/engine/test_prompts.py -v
"""
import asyncio
from types import SimpleNamespace

import pytest

import engine.dubbing.prompts as prm


def _run(monkeypatch, get_prompt):
    """把 SDK client 换成只认 get_prompt 的假对象，跑一次 resolve。"""
    monkeypatch.setattr(prm, "_langfuse_client",
                        lambda: SimpleNamespace(get_prompt=get_prompt))
    return asyncio.run(prm.resolve("dub/x", "代码版"))


def test_resolve_passes_through_text_and_client(monkeypatch):
    fake = SimpleNamespace(is_fallback=False, compile=lambda: "Langfuse 版", version=3)
    r = _run(monkeypatch, lambda *a, **k: fake)
    assert r.text == "Langfuse 版" and r.client is fake
    assert prm.ref("dub/x", r) == "dub/x@v3"


def test_resolve_passes_fallback_and_label_to_sdk(monkeypatch):
    """fallback / label / ttl 必须原样传给 SDK，否则兜底与默认标签语义失效。"""
    seen = {}

    def get_prompt(*a, **k):
        seen.update(a=a, k=k)
        return SimpleNamespace(is_fallback=False, compile=lambda: "x")

    _run(monkeypatch, get_prompt)
    assert seen["a"] == ("dub/x",)
    assert seen["k"]["fallback"] == "代码版"
    assert seen["k"]["label"] == prm.PRODUCTION == "production"
    assert seen["k"]["type"] == "text"


def test_resolve_fallback_when_is_fallback(monkeypatch):
    """冷启动不可达 / label 缺失（404 被吞）：SDK 返回 is_fallback=True。"""
    fake = SimpleNamespace(is_fallback=True, compile=lambda: "代码版")
    r = _run(monkeypatch, lambda *a, **k: fake)
    assert r.text == "代码版" and r.client is None
    assert prm.ref("dub/x", r) == "dub/x@fallback"


def test_resolve_fallback_when_client_raises(monkeypatch):
    """未配 key / SDK 被禁用：client 抛异常 → 代码文本，不向上传播。"""
    def boom(*a, **k):
        raise RuntimeError("client disabled")

    r = _run(monkeypatch, boom)
    assert r.text == "代码版" and r.client is None


def test_resolve_fallback_when_client_returns_none(monkeypatch):
    """门面式空对象会返回 None（本模块不该走到，但 defensive 分支要成立）。"""
    r = _run(monkeypatch, lambda *a, **k: None)
    assert r.text == "代码版" and r.client is None


def test_link_with_fallback_is_noop():
    """兜底时 prompt=None 合法，with 不抛。"""
    with prm.link(prm.ResolvedPrompt("代码版", None)):
        pass


def test_keep_warm_touches_every_name_and_survives_errors(monkeypatch):
    """保温循环：每个 name 按 production 调；某次失败静默、循环不断；cancel 能停。"""
    calls = []

    def get_prompt(*a, **k):
        calls.append((a[0], k.get("label")))
        raise RuntimeError("down")          # 保温失败必须静默

    monkeypatch.setattr(prm, "_langfuse_client", lambda: SimpleNamespace(get_prompt=get_prompt))

    async def run():
        t = asyncio.create_task(prm.keep_warm(["a", "b"], every_s=0.01))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(run())
    assert [c[0] for c in calls[:2]] == ["a", "b"]
    assert all(label == "production" for _, label in calls)
    assert len(calls) >= 4                    # 失败后至少又跑了一轮
