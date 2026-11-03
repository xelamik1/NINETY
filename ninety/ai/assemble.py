"""Build the exact prompt an AI call sees, from versioned layers (roadmap P6.3, section 7.2).

System message, in this order (each layer is a file under prompts/layers/):
    base.txt                     shared rules + output discipline
    role/<role>.txt              the job (reasoner, reviewer, ...) + its JSON schema
    sport/<sport>.txt            what matters in this sport
    market/<market>.txt          what drives this market + common traps
    confirmed lessons            only status = confirmed AND prompt_injectable, for this
                                 league / market / the game's teams / players
User message: the frozen data packet as sorted JSON (numbers come only from here).

The same inputs always give byte-identical text, so a hash identifies a prompt exactly.
Every layer body and every assembled system prompt is stored in prompt_versions
(append-only body; status/eval_score may change). The assembled row's parent_hash is the
hash of its layer hashes, so we can always see which layer versions made a prompt.
"""
import hashlib
import json
from pathlib import Path

LAYER_DIR = Path(__file__).resolve().parents[2] / "prompts" / "layers"
SEPARATOR = "\n\n---\n\n"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_layer(kind, key, layer_dir=None):
    root = Path(layer_dir) if layer_dir else LAYER_DIR
    path = root / "base.txt" if kind == "base" else root / kind / f"{key}.txt"
    if not path.is_file():
        raise ValueError(f"prompt layer missing: {'base' if kind == 'base' else kind + '/' + key}.txt")
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError(f"prompt layer is empty: {path.name}")
    return text


def lessons_for(store, league_id, market, team_ids=(), player_ids=()):
    """Confirmed, prompt-injectable lessons that apply to this call, in a stable order."""
    wanted = {("league", league_id), ("market", market)}
    wanted |= {("team", t) for t in team_ids} | {("player", p) for p in player_ids}
    rows = store.select("lessons", {"status": "confirmed", "prompt_injectable": True}, order_by="lesson_id",
                        limit=1000)
    return [r for r in rows if (r["scope"], r["scope_key"]) in wanted]


def lessons_text(lessons):
    if not lessons:
        return "Confirmed lessons: none apply to this game yet."
    lines = ["Confirmed lessons (tested on later games; treat as context, never as numbers you may change):"]
    lines += [f"- [{l['lesson_id']}] ({l['scope']} {l['scope_key']}) {l['statement']}" for l in lessons]
    return "\n".join(lines)


def assemble(role, sport, market, packet, lessons=(), layer_dir=None):
    """-> dict(system, user, prompt_hash, layers=[(layer, key, hash, body)])"""
    layers = [("base", "base", read_layer("base", None, layer_dir)),
              ("role", role, read_layer("role", role, layer_dir)),
              ("sport", sport, read_layer("sport", sport, layer_dir)),
              ("market", market, read_layer("market", market, layer_dir))]
    lesson_body = lessons_text(sorted(lessons, key=lambda l: l["lesson_id"]))
    layers.append(("lessons", "applied", lesson_body))
    system = SEPARATOR.join(body for _, _, body in layers)
    user = "DATA PACKET (frozen; every number you mention must come from here):\n" + \
           json.dumps(packet, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    # prompt_hash names the SYSTEM prompt version (shared by every game); packet_hash names this exact request's data
    return {"system": system, "user": user, "prompt_hash": sha(system), "packet_hash": sha(user),
            "layers": [(layer, key, sha(body), body) for layer, key, body in layers]}


def register(store, assembled):
    """Store each layer body and the assembled system prompt once (by hash)."""
    rows = [{"prompt_hash": h, "layer": layer, "key": key, "body": body, "status": "active"}
            for layer, key, h, body in assembled["layers"] if layer != "lessons"]
    parent = sha("|".join(h for _, _, h, _ in assembled["layers"]))
    rows.append({"prompt_hash": assembled["prompt_hash"], "layer": "assembled",
                 "key": "+".join(k for l, k, _, _ in assembled["layers"] if l != "lessons"),
                 "body": assembled["system"], "parent_hash": parent, "status": "active"})
    known = store.get_many("prompt_versions", [r["prompt_hash"] for r in rows])
    fresh = [r for r in rows if r["prompt_hash"] not in known]
    if fresh:
        store.insert("prompt_versions", fresh)
    return len(fresh)


def messages(assembled):
    return [{"role": "system", "content": assembled["system"]}, {"role": "user", "content": assembled["user"]}]
