"""TTS 调用限时(2026-12-09 补)的纪律:每次调用都包在 asyncio.wait_for(DUB.TTS_TIMEOUT_S) 里——
"永远不返回"的 provider 也必须在限时内变成一次失败;失败按既有退避重试;重试耗尽抛 RuntimeError
(管线据此写 FAILED 终态,而不是挂着等一个永远不会来的结果)。不碰网络:provider 是替身,退避被替掉。
跑法(仓库根目录):uv run pytest tests/engine/test_synth_timeout.py -v
"""
import asyncio

import pytest

from engine.config import DUB
from engine.dubbing.pipeline import common


class _Hung:
    """音频流中途停了:永远不返回(2026-12-09 e2e 里第 32 个单元就是这样)。"""

    calls = 0

    async def synthesize(self, text: str):
        self.calls += 1
        await asyncio.Event().wait()


class _Flaky:
    """第一次睡过限时(超时),之后正常返回。"""

    def __init__(self, delay: float):
        self.delay, self.calls = delay, 0

    async def synthesize(self, text: str):
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(self.delay)
        return f"audio:{text}"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(DUB, "TTS_TIMEOUT_S", 0.05)
    monkeypatch.setattr(common, "_TTS_RETRY", 2)

    async def _no_backoff(attempt):          # 退避替掉:不然每个用例真睡 1–3 s
        pass

    monkeypatch.setattr(common, "_tts_backoff", _no_backoff)


def test_hung_provider_times_out_then_exhausts():
    provider = _Hung()
    with pytest.raises(RuntimeError, match="retries exhausted: TTS timed out after 0.05s"):
        asyncio.run(common._synth_with_retry(provider, "hi"))
    assert provider.calls == 2                                  # 每次尝试都被限时截断,没有一次挂住


def test_one_timeout_then_success_counts_as_one_retry():
    provider = _Flaky(delay=0.5)                                # 比限时长 10 倍:第一次必超时
    result, retries = asyncio.run(common._synth_with_retry(provider, "hi"))
    assert (result, retries, provider.calls) == ("audio:hi", 1, 2)
