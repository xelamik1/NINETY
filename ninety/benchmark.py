"""Offline four-block baselines. No test-set tuning, promotion or wager claims.

Small standard-library solvers make this first experiment portable; their
objectives and convergence are tested. This is not a replacement for the richer
workload/possession/availability models in the governing research contract.
"""
from collections import defaultdict
from datetime import date
import math
import json
from pathlib import Path
import random
from .contracts import closed, digest, identity, number, require, utc
from .evaluation import binary_scores

VERSION = "team-benchmark-v1"
GRID = {"logistic": [0.1, 1.0, 10.0], "ridge": [1.0, 10.0, 100.0]}


def sigmoid(z):
    return 1/(1+math.exp(-z)) if z >= 0 else math.exp(z)/(1+math.exp(z))


def solve(a, b):
    """Pivoted elimination for tiny positive-definite systems (not matrix inverse)."""
    n = len(b)
    matrix = [list(row)+[target] for row, target in zip(a, b)]
    for column in range(n):
        pivot = max(range(column, n), key=lambda r: abs(matrix[r][column]))
        require(abs(matrix[pivot][column]) > 1e-12, "singular fitted system")
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        scale = matrix[column][column]
        matrix[column] = [v/scale for v in matrix[column]]
        for row in range(n):
            if row != column:
                scale = matrix[row][column]
                matrix[row] = [v-scale*w for v, w in zip(matrix[row], matrix[column])]
    return [row[-1] for row in matrix]


def fit_scaler(x):
    require(x and all(len(row) == len(x[0]) for row in x), "aligned feature matrix required")
    for row in x:
        for v in row:
            number(v)
    means = [sum(row[j] for row in x)/len(x) for j in range(len(x[0]))]
    scales = [math.sqrt(sum((row[j]-means[j])**2 for row in x)/len(x)) or 1.0 for j in range(len(x[0]))]
    return {"means": means, "scales": scales}


def transform(x, scaler):
    require(len(x) == len(scaler["means"]) == len(scaler["scales"]), "feature dimension mismatch")
    return [1.0]+[(number(v)-m)/s for v, m, s in zip(x, scaler["means"], scaler["scales"])]


def linear(model, x):
    return sum(w*v for w, v in zip(model["coefficients"], transform(x, model["scaler"])))


def predict(model, x):
    z = linear(model, x)
    number(z)
    # Finite precision protection only; not a fitted calibration or risk buffer.
    return min(1-1e-15, max(1e-15, sigmoid(z))) if model["kind"] == "logistic" else z


def fit_ridge(x, y, alpha):
    require(len(x) == len(y) and x, "aligned regression rows required")
    number(alpha, 0.000001)
    scaler = fit_scaler(x)
    design = [transform(row, scaler) for row in x]
    n = len(design[0])
    a = [[sum(row[j]*row[k] for row in design)+(alpha if j == k and j > 0 else 0) for k in range(n)] for j in range(n)]
    b = [sum(row[j]*number(target) for row, target in zip(design, y)) for j in range(n)]
    return {"kind": "ridge", "scaler": scaler, "coefficients": solve(a, b), "alpha": alpha,
            "objective": "sum_squared_error_plus_alpha_slope_squared; intercept_unpenalized"}


