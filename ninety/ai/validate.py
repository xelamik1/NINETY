"""Check AI output before anyone sees it (roadmap P6.2). The AI explains; it never sets numbers.

Rules:
1. Shape: exactly the role's schema (schemas.py): required fields, types, lengths, choices,
   no extra keys.
2. No invented numbers: every number written anywhere in the text must be one the code
   supplied, as it would be shown (a probability 0.536 may appear as 54%, 53.6% or 53.6;
   other values as whole number or one decimal), or appear in a supplied name (76ers).
3. Every metric_id the AI cites must be one we supplied.
4. No guarantee / hype language ("lock", "guaranteed", "can't lose", ...).
5. confidence_words must match the calibrated band of the published probability:
   < 55% lean, 55-65% moderate, > 65% strong (section 7.3 defaults; Alex may tune).
If anything fails, the forecast is still published with template_reasoning() instead.
"""
import re
from .schemas import SCHEMAS

BANNED = ("lock", "guarantee", "guaranteed", "can't lose", "cannot lose", "sure thing", "free money",
          "no-brainer", "no brainer", "risk-free", "risk free", "easy money", "will definitely", "100% sure",
          "slam dunk bet", "bank on it")
_NUMBER = re.compile(r"(?<![A-Za-z_\d.])[-+]?\d+(?:\.\d+)?%?")


def band_word(probability):
    """Confidence word for the explained pick's own probability (section 7.3 defaults)."""
    if probability < 0.55:
        return "lean"
    if probability <= 0.65:
        return "moderate"
    return "strong"


BENCHMARKS = (50.0,)        # "50%" / "50/50" = a coin flip: a reference point, not a claimed fact


def _parse(raw):
    """'53.6%' -> (53.6, 1 decimal, is_percent)"""
    text = raw.strip().lstrip("+")
    percent = text.endswith("%")
    text = text.rstrip("%")
    try:
        value = abs(float(text))
    except ValueError:
        return None
    decimals = len(text.split(".")[1]) if "." in text else 0
    return value, decimals, percent


def allowed_values(metrics, names=()):
    """Supplied numbers as they may be written: probabilities/prices also as percentages."""
    values = []
    for spec in metrics.values():
        value = spec["value"]
        if not isinstance(value, (int, float)):
            continue
        values.append(abs(float(value)))
        if spec.get("kind") in ("probability", "price"):
            values.append(abs(float(value)) * 100)
    for name in names:
        values += [float(d) for d in re.findall(r"\d+", str(name))]
    return values + list(BENCHMARKS)


def number_allowed(raw, values):
    """True if the written number is a correct rounding of a supplied value at the precision written."""
    parsed = _parse(raw)
    if parsed is None:
        return True
    written, decimals, _ = parsed
    tolerance = 0.5 * 10 ** (-decimals) + 1e-9
    return any(abs(written - v) <= tolerance for v in values)


def allowed_numbers(metrics, names=()):
    """Legacy helper (tests): the 1-decimal forms of supplied values."""
    return {f"{v:.1f}" for v in allowed_values(metrics, names)} |            {f"{round(v):.1f}" for v in allowed_values(metrics, names)}


def _texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, dict):
        for k, item in value.items():
            if k not in ("metric_id", "metric_ids", "evidence_refs", "scope_key", "quote"):
                yield from _texts(item)


