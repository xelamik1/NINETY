"""Environment configuration and opt-in private JSON secrets; never echo values."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from .contracts import require

SECRET_NAMES = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "ODDS_API_KEY",
                "SUPABASE_URL", "SUPABASE_SECRET_KEY")
STORE_BACKENDS = ("local", "supabase")


@dataclass(frozen=True)
class Settings:
    network_enabled: bool = False
    timeout_seconds: int = 10
    requests_per_provider_day: int = 300
    slate_ttl_seconds: int = 120
    store_backend: str = "local"
    local_db: str = "runtime/brain.sqlite3"
    ai_monthly_cap_usd: float = 0.0
    secrets: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def load(cls, environ=None):
        env = os.environ if environ is None else environ
        values = {}
        if env.get("NINETY_SECRET_FILE"):
            try:
                path = Path(env["NINETY_SECRET_FILE"]).expanduser()
                require(path.is_absolute(), "secret file requires an absolute path")
                require(path.stat().st_size <= 65536, "secret file too large")
                if os.name != "nt":
                    require(path.stat().st_mode & 0o077 == 0, "secret file permissions must be private")
                values = json.loads(path.read_text(encoding="utf-8-sig"))
                require(isinstance(values, dict) and set(values) <= set(SECRET_NAMES),
                        "unsupported secret names")
                require(all(isinstance(v, str) and len(v) <= 4096 and not any(c in v for c in "\r\n")
                            for v in values.values()), "invalid secret value")
            except (OSError, ValueError, TypeError):
                raise ValueError("private secret configuration invalid") from None
        for name in SECRET_NAMES:
            if name in env:
                values[name] = env[name]
        require(all(isinstance(v, str) and len(v) <= 4096 and not any(c in v for c in "\r\n")
                    for v in values.values()), "private secret configuration invalid")
        enabled = env.get("NINETY_NETWORK_ENABLED", "false").lower()
        require(enabled in {"true", "false"}, "invalid network setting")
        def bounded(name, default, lower, upper):
            try:
                value = int(env.get(name, default))
            except (ValueError, TypeError):
                raise ValueError("invalid numeric configuration") from None
            require(lower <= value <= upper, "configuration outside supported bounds")
            return value
        backend = env.get("NINETY_STORE", "local").lower()
        require(backend in STORE_BACKENDS, "NINETY_STORE must be local or supabase")
        local_db = env.get("NINETY_LOCAL_DB", "runtime/brain.sqlite3")
        require(isinstance(local_db, str) and 0 < len(local_db) <= 512, "invalid local database path")
        try:
            cap = float(env.get("NINETY_AI_MONTHLY_CAP_USD", "0"))
        except (ValueError, TypeError):
            raise ValueError("invalid numeric configuration") from None
        # Zero means paid AI calls are blocked. The cap is enforced by the AI client (P6.1).
        require(0 <= cap <= 500, "AI monthly cap must be between 0 and 500 USD")
        if backend == "supabase":
            url = values.get("SUPABASE_URL", "")
            require(url.startswith("https://") and url.rstrip("/").endswith(".supabase.co"),
                    "SUPABASE_URL must be https://<project>.supabase.co")
            require(bool(values.get("SUPABASE_SECRET_KEY")), "SUPABASE_SECRET_KEY is required for the supabase store")
        return cls(network_enabled=enabled == "true",
                   timeout_seconds=bounded("NINETY_HTTP_TIMEOUT_SECONDS", 10, 1, 20),
                   requests_per_provider_day=bounded("NINETY_REQUESTS_PER_PROVIDER_DAY", 300, 1, 10000),
                   slate_ttl_seconds=bounded("NINETY_SLATE_TTL_SECONDS", 120, 15, 3600),
                   store_backend=backend, local_db=local_db, ai_monthly_cap_usd=cap, secrets=values)

    def public(self):
        return {"network_enabled": self.network_enabled, "timeout_seconds": self.timeout_seconds,
                "requests_per_provider_day": self.requests_per_provider_day,
                "slate_ttl_seconds": self.slate_ttl_seconds,
                "store_backend": self.store_backend,
                "ai_monthly_cap_usd": self.ai_monthly_cap_usd,
                "configured_keys": {name: bool(self.secrets.get(name)) for name in SECRET_NAMES},
                "paid_calls_enabled": False}
