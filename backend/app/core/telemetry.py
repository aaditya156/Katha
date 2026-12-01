from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Iterator, Literal
from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Active trace ID for nesting LangGraph node and LLM generation spans
_active_trace_id: ContextVar[str | None] = ContextVar("active_trace_id", default=None)

# Standard Pricing per 1M tokens ($USD) - Configurable runtime registry
MODEL_PRICING: dict[str, dict[str, float]] = {
    # Gemini 1.5 Flash: $0.075 / 1M prompt, $0.30 / 1M completion
    "gemini-1.5-flash": {"prompt": 0.075, "completion": 0.30},
    # Gemini 1.5 Pro: $1.25 / 1M prompt, $5.00 / 1M completion
    "gemini-1.5-pro": {"prompt": 1.25, "completion": 5.00},
    # Gemini 2.0 Flash: $0.10 / 1M prompt, $0.40 / 1M completion
    "gemini-2.0-flash": {"prompt": 0.10, "completion": 0.40},
    # Groq Llama 3.3 70B Versatile: $0.59 / 1M prompt, $0.79 / 1M completion
    "llama-3.3-70b-versatile": {"prompt": 0.59, "completion": 0.79},
    # Groq Llama 3.1 8B Instant: $0.05 / 1M prompt, $0.08 / 1M completion
    "llama-3.1-8b-instant": {"prompt": 0.05, "completion": 0.08},
    # Mock / Testing: $0.00
    "mock": {"prompt": 0.0, "completion": 0.0},
    "mock-model": {"prompt": 0.0, "completion": 0.0},
    "mock-low": {"prompt": 0.0, "completion": 0.0},
}


def register_model_pricing(model_name: str, prompt_price_per_1m: float, completion_price_per_1m: float) -> None:
    """Register or update runtime pricing per 1M tokens for a given model without hardcoding."""
    MODEL_PRICING[model_name.lower()] = {
        "prompt": prompt_price_per_1m,
        "completion": completion_price_per_1m,
    }
    logger.info(f"Registered model pricing for '{model_name}': prompt=${prompt_price_per_1m}/1M, completion=${completion_price_per_1m}/1M")


