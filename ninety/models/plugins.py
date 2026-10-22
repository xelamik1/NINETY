"""Model plug-ins + registry (roadmap section 3a).

A plug-in is anything with:
    kind            e.g. "elo", "totals"  (one kind = one job)
    output          which standard output it returns (see outputs.py)
    default_params  the recipe used when no version has been promoted
    params_from(row)  turn a model_versions row into params
    version_for(params) the version id those params would have
    predict(packet, params) -> output   (packet from ninety/features; nothing else)

To add or replace a model: write a new plug-in (or new params for an existing one),
train it, register it as a challenger, and Alex promotes it. Nothing else in NINETY
changes, because everything downstream only reads the standard outputs.
"""
from dataclasses import fields
from .elo import EloParams, replay as elo_replay
from .outputs import ScoreDistribution, WinProbabilities
from .totals import TotalsParams, replay as totals_replay

DEFAULT_TOTAL_SD = 19.0      # from the first local training run; replaced by each trained version's own value
DEFAULT_MARGIN_SD = 13.5


def _stub(packet):
    """The game being forecast, shaped like a history row. Its score is a placeholder: models record
    their pregame number BEFORE using a result, so the placeholder never affects the forecast."""
    return {"game_id": packet["game_id"], "league_id": packet["league_id"], "season": packet["season"],
            "phase": packet["phase"], "scheduled_at": packet["scheduled_at"], "home_id": packet["home_id"],
            "away_id": packet["away_id"], "neutral_site": packet.get("neutral_site"), "status": "final",
            "home_score": 1, "away_score": 0}


class EloPlugin:
    kind = "elo"
    output = WinProbabilities
    default_params = EloParams()

    @staticmethod
    def params_from(row):
        names = {f.name for f in fields(EloParams)}
        return EloParams(**{k: v for k, v in row["params"].items() if k in names})

    @staticmethod
    def version_for(params):
        return params.version_id()

    @staticmethod
    def predict(packet, params, version_id=""):
        predictions, _, _ = elo_replay(packet["history"] + [_stub(packet)], params)
        p_home = next(p for p in reversed(predictions) if p["game_id"] == packet["game_id"])["p_home"]
        return WinProbabilities(home=p_home, away=1 - p_home, model_version=version_id or params.version_id())


class TotalsPlugin:
    kind = "totals"
    output = ScoreDistribution
    default_params = TotalsParams()

    @staticmethod
    def params_from(row):
        names = {f.name for f in fields(TotalsParams)}
        params = TotalsParams(**{k: v for k, v in row["params"].items() if k in names})
        return params, row["params"].get("sigma_total"), row["params"].get("sigma_margin")

    @staticmethod
    def version_for(params):
        return params.version_id()

    @staticmethod
    def predict(packet, params, version_id="", sigma_total=None, sigma_margin=None):
        rows = totals_replay(packet["history"] + [_stub(packet)], packet.get("boxes") or {}, params,
                             absences=packet.get("absences"), season_changes=packet.get("season_changes"))
        row = next(r for r in reversed(rows) if r["game_id"] == packet["game_id"])
        notes = () if sigma_total else ("spreads are defaults, not fitted",)
        return ScoreDistribution(home_mean=max(row["exp_home"], 0.0), away_mean=max(row["exp_away"], 0.0),
                                 total_sd=sigma_total or DEFAULT_TOTAL_SD, margin_sd=sigma_margin or DEFAULT_MARGIN_SD,
                                 model_version=version_id or params.version_id(), notes=notes)


from .props import PropsPlugin  # noqa: E402  (kept here so the registry lists every plug-in in one place)

from .soccer import SoccerPlugin  # noqa: E402

from .corners import CornersPlugin  # noqa: E402

PLUGINS = {p.kind: p for p in (EloPlugin, TotalsPlugin, PropsPlugin, SoccerPlugin, CornersPlugin)}


def resolve(store, kind, league_id="NBA"):
    """Which version forecasts for `kind`: the promoted champion, else the default recipe.
    -> {"plugin", "params", "version_id", "status", "extra"}"""
    if kind not in PLUGINS:
        raise ValueError(f"unknown model kind {kind!r}; known: {sorted(PLUGINS)}")
    plugin = PLUGINS[kind]
    rows = store.select("model_versions", {"league_id": league_id, "kind": kind, "status": "champion"}, limit=2)
    if len(rows) > 1:
        raise ValueError(f"more than one {kind} champion; fix the registry before forecasting")
    if rows:
        loaded = plugin.params_from(rows[0])
        params, extra = (loaded[0], {"sigma_total": loaded[1], "sigma_margin": loaded[2]}) \
            if isinstance(loaded, tuple) else (loaded, {})
        return {"plugin": plugin, "params": params, "version_id": rows[0]["version_id"], "status": "champion",
                "extra": extra}
    return {"plugin": plugin, "params": plugin.default_params, "version_id": plugin.version_for(plugin.default_params),
            "status": "default", "extra": {}}


def predict(store, kind, packet, league_id="NBA"):
    chosen = resolve(store, kind, league_id)
    output = chosen["plugin"].predict(packet, chosen["params"], chosen["version_id"], **chosen["extra"])
    return output, chosen
