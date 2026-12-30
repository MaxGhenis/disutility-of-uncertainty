"""Conditional welfare effects of signed latent rate errors by annual pay."""

import argparse
import json
from pathlib import Path

import numpy as np

from taxuncertainty.analysis.national import (
    OUTCOMES,
    content_sha256,
    extract_person_records,
    per_dollar_outcomes,
    weighted_percentile,
)
from taxuncertainty.models.beliefs import NormalBeliefs
from taxuncertainty.models.preferences import QuasilinearIsoelastic

# Scenario from the brief citing Dur, Harms & Non, IZA DP 18870.
# EUR 2,000/3,000 monthly x 12 at roughly USD 1.08/EUR (2023,
# FRED AEXUSEU reference, unverified), rounded to the nearest $1,000.
PAY_CUTOFFS = (26_000, 39_000)
DUTCH_MEANS = (0.28, -0.0238, -0.044)
SPREADS = (0.05, 0.12, 0.20, 0.26)
ARTIFACT_PATH = Path(__file__).parents[1] / "data/errors_by_pay.json"


def _grid(rates, dollars):
    """Collapse pay onto a regular grid in -log(1-rate).

    Interpolate each per-dollar response on ten neighboring nodes. Since
    interpolation is linear in node outcomes, accumulate its coefficients
    once, before varying beliefs or searching for a break-even mean.
    """
    unique, inverse = np.unique(rates, return_inverse=True)
    pay = np.bincount(inverse, weights=dollars)
    if len(unique) <= 10:
        return unique, pay
    step = 0.0125
    x = -np.log1p(-unique) / step
    start = np.maximum(0, x.astype(int) - 4)
    offset = x - start
    weights = np.zeros(start.max() + 10)
    for i in range(10):
        coefficient = pay.copy()
        for j in range(10):
            if i != j:
                coefficient *= (offset - j) / (i - j)
        weights += np.bincount(start + i, weights=coefficient, minlength=len(weights))
    nodes = np.flatnonzero(weights)
    return -np.expm1(-step * nodes), weights[nodes]


def _break_even(loss, bracket):
    """Illinois false position for monotone loss, retaining the bracket."""
    low, high = bracket
    if not np.isfinite([low, high]).all() or low >= high:
        raise ValueError("expected a finite increasing bracket")
    left, right = loss(low), loss(high)
    if left == 0:
        return low
    if right == 0:
        return high
    if left > 0 or right < 0:
        raise ValueError(f"no zero of social loss in bracket {bracket}")
    previous = 0
    for _ in range(80):
        mid = low - left * (high - low) / (right - left)
        value = loss(mid)
        if value == 0 or high - low < 1e-11:
            return mid
        if value < 0:
            low, left = mid, value
            if previous == -1:
                right /= 2
            previous = -1
        else:
            high, right = mid, value
            if previous == 1:
                left /= 2
            previous = 1
    raise ArithmeticError("break-even search did not converge")


def _summary(stats, effects, centered):
    workers, excluded, pay, rate_sum = stats

    def amounts(values):
        return dict(zip(OUTCOMES, map(float, values)))

    totals = {
        "total_earnings": pay,
        **amounts(effects),
        "removed_zero_mean": amounts(effects - centered),
        "removed_no_error": amounts(effects),
    }
    return {
        "weighted_workers": workers,
        "excluded_workers": excluded,
        "mean_true_rate": rate_sum / workers if workers else None,
        **totals,
        "per_worker": (
            {
                "total_earnings": pay / workers,
                **amounts(effects / workers),
                "removed_zero_mean": amounts((effects - centered) / workers),
                "removed_no_error": amounts(effects / workers),
            }
            if workers
            else None
        ),
    }


