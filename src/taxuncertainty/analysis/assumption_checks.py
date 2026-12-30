"""Sensitivity of annual welfare accounting to beliefs and budget assumptions."""

import argparse
import json
from pathlib import Path
from statistics import NormalDist

import numpy as np

from taxuncertainty.analysis.calibration import Illustration, beliefs_with_rmse
from taxuncertainty.analysis.national import (
    ARTIFACT_PATH,
    PersonRecords,
    content_sha256,
    extract_person_records,
)
from taxuncertainty.analysis.policyengine_budgets import load_household_budget
from taxuncertainty.models.accounting import evaluate_worker

BASE = Illustration()
MEANS = (-0.03, 0.0, 0.03)
CHECKS_PATH = ARTIFACT_PATH.with_name("national_checks.json")


def worker(mean_error, tax_rate=0.30, rmse=0.12, elasticity=0.33, value=1.0):
    """Hold baseline earnings fixed by recalibrating labor disutility."""
    inputs = Illustration(tax_rate=tax_rate, elasticity=elasticity)
    out = evaluate_worker(
        inputs.hourly_wage,
        tax_rate,
        inputs.preferences,
        beliefs_with_rmse(mean_error, rmse),
    )
    m = out.expected_earnings / out.baseline_earnings
    loss = out.private_regret - value * out.revenue_change
    return {
        "mean_error": mean_error,
        "tax_rate": tax_rate,
        "private_regret": out.private_regret,
        "revenue_change": out.revenue_change,
        "social_loss": loss,
        "m": m,
        "observed_loss": loss / m if m else None,
    }


def break_even(tax_rate=0.30, rmse=0.12, elasticity=0.33, value=1.0):
    """Bisect within the feasible range of latent means at fixed RMSE."""

    def loss(mu):
        return worker(mu, tax_rate, rmse, elasticity, value)["social_loss"]

    low, high = -rmse, rmse
    if loss(low) > 0 or loss(high) < 0:
        raise ValueError("No bracketed break-even mean")
    for _ in range(48):
        mid = (low + high) / 2
        if loss(mid) < 0:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def approximate_mean(tax_rate, rmse, elasticity=0.33):
    return -(rmse**2) / 2 * (1 / tax_rate + (1 - elasticity) / (1 - tax_rate))


def national_checks(records: PersonRecords, mean_error, rmse, elasticity):
    """Dollar totals on [0,1). Split all ties at median earnings proportionally."""
    rates = records.marginal_tax_rate
    sample = records.subset((rates >= 0) & (rates < 1) & (records.weight > 0))
    y, w = sample.earnings, sample.weight
    _, groups = np.unique(y, return_inverse=True)
    mass = np.bincount(groups, weights=w)
    above = np.cumsum(mass) - mass.sum() / 2
    lower = np.clip(1 - above / mass, 0, 1)[groups]
    rates, index = np.unique(sample.marginal_tax_rate, return_inverse=True)

    def effects(mu, r):
        rows = [worker(mu, float(t), r, elasticity) for t in rates]
        loss = np.array([row["social_loss"] for row in rows]) / BASE.earnings
        return loss[index], np.array([row["m"] for row in rows])[index]

    common, m = effects(mean_error, rmse)
    if np.any(m <= 0):
        raise ValueError("Cannot infer informed earnings from zero expected hours")
    minus, _ = effects(-0.03, 0.12)
    plus, _ = effects(0.03, 0.12)
    dollars = y * w
    return {
        "informed": float(dollars @ common),
        "observed": float(dollars @ (common / m)),
        "lower_minus": float(dollars @ (lower * minus + (1 - lower) * plus)),
        "lower_plus": float(dollars @ (lower * plus + (1 - lower) * minus)),
    }


def budget_shape(nodes=65536):
    """Midpoint normal quantiles, censored at the common local rate."""
    grid = load_household_budget(
        ARTIFACT_PATH.with_name("household_budget.json")
    ).budget
    y = np.asarray(grid.earnings)
    actual = np.asarray(grid.net_incomes)
    prefs = BASE.preferences
    cost = np.array([-prefs.utility(0, x / BASE.hourly_wage) for x in y])
    anchor = np.argmax(actual - cost)
    step = grid.net_income(y[anchor] + 1000) - actual[anchor]
    slope = step / 1000
    line = actual[anchor] + slope * (y - y[anchor])
    rate = 1 - slope
    normal = NormalDist()
    z = np.array([normal.inv_cdf((i + 0.5) / nodes) for i in range(nodes)])
    rows = []
    for name, income in (("Texas", actual), ("Linear", line)):
        utility = income - cost
        best = np.argmax(utility)
        revenue = y - income
        # Each higher choice beats all lower choices below its smallest
        # pairwise crossing. The highest such feasible index wins globally.
        crossings = np.array(
            [
                np.min((utility[i] - utility[:i]) / (y[i] - y[:i]))
                for i in range(1, len(y))
            ]
        )
        limits = np.maximum.accumulate(crossings[::-1])
        for mu in MEANS:
            beliefs = beliefs_with_rmse(mu)
            errors = beliefs.clip(rate + mu + beliefs.std_error * z) - rate
            chosen = len(y) - 1 - np.searchsorted(limits, errors, side="right")
            regret = float(np.mean(utility[best] - utility[chosen]))
            change = float(np.mean(revenue[chosen] - revenue[best]))
            rows.append(
                {
                    "budget": name,
                    "mean_error": mu,
                    "informed_earnings": float(y[best]),
                    "private_regret": regret,
                    "revenue_change": change,
                    "social_loss": regret - change,
                }
            )
    return {"local_rate": float(rate), "nodes": nodes, "rows": rows}


def assumption_checks():
    minus = worker(-0.03)
    return {
        "curve": [worker(i / 200) for i in range(-16, 17)],
        "break_even": [
            {
                "tax_rate": t,
                "rmse": r,
                "exact": break_even(t, r),
                "approximate": approximate_mean(t, r),
            }
            for t in (0.15, 0.30, 0.43)
            for r in (0.05, 0.12, 0.20)
        ],
        "revenue_value": [
            {
                "value": value,
                "losses": [worker(mu, value=value)["social_loss"] for mu in MEANS],
                "break_even": break_even(value=value),
            }
            for value in (0.5, 0.9, 1.0, 1.1, 1.5)
        ],
        "critical_value": minus["private_regret"] / minus["revenue_change"],
        "observed_earnings": [
            worker(mu, t) for t in (0.15, 0.30, 0.43, 0.80, 0.95) for mu in MEANS
        ],
        "budget_shape": budget_shape(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records-cache", required=True, type=Path)
    args = parser.parse_args()
    if not args.records_cache.is_file():
        parser.error("An existing records cache is required")
    records, provenance = extract_person_records(cache=args.records_cache)
    artifact = {
        "schema_version": 1,
        "provenance": provenance,
        "rmse": BASE.error_rmse,
        "elasticity": BASE.elasticity,
        "rows": [
            {
                "mean_error": mu,
                **national_checks(records, mu, BASE.error_rmse, BASE.elasticity),
            }
            for mu in MEANS
        ],
    }
    artifact["artifact_sha256"] = content_sha256(artifact)
    CHECKS_PATH.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
