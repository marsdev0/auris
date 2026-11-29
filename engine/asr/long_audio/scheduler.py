# Copyright (c) 2026 marsdev0
# Licensed under the MIT License. See the LICENSE file for details.
"""长音频并发调度(形态④管线第二步)。

segmenter 的 list[Seg] → 有界并发逐段 provider.transcribe() → list[SegmentResult]。

四件套(老项目 parallel_asr.py 验收过的模式,平移到新协议):
  ① 模块级全局信号量 —— 整段路径(短音频)与分段路径共享同一个 M,
     多任务叠加时在跑推理恒 ≤ M(老项目验收#6:两层 semaphore 不叠加);
  ② wait_for 段级超时 —— 单段卡死不拖垮任务;
  ③ 段级重试 —— 瞬态失败自愈;
  ④ 段级隔离 —— 一段最终失败只污染自己的 SegmentResult,不冒泡。

已知限制(asyncio+线程,老项目验收偏差#1,继承不修):
  wait_for 超时只 cancel 协程,to_thread 里的 whisper 线程杀不掉会跑完
  占 worker/CPU;全局信号量把同时在跑的压在 ≤ M,堆积可控。
  qwen3-asr 是 HTTP provider,cancel 即断连接,无此问题。

on_done 回调:每段终态(无论成败)触发一次,供任务表推进度——
回调在信号量外调,慢回调不占推理槽位。
"""
import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from loguru import logger

from engine.asr import gate
from engine.asr.audio import pcm_to_wav
from engine.asr.long_audio.segmenter import Seg
from engine.asr.provider import AsrProvider
from engine.config import ASR
from engine.telemetry.tracing import traced_generation, get_client


@dataclass
class SegmentResult:
    """一段的终态。start/end 是报告边界样本位(与 Seg 一致,无 overlap)。"""
    index: int
    start: int
    end: int
    text: str          # 失败段为空串,由 assembler 决定占位策略
    ok: bool
    latency_ms: float  # 单段耗时(含重试),观测用
    # 句级明细(相对段内秒,时间戳透出):provider verbose_json 的 segments 原样带出,
    # 时间轴拼接在 dubbing._transcribe_seg 消费侧完成——asr 域不长 dubbing 依赖
    seg_detail: list[tuple[float, float, str]] = field(default_factory=list)


# 段终态回调:(seg_index, ok) -> None
OnSegDone = Callable[[int, bool], Awaitable[None]]


class Scheduler:
    """无状态(闸门在模块级),可随意复用/并发调用。"""

    async def transcribe_all(
        self,
        segs: list[Seg],
        provider: AsrProvider,
        on_done: OnSegDone | None = None,
        task_id: str | None = None,
    ) -> list[SegmentResult]:
        """并发转写所有分段。返回顺序与 segs 一致(gather 保序)。
        task_id 透传给闸门做 per-task cap 记账(priority 模式)。"""
        return await asyncio.gather(
            *(self._transcribe_one(seg, provider, on_done, task_id) for seg in segs)
        )

    @traced_generation("asr.seg")
    async def _transcribe_one(
        self,
        seg: Seg,
        provider: AsrProvider,
        on_done: OnSegDone | None,
        task_id: str | None,
    ) -> SegmentResult:
        # tracing:traced_generation 建在取闸门之前——时长里包含排队;没有活动任务(纯转写路径)时整段不被包装
        lf = get_client()
        lf.update_current_generation(
            name=f"asr.seg#{seg.index}", model=provider.name,
            input={"start_s": round(seg.start / ASR.SAMPLE_RATE, 3),
                   "end_s": round(seg.end / ASR.SAMPLE_RATE, 3)})
        # 闸门持有期间恰是一次推理(重试间也持有,防失败热旋打满引擎)
        try:
            async with gate.segment_lease(task_id):
                t0 = asyncio.get_running_loop().time()
                last_err: Exception | None = None
                for attempt in range(1, ASR.SEG_RETRY + 1):
                    try:
                        # 裸 PCM 包 WAV 头(provider.transcribe 契约是"任意格式字节",
                        # 与流式路径 stream_handler._transcribe 同一条路)
                        res = await asyncio.wait_for(
                            provider.transcribe(pcm_to_wav(seg.pcm)),
                            timeout=ASR.SEG_TIMEOUT_S)
                        latency = (asyncio.get_running_loop().time() - t0) * 1000
                        await self._notify(on_done, seg.index, True)
                        lf.update_current_generation(  # tracing:成功
                            output={"text": res.text.strip(), "sentences": len(res.segments)},
                            metadata={"attempts": attempt, "latency_ms": round(latency)})
                        return SegmentResult(
                            index=seg.index, start=seg.start, end=seg.end,
                            text=res.text.strip(), ok=True, latency_ms=latency,
                            seg_detail=[(s.start, s.end, s.text) for s in res.segments]
                            if res.segments else [])
                    except Exception as e:  # 含 TimeoutError;段级隔离,不冒泡
                        last_err = e
                        logger.warning(
                            f"seg#{seg.index} 第{attempt}/{ASR.SEG_RETRY}次失败: {e}")
                        if attempt < ASR.SEG_RETRY:
                            # 重试退避:base×2^(n-1)+jitter(重试间仍持闸门,
                            # 防断连重试瞬间新旧请求并行占用下游容量)
                            await asyncio.sleep(
                                ASR.RETRY_BACKOFF_BASE_S * 2 ** (attempt - 1)
                                + random.uniform(0, 0.5))

                latency = (asyncio.get_running_loop().time() - t0) * 1000
                logger.error(f"seg#{seg.index} retries exhausted, marked failed: {last_err}")
                await self._notify(on_done, seg.index, False)
                lf.update_current_generation(  # tracing:重试耗尽
                    output={"text": ""}, level="ERROR", status_message=str(last_err),
                    metadata={"attempts": ASR.SEG_RETRY, "latency_ms": round(latency)})
                return SegmentResult(
                    index=seg.index, start=seg.start, end=seg.end,
                    text="", ok=False, latency_ms=latency)
        except gate.QueueFullError:
            # 闸门获取处单独接:段级隔离兑底,任务不失败;不进重试
            # (队列满是过载信号,重试只会加剧,且此时未持闸门)
            logger.error(f"seg#{seg.index} rejected by gate (queue full): overload signal")
            await self._notify(on_done, seg.index, False)
            lf.update_current_generation(  # tracing:闸门拒绝
                output={"text": ""}, level="ERROR", status_message="rejected by gate (queue full)")
            return SegmentResult(
                index=seg.index, start=seg.start, end=seg.end,
                text="", ok=False, latency_ms=0.0)

    @staticmethod
    async def _notify(on_done: OnSegDone | None, index: int, ok: bool) -> None:
        """信号量外回调;回调自身异常不影响调度(记日志吞掉)。"""
        if on_done is None:
            return
        try:
            await on_done(index, ok)
        except Exception as e:
            logger.warning(f"on_done callback error (ignored): {e}")
