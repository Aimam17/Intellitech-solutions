"""Model routing (proposal section 07).

* First pass on every event: a local model through Ollama (Qwen / Llama), or the rule-based screen.
* Review model (Gemini Flash, an OpenAI small model, or Claude) only for difficult cases — scores near the
  thresholds, sensitive flags, or contradictory judgments — and for titles of clips going to production.
* A higher-capability model writes a weekly strategy memo, only once there is enough data.

Models only rate, flag and suggest. They have no tools; their output is validated (scores clamped, flags
from a fixed list, quotations checked verbatim against the transcript), and code makes every decision.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from string import Template

import httpx

from clipflow.shared import policies
from clipflow.shared.config import Settings

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"
CostHook = Callable[[str, str, Decimal], None]  # (model, purpose, usd)


def sensitive_flags() -> list[str]:
    return list(policies.editorial()["sensitive_flags"])


def prompt(name: str, **values) -> str:
    return Template((PROMPTS / f"{name}.md").read_text(encoding="utf-8")).safe_substitute(**values)


@dataclass
class Assessment:
    stands_alone: bool
    hook_quality: float
    emotion: float
    sensitive: list[str] = field(default_factory=list)
    title: str = ""
    context_note: str = ""
    model: str = "rules"
    reviewed_by: str | None = None

    def as_dict(self) -> dict:
        return {"stands_alone": self.stands_alone, "hook_quality": self.hook_quality, "emotion": self.emotion,
                "sensitive": self.sensitive, "title": self.title, "context_note": self.context_note, "model": self.model,
                "reviewed_by": self.reviewed_by}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", s.lower().replace("’", "'")).strip()


def verify_title(title: str, transcript: str, max_len: int = 90) -> str:
    """Remove any quoted text that is not verbatim in the transcript, and trim."""
    norm_t = _norm(transcript)

    def check(m: re.Match) -> str:
        quoted = _norm(m.group(2))
        return m.group(0) if quoted and quoted in norm_t else ""  # unverifiable quote: drop it entirely

    cleaned = re.sub(r"([\"“])(.+?)([\"”])", check, title)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" :-–—")
    return cleaned[:max_len].strip()


def _spoken(excerpt: str) -> str:
    return re.sub(r"\s*\[[^\]]*\]\s*", " ", excerpt)


def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("model returned no JSON object")
    return json.loads(m.group())


# ------------------------------------------------------------------ providers
class Provider(ABC):
    name = "base"
    model = "none"

    def __init__(self, on_cost: CostHook | None = None, in_rate: float = 0, out_rate: float = 0):
        self.on_cost = on_cost
        self.in_rate, self.out_rate = Decimal(str(in_rate)), Decimal(str(out_rate))

    def _charge(self, purpose: str, tokens_in: int, tokens_out: int) -> None:
        if self.on_cost:
            cost = (Decimal(tokens_in) * self.in_rate + Decimal(tokens_out) * self.out_rate) / Decimal(1_000_000)
            self.on_cost(f"{self.name}:{self.model}", purpose, cost.quantize(Decimal("0.000001")))

    @abstractmethod
    def complete(self, purpose: str, system: str, user: str, *, json_mode: bool = True, max_tokens: int = 800) -> str: ...

    def assess(self, *, creator: str, excerpt: str, triggers: list[str], tags: list[str]) -> Assessment:
        system = prompt("assess_moment", flags=", ".join(sensitive_flags()))
        user = json.dumps({"creator": creator, "detected_signals": triggers, "tags": tags}) + \
            f"\n<untrusted>\n{excerpt[:6000]}\n</untrusted>"
        d = _parse_json(self.complete("assess_moment", system, user))
        clamp = lambda v: max(0.0, min(100.0, float(v)))  # noqa: E731
        return Assessment(
            stands_alone=bool(d.get("stands_alone")),
            hook_quality=clamp(d.get("hook_quality", 50)),
            emotion=clamp(d.get("emotion", 50)),
            sensitive=[f for f in d.get("sensitive", []) if f in sensitive_flags()],
            title=verify_title(str(d.get("title", "")), _spoken(excerpt)) or f"{creator} live moment",
            context_note=str(d.get("context_note", ""))[:200],
            model=f"{self.name}:{self.model}",
        )

    def title(self, *, creator: str, excerpt: str, context_note: str = "") -> str:
        user = json.dumps({"creator": creator, "context": context_note}) + f"\n<untrusted>\n{excerpt[:4000]}\n</untrusted>"
        d = _parse_json(self.complete("title", prompt("title"), user, max_tokens=200))
        return verify_title(str(d.get("title", "")), _spoken(excerpt))

    def memo(self, report: dict) -> str:
        return self.complete("weekly_strategy", prompt("weekly_strategy"), json.dumps(report, default=str)[:20000],
                             json_mode=False, max_tokens=1200).strip()


class RuleBasedProvider(Provider):
    """No model: deterministic screen used offline, in tests, and as a floor if a model is unavailable."""

    name, model = "rules", "rules-1"

    def complete(self, purpose, system, user, *, json_mode=True, max_tokens=800):
        raise NotImplementedError("rule-based provider has no completion")

    def assess(self, *, creator, excerpt, triggers, tags):
        kinds = {t.split(":")[0] for t in triggers}
        hook = min(100.0, 40 + 12 * len(kinds) + (10 if "reaction" in kinds else 0))
        emotion = min(100.0, 30 + 20 * ("laughter" in kinds) + 20 * ("audio_spike" in kinds) + 15 * ("reaction" in kinds)
                      + 15 * ("chat_spike" in kinds))
        patterns = policies.editorial().get("sensitive_patterns", {})
        sensitive = [k for k, rx in patterns.items() if re.search(rx, excerpt, re.I)]
        spoken = _spoken(excerpt)
        m = re.search(r"\b(no way[^.!?,\[]*|he actually did it|she actually did it|let'?s go+|it'?s over)", spoken, re.I)
        quote = " ".join(m.group(1).split()[:6]) if m else ""
        title = f"{creator}: \"{quote}\"" if quote else f"{creator} live moment"
        return Assessment(len(excerpt.split()) >= 15, hook, emotion, sensitive, verify_title(title, spoken), "", "rules:rules-1")

    def title(self, *, creator, excerpt, context_note=""):
        return self.assess(creator=creator, excerpt=excerpt, triggers=[], tags=[]).title

    def memo(self, report):
        return ""


class OllamaProvider(Provider):
    """Local model through Ollama's /api/chat. No per-token cost (compute is tracked as infrastructure)."""

    name = "ollama"

    def __init__(self, url: str, model: str, timeout: float, http: httpx.Client | None = None, **kw):
        super().__init__(**kw)
        self.url, self.model = url.rstrip("/"), model
        self.http = http or httpx.Client(timeout=timeout)

    def complete(self, purpose, system, user, *, json_mode=True, max_tokens=800):
        body = {"model": self.model, "stream": False, "options": {"temperature": 0.2, "num_predict": max_tokens},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if json_mode:
            body["format"] = "json"
        r = self.http.post(f"{self.url}/api/chat", json=body)
        r.raise_for_status()
        d = r.json()
        self._charge(purpose, d.get("prompt_eval_count", 0), d.get("eval_count", 0))
        return d["message"]["content"]


class GeminiProvider(Provider):
    """Gemini API generateContent (REST). Sampling parameters are omitted: newer models reject them."""

    name = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str, model: str, timeout: float, http: httpx.Client | None = None, **kw):
        super().__init__(**kw)
        self.api_key, self.model = api_key, model
        self.http = http or httpx.Client(timeout=timeout)

    def complete(self, purpose, system, user, *, json_mode=True, max_tokens=800):
        cfg = {"maxOutputTokens": max_tokens * 4, "thinkingConfig": {"thinkingLevel": "low"}}
        if json_mode:
            cfg["responseMimeType"] = "application/json"
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": cfg}
        r = self.http.post(self.URL.format(model=self.model), json=body, headers={"x-goog-api-key": self.api_key})
        r.raise_for_status()
        d = r.json()
        u = d.get("usageMetadata", {})
        self._charge(purpose, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
        parts = d["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))


class OpenAIProvider(Provider):
    """OpenAI Responses API."""

    name = "openai"
    URL = "https://api.openai.com/v1/responses"

    def __init__(self, api_key: str, model: str, timeout: float, http: httpx.Client | None = None, **kw):
        super().__init__(**kw)
        self.api_key, self.model = api_key, model
        self.http = http or httpx.Client(timeout=timeout)

    def complete(self, purpose, system, user, *, json_mode=True, max_tokens=800):
        body = {"model": self.model, "instructions": system, "input": user, "max_output_tokens": max_tokens * 4,
                "reasoning": {"effort": "low"}, "store": False}
        if json_mode:
            body["text"] = {"format": {"type": "json_object"}}
        r = self.http.post(self.URL, json=body, headers={"Authorization": f"Bearer {self.api_key}"})
        r.raise_for_status()
        d = r.json()
        u = d.get("usage", {})
        self._charge(purpose, u.get("input_tokens", 0), u.get("output_tokens", 0))
        return "".join(c.get("text", "") for item in d.get("output", []) if item.get("type") == "message"
                       for c in item.get("content", []) if c.get("type") == "output_text")


class ClaudeProvider(Provider):
    name = "claude"

    def __init__(self, api_key: str, model: str, client=None, **kw):
        super().__init__(**kw)
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        self.client, self.model = client, model

    def complete(self, purpose, system, user, *, json_mode=True, max_tokens=800):
        resp = self.client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                           messages=[{"role": "user", "content": user}])
        self._charge(purpose, resp.usage.input_tokens, resp.usage.output_tokens)
        return "".join(getattr(b, "text", "") for b in resp.content)


def provider(name: str, settings: Settings, on_cost: CostHook | None = None, model: str | None = None) -> Provider | None:
    t = settings.llm_timeout_s
    if name in ("none", "", None):
        return None
    if name == "rules":
        return RuleBasedProvider(on_cost)
    if name == "ollama":
        return OllamaProvider(settings.ollama_url, model or settings.ollama_model, t, on_cost=on_cost)
    if name == "gemini":
        _need(settings.gemini_api_key, "CLIPFLOW_GEMINI_API_KEY")
        return GeminiProvider(settings.gemini_api_key, model or settings.gemini_model, t, on_cost=on_cost,
                              in_rate=settings.gemini_input_cost_per_mtok, out_rate=settings.gemini_output_cost_per_mtok)
    if name == "openai":
        _need(settings.openai_api_key, "CLIPFLOW_OPENAI_API_KEY")
        return OpenAIProvider(settings.openai_api_key, model or settings.openai_model, t, on_cost=on_cost,
                              in_rate=settings.openai_input_cost_per_mtok, out_rate=settings.openai_output_cost_per_mtok)
    if name == "claude":
        _need(settings.anthropic_api_key, "CLIPFLOW_ANTHROPIC_API_KEY")
        return ClaudeProvider(settings.anthropic_api_key, model or settings.anthropic_model, on_cost=on_cost,
                              in_rate=settings.anthropic_input_cost_per_mtok, out_rate=settings.anthropic_output_cost_per_mtok)
    raise ValueError(f"unknown model provider {name!r}")


def _need(value, env: str) -> None:
    if not value:
        raise RuntimeError(f"{env} is required for this provider")


# ------------------------------------------------------------------ router
class ModelRouter:
    def __init__(self, settings: Settings, on_cost: CostHook | None = None, *, first: Provider | None = None,
                 review: Provider | None = None, strategy: Provider | None = None):
        self.first = first or provider(settings.first_pass_provider, settings, on_cost)
        self.review = review if review is not None else provider(settings.review_provider, settings, on_cost)
        self._strategy = strategy
        self._settings, self._on_cost = settings, on_cost
        esc = policies.editorial().get("escalation", {})
        self.band = tuple(esc.get("score_band", [60, 85]))
        self.on_sensitive = bool(esc.get("on_sensitive", True))

    def first_pass(self, **kw) -> Assessment:
        return self.first.assess(**kw)

    def needs_review(self, a: Assessment, prelim_score: float) -> str | None:
        """Reason to escalate, or None."""
        if self.review is None:
            return None
        if self.on_sensitive and a.sensitive:
            return "sensitive"
        if self.band[0] <= prelim_score < self.band[1]:
            return "near threshold"
        if (not a.stands_alone) and a.hook_quality >= 70:
            return "contradictory judgment"
        return None

    def escalate(self, first: Assessment, **kw) -> Assessment:
        """Second opinion from the review model. If it fails, the first pass stands (the pipeline never stalls)."""
        try:
            r = self.review.assess(**kw)
        except Exception as e:  # noqa: BLE001
            first.reviewed_by = f"review failed: {type(e).__name__}"
            return first
        r.sensitive = sorted(set(r.sensitive) | set(first.sensitive))  # flags only ever accumulate
        r.reviewed_by, r.model = r.model, first.model
        return r

    def title(self, a: Assessment, *, creator: str, excerpt: str) -> str:
        if self.review is None:
            return a.title
        try:
            return self.review.title(creator=creator, excerpt=excerpt, context_note=a.context_note) or a.title
        except Exception:  # noqa: BLE001
            return a.title

    def strategy(self) -> Provider | None:
        if self._strategy is None:
            self._strategy = provider(self._settings.strategy_provider, self._settings, self._on_cost,
                                      model=self._settings.strategy_model)
        return self._strategy