def estimate_token_cost_with_status(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> tuple[float, str]:
    """Calculate the estimated USD cost for an LLM invocation.

    Returns (cost_usd, status) where status is 'ESTIMATED', 'UNKNOWN', or 'MOCK'.
    Does NOT fabricate pricing for unconfigured models.
    """
    key = model_name.lower()
    if key in ("mock", "mock-model", "mock-low"):
        return 0.0, "MOCK"

    pricing = MODEL_PRICING.get(key)
    if not pricing:
        logger.warning(f"Pricing for model '{model_name}' is not configured; marking as UNKNOWN without fabricating costs.")
        return 0.0, "UNKNOWN"

    prompt_cost = (prompt_tokens / 1_000_000.0) * pricing["prompt"]
    completion_cost = (completion_tokens / 1_000_000.0) * pricing["completion"]
    return round(prompt_cost + completion_cost, 6), "ESTIMATED"


def estimate_token_cost(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Calculate estimated USD cost; returns 0.0 if pricing is unknown (see estimate_token_cost_with_status)."""
    cost, _ = estimate_token_cost_with_status(model_name, prompt_tokens, completion_tokens)
    return cost


@dataclass
class TelemetrySpan:
    """Represents an execution span in a LangGraph or service workflow."""

    span_id: str
    name: str
    start_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    end_time: datetime | None = None
    latency_ms: float = 0.0
    model_name: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    status: str = "RUNNING"  # RUNNING, SUCCESS, ERROR
    metadata: dict[str, Any] = field(default_factory=dict)
    _lf_observation: Any = field(default=None, repr=False)

    def finish(
        self,
        status: str = "SUCCESS",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model_name: str | None = None,
        output: Any = None,
        error_message: str | None = None,
    ) -> None:
        self.end_time = datetime.now(timezone.utc)
        self.latency_ms = (self.end_time - self.start_time).total_seconds() * 1000.0
        self.status = status
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        if model_name:
            self.model_name = model_name
        if self.model_name:
            self.cost_usd = estimate_token_cost(self.model_name, self.prompt_tokens, self.completion_tokens)

        if self._lf_observation is not None:
            try:
                update_kwargs: dict[str, Any] = {
                    "level": "ERROR" if status == "ERROR" else "DEFAULT",
                }
                if output is not None:
                    update_kwargs["output"] = output
                if error_message:
                    update_kwargs["status_message"] = error_message
                if self.model_name and (self.prompt_tokens or self.completion_tokens):
                    update_kwargs["usage_details"] = {
                        "input": self.prompt_tokens,
                        "output": self.completion_tokens,
                        "total": self.prompt_tokens + self.completion_tokens,
                    }
                    if self.cost_usd > 0:
                        update_kwargs["cost_details"] = {"total": self.cost_usd}
                self._lf_observation.update(**update_kwargs)
                self._lf_observation.end()
            except Exception as exc:
                logger.debug(f"Langfuse observation end failed (non-fatal): {exc}")


class TelemetryTracer:
    """Thread-safe telemetry & observability tracer with Langfuse SDK integration and local in-memory fallback."""

    def __init__(self) -> None:
        self._spans: list[TelemetrySpan] = []
        self._langfuse: Any = None
        self._langfuse_initialized: bool = False

    def _get_langfuse(self) -> Any:
        """Lazily initialize Langfuse client when public & secret keys are configured."""
        if self._langfuse_initialized:
            return self._langfuse

        self._langfuse_initialized = True
        settings = get_settings()
        if not settings.LANGFUSE_PUBLIC_KEY or not settings.LANGFUSE_SECRET_KEY:
            logger.debug("Langfuse keys not configured; using local in-memory TelemetryTracer.")
            return None

        try:
            from langfuse import Langfuse

            self._langfuse = Langfuse(
                public_key=settings.LANGFUSE_PUBLIC_KEY,
                secret_key=settings.LANGFUSE_SECRET_KEY,
                host=settings.LANGFUSE_HOST,
            )
            logger.info(f"Langfuse telemetry initialized (host={settings.LANGFUSE_HOST}).")
        except Exception as exc:
            logger.warning(f"Failed to initialize Langfuse SDK; falling back to local telemetry: {exc}")
            self._langfuse = None
        return self._langfuse

    def reset_client(self) -> None:
        """Reset cached Langfuse client (useful for testing configuration changes)."""
        self._langfuse = None
        self._langfuse_initialized = False

    @contextmanager
    def trace_context(self, trace_id: str) -> Iterator[str]:
        """Bind a trace_id to the current async/thread execution context."""
        token = _active_trace_id.set(trace_id)
        try:
            yield trace_id
        finally:
            _active_trace_id.reset(token)

    def start_trace(
        self,
        name: str,
        trace_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> TelemetrySpan:
        """Start a root trace span (Langfuse + local in-memory sink)."""
        return self.start_span(
            name=name,
            span_id=trace_id,
            trace_id=trace_id,
            as_type="chain",
            metadata=metadata,
        )

    def start_span(
        self,
        name: str,
        span_id: str,
        metadata: dict[str, Any] | None = None,
        trace_id: str | None = None,
        as_type: Literal["span", "agent", "chain", "generation", "evaluator"] = "span",
        model_name: str | None = None,
    ) -> TelemetrySpan:
        lf_obs = None
        lf = self._get_langfuse()
        resolved_trace_id = trace_id or _active_trace_id.get()

        if lf is not None:
            try:
                obs_kwargs: dict[str, Any] = {
                    "name": name,
                    "as_type": as_type,
                    "metadata": metadata or {},
                }
                if resolved_trace_id:
                    obs_kwargs["trace_context"] = {"trace_id": resolved_trace_id}
                if model_name:
                    obs_kwargs["model"] = model_name
                lf_obs = lf.start_observation(**obs_kwargs)
            except Exception as exc:
                logger.debug(f"Langfuse start_observation failed (non-fatal): {exc}")
                lf_obs = None

        span = TelemetrySpan(
            span_id=span_id,
            name=name,
            model_name=model_name,
            metadata=metadata or {},
            _lf_observation=lf_obs,
        )
        self._spans.append(span)
        return span

    def record_generation(
        self,
        name: str,
        model_name: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: float,
        status: str = "SUCCESS",
        trace_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> TelemetrySpan:
        """Record a completed LLM generation observation to Langfuse and local sink."""
        span = self.start_span(
            name=name,
            span_id=f"gen_{name}_{int(datetime.now(timezone.utc).timestamp() * 1000)}",
            metadata=metadata,
            trace_id=trace_id,
            as_type="generation",
            model_name=model_name,
        )
        span.finish(
            status=status,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=model_name,
            error_message=error_message,
        )
        span.latency_ms = latency_ms
        return span

    def flush(self) -> None:
        """Flush buffered Langfuse events safely without raising."""
        if self._langfuse is not None:
            try:
                self._langfuse.flush()
            except Exception as exc:
                logger.debug(f"Langfuse flush failed (non-fatal): {exc}")

    def get_recent_spans(self, limit: int = 100) -> list[TelemetrySpan]:
        return self._spans[-limit:]

    def clear(self) -> None:
        self._spans.clear()


telemetry_tracer = TelemetryTracer()
