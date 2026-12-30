"""Weighted accounting and independent exact checks for pay scenarios."""

import json

import numpy as np
import pytest

from taxuncertainty.analysis import errors_by_pay as model
from taxuncertainty.analysis.national import (
    OUTCOMES,
    PersonRecords,
    aggregate,
    content_sha256,
)
from taxuncertainty.models.accounting import evaluate_worker
from taxuncertainty.models.beliefs import NormalBeliefs
from taxuncertainty.models.preferences import QuasilinearIsoelastic


@pytest.fixture
def records():
    return PersonRecords(
        [10000, 20000, 26000, 35000, 39000, 60000],
        [0.15, -0.1, 0.24, 1, 0.46, 0.32],
        [3, 7, 2, 5, 4, 1],
    )


def run(records, means=model.DUTCH_MEANS):
    return model.errors_by_pay(records, model.PAY_CUTOFFS, means, [0.12], 0.33)[
        "scenarios"
    ][0]


def test_groups_sum_and_exclusions(records):
    result = run(records)
    groups = result["groups"]
    assert [row["weighted_workers"] for row in groups] == [3, 2, 5]
    assert [row["excluded_workers"] for row in groups] == [7, 5, 0]
    assert groups[-1]["mean_true_rate"] == pytest.approx((4 * 0.46 + 0.32) / 5)
    for key in (*OUTCOMES, "weighted_workers", "total_earnings", "excluded_workers"):
        assert result["total"][key] == pytest.approx(sum(row[key] for row in groups))


def test_accounting_and_counterfactuals(records):
    result = run(records)
    centered = run(records, (0, 0, 0))
    national = aggregate(records, 0.33, 0.12)[2]
    for key in OUTCOMES:
        assert centered["total"][key] == pytest.approx(national[key], rel=1e-12)
    for row, zero in zip(
        [*result["groups"], result["total"]], [*centered["groups"], centered["total"]]
    ):
        assert row["social_loss"] == pytest.approx(
            row["private_regret"] - row["revenue_change"]
        )
        for key in OUTCOMES:
            assert row["per_worker"][key] == pytest.approx(
                row[key] / row["weighted_workers"]
            )
            assert row["removed_zero_mean"][key] == pytest.approx(row[key] - zero[key])
            assert row["removed_no_error"][key] == row[key]


def test_reorder_and_split(records):
    expected = run(records)
    assert run(records.subset(slice(None, None, -1))) == expected
    split = PersonRecords(
        np.repeat(records.earnings, 2),
        np.repeat(records.marginal_tax_rate, 2),
        np.repeat(records.weight / 2, 2),
    )
    assert run(split) == expected


@pytest.mark.parametrize("mean, spread", [(0.28, 0.05), (-0.044, 0.26)])
def test_grid_against_workers(mean, spread):
    rng = np.random.default_rng(18)
    rates = np.r_[0, rng.uniform(size=200), 1 - np.geomspace(1e-7, 0.1, 60)]
    records = PersonRecords(
        rng.uniform(1000, 90000, len(rates)), rates, rng.uniform(1, 4, len(rates))
    )
    total = model.errors_by_pay(records, [], [mean], [spread], 0.33)["scenarios"][0][
        "total"
    ]
    exact = np.zeros(3)
    for rate, pay in zip(rates, records.weight * records.earnings):
        outcome = evaluate_worker(
            1, rate, QuasilinearIsoelastic(1 - rate, 0.33), NormalBeliefs(mean, spread)
        )
        exact += pay * np.array([getattr(outcome, key) for key in OUTCOMES])
    np.testing.assert_allclose([total[key] for key in OUTCOMES], exact, rtol=1e-6)


def test_break_even_and_refusal(records):
    roots = [row["break_even_mean"] for row in run(records)["groups"]]
    for row in run(records, roots)["groups"]:
        assert abs(row["social_loss"]) < 1e-6
    with pytest.raises(ValueError, match="no zero"):
        model.errors_by_pay(records, [], [0], [0.12], 0.33, bracket=(0.1, 0.5))


def test_empty_group_and_no_error(records):
    result = model.errors_by_pay(records, [1], [0, 0], [0], 0.33)["scenarios"][0]
    assert result["groups"][0]["per_worker"] is None
    assert result["groups"][0]["break_even_mean"] is None
    assert result["groups"][1]["break_even_mean"] == 0
    assert result["total"]["social_loss"] == 0.0000


def test_cache_command_in_memory(records, monkeypatch):
    provenance = {"records_sha256": records.digest()}

    def extract(cache):
        assert str(cache) == __file__
        return records, provenance

    output = []
    monkeypatch.setattr(model, "extract_person_records", extract)
    monkeypatch.setattr(
        type(model.ARTIFACT_PATH), "write_text", lambda _, s: output.append(s)
    )
    model.main(["--records-cache", __file__, "--dutch-shares", "2", "3", "5"])
    artifact = json.loads(output[0])
    assert artifact["provenance"] == provenance
    assert artifact["artifact_sha256"] == content_sha256(artifact)
    assert artifact["target_worker_shares"] == [0.2, 0.3, 0.5]
    assert len(artifact["matched_pay"]["scenarios"]) == 4
    assert artifact["fixed_pay"]["cutoffs"] == [26000, 39000]
