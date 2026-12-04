"""Single entry point for every LLM call in the system.

What it handles so agent code doesn't have to:
  * provider fallback (Groq, then Gemini, in the configured order)
  * a circuit breaker per provider so a dead provider isn't retried on every call
  * JSON output validated against a Pydantic schema, with one repair attempt
  * token accounting per call, which ends up on the incident for cost tracking
  * a deterministic rules fallback when no provider is configured or all are down,
    so the pipeline keeps producing a result instead of failing the incident
"""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from opspilot.config import Settings
from opspilot.llm.circuit_breaker import CircuitBreaker
from opspilot.metrics import LLM_CALLS, LLM_TOKENS

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class ChatProvider(Protocol):
    name: str

    def chat(self, system: str, user: str) -> tuple[str, dict[str, int]]:
        """Return (text, usage) where usage has input_tokens / output_tokens."""


class OpenAICompatibleProvider:
    """Groq and Gemini both expose OpenAI compatible chat endpoints, so one class covers both."""

    def __init__(self, name: str, base_url: str, api_key: str, model: str, timeout: float):
        from langchain_openai import ChatOpenAI

        self.name = name
        self.llm = ChatOpenAI(
            base_url=base_url, api_key=api_key, model=model, temperature=0,
            timeout=timeout, max_retries=1,
        )

    def chat(self, system: str, user: str) -> tuple[str, dict[str, int]]:
        from langchain_core.messages import HumanMessage, SystemMessage

        msg = self.llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
        usage = getattr(msg, "usage_metadata", None) or {}
        return str(msg.content), {
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
        }


@dataclass
class CallResult:
    value: BaseModel
    provider: str
    usage: dict[str, int] = field(default_factory=dict)


class AllProvidersFailed(Exception):
    pass


def extract_json(text: str) -> dict[str, Any]:
    """Models sometimes wrap JSON in prose or code fences. Pull out the first object."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in model output")
        candidate = text[start : end + 1]
    return json.loads(candidate)


class LLMGateway:
    def __init__(self, providers: list[ChatProvider], breaker_threshold: int = 3, breaker_reset: float = 60.0):
        self.providers = providers
        self.breakers = {p.name: CircuitBreaker(breaker_threshold, breaker_reset) for p in providers}

    @classmethod
    def from_settings(cls, s: Settings) -> "LLMGateway":
        providers: list[ChatProvider] = []
        for name in [p.strip() for p in s.llm_providers.split(",") if p.strip()]:
            if name == "groq" and s.groq_api_key:
                providers.append(OpenAICompatibleProvider(
                    "groq", "https://api.groq.com/openai/v1", s.groq_api_key, s.groq_model, s.llm_timeout_seconds))
            elif name == "gemini" and s.gemini_api_key:
                providers.append(OpenAICompatibleProvider(
                    "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/",
                    s.gemini_api_key, s.gemini_model, s.llm_timeout_seconds))
        if not providers:
            log.warning("no LLM provider configured, running on rules fallback only")
        return cls(providers, s.llm_breaker_failure_threshold, s.llm_breaker_reset_seconds)

    def structured(
        self,
        *,
        system: str,
        user: str,
        schema: type[T],
        fallback: Callable[[], T],
    ) -> CallResult:
        schema_hint = json.dumps(schema.model_json_schema())
        full_system = (
            f"{system}\n\nRespond with a single JSON object that matches this JSON schema. "
            f"No prose outside the JSON.\n{schema_hint}"
        )
        for p in self.providers:
            breaker = self.breakers[p.name]
            if not breaker.allow():
                LLM_CALLS.labels(p.name, "skipped_open_circuit").inc()
                continue
            try:
                value, usage = self._call_with_repair(p, full_system, user, schema)
                breaker.record_success()
                LLM_CALLS.labels(p.name, "ok").inc()
                for k, v in usage.items():
                    LLM_TOKENS.labels(p.name, k).inc(v)
                return CallResult(value, p.name, usage)
            except Exception as exc:  # provider errors, timeouts, invalid output after repair
                breaker.record_failure()
                LLM_CALLS.labels(p.name, "error").inc()
                log.warning("llm provider failed", extra={"ctx": {"provider": p.name, "error": str(exc)[:300]}})

        LLM_CALLS.labels("rules", "ok").inc()
        return CallResult(fallback(), "rules", {})

    def _call_with_repair(
        self, p: ChatProvider, system: str, user: str, schema: type[T]
    ) -> tuple[T, dict[str, int]]:
        text, usage = p.chat(system, user)
        try:
            return schema.model_validate(extract_json(text)), usage
        except (ValueError, ValidationError) as first_error:
            repair_user = (
                f"Your previous answer was not valid for the schema.\nError: {first_error}\n"
                f"Previous answer:\n{text[:2000]}\n\nReturn only the corrected JSON object."
            )
            text2, usage2 = p.chat(system, repair_user)
            merged = {k: usage.get(k, 0) + usage2.get(k, 0) for k in set(usage) | set(usage2)}
            return schema.model_validate(extract_json(text2)), merged
