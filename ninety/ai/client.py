"""One guarded way to call an AI model (roadmap P6.1).

Spend guard (checked BEFORE every call):
- NINETY_AI_MONTHLY_CAP_USD = the monthly limit in dollars. 0 (the default) = AI is off.
- NINETY_AI_OFF=1 = kill switch, refuses every call immediately.
- Each call first writes a "reserved" ai_calls row with the WORST-CASE cost (estimated
  prompt tokens + the full max_tokens answer, at conservative prices). If this month's
  spend + that reservation would pass the cap, the call is refused and nothing is sent.
- After the call a second row records the real tokens and cost. ai_calls is append-only,
  so a call that crashed mid-way keeps its reservation counted: the cap can't be
  overshot by crashes.
Costs use PRICES below, set ABOVE DeepSeek's published rates on purpose, so the guard is
conservative (the real bill should be lower). Update PRICES when providers change rates.

Network: own HTTPS call to the provider (not the public-data allowlist), 30 s timeout,
one retry only for network errors / 429 / 5xx. The key goes in a header only and is
removed from every error message.
"""
import calendar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import time
import urllib.error
import urllib.request
import uuid
from ..store.cache import cached_rows

PROVIDERS = {
    "deepseek": {"url": "https://api.deepseek.com/chat/completions", "secret": "DEEPSEEK_API_KEY",
                 "default_model": "deepseek-chat"},
}
# USD per token, deliberately above published prices (DeepSeek chat, checked 2026-10) -> conservative cap.
PRICES = {"deepseek-chat": {"in": 0.60 / 1_000_000, "out": 2.20 / 1_000_000}}
CHARS_PER_TOKEN = 3          # pessimistic estimate (real is ~4 for English)
TIMEOUT = 30
MAX_RESPONSE = 2_000_000


class AIError(ValueError):
    """An AI call failed or was refused. Message never contains a key."""


class BudgetExceeded(AIError):
    pass


@dataclass
class AIResult:
    content: dict
    tokens_in: int
    tokens_out: int
    cost_usd: float
    call_id: str
    model: str