def _check_shape(obj, schema, path, errors):
    if not isinstance(obj, dict):
        errors.append(f"{path or 'output'} must be an object")
        return
    extra = set(obj) - set(schema)
    if extra:
        errors.append(f"{path or 'output'}: unexpected fields {sorted(extra)}")
    for key, rule in schema.items():
        where = f"{path}.{key}" if path else key
        if key not in obj or obj[key] is None:
            if rule.get("required"):
                errors.append(f"{where} is required")
            continue
        value = obj[key]
        if not isinstance(value, rule["type"]):
            errors.append(f"{where} must be {rule['type'].__name__}")
            continue
        if isinstance(value, str):
            if "max" in rule and len(value) > rule["max"]:
                errors.append(f"{where} longer than {rule['max']} characters")
            if "choices" in rule and value not in rule["choices"]:
                errors.append(f"{where} must be one of {rule['choices']}")
        if isinstance(value, list):
            if len(value) < rule.get("min_items", 0) or len(value) > rule.get("max_items", 99):
                errors.append(f"{where} must have {rule.get('min_items', 0)}-{rule.get('max_items', 99)} items")
            for i, item in enumerate(value):
                if "item" in rule:
                    _check_shape(item, rule["item"], f"{where}[{i}]", errors)
                elif "item_type" in rule:
                    if not isinstance(item, rule["item_type"]):
                        errors.append(f"{where}[{i}] must be {rule['item_type'].__name__}")
                    elif len(item) > rule.get("item_max", 10_000):
                        errors.append(f"{where}[{i}] too long")


def _plain(text):
    return " ".join(str(text).split()).lower()


def validate(role, output, metrics, names=(), probability=None, refs=(), audited=None):
    """-> list of problems (empty = OK to show). refs: ids the AI may cite in evidence_refs.
    audited: (auditor only) the explanation being audited; every quote must be its exact words."""
    errors = []
    _check_shape(output, SCHEMAS[role], "", errors)
    if errors:
        return errors
    allowed = allowed_values(metrics, names)
    for text in _texts(output):
        lowered = text.lower()
        for word in BANNED:
            if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", lowered):
                errors.append(f"banned wording: {word!r}")
        for raw in _NUMBER.findall(text):
            if not number_allowed(raw, allowed):
                errors.append(f"number {raw!r} was not supplied by the model")
    for list_key in ("key_drivers", "supported_diagnostics"):
        for item in output.get(list_key, []) or []:
            if item.get("metric_id") not in metrics:
                errors.append(f"unknown metric_id {item.get('metric_id')!r}")
    allowed_refs = set(refs)
    for list_key in ("lesson_drafts", "experiment_proposals"):
        for item in output.get(list_key, []) or []:
            for ref in item.get("evidence_refs", []):
                if ref not in allowed_refs:
                    errors.append(f"unknown evidence ref {ref!r}")
    if role == "auditor":
        # quotes are excluded from the number check (they are the writer's words, already checked)
        # but must really be in the explanation: an auditor can't complain about text that isn't there
        written = _plain(" | ".join(_texts(audited or {})))
        for item in output["findings"]:
            if not _plain(item["quote"]) or _plain(item["quote"]) not in written:
                errors.append("quote not found in the explanation")
            for mid in item["metric_ids"]:
                if mid not in metrics:
                    errors.append(f"unknown metric_id {mid!r}")
        if (output["status"] == "review_required") != bool(output["findings"]):
            errors.append("status must be review_required exactly when there are findings")
    if role == "reasoner" and probability is not None:
        expected = band_word(probability)
        if output["confidence_words"] != expected:
            errors.append(f"confidence_words must be {expected!r} for {probability:.1%}")
    return sorted(set(errors))


def template_reasoning(selection_name, probability, metrics, missing=()):
    """Plain fallback when the AI is off or its output failed validation. Uses only supplied numbers."""
    word = band_word(probability)
    drivers = [{"metric_id": mid, "direction": "neutral",
                "plain_text": f"{mid.replace('_', ' ')}: {spec['value'] * 100:.1f}%" if spec.get("kind") == "probability"
                else f"{mid.replace('_', ' ')}: {spec['value']:.1f}"}
               for mid, spec in list(metrics.items())[:3]]
    return {"summary": f"Model probability for {selection_name}: {probability * 100:.1f}% ({word}). "
                       "Automatic summary (no AI explanation available).",
            "key_drivers": drivers or [{"metric_id": "none", "direction": "neutral", "plain_text": "no metrics"}],
            "risks": ["Single-game outcomes vary a lot; one result proves nothing."],
            "why_this_line": "Line taken from the market when available, otherwise a standard line.",
            "value_note": "See the value view for price and edge after fees.",
            "confidence_words": word, "unknowns": list(missing)[:6]}
