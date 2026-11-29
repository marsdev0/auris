"""Engine platform LLM client.

OpenAI-compatible egress (AsyncOpenAI), construction aligned with byok/factory.py::build_llm_client;
After the llm-gateway lands, base_url flips to the gateway, consumer code untouched.

Policies:
- Missing config does not block startup: validated on first call, raising LlmError — Chinese-source tasks (skip translation) and other domains unaffected;
- Call-level retry, 3x exponential backoff (1s/2s/4s + jitter): transient failures (5xx/timeout/disconnect/429) self-heal;
  exhaustion raises LlmError, disposition belongs to the calling domain;
- Deterministic errors are not retried: 4xx (except 429) raises immediately — bad params/credentials/model names will not heal;
  response_format incompatibility is the exception: drop the param and retry once;
- Metering log: model/token usage/latency per call, data for P9 quotas, no billing.
"""
import asyncio
import random
import time
from dataclasses import dataclass

import httpx
from engine.telemetry.tracing import observe, get_client
from loguru import logger
from openai import AsyncOpenAI, APIStatusError

from engine.config import LLM

_TIMEOUT = httpx.Timeout(60.0, connect=5.0)  # production read 60s (batch translation responses are slow; byok probe is the 30s tier)
_RETRY = 3
_BACKOFF_S = 1.0


class LlmError(Exception):
    """LLM call failure (including unconfigured)."""

@dataclass
class LlmEndpoint:
    client: AsyncOpenAI
    model: str | None = None


class LlmClient:
    """Lazy singleton wrapper: AsyncOpenAI built on first call; missing config errors at that moment."""

    def __init__(self):
        self._client: AsyncOpenAI | None = None

    def _ensure(self) -> AsyncOpenAI:
        if self._client is None:
            if not (LLM.BASE_URL and LLM.API_KEY):
                raise LlmError("未配置 LLM 端点:请设置 LLM_BASE_URL / LLM_API_KEY")
            self._client = AsyncOpenAI(base_url=LLM.BASE_URL,
                                       api_key=LLM.API_KEY,
                                       timeout=_TIMEOUT)
        return self._client

    @observe(name="llm.chat", as_type="generation", capture_input=False, capture_output=False)
    async def llm_chat(self, messages: list[dict], *, model: str | None = None,
                       temperature: float = 0.1, json_mode: bool = False,
                       endpoint: LlmEndpoint | None = None,
                       trace_name: str | None = None, trace_meta: dict | None = None) -> str:
        """One chat call, returns the first choice text.

        Without model, uses LLM.MODEL (platform default); an external model (e.g. BYOK user model)
        takes precedence. temperature defaults to 0.1 (numbered batch translation is temperature-sensitive); json_mode
        requests JSON output; endpoints without response_format support get the param dropped and one retry (compat first).
        """
        client = endpoint.client if endpoint else self._ensure()
        use_model = (endpoint.model if endpoint else None) or model or LLM.MODEL
        if not use_model:
            raise LlmError("未指定 model 且未配置 LLM_MODEL(默认模型)")
        lf = get_client()
        lf.update_current_generation(
            name=trace_name or "llm.chat",
            input=messages,
            model=use_model,
            model_parameters={"temperature": temperature, "json_mode": json_mode},
            metadata={"byok": endpoint is not None, **(trace_meta or {})})
        use_json = json_mode
        json_mode_dropped = False
        last: Exception | None = None
        for attempt in range(1, _RETRY + 1):
            try:
                kwargs = {"response_format": {"type": "json_object"}} if use_json else {}
                t0 = time.monotonic()
                resp = await client.chat.completions.create(
                    model=use_model, messages=messages,
                    temperature=temperature, **kwargs)
                latency_ms = (time.monotonic() - t0) * 1000
                u = resp.usage
                logger.info(f"llm chat {use_model} "
                            f"pt={u.prompt_tokens if u else -1} "
                            f"ct={u.completion_tokens if u else -1} {latency_ms:.0f}ms")
                out = resp.choices[0].message.content or ""
                lf.update_current_generation(
                    output=out,
                    usage_details={"input": u.prompt_tokens, "output": u.completion_tokens,
                                   "total": u.total_tokens} if u else None,
                    metadata={"attempts": attempt, "latency_ms": round(latency_ms),
                              "json_mode_dropped": json_mode_dropped})
                return out
            except Exception as e:
                # json_mode compat fallback: 400 related to response_format → drop the param and retry once
                if use_json and isinstance(e, APIStatusError) \
                        and e.status_code == 400 and "response_format" in str(e):
                    use_json = False
                    json_mode_dropped = True
                    continue
                # Deterministic 4xx (except 429 rate limit): params/credentials/model errors, retrying is pointless — raise
                if isinstance(e, APIStatusError) and e.status_code is not None \
                        and 400 <= e.status_code < 500 and e.status_code != 429:
                    lf.update_current_generation(  # tracing:确定性 4xx,ERROR 由 observe 自动标
                        metadata={"attempts": attempt, "json_mode_dropped": json_mode_dropped})
                    raise LlmError(f"LLM 请求被拒绝({e.status_code}): {e}") from e
                # Transient (5xx/timeout/disconnect/429): backoff retry
                last = e
                logger.warning(f"llm chat attempt {attempt}/{_RETRY} failed: {e}")
                if attempt < _RETRY:
                    await asyncio.sleep(_BACKOFF_S * 2 ** (attempt - 1) + random.uniform(0, 0.5))
        lf.update_current_generation(
            metadata={"attempts": _RETRY, "json_mode_dropped": json_mode_dropped})
        raise LlmError(f"LLM 调用重试耗尽: {last}")


_client: LlmClient | None = None


def get_llm_client() -> LlmClient:
    """Process singleton (symmetric with tts/service.get_tts_service)."""
    global _client
    if _client is None:
        _client = LlmClient()
    return _client


def warn_if_unconfigured() -> None:
    """Startup reminder (called from main.py lifespan): missing config warns only, never blocks startup."""
    if not (LLM.BASE_URL and LLM.API_KEY):
        logger.warning("LLM endpoint not configured (LLM_BASE_URL/LLM_API_KEY): LLM features (e.g. translation) unavailable")
    elif not LLM.MODEL:
        logger.warning("LLM_MODEL not configured: calls without explicit model (e.g. translation) will fail; explicit model still works")