def _urllib_transport(url, headers, body, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(MAX_RESPONSE)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(65536)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, b""


def month_spend(store, now=None):
    """Dollars used this calendar month (UTC). A reservation without a final row counts in full."""
    return sum(cost for _, cost in _month_calls(store, now))


def _month_calls(store, now=None):
    """-> [(created, dollars)] per call this calendar month (UTC)."""
    now = now or datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    groups = {}
    # local cache: only rows inserted since the last check are downloaded (this read was ~half of all egress)
    for row in cached_rows(store, "ai_calls", order_by="created_at"):
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if created < start:
            continue
        base = row["call_id"].split("#")[0]
        g = groups.setdefault(base, {"created": created})
        g["created"] = min(g["created"], created)
        g["final" if row["status"] != "reserved" else "reserved"] = float(row["cost_usd"] or 0)
    return [(g["created"], g.get("final", g.get("reserved", 0.0))) for g in groups.values()]


def daily_allowance(store, cap, now=None):
    """A10 pacing: -> (today's share of what is left of the month's cap, spent today so far).
    Share = (cap - spent before today) / days left in the month including today, so a quiet day
    leaves more for later days and the cap is never used up by the 27th."""
    now = now or datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    calls = _month_calls(store, now)
    before = sum(c for t, c in calls if t < today)
    spent_today = sum(c for t, c in calls if t >= today)
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1
    return max(0.0, cap - before) / days_left, spent_today


def worst_case_cost(model, messages, max_tokens):
    price = PRICES[model]
    chars = sum(len(m["content"]) for m in messages)
    return math.ceil(chars / CHARS_PER_TOKEN) * price["in"] + max_tokens * price["out"]


class AIClient:
    def __init__(self, settings, store, run=None, provider="deepseek", model=None, transport=None,
                 environ=None, sleep=time.sleep):
        if provider not in PROVIDERS:
            raise AIError(f"unknown AI provider {provider!r}")
        self.settings, self.store, self.run = settings, store, run
        self.provider, self.config = provider, PROVIDERS[provider]
        self.model = model or self.config["default_model"]
        if self.model not in PRICES:
            raise AIError(f"no price known for model {self.model}; add it to PRICES first")
        self._key = settings.secrets.get(self.config["secret"]) or ""
        self.transport = transport or _urllib_transport
        self.env = os.environ if environ is None else environ
        self.sleep = sleep

    def _clean(self, text):
        text = str(text)
        return text.replace(self._key, "***") if len(self._key) >= 8 else text

    def _log(self, call_id, status, cost, role, prompt_hash, tokens_in=None, tokens_out=None, latency_ms=None):
        self.store.insert("ai_calls", {"call_id": call_id, "run_id": self.run.run_id if self.run else None,
                                       "provider": self.provider, "model": self.model, "role": role,
                                       "prompt_hash": prompt_hash, "tokens_in": tokens_in, "tokens_out": tokens_out,
                                       "cost_usd": round(cost, 8), "status": status, "latency_ms": latency_ms})

    def complete_json(self, messages, role, max_tokens=800, prompt_hash=None, temperature=0.2, priority="normal"):
        """Send chat messages, get back a JSON object. Raises AIError / BudgetExceeded.
        priority="low" (A10): refused once today's spend + this call would pass today's share of the cap,
        so the calls that matter most (first and near-tip explanations, reviews) keep budget all month."""
        if self.env.get("NINETY_AI_OFF") == "1":
            raise AIError("AI is switched off (NINETY_AI_OFF=1)")
        cap = float(self.settings.ai_monthly_cap_usd or 0)
        if cap <= 0:
            raise BudgetExceeded("AI monthly cap is 0 (AI off). Set NINETY_AI_MONTHLY_CAP_USD to enable.")
        if not self._key:
            raise AIError(f"{self.config['secret']} is not set")
        if not 1 <= max_tokens <= 4000:
            raise AIError("max_tokens must be 1-4000")
        reserve = worst_case_cost(self.model, messages, max_tokens)
        # reserve FIRST, then check with the reservation counted: two callers at once both see each other and
        # refuse, instead of both passing a check made before either reserved (AUDIT-3 F26)
        call_id = "ai:" + uuid.uuid4().hex
        self._log(call_id, "reserved", reserve, role, prompt_hash)
        spent = month_spend(self.store)
        refusal = None
        if spent > cap:
            refusal = (f"monthly AI cap ${cap:.2f} would be passed (spent ${spent - reserve:.4f}, "
                       f"this call up to ${reserve:.4f}); call refused")
        elif priority == "low":
            share, today = daily_allowance(self.store, cap)
            if today > share:
                refusal = (f"paced: today's AI share ${share:.4f} is used (${today - reserve:.4f}); "
                           "low-priority call skipped to keep budget for the rest of the month")
        if refusal:
            self._log(call_id + "#final", "refused", 0.0, role, prompt_hash)       # nothing sent: release it
            raise BudgetExceeded(refusal)
        body = json.dumps({"model": self.model, "messages": messages, "max_tokens": max_tokens,
                           "temperature": temperature, "response_format": {"type": "json_object"}}).encode()
        headers = {"Authorization": "Bearer " + self._key, "Content-Type": "application/json"}
        started = time.monotonic()
        status, data, sent = 0, b"", 0
        for attempt in range(2):
            sent += 1
            status, data = self.transport(self.config["url"], headers, body, TIMEOUT)
            if status == 200 or not (status == 0 or status == 429 or status >= 500):
                break
            if attempt == 0:
                self.sleep(2)
        latency = int((time.monotonic() - started) * 1000)
        if status != 200:
            # a timeout / dropped connection / 5xx may still have been processed (and billed) by the provider:
            # keep each such attempt's worst case counted; only a clear refusal (4xx other than 429) is free
            ambiguous = sent if (status == 0 or status >= 500) else 0
            self._log(call_id + "#final", "failed", reserve * ambiguous, role, prompt_hash, latency_ms=latency)
            detail = ""
            try:
                detail = json.loads(data or b"{}").get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                pass
            raise AIError(self._clean(f"{self.provider} call failed ({status}) {detail}")[:300])
        try:
            reply = json.loads(data)
            usage = reply.get("usage") or {}
            tokens_in, tokens_out = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
            text = reply["choices"][0]["message"]["content"]
            cut_off = reply["choices"][0].get("finish_reason") == "length"
        except (ValueError, KeyError, IndexError, TypeError):
            self._log(call_id + "#final", "failed", reserve, role, prompt_hash, latency_ms=latency)
            raise AIError(f"{self.provider} returned an unreadable reply") from None
        price = PRICES[self.model]
        cost = tokens_in * price["in"] + tokens_out * price["out"]
        try:
            content = json.loads(text)
            if not isinstance(content, dict):
                raise ValueError
        except ValueError:
            self._log(call_id + "#final", "failed", cost, role, prompt_hash, tokens_in, tokens_out, latency)
            if cut_off:      # the schema needs more room than max_tokens: raise the caller's MAX_TOKENS
                raise AIError(f"{self.provider} reply was cut off at max_tokens={max_tokens}") from None
            raise AIError(f"{self.provider} reply was not a JSON object") from None
        self._log(call_id + "#final", "ok", cost, role, prompt_hash, tokens_in, tokens_out, latency)
        if self.run:
            self.run.add_cost(cost)
        return AIResult(content, tokens_in, tokens_out, cost, call_id, self.model)


def prompt_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()
