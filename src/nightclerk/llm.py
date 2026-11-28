"""One door to the model: cost accounting, budget, kill switch, record and replay.

Modes:
  live    call the Anthropic API
  record  call the API and save every response to a cassette file
  replay  answer from a cassette, no API key needed (judges can run the
          whole pipeline offline; the bank, mail, policy and tools still run
          for real, only the model's words are replayed)

Every call is checked against the kill switch and the run's dollar budget
before it goes out, and logged to the trace with tokens and cost after.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .interrupt import Killed  # noqa: F401  (re-exported)
from .trace import Trace, canonical

DEFAULT_MODEL = "claude-opus-5-5"

# USD per million tokens: input, output, cache write (5 min), cache read.
PRICES: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("5"), Decimal("0.20")),
    # Where server-side refusal fallback can send a declined Opus 5.5 request:
    "claude-opus-5": (Decimal("5"), Decimal("25"), Decimal("6.25"), Decimal("0.50")),
    "claude-opus-4-8": (Decimal("5"), Decimal("25"), Decimal("6.25"), Decimal("0.50")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("2.5"), Decimal("0.10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.125"), Decimal("0.01")),
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class BudgetExceeded(Exception):
    """The run spent its model budget."""


class ModelUnavailable(Exception):
    """The model could not answer (API down, rate limited, refused, or no recording)."""


def cost_of(model: str, usage: dict) -> Decimal:
    # A model we have no price for is charged at the dearest known rate, so the
    # run budget can only be overcounted, never undercounted.
    p_in, p_out, p_cw, p_cr = PRICES.get(model) or max(PRICES.values(), key=lambda p: p[1])
    m = Decimal(1_000_000)
    return (
        Decimal(usage.get("input_tokens") or 0) * p_in / m
        + Decimal(usage.get("output_tokens") or 0) * p_out / m
        + Decimal(usage.get("cache_creation_input_tokens") or 0) * p_cw / m
        + Decimal(usage.get("cache_read_input_tokens") or 0) * p_cr / m
    ).quantize(Decimal("0.000001"))


class LLM:
    def __init__(
        self,
        *,
        mode: str,
        trace: Trace,
        budget_usd: Decimal,
        kill_check: Callable[[], bool],
        cassette: Path | None = None,
        model: str | None = None,
    ):
        if mode not in ("live", "record", "replay"):
            raise ValueError(mode)
        self.mode = mode
        self.trace = trace
        self.budget = budget_usd
        self.kill_check = kill_check
        self.model = model or os.environ.get("NIGHTCLERK_MODEL") or DEFAULT_MODEL
        self.spent = Decimal("0")
        self.recorded_cost = Decimal("0")
        self.calls = 0
        self.cassette = cassette
        self._ordinals: dict[str, int] = defaultdict(int)
        self._tape: dict[str, list[dict]] = defaultdict(list)
        self._client = None
        if mode == "replay":
            if not cassette or not cassette.exists():
                raise FileNotFoundError(f"replay needs a cassette file, not found: {cassette}")
            for line in cassette.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rec = json.loads(line)
                    self._tape[rec["key"]].append(rec)
        else:
            import anthropic

            # The SDK retries 408/409/429/5xx and connection errors itself.
            self._client = anthropic.Anthropic(max_retries=3, timeout=120.0)
            self._anthropic = anthropic
            if mode == "record" and cassette:
                cassette.parent.mkdir(parents=True, exist_ok=True)

    def remaining(self) -> Decimal:
        return self.budget - self.spent

    def call(self, key: str, *, purpose: str, **params: Any) -> dict:
        if self.kill_check():
            raise Killed("kill switch engaged before model call")
        if self.spent >= self.budget:
            self.trace.emit("guardrail_block", guard="llm_budget", spent_usd=self.spent, budget_usd=self.budget)
            raise BudgetExceeded(f"model budget of ${self.budget} for this run is spent (${self.spent})")

        ordinal = self._ordinals[key]
        self._ordinals[key] += 1
        params = {"model": self.model, **params}
        digest = hashlib.sha256(canonical(params).encode()).hexdigest()[:16]
        t0 = time.monotonic()

        if self.mode == "replay":
            tape = self._tape.get(key, [])
            if ordinal >= len(tape):
                self.trace.emit("model_call", purpose=purpose, key=key, mode="replay", outcome="no_recording")
                raise ModelUnavailable(f"no recorded response for {key} #{ordinal}")
            rec = tape[ordinal]
            response = rec["response"]
            diverged = rec.get("digest") != digest
        else:
            response = self._live(params)
            diverged = False
            if self.mode == "record" and self.cassette:
                with self.cassette.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"key": key, "ordinal": ordinal, "digest": digest, "response": response}) + "\n")

        usage = response.get("usage") or {}
        model_used = response.get("model") or self.model
        cost = cost_of(model_used, usage)
        if self.mode != "replay":
            self.spent += cost
        else:
            # Replays are free; the trace and digest still show what the recording cost.
            self.recorded_cost += cost
        self.calls += 1
        self.trace.emit(
            "model_call",
            purpose=purpose,
            key=key,
            mode=self.mode,
            model=model_used,
            stop_reason=response.get("stop_reason"),
            usage={k: usage.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")},
            cost_usd=cost,
            run_cost_usd=self.spent,
            latency_ms=int((time.monotonic() - t0) * 1000),
            request_digest=digest,
            replay_diverged=diverged if self.mode == "replay" else None,
        )
        if response.get("stop_reason") == "refusal":
            raise ModelUnavailable("the model declined this request")
        return response

    def _live(self, params: dict) -> dict:
        a = self._anthropic
        kwargs = dict(params)
        fb = os.environ.get("NIGHTCLERK_FALLBACKS", "default")
        try:
            if fb != "off":
                msg = self._client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks=fb, **kwargs)  # type: ignore[union-attr]
            else:
                msg = self._client.messages.create(**kwargs)  # type: ignore[union-attr]
        except a.AuthenticationError as e:
            raise ModelUnavailable(f"API key rejected: {e}") from e
        except a.BadRequestError as e:
            raise ModelUnavailable(f"request rejected by the API (400): {e}") from e
        except a.RateLimitError as e:
            raise ModelUnavailable(f"rate limited after retries: {e}") from e
        except a.APIStatusError as e:
            raise ModelUnavailable(f"API error {e.status_code} after retries: {e}") from e
        except a.APIConnectionError as e:
            raise ModelUnavailable(f"could not reach the API after retries: {e}") from e
        return msg.to_dict()


def text_of(response: dict) -> str:
    return "".join(b.get("text", "") for b in response.get("content", []) if b.get("type") == "text")