def fit_logistic(x, y, alpha):
    require(len(x) == len(y) and x and all(type(v) is int and v in {0, 1} for v in y), "aligned binary rows required")
    require(set(y) == {0, 1}, "both outcomes required for logistic fit")
    number(alpha, 0.000001)
    scaler = fit_scaler(x)
    design = [transform(row, scaler) for row in x]
    n = len(design[0])
    p = sum(y)/len(y)
    w = [math.log(p/(1-p))]+[0.0]*(n-1)
    def objective(weights):
        result = alpha*sum(v*v for v in weights[1:])/2
        for row, target in zip(design, y):
            z = sum(v*b for v, b in zip(row, weights))
            result += max(z, 0)+math.log1p(math.exp(-abs(z)))-target*z
        return result
    converged = False
    for iteration in range(60):
        probs = [sigmoid(sum(v*b for v, b in zip(row, w))) for row in design]
        grad = [sum(row[j]*(p-target) for row, p, target in zip(design, probs, y))+(alpha*w[j] if j else 0) for j in range(n)]
        hessian = [[sum(row[j]*row[k]*p*(1-p) for row, p in zip(design, probs))+(alpha if j == k and j > 0 else 0) for k in range(n)] for j in range(n)]
        if max(abs(v) for v in grad) < 1e-7:
            converged = True
            break
        step = solve(hessian, grad)
        loss, scale = objective(w), 1.0
        while scale > 1e-8:
            candidate = [v-scale*d for v, d in zip(w, step)]
            if objective(candidate) <= loss:
                break
            scale /= 2
        require(scale > 1e-8, "logistic solver failed line search")
        w = candidate
        if max(abs(scale*v) for v in step) < 1e-7:
            converged = True
            break
    require(converged and all(math.isfinite(v) for v in w), "logistic fit did not converge")
    return {"kind": "logistic", "scaler": scaler, "coefficients": w, "alpha": alpha,
            "iterations": iteration+1, "converged": True,
            "objective": "sum_log_loss_plus_alpha_slope_squared_over_two; intercept_unpenalized"}


def logit(p):
    # Numerical boundary handling only, not a confidence cap/calibration haircut.
    p = min(1-1e-12, max(1e-12, p))
    return math.log(p/(1-p))


def winner_metrics(probabilities, outcomes):
    scores = binary_scores(probabilities, outcomes)
    scores["accuracy"] = sum((p >= 0.5) == bool(y) for p, y in zip(probabilities, outcomes))/len(outcomes)
    bins = []
    for index in range(10):
        pairs = [(p, y) for p, y in zip(probabilities, outcomes) if min(9, int(p*10)) == index]
        if pairs:
            bins.append({"lower": index/10, "upper": (index+1)/10, "n": len(pairs),
                         "mean_home_probability": sum(p for p, y in pairs)/len(pairs),
                         "observed_home_rate": sum(y for p, y in pairs)/len(pairs)})
    scores["reliability_bins"] = bins
    positives = [p for p, y in zip(probabilities, outcomes) if y]
    negatives = [p for p, y in zip(probabilities, outcomes) if not y]
    scores["auc"] = (sum((p > q)+0.5*(p == q) for p in positives for q in negatives)/(len(positives)*len(negatives))) if positives and negatives else None
    return scores


def total_mass(mean, residuals):
    require(residuals, "calibration residuals required")
    mass = defaultdict(float)
    for residual in residuals:
        # Explicit discrete marginal-total kernel; not a coherent joint score model.
        score = max(1, math.floor(number(mean)+number(residual)+0.5))
        mass[score] += 1/len(residuals)
    return sorted(mass.items())


def quantile(mass, q):
    cumulative = 0
    for value, p in mass:
        cumulative += p
        if cumulative >= q-1e-12:
            return value
    return mass[-1][0]


def crps(mass, outcome):
    # E|X-y| - 0.5 E|X-X'| for a discrete distribution.
    first = sum(p*abs(value-outcome) for value, p in mass)
    cumulative_p = cumulative_x = pair_half = 0
    for value, p in mass:
        pair_half += p*(value*cumulative_p-cumulative_x)
        cumulative_p += p
        cumulative_x += p*value
    return first-pair_half


def total_metrics(means, residuals, outcomes):
    masses = [total_mass(mean, residuals) for mean in means]
    expected = [sum(x*p for x, p in mass) for mass in masses]
    return {"n": len(outcomes), "mae": sum(abs(m-y) for m, y in zip(expected, outcomes))/len(outcomes),
            "bias_prediction_minus_actual": sum(m-y for m, y in zip(expected, outcomes))/len(outcomes),
            "crps": sum(crps(mass, y) for mass, y in zip(masses, outcomes))/len(outcomes),
            "central_80_interval_coverage": sum(quantile(m, .1) <= y <= quantile(m, .9) for m, y in zip(masses, outcomes))/len(outcomes),
            "distribution": "calibration_block_empirical_residual_marginal; rounded_and_lower_bounded_at_1"}


