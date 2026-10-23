"""Every NINETY command leaves a `runs` row: what ran, when, how it ended, what it did.

Usage inside a command:

    with RunLog(store, "pull-slate", {"league": "NBA"}) as run:
        ...
        run.count("games", 12)
        run.error("espn summary 404 for game 401...")   # non-fatal, makes status 'partial'

If the body raises, the row is closed as 'failed' and the error is re-raised.
Error text is sanitised: secrets known to Settings are masked and length is capped.
"""
import uuid
from .store.base import utc_now

MAX_ERRORS = 50
MAX_ERROR_CHARS = 300


class RunLog:
    def __init__(self, store, command, args=None, secrets=()):
        self.store = store
        self.command = command
        self.args = dict(args or {})
        self.run_id = f"run:{command}:{uuid.uuid4().hex}"
        self.counts = {}
        self.errors = []
        self.notes = []                 # information worth showing (daily scorecard, storage); not errors
        self.cost_usd = 0.0
        self._secrets = [s for s in secrets if isinstance(s, str) and len(s) >= 8]

    def _clean(self, text):
        text = str(text)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text[:MAX_ERROR_CHARS]

    def count(self, name, amount=1):
        self.counts[name] = self.counts.get(name, 0) + amount

    def error(self, message):
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(self._clean(message))
        elif len(self.errors) == MAX_ERRORS:
            self.errors.append("(more errors truncated)")

    def note(self, message):
        """Information for the operator. Unlike error(), it does not make the run 'partial'."""
        if len(self.notes) < MAX_ERRORS:
            self.notes.append(self._clean(message))

    def add_cost(self, usd):
        self.cost_usd += float(usd)

    def __enter__(self):
        self.store.insert("runs", {"run_id": self.run_id, "command": self.command,
                                   "args": self.args, "started_at": utc_now()})
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.error(f"{exc_type.__name__}: {exc}")
            status = "failed"
        else:
            status = "partial" if self.errors else "ok"
        self.store.update("runs", {"run_id": self.run_id},
                          {"status": status, "finished_at": utc_now(), "counts": self.counts,
                           "errors": self.errors, "cost_usd": round(self.cost_usd, 6)})
        self.status = status
        return False
