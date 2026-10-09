"""Strict boundary contracts: unknown != zero, event != display name."""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math


class ContractError(ValueError):
    pass


class Status(str, Enum):
    OK = "ok"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    SCHEMA_INVALID = "schema_invalid"
    STALE = "stale"
    UNRESOLVED = "unresolved"


def require(condition, message):
    if not condition:
        raise ContractError(message)


def utc(value):
    require(isinstance(value, str), "timestamp must be an ISO string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("invalid timestamp") from exc
    require(parsed.tzinfo is not None and parsed.utcoffset() is not None,
            "timestamp requires an explicit timezone")
    return parsed.astimezone(timezone.utc)


def number(value, minimum=None, maximum=None):
    require(type(value) in (int, float) and math.isfinite(value), "finite numeric value required")
    require(minimum is None or value >= minimum, "value below minimum")
    require(maximum is None or value <= maximum, "value above maximum")
    return float(value)


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, "nonnegative integer required")
    return value


def identity(value):
    require(isinstance(value, str) and 0 < len(value) <= 160 and not value.isspace(),
            "nonempty canonical ID required")
    return value


def closed(data, required, optional=()):
    require(isinstance(data, dict), "object required")
    require(not (set(data) - set(required) - set(optional)), "unknown contract fields")
    require(set(required) <= set(data), "missing contract fields")


def observed_leaf(value):
    if value is None:
        return False
    if isinstance(value, dict):
        return any(observed_leaf(v) for v in value.values())
    if isinstance(value, list):
        return any(observed_leaf(v) for v in value)
    if isinstance(value, str):
        return bool(value.strip())
    if type(value) in (int, float):
        number(value)
        return True
    return type(value) is bool


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class Event:
    event_id: str
    league: str
    home_id: str
    away_id: str
    scheduled_at: str
    game_number: int
    rules_id: str
    phase: str
    provider_ids: tuple

    @classmethod
    def parse(cls, d):
        closed(d, ("event_id", "league", "home_id", "away_id", "scheduled_at",
                   "game_number", "rules_id", "phase", "provider_ids"))
        require(d["league"] in {"MLB", "NBA", "WNBA"}, "league not in v1 scope")
        require(d["home_id"] != d["away_id"], "participants must differ")
        require(d["phase"] in {"regular", "postseason", "preseason"}, "unknown season phase")
        utc(d["scheduled_at"])
        integer(d["game_number"], 1)
        require(isinstance(d["provider_ids"], dict), "provider crosswalk must be explicit")
        for key in ("event_id", "home_id", "away_id", "rules_id"):
            identity(d[key])
        for key, value in d["provider_ids"].items():
            identity(key)
            identity(value)
        return cls(**{**d, "provider_ids": tuple(sorted(d["provider_ids"].items()))})

    def payload(self):
        d = asdict(self)
        d["provider_ids"] = dict(self.provider_ids)
        return d


def match_event(target, candidates, provider=None):
    """No team-title inference, first-match selection or broad time fallback."""
    matches = []
    for candidate in candidates:
        if provider and provider in dict(target.provider_ids):
            if dict(candidate.provider_ids).get(provider) != dict(target.provider_ids)[provider]:
                continue
        if (candidate.league, candidate.home_id, candidate.away_id, candidate.game_number,
                candidate.rules_id, candidate.phase) != (
                target.league, target.home_id, target.away_id, target.game_number,
                target.rules_id, target.phase):
            continue
        if abs((utc(candidate.scheduled_at) - utc(target.scheduled_at)).total_seconds()) <= 300:
            matches.append(candidate)
    require(len(matches) == 1, "event mapping missing or ambiguous")
    return matches[0]