def paired_day_interval(rows, differences, repetitions=500):
    grouped = defaultdict(list)
    for row, difference in zip(rows, differences):
        grouped[utc(row["scheduled_at"]).date().isoformat()].append(difference)
    days, rng = sorted(grouped), random.Random(9026)
    samples = []
    for _ in range(repetitions):
        values = [v for day in rng.choices(days, k=len(days)) for v in grouped[day]]
        samples.append(sum(values)/len(values))
    samples.sort()
    return {"mean_candidate_minus_baseline": sum(differences)/len(differences),
            "interval_95": [samples[int(.025*repetitions)], samples[int(.975*repetitions)-1]],
            "method": "paired_calendar_day_cluster_bootstrap", "days": len(days), "replicates": repetitions,
            "limitations": "Screening interval: few days and repeated teams can make it optimistic."}


def _split(rows, boundaries):
    result = {key: [] for key in ("train", "tune", "calibration", "test")}
    for row in rows:
        day = utc(row["scheduled_at"]).date().isoformat()
        key = "train" if day < boundaries[0] else "tune" if day < boundaries[1] else "calibration" if day < boundaries[2] else "test"
        result[key].append(row)
    require(len(result["train"]) >= 50 and all(len(result[k]) >= 20 for k in ("tune", "calibration", "test")), "insufficient chronological blocks (50/20/20/20 screening minimum)")
    return result


def _saved_report(store, plan_id, report_id, request):
    """Replay immutable completed work without fitting under today's code.

    Code fixes must not make old receipts unreadable, nor authorize recomputing
    a consumed test set. The original plan/artifact hashes remain authoritative.
    An incomplete plan is not a cache hit; the caller may resume it only under
    its original code identity.
    """
    old = store.db.execute("SELECT id FROM records WHERE id=?", (report_id,)).fetchone()
    if not old:
        return None
    plan = store.get(plan_id, "experiment_plan")
    require(plan["request"] == request, "experiment ID used for different request")
    report = store.get(report_id, "experiment_report")
    require(report["plan_id"] == plan_id and report["dataset_id"] == request["dataset_id"], "cached experiment lineage mismatch")
    artifact = store.get(report["artifact_id"], "research_model")
    require(artifact["plan_id"] == plan_id and artifact["dataset_id"] == request["dataset_id"]
            and artifact["code_hash"] == plan["code_hash"], "cached artifact lineage mismatch")
    return {"report_id": report_id, "cached": True, "report": report, "plan": plan,
            "frozen_code_hash": plan["code_hash"], "frozen_artifact_id": report["artifact_id"]}


