"""Accounting, local expansions and weighted aggregation on synthetic workers."""

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from taxuncertainty.analysis.assumption_checks import (
    approximate_mean,
    break_even,
    budget_shape,
    national_checks,
    worker,
)
from taxuncertainty.analysis.calibration import Illustration, beliefs_with_rmse
from taxuncertainty.analysis.national import PersonRecords
from taxuncertainty.models.accounting import evaluate_worker


@given(st.floats(-0.12, 0.12), st.floats(0.5, 1.5), st.floats(0, 0.95))
def test_valued_accounting(mu, value, rate):
    row = worker(mu, rate, value=value)
    assert row["private_regret"] >= 0
    assert row["social_loss"] == row["private_regret"] - value * row["revenue_change"]


@given(st.floats(0.15, 0.43), st.floats(0.05, 0.12))
@settings(max_examples=30)
def test_break_even_and_distance(rate, rmse):
    root = break_even(rate, rmse)
    assert abs(worker(root, rate, rmse)["social_loss"]) < 1e-8
    assert break_even(rate, rmse + 0.05) < root < 0


@given(st.floats(0.25, 0.43), st.floats(0.003, 0.02))
@settings(max_examples=30)
def test_small_error_expansion(rate, rmse):
    assert abs(break_even(rate, rmse) - approximate_mean(rate, rmse)) < 8 * rmse**4


@given(st.floats(0, 0.95), st.floats(0.2, 0.6))
def test_no_error_earnings(rate, elasticity):
    row = worker(0, rate, 0, elasticity)
    assert row["m"] == pytest.approx(1.0, abs=1e-14)
    assert row["observed_loss"] == pytest.approx(row["social_loss"], abs=1e-10)


@given(st.floats(0.01, 0.99), st.floats(-0.03, 0.03), st.integers(1, 9))
@settings(max_examples=30)
def test_national_direct_sum_and_split(rate, mu, split):
    # Of ten workers at middle earnings, six fall below the median cut.
    sample = PersonRecords(
        [70000, 10000, 30000, 20000, 90000], [0.4, 0, rate, -0.1, 1], [4, 2, 10, 8, 5]
    )
    result = national_checks(sample, mu, 0.09, 0.4)
    divided = PersonRecords(
        [30000, 10000, 70000, 30000], [rate, 0, 0.4, rate], [split, 2, 4, 10 - split]
    )
    assert national_checks(divided, mu, 0.09, 0.4) == pytest.approx(result, abs=1e-8)
    expected = dict.fromkeys(result, 0.0)
    for i, lower in enumerate((0, 2, 6)):
        y, t, w = sample.earnings[i], sample.marginal_tax_rate[i], sample.weight[i]
        person = Illustration(hourly_wage=y / 2000, tax_rate=t, elasticity=0.4)

        def evaluate(mean, r):
            return evaluate_worker(
                person.hourly_wage, t, person.preferences, beliefs_with_rmse(mean, r)
            )

        common = evaluate(mu, 0.09)
        expected["informed"] += w * common.social_loss
        expected["observed"] += w * common.social_loss * y / common.expected_earnings
        minus = evaluate(-0.03, 0.12).social_loss
        plus = evaluate(0.03, 0.12).social_loss
        expected["lower_minus"] += lower * minus + (w - lower) * plus
        expected["lower_plus"] += lower * plus + (w - lower) * minus
    assert result == pytest.approx(expected, abs=1e-8)


def test_budget_convergence():
    def outcomes(n):
        return np.array(
            [
                [r["private_regret"], r["revenue_change"], r["social_loss"]]
                for r in budget_shape(n)["rows"]
            ]
        )

    fine = outcomes(262144)
    assert np.max(abs(outcomes(65536) - fine)) < 0.0200
    assert np.max(abs(outcomes(2048) - fine)) > 0.2000
    assert np.all(fine[:, 0] >= 0)
    np.testing.assert_allclose(fine[:, 0] - fine[:, 1], fine[:, 2])


@given(st.floats(0.05, 0.2), st.floats(0.15, 0.95))
def test_zero_mean_matches_paper(rmse, rate):
    inputs = Illustration(tax_rate=rate)
    paper = evaluate_worker(
        inputs.hourly_wage, rate, inputs.preferences, beliefs_with_rmse(0, rmse)
    )
    row = worker(0, rate, rmse)
    for key in ("private_regret", "revenue_change", "social_loss"):
        assert row[key] == getattr(paper, key)


def test_budget_choices_against_exhaustive_search():
    from statistics import NormalDist

    from taxuncertainty.analysis.national import ARTIFACT_PATH
    from taxuncertainty.analysis.policyengine_budgets import load_household_budget

    grid = load_household_budget(
        ARTIFACT_PATH.with_name("household_budget.json")
    ).budget
    report = budget_shape(101)
    inputs = Illustration()
    y = np.array(grid.earnings)
    actual = np.array(grid.net_incomes)
    cost = np.array([-inputs.preferences.utility(0, x / inputs.hourly_wage) for x in y])
    anchor = np.argmax(actual - cost)
    slope = (actual[anchor + 4] - actual[anchor]) / 1000
    line = actual[anchor] + slope * (y - y[anchor])
    for row in report["rows"]:
        income = actual if row["budget"] == "Texas" else line
        utility = income - cost
        best = np.argmax(utility)
        mu = row["mean_error"]
        normal = NormalDist(mu, (0.12**2 - mu**2) ** 0.5)
        errors = np.clip(
            [normal.inv_cdf((i + 0.5) / 101) for i in range(101)], slope - 1, slope
        )
        choices = [np.argmax(utility - error * y) for error in errors]
        assert row["private_regret"] == pytest.approx(
            utility[best] - utility[choices].mean(), abs=1e-9
        )
        revenue = y - income
        assert row["revenue_change"] == pytest.approx(
            revenue[choices].mean() - revenue[best], abs=1e-9
        )