@dataclass(frozen=True)
class Fact:
    evidence_id: str
    entity_id: str
    field: str
    value: object
    unit: str
    status: Status
    source_id: str
    published_at: str
    observed_at: str
    effective_at: str
    max_age_seconds: int
    observations: int
    critical: bool

    @classmethod
    def parse(cls, d):
        closed(d, tuple(cls.__dataclass_fields__))
        for key in ("evidence_id", "entity_id", "field", "unit", "source_id"):
            identity(d[key])
        for key in ("published_at", "observed_at", "effective_at"):
            utc(d[key])
        require(utc(d["observed_at"]) >= utc(d["published_at"]), "observation precedes publication")
        integer(d["max_age_seconds"], 1)
        integer(d["observations"])
        require(type(d["critical"]) is bool, "critical must be boolean")
        try:
            status = Status(d["status"])
        except ValueError as exc:
            raise ContractError("unknown provider status") from exc
        if status == Status.OK:
            require(observed_leaf(d["value"]), "empty wrapper is not evidence")
            require(d["observations"] > 0, "observed statistic requires observations")
            if type(d["value"]) in (int, float):
                number(d["value"])
        else:
            require(d["value"] is None, "unavailable facts must not contain default values")
        return cls(**{**d, "status": status})

    def issue(self, cutoff):
        if self.status != Status.OK:
            return self.status.value
        instant = utc(cutoff)
        # Conservative exact replay; later-retrieved historical reconstructions are a separate mode.
        if utc(self.published_at) > instant or utc(self.observed_at) > instant:
            return "after_cutoff"
        if (instant - utc(self.observed_at)).total_seconds() > self.max_age_seconds:
            return "stale"
        return None


@dataclass(frozen=True)
class Workload:
    workload_id: str
    player_id: str
    role: str
    scenarios: tuple

    @classmethod
    def parse(cls, d):
        closed(d, ("workload_id", "player_id", "role", "scenarios"))
        identity(d["workload_id"])
        identity(d["player_id"])
        require(d["role"] in {"starter", "opener", "bulk", "unknown"}, "unknown pitcher role")
        require(isinstance(d["scenarios"], list) and d["scenarios"], "workload scenarios required")
        require(len(d["scenarios"]) <= 100, "workload scenario limit exceeded")
        scenarios = []
        for row in d["scenarios"]:
            closed(row, ("probability", "batters_faced", "outs", "pitches"))
            p = number(row["probability"], 0, 1)
            bf = integer(row["batters_faced"])
            outs = integer(row["outs"])
            pitches = integer(row["pitches"])
            require(bf <= 100 and outs <= 45 and pitches <= 300, "fixture workload exceeds supported bounds")
            # Outs can include inherited runners and pickoffs; automatic intentional
            # walks can add a batter faced without a pitch. These counts therefore
            # have no universal outs<=BF or pitches>=BF relationship.
            scenarios.append((p, bf, outs, pitches))
        require(math.isclose(sum(r[0] for r in scenarios), 1, abs_tol=1e-9), "workload mass must sum to one")
        return cls(d["workload_id"], d["player_id"], d["role"], tuple(scenarios))


@dataclass(frozen=True)
class Market:
    market_id: str
    event_id: str
    family: str
    selection: str
    line: float | None
    player_id: str | None
    period: str
    rules_id: str

    @classmethod
    def parse(cls, d, event):
        closed(d, tuple(cls.__dataclass_fields__))
        identity(d["market_id"])
        require(d["event_id"] == event.event_id, "wrong event contract")
        require(d["period"] == "full_game", "unsupported period")
        require(d["rules_id"] == event.rules_id, "unverified rule equivalence")
        family = d["family"]
        require(family in {"moneyline", "total", "pitcher_ks", "hits", "runs", "rbis",
                           "points", "rebounds", "assists", "threes", "home_runs"}, "unknown market")
        if family == "moneyline":
            require(d["selection"] in {event.home_id, event.away_id}, "wrong winner identity")
            require(d["line"] is None and d["player_id"] is None, "moneyline has no player/line")
        else:
            number(d["line"], 0)
            require(d["selection"] in {"over", "under"}, "threshold side required")
            require(d["player_id"] is None if family == "total" else isinstance(d["player_id"], str),
                    "player contract identity required")
            if family != "total":
                identity(d["player_id"])
        if family == "pitcher_ks":
            require(event.league == "MLB", "K market requires MLB")
        require(not (event.league != "MLB" and family in {"hits", "runs", "rbis", "home_runs"}),
                "baseball prop in basketball")
        require(not (event.league == "MLB" and family in {"points", "rebounds", "assists", "threes"}),
                "basketball prop in baseball")
        return cls(**d)


def quote_for_side(outcome_mapping, selection, quotes):
    """Explicit participant/side metadata only; never parse a headline."""
    require(set(outcome_mapping) == {"YES", "NO"}, "binary mapping required")
    require(len(set(outcome_mapping.values())) == 2, "sides must be distinct")
    matches = [side for side, entity in outcome_mapping.items() if entity == selection]
    require(len(matches) == 1, "outcome mapping unresolved")
    side = matches[0]
    require(side in quotes, "requested side unavailable")
    return side, quotes[side]