def benchmark(store, payload):
    closed(payload, ("experiment_id", "dataset_id", "train_end", "tune_end", "calibration_end"))
    experiment = identity(payload["experiment_id"])
    boundaries = [payload[k] for k in ("train_end", "tune_end", "calibration_end")]
    require(all(isinstance(d, str) and date.fromisoformat(d).isoformat() == d for d in boundaries) and boundaries[0] < boundaries[1] < boundaries[2], "ordered date cutoffs required")
    plan_id = "experiment_plan:"+experiment
    report_id = "experiment_report:"+experiment
    cached = _saved_report(store, plan_id, report_id, payload)
    if cached:
        return cached
    dataset = store.get(payload["dataset_id"], "research_dataset")
    require(dataset["version"] == "lagged-results-v1" and dataset["row_hash"] == digest(dataset["rows"]), "unsupported/corrupt dataset")
    require(dataset["cohort"] == "retrospective_exploratory" and not dataset["production_eligible"], "benchmark cohort mismatch")
    rows = dataset["rows"]
    require(len({r["event_id"] for r in rows}) == len(rows), "duplicate game in dataset")
    for row in rows:
        require(all(p["event_id"] != row["event_id"] and utc(p["scheduled_at"]).date() < utc(row["scheduled_at"]).date() for p in row["feature_lineage"]), "future/self feature lineage")
    splits = _split(rows, boundaries)
    code_hash = digest({name: Path(__file__).with_name(name).read_text(encoding="utf-8") for name in ("benchmark.py", "history.py", "evaluation.py", "contracts.py")})
    plan = {"version": VERSION, "request": payload, "code_hash": code_hash, "dataset_row_hash": dataset["row_hash"],
            "grids": GRID, "selection": {"winner": "tune_log_loss", "total": "tune_mae"},
            "calibration": "fixed_alpha_1_logistic_scaling_and_empirical_total_residuals; neither_selected_using_test",
            "split_ids": {key: [r["event_id"] for r in group] for key, group in splits.items()},
            "primary_test_metric": "winner_log_loss; totals_crps", "promotion_authorized": False}
    test_ids = set(plan["split_ids"]["test"])
    # Freeze before fitting/evaluation. One experiment can resume, but a new one
    # cannot repeatedly consume the same final games to hunt a favorable result.
    with store.transaction():
        # Another worker may have completed the same plan while this one built
        # its candidate manifest. Never re-score the newly completed holdout.
        cached = _saved_report(store, plan_id, report_id, payload)
        if cached:
            return cached
        for record in store.db.execute("SELECT id,payload FROM records WHERE kind='experiment_plan'").fetchall():
            previous = json.loads(record["payload"])
            if record["id"] == plan_id:
                require(previous["request"] == payload, "experiment ID used for different request")
                require(previous["code_hash"] == code_hash, "unfinished experiment code changed; frozen plan cannot be refitted")
            require(record["id"] == plan_id or not test_ids.intersection(previous["split_ids"]["test"]), "holdout already consumed by another experiment; choose new untouched games")
        store.put(plan_id, "experiment_plan", plan, [payload["dataset_id"]])
    train, tune, calibration, test = [splits[k] for k in ("train", "tune", "calibration", "test")]
    x = [r["features"] for r in train]
    y = [r["label"]["home_win"] for r in train]
    totals = lambda group: [r["label"]["home_score"]+r["label"]["away_score"] for r in group]
    # Baseline and candidate train on identical rows. No refit on tune/test labels.
    home_rate = (sum(y)+.5)/(len(y)+1)  # Jeffreys-smoothed constant home baseline.
    total_mean = sum(totals(train))/len(train)
    candidates, selection = {}, {}
    for kind, alphas in GRID.items():
        fits = []
        for alpha in alphas:
            model = fit_logistic(x, y, alpha) if kind == "logistic" else fit_ridge(x, totals(train), alpha)
            predictions = [predict(model, r["features"]) for r in tune]
            metric = binary_scores(predictions, [r["label"]["home_win"] for r in tune])["log_loss"] if kind == "logistic" else sum(abs(m-t) for m, t in zip(predictions, totals(tune)))/len(tune)
            fits.append((metric, alpha, model))
        best = min(fits, key=lambda v: (v[0], v[1]))
        candidates[kind] = best[2]
        selection[kind] = {"alpha": best[1], "tune_metrics": [{"alpha": a, "metric": m} for m, a, model in fits]}
    raw_cal = [predict(candidates["logistic"], r["features"]) for r in calibration]
    cal_y = [r["label"]["home_win"] for r in calibration]
    calibrator = fit_logistic([[logit(p)] for p in raw_cal], cal_y, 1.0) if len(set(cal_y)) == 2 else None
    candidate_residuals = [y-predict(candidates["ridge"], r["features"]) for r, y in zip(calibration, totals(calibration))]
    base_residuals = [y-total_mean for y in totals(calibration)]
    artifact = {"version": VERSION, "plan_id": plan_id, "code_hash": code_hash, "dataset_id": payload["dataset_id"],
                "train_ids": plan["split_ids"]["train"], "tune_ids": plan["split_ids"]["tune"],
                "calibration_ids": plan["split_ids"]["calibration"], "selection": selection,
                "models": candidates, "calibrator": calibrator, "baseline_home_rate": home_rate,
                "baseline_total_mean": total_mean, "total_residuals": candidate_residuals,
                "baseline_total_residuals": base_residuals, "production_eligible": False,
                "coherence": "winner_and_total_are_separate_offline_models_not_a_joint_distribution"}
    artifact_id = "research_model:"+digest(artifact)
    probs = [predict(candidates["logistic"], r["features"]) for r in test]
    calibrated = [predict(calibrator, [logit(p)]) for p in probs] if calibrator else None
    test_y, test_totals = [r["label"]["home_win"] for r in test], totals(test)
    means = [predict(candidates["ridge"], r["features"]) for r in test]
    scored = {"constant_home_baseline": winner_metrics([home_rate]*len(test), test_y),
              "raw_logistic": winner_metrics(probs, test_y)}
    if calibrated:
        scored["calibrated_logistic"] = winner_metrics(calibrated, test_y)
    losses = lambda ps: [-math.log(max(1e-300, p if y else 1-p)) for p, y in zip(ps, test_y)]
    baseline_losses = losses([home_rate]*len(test))
    comparisons = {"raw_logistic_log_loss": paired_day_interval(test, [a-b for a, b in zip(losses(probs), baseline_losses)])}
    if calibrated:
        comparisons["calibrated_logistic_log_loss"] = paired_day_interval(test, [a-b for a, b in zip(losses(calibrated), baseline_losses)])
    candidate_crps = [crps(total_mass(m, candidate_residuals), y) for m, y in zip(means, test_totals)]
    base_crps = [crps(total_mass(total_mean, base_residuals), y) for y in test_totals]
    comparisons["ridge_total_crps"] = paired_day_interval(test, [a-b for a, b in zip(candidate_crps, base_crps)])
    report = {"version": VERSION, "experiment_id": experiment, "plan_id": plan_id, "artifact_id": artifact_id,
              "dataset_id": payload["dataset_id"], "league": dataset["league"], "cohort": dataset["cohort"],
              "counts": {k: len(v) for k, v in splits.items()}, "universe": len(dataset["universe"]),
              "eligible": len(rows), "coverage": len(rows)/len(dataset["universe"]), "rejected": dataset["rejected"],
              "winner": scored, "totals": {"constant_mean_baseline": total_metrics([total_mean]*len(test), base_residuals, test_totals),
                                          "ridge": total_metrics(means, candidate_residuals, test_totals)},
              "paired_comparisons": comparisons, "selection": selection,
              "unavailable_comparisons": ["same-time_market", "frozen_legacy_model"],
              "roi": None, "clv": None, "recommended_bets": [], "production_eligible": False,
              "limitations": dataset["limitations"]+["Single season/time fold; no untouched multi-season validation.",
                             "Small calibration samples and day clusters; intervals are screening evidence only.",
                             "Independent winner and marginal-total models cannot serve coherent cross-market forecasts.",
                             "No player props, fees, historical quotes or prospective model approval."],
              "prediction_ids": [], "review_ids": []}
    with store.transaction():
        store.put(artifact_id, "research_model", artifact, [plan_id])
        for index, row in enumerate(test):
            prediction = {"artifact_id": artifact_id, "dataset_id": payload["dataset_id"], "event_id": row["event_id"],
                          "scheduled_at": row["scheduled_at"], "features": row["features"], "feature_lineage": row["feature_lineage"],
                          "home_id": row["home_id"], "away_id": row["away_id"], "home_name": row["home_name"], "away_name": row["away_name"],
                          "home_probability": probs[index], "calibrated_home_probability": calibrated[index] if calibrated else None,
                          "total_mean_before_residual_calibration": means[index], "total_mass": total_mass(means[index], candidate_residuals),
                          "cohort": dataset["cohort"], "executable": False,
                          "reasoning": "Fitted lagged team-score/history-gap features; calibration uses an earlier separate block. Missing lineup/opportunity/price data prevents betting use."}
            pred_id = "research_prediction:"+digest(prediction)
            store.put(pred_id, "research_prediction", prediction, [artifact_id])
            review = {"version": "benchmark-review-v1", "prediction_id": pred_id, "label": row["label"],
                      "label_source_ids": row["label_source_ids"], "correct_raw_winner": (probs[index] >= .5) == bool(test_y[index]),
                      "probability_assigned_to_observed_winner": probs[index] if test_y[index] else 1-probs[index],
                      "total_residual_actual_minus_raw_mean": test_totals[index]-means[index],
                      "supported_causes": [], "classification": "ordinary_variation_or_unresolved",
                      "note": "A correct/incorrect winner does not establish its cause. Historical lineup/workload evidence is absent.",
                      "production_change_authorized": False}
            review_id = "research_review:"+digest(review)
            store.put(review_id, "research_review", review, [pred_id]+row["label_source_ids"])
            report["prediction_ids"].append(pred_id)
            report["review_ids"].append(review_id)
        store.put(report_id, "experiment_report", report, [artifact_id])
    return {"report_id": report_id, "cached": False, "report": report, "plan": plan,
            "frozen_code_hash": code_hash, "frozen_artifact_id": artifact_id}
