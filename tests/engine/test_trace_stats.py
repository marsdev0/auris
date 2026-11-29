"""tracing 两个纯函数的单测(P13-D4 步骤 7 / 8):不碰 SDK,普通单测。

跑法(仓库根目录):uv run pytest tests/engine/test_trace_stats.py -v
"""
from engine.config import DUB
from engine.dubbing.timeline import align_stats, estimate, resplit, window_fit_ratio
from engine.dubbing.types import Seg


def _seg(text: str, window: float) -> Seg:
    return Seg(text=text, start=0.0, end=window)


def test_window_fit_empty_is_one():
    assert window_fit_ratio([]) == 1.0


def test_window_fit_all_fit_and_resplit_keeps():
    win = 5.0
    segs = [_seg("字" * int(win * DUB.CPS), win)] * 3          # 刚好填满窗口,不超
    assert window_fit_ratio(segs) == 1.0
    assert len(resplit(segs)) == 3                              # 全契合 → resplit 不切


def test_window_fit_partial():
    segs = [_seg("字" * 10, 5.0)] * 6 + [_seg("字" * 60, 2.0)] * 4
    assert window_fit_ratio(segs) == 0.6                        # 10 段中 4 段超窗 → 0.6


def test_window_fit_over_without_punctuation_is_zero_but_not_split():
    segs = [_seg("字" * 60, 2.0)]                              # 超窗但无标点 → 留给变速层
    assert window_fit_ratio(segs) == 0.0
    assert len(resplit(segs)) == 1


def test_window_fit_criterion_is_resplit_threshold():
    for text, win in [("字" * 10, 5.0), ("字" * 60, 2.0), ("字" * 30 + "。", 4.0)]:
        s = _seg(text, win)
        assert (estimate(s.text) <= win + DUB.TOL) == (window_fit_ratio([s]) == 1.0)


def test_align_stats():
    speed_log = [
        {"chunk": [0, 1, 2], "speed": 1.0, "over": 0.0},
        {"chunk": [3], "speed": 1.2, "over": 0.0},
        {"chunk": [4, 5], "speed": 1.35, "over": 0.12},      # 触发尾部截断
    ]
    assert align_stats(speed_log, 6) == {"zero_speed_ratio": 0.5, "speed_max": 1.35, "trimmed_chunks": 1}


def test_align_stats_doc_example():
    speed_log = [{"chunk": list(range(150)), "speed": 1.0, "over": 0.0},
                 {"chunk": list(range(150, 184)), "speed": 1.3, "over": 0.0}]
    assert align_stats(speed_log, 184)["zero_speed_ratio"] == 0.815   # 文档 §3.4:184 单元 / 150 未变速


def test_align_stats_empty():
    assert align_stats([], 0) == {"zero_speed_ratio": 1.0, "speed_max": 1.0, "trimmed_chunks": 0}