def errors_by_pay(records, cutoffs, means, spreads, elasticity, *, bracket=(-1.0, 1.0)):
    """Use left-closed pay bands and worker-weighted mean true rates.

    Means and spreads are fractions before censoring. Removed amounts are
    signed differences from each counterfactual, so removing a gain can
    yield a negative saving. Empty bands have no per-worker values or root.
    """
    cutoffs = list(map(float, cutoffs))
    means = list(map(float, means))
    spreads = list(map(float, spreads))
    if not np.isfinite(cutoffs).all() or np.any(np.diff([0, *cutoffs]) <= 0):
        raise ValueError("pay cutoffs must be positive and strictly increasing")
    if len(means) != len(cutoffs) + 1 or not np.isfinite(means).all():
        raise ValueError("provide one finite mean per pay group")
    if not spreads or not np.isfinite(spreads).all() or min(spreads) < 0:
        raise ValueError("provide finite nonnegative spreads")
    QuasilinearIsoelastic(1, elasticity)
    bands = np.searchsorted(cutoffs, records.earnings, side="right")
    rates = records.marginal_tax_rate
    valid = (rates >= 0) & (rates < 1)
    scenarios = [{"spread": spread, "groups": []} for spread in spreads]
    counts = np.zeros(4)
    sums = np.zeros((len(spreads), 2, len(OUTCOMES)))
    for band, mean in enumerate(means):
        mask = bands == band
        excluded = records.weight[mask & ~valid].sum()
        group = records.subset(mask & valid & (records.weight > 0))
        dollars = group.weight * group.earnings
        stats = [
            float(group.weight.sum()),
            float(excluded),
            float(dollars.sum()),
            float((group.weight * group.marginal_tax_rate).sum()),
        ]
        counts += stats
        grid, pay = _grid(group.marginal_tax_rate, dollars)
        for index, spread in enumerate(spreads):

            def evaluate(bias):
                # Deterministic beliefs have kinks at the censoring bounds.
                nodes, weights = (
                    (grid, pay) if spread else (group.marginal_tax_rate, dollars)
                )
                beliefs = NormalBeliefs(bias, spread)
                table = per_dollar_outcomes(nodes, elasticity, lambda _: beliefs)
                return np.array([weights @ table[key] for key in OUTCOMES])

            centered = evaluate(0.0)
            effects = evaluate(mean) if mean else centered
            sums[index] += [effects, centered]
            row = _summary(stats, effects, centered)
            row["mean_error"] = mean
            root = None
            if stats[0]:
                if not spread and bracket[0] <= 0 <= bracket[1]:
                    root = 0.0
                else:
                    root = _break_even(lambda bias: evaluate(bias)[2], bracket)
            row["break_even_mean"] = root
            scenarios[index]["groups"].append(row)
    for scenario, (effects, centered) in zip(scenarios, sums):
        scenario["total"] = _summary(counts, effects, centered)
    return {
        "cutoffs": cutoffs,
        "elasticity": elasticity,
        "bracket": list(bracket),
        "scenarios": scenarios,
    }


def build_artifact(records, provenance, shares=None):
    """Optionally match worker percentiles before the rate exclusions."""
    artifact = {
        "schema_version": 1,
        "status": "Conditional scenario using latent errors before censoring",
        "provenance": provenance,
        "fixed_pay": errors_by_pay(records, PAY_CUTOFFS, DUTCH_MEANS, SPREADS, 0.33),
    }
    if shares is not None:
        shares = np.asarray(shares, dtype=float)
        if shares.shape != (3,) or not np.isfinite(shares).all() or min(shares) <= 0:
            raise ValueError("provide three positive Dutch worker shares or counts")
        shares = shares / shares.sum()
        cutoffs = [
            weighted_percentile(records.earnings, records.weight, p)
            for p in 100 * np.cumsum(shares)[:-1]
        ]
        artifact["target_worker_shares"] = shares.tolist()
        artifact["matched_pay"] = errors_by_pay(
            records, cutoffs, DUTCH_MEANS, SPREADS, 0.33
        )
    artifact["artifact_sha256"] = content_sha256(artifact)
    return artifact


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records-cache", type=Path, required=True)
    parser.add_argument("--dutch-shares", type=float, nargs=3, help="Counts or shares")
    args = parser.parse_args(argv)
    if not args.records_cache.is_file():
        parser.error("an existing records cache is required")
    records, provenance = extract_person_records(cache=args.records_cache)
    artifact = build_artifact(records, provenance, args.dutch_shares)
    ARTIFACT_PATH.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
