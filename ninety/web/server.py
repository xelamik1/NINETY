"""Local web server (stdlib only). Binds 127.0.0.1, so only this PC can open it.

    /                    slate page (league + date picker)
    /game/<game_id>      game page
    /api/slate?league=NBA&date=YYYY-MM-DD
    /api/game/<game_id>
    /api/report?days=7

The Supabase key stays in this process; responses contain only stored forecast data.
Pages insert every value with textContent (never as HTML), so stored text can't inject markup.
"""
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import time
from urllib.parse import parse_qs, unquote, urlsplit
from . import data, live

CACHE_SECONDS = 60
CACHE_MAX = 500
MAX_REPORT_DAYS = 90
LIVE_SECONDS = 30
LEAGUES = ("NBA", "EPL", "LALIGA", "LIGUE1", "BUNDESLIGA", "MLS", "UCL", "UEL", "UECL")

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>NINETY</title>
<style>
:root { --bg:#fff; --fg:#111; --muted:#666; --line:#ddd; --accent:#0b5; }
@media (prefers-color-scheme: dark) { :root { --bg:#111; --fg:#eee; --muted:#999; --line:#333; --accent:#3d8; } }
body { font-family: system-ui, sans-serif; background:var(--bg); color:var(--fg); margin:0 auto; max-width:900px; padding:16px; }
a { color:var(--accent); } table { border-collapse:collapse; width:100%; } td, th { border-bottom:1px solid var(--line);
padding:6px 4px; text-align:left; font-size:14px; } .muted { color:var(--muted); font-size:13px; } h1 { font-size:22px; }
h2 { font-size:17px; margin-top:24px; } select, input { font-size:15px; padding:4px; }
</style></head><body><h1>NINETY <span class="muted">research — not betting advice</span></h1><div id="app"></div>
<script>
const LEAGUES = __LEAGUES__;
const app = document.getElementById("app");
function el(tag, text, cls) { const e = document.createElement(tag); if (text !== undefined && text !== null) e.textContent = String(text); if (cls) e.className = cls; return e; }
function pct(p) { return p === undefined || p === null ? "-" : (100 * p).toFixed(1) + "%"; }
function row(cells, head) { const tr = el("tr"); cells.forEach(c => { const td = el(head ? "th" : "td"); if (c instanceof Node) td.appendChild(c); else td.textContent = c === null || c === undefined ? "-" : String(c); tr.appendChild(td); }); return tr; }
function table(headers, rows) { const t = el("table"); t.appendChild(row(headers, true)); rows.forEach(r => t.appendChild(row(r))); return t; }
async function getJSON(url) { const r = await fetch(url); if (!r.ok) throw new Error(await r.text()); return r.json(); }
const path = location.pathname;
if (path.startsWith("/game/")) { gamePage(decodeURIComponent(path.slice(6))); } else { slatePage(); }
async function slatePage() {
  const q = new URLSearchParams(location.search);
  const league = q.get("league") || "NBA", day = q.get("date") || new Date().toLocaleDateString("en-CA", {timeZone: "America/New_York"});
  const form = el("form"); const sel = el("select"); sel.name = "league";
  LEAGUES.forEach(l => { const o = el("option", l); o.value = l; if (l === league) o.selected = true; sel.appendChild(o); });
  const d = el("input"); d.type = "date"; d.name = "date"; d.value = day; const b = el("button", "Show");
  form.append(sel, " ", d, " ", b); app.appendChild(form);
  const sq = el("input"); sq.placeholder = "Search team or player"; const sres = el("div");
  sq.addEventListener("input", async () => {
    sres.textContent = ""; if (sq.value.trim().length < 2) return;
    const r = await getJSON("/api/search?q=" + encodeURIComponent(sq.value));
    r.results.forEach(x => {
      if (x.kind === "game") { const a = el("a", x.name + " (" + x.league + ", " + x.status + ")"); a.href = "/game/" + encodeURIComponent(x.id); sres.append(a, el("br")); }
      else sres.appendChild(el("div", x.kind + ": " + x.name + (x.team ? " - " + x.team : "") + " (" + x.league + ")"));
    });
  });
  app.append(el("p"), sq, sres);
  const s = await getJSON(`/api/slate?league=${encodeURIComponent(league)}&date=${encodeURIComponent(day)}`);
  if (!s.games.length) { app.appendChild(el("p", "No games stored for this day.", "muted")); return; }
  const rows = s.games.map(g => {
    const a = el("a", `${g.away.name} @ ${g.home.name}`); a.href = "/game/" + encodeURIComponent(g.game_id);
    const time = new Date(g.scheduled_at).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
    const fav = Object.entries(g.model_win).sort((x, y) => y[1] - x[1])[0];
    const name = id => id === g.home.id ? g.home.name : id === g.away.id ? g.away.name : id;
    return [a, time, g.status + (g.score ? ` ${g.score[0]}-${g.score[1]}` : ""), fav ? `${name(fav[0])} ${pct(fav[1])}` : "-",
            fav && g.market_ask[fav[0]] !== undefined ? pct(g.market_ask[fav[0]]) : "-"];
  });
  app.appendChild(table(["Game", "Time", "Status", "Model favourite", "Market ask"], rows));
  app.appendChild(el("p", "Model numbers are frozen before each game. Market = cheapest price to buy that outcome now.", "muted"));
}
async function gamePage(id) {
  const g = await getJSON("/api/game/" + encodeURIComponent(id));
  const back = el("a", "← slate"); back.href = "/?league=" + encodeURIComponent(g.league); app.appendChild(back);
  app.appendChild(el("h2", `${g.away.name} @ ${g.home.name}`));
  app.appendChild(el("p", `${new Date(g.scheduled_at).toLocaleString()} · ${g.status}` + (g.score ? ` · ${g.score[0]}-${g.score[1]}` : "") +
    (g.regulation_score && g.score && (g.regulation_score[0] !== g.score[0] || g.regulation_score[1] !== g.score[1]) ? ` (90 min ${g.regulation_score[0]}-${g.regulation_score[1]})` : ""), "muted"));
  const name = id => id === g.home.id ? g.home.name : id === g.away.id ? g.away.name : id;
  if (g.status === "live" || g.status === "scheduled") {
    const box = el("div"); app.appendChild(box);
    const tick = async () => {
      try {
        const l = await getJSON("/api/live/" + encodeURIComponent(id)); box.textContent = "";
        if (!l.available || l.state === "pre") return;
        box.appendChild(el("h2", "LIVE: " + g.home.name + " " + l.score[0] + " - " + l.score[1] + " " + g.away.name + " | " + (l.detail || "")));
        if (l.players.length) box.appendChild(table(["Player", "Min", "Pts", "Reb", "Ast"], l.players.map(p => [p.name, p.min, p.pts, p.reb, p.ast])));
        box.appendChild(el("p", "Live stats are display only; the forecasts below were frozen before the game.", "muted"));
      } catch (e) {}
    };
    tick(); setInterval(tick, 30000);
  }
  app.appendChild(el("h2", "Game markets (model probability)"));
  const tm = g.team_markets.sort((a, b) => a.market.localeCompare(b.market) || (a.line || 0) - (b.line || 0));
  app.appendChild(table(["Market", "Pick", "Line", "Model", "Frozen at"], tm.map(f => [f.market, name(f.selection), f.line, pct(f.probability), f.horizon])));
  const why = tm.filter(f => f.reasoning);
  if (why.length) { app.appendChild(el("h2", "Why")); why.forEach(f => app.appendChild(el("p", `${f.market} · ${name(f.selection)}: ${f.reasoning}`))); }
  const st = Object.entries(g.starters);
  if (st.length) { app.appendChild(el("h2", "Starters")); st.forEach(([t, s]) => app.appendChild(el("p", `${name(t)} (${s.kind}): ${s.players.join(", ")}`))); }
  if (g.props.length) {
    app.appendChild(el("h2", "Player props — most likely first (over the main line)"));
    app.appendChild(table(["Player", "Stat", "Over", "Model"], g.props.slice(0, 60).map(p => [p.player, p.market.replace("player_", ""), p.line, pct(p.probability)])));
  }
  if (g.reviews.length) {
    app.appendChild(el("h2", "After the game"));
    app.appendChild(table(["Outcome", "Error class", "Log loss"], g.reviews.slice(0, 20).map(r => [r.outcome, r.error_class, r.log_loss])));
  }
  const missing = [...new Set(tm.flatMap(f => f.missing || []))];
  if (missing.length) app.appendChild(el("p", "Unknown when frozen: " + missing.join("; "), "muted"));
}
</script></body></html>"""


def make_handler(store_factory, report_fn=None):
    cache = {}

    class Handler(BaseHTTPRequestHandler):
        server_version = "NINETY/1"

        def log_message(self, *args):          # quiet console
            pass

        def _send(self, status, body, ctype):
            data_bytes = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data_bytes)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(data_bytes)

        def _json(self, payload, status=200):
            self._send(status, json.dumps(payload, default=str), "application/json; charset=utf-8")

        def _cached(self, key, fn):
            hit = cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1]
            value = fn()
            now = time.monotonic()
            if len(cache) > CACHE_MAX:         # live / search keys are new every poll: drop expired ones
                for old in [k for k, (at, _) in list(cache.items()) if now - at >= CACHE_SECONDS]:
                    cache.pop(old, None)
            cache[key] = (now, value)
            return value

        def do_GET(self):
            parts = urlsplit(self.path)
            q = parse_qs(parts.query)
            try:
                if parts.path == "/" or parts.path.startswith("/game/"):
                    return self._send(200, PAGE.replace("__LEAGUES__", json.dumps(list(LEAGUES))), "text/html; charset=utf-8")
                if parts.path == "/api/slate":
                    league = (q.get("league") or ["NBA"])[0]
                    day = (q.get("date") or [""])[0]
                    if league not in LEAGUES:
                        return self._json({"error": "unknown league"}, 400)
                    try:
                        date.fromisoformat(day)
                    except ValueError:
                        return self._json({"error": "date must be YYYY-MM-DD"}, 400)
                    return self._json(self._cached(("slate", league, day), lambda: data.slate(store_factory(), league, day)))
                if parts.path.startswith("/api/game/"):
                    game_id = unquote(parts.path[len("/api/game/"):])
                    if not game_id or len(game_id) > 64:
                        return self._json({"error": "bad game id"}, 400)
                    view = self._cached(("game", game_id), lambda: data.game(store_factory(), game_id))
                    return self._json(view) if view else self._json({"error": "game not found"}, 404)
                if parts.path.startswith("/api/live/"):
                    game_id = unquote(parts.path[len("/api/live/"):])
                    if not game_id or len(game_id) > 64:
                        return self._json({"error": "bad game id"}, 400)
                    view = self._cached(("live", game_id, int(time.monotonic() // LIVE_SECONDS)),
                                        lambda: live.live(store_factory(), game_id))
                    return self._json(view) if view else self._json({"error": "game not found"}, 404)
                if parts.path == "/api/search":
                    term = (q.get("q") or [""])[0][:60]
                    return self._json(self._cached(("search", term.lower()), lambda: live.search(store_factory(), term)))
                if parts.path == "/api/report" and report_fn:
                    try:
                        days = int((q.get("days") or ["7"])[0])
                    except ValueError:
                        days = 0
                    if not 1 <= days <= MAX_REPORT_DAYS:
                        return self._json({"error": f"days must be 1-{MAX_REPORT_DAYS}"}, 400)
                    return self._json(self._cached(("report", days), lambda: report_fn(days)))
                return self._json({"error": "not found"}, 404)
            except Exception as exc:              # noqa: BLE001 — never leak internals
                return self._json({"error": f"server error ({type(exc).__name__})"}, 500)
    return Handler


def serve(store_factory, port=8090, report_fn=None):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(store_factory, report_fn))
    return httpd
