"""Invariants for the conditional national aggregation (audit 2026-09-25)."""

import json
import os

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from taxuncertainty.analysis import national, policyengine_budgets
from taxuncertainty.analysis.calibration import private_regret_approx
from taxuncertainty.analysis.national import (
    OUTCOMES,
    PersonRecords,
    build_artifact,
    combine_parts,
    eligible_earners,
    load_national_estimate,
    national_estimate,
    per_dollar_outcomes,
    plan_parts,
    quantile_labels,
    weighted_percentile,
)
from taxuncertainty.models.accounting import evaluate_worker
from taxuncertainty.models.beliefs import NormalBeliefs
from taxuncertainty.models.preferences import QuasilinearIsoelastic

finite = dict(allow_nan=False, allow_infinity=False)
FIELDS = (*OUTCOMES, "second_order")
# Rates are drawn from a small grid so each example needs few exact evaluations.
RATE_GRID = [-0.3, -0.05, 0.0, 0.1, 0.25, 0.3, 0.45, 0.9, 0.99, 1.0, 1.4]


@st.composite
def populations(draw, min_size=5, max_size=40, rates=RATE_GRID):
    n = draw(st.integers(min_size, max_size))
    earnings = draw(st.lists(st.floats(100, 4e5, **finite), min_size=n, max_size=n))
    tax = draw(st.lists(st.sampled_from(rates), min_size=n, max_size=n))
    weights = draw(
        st.lists(
            st.one_of(st.just(0.0), st.floats(0.5, 5e3, **finite)),
            min_size=n,
            max_size=n,
        )
    )
    return PersonRecords(np.array(earnings), np.array(tax), np.array(weights))


def in_domain_populations():
    return populations(rates=[r for r in RATE_GRID if 0 <= r < 1])


def _close(a, b, scale):
    return a == pytest.approx(b, rel=1e-9, abs=1e-9 * max(scale, 1.0))


class TestPerDollarOutcomes:
    @given(
        st.floats(1.0, 80.0, **finite),
        st.floats(0.1, 5.0, **finite),
        st.floats(0.1, 1.5, **finite),
        st.sampled_from([0.0, 0.2, 0.3, 0.6, 0.95]),
        st.floats(0.02, 0.2, **finite),
    )
    @settings(max_examples=40, deadline=None)
    def test_scale_invariant_in_wage_and_psi(self, wage, psi, eps, rate, sd):
        """Every outcome is proportional to informed earnings."""
        prefs = QuasilinearIsoelastic(psi, eps)
        beliefs = NormalBeliefs(0.0, sd)
        worker = evaluate_worker(wage, rate, prefs, beliefs)
        unit = per_dollar_outcomes([rate], eps, lambda r: beliefs)
        for name in OUTCOMES:
            assert getattr(worker, name) / worker.baseline_earnings == pytest.approx(
                unit[name][0], rel=1e-9, abs=1e-15
            )

    @given(st.sampled_from([0.0, 0.3, 0.9]), st.floats(0.05, 1.5, **finite))
    @settings(max_examples=20, deadline=None)
    def test_second_order_matches_calibration_formula(self, rate, eps):
        """Differential test against analysis.calibration.private_regret_approx."""
        unit = per_dollar_outcomes([rate], eps, national.default_beliefs(0.12))
        assert unit["second_order"][0] == pytest.approx(
            private_regret_approx(1.0, eps, rate, 0.12**2)
        )

    def test_rejects_rates_of_one_or_more(self):
        with pytest.raises(ValueError):
            per_dollar_outcomes([1.0], 0.33, national.default_beliefs(0.12))


class TestAggregation:
    @given(populations())
    @settings(max_examples=25, deadline=None)
    def test_group_totals_add_up_and_identity_holds(self, records):
        in_domain = (records.marginal_tax_rate >= 0) & (records.marginal_tax_rate < 1)
        if not (in_domain & (records.weight > 0)).any():
            return
        est = national_estimate(records)
        totals = est["totals"]
        scale = abs(totals["private_regret"]) + abs(totals["revenue_change"])
        for group in ("quintiles", "mtr_bands"):
            rows = [r for r in est[group] if "private_regret" in r]
            for name in FIELDS:
                assert _close(sum(r[name] for r in rows), totals[name], scale)
        assert sum(q["weighted_workers"] for q in est["quintiles"]) == pytest.approx(
            totals["weighted_workers"]
        )
        rows = [totals, est["subsidy_inclusive"], *est["quintiles"]]
        rows += [r for r in est["mtr_bands"] if "private_regret" in r]
        rows += est["sensitivity"]
        for row in rows:
            assert _close(
                row["social_loss"], row["private_regret"] - row["revenue_change"], scale
            )
            assert row["private_regret"] >= 0

    @given(populations())
    @settings(max_examples=25, deadline=None)
    def test_domains_partition_records_without_clipping(self, records):
        est_zero = int(np.sum(records.weight == 0))
        records = records.subset(records.weight > 0)
        rates = records.marginal_tax_rate
        if not ((rates >= 0) & (rates < 1)).any():
            return
        est = national_estimate(records)
        assert est["zero_weight_records"] == 0 <= est_zero
        domain = est["domain"]
        assert sum(d["records"] for d in domain.values()) == len(rates)
        assert sum(d["weighted_workers"] for d in domain.values()) == pytest.approx(
            records.weight.sum()
        )
        assert domain["rate_at_least_one"]["records"] == int((rates >= 1).sum())
        assert domain["negative_rate"]["records"] == int((rates < 0).sum())
        assert est["totals"]["weighted_workers"] == pytest.approx(
            domain["in_domain"]["weighted_workers"]
        )
        assert est["subsidy_inclusive"]["weighted_workers"] == pytest.approx(
            domain["in_domain"]["weighted_workers"]
            + domain["negative_rate"]["weighted_workers"]
        )
        bands = est["mtr_bands"]
        assert sum(b["records"] for b in bands) == len(rates)

    @given(in_domain_populations(), st.data())
    @settings(max_examples=20, deadline=None)
    def test_permutation_and_split_invariance(self, records, data):
        if not (records.weight > 0).any():
            return
        base = national_estimate(records)
        order = data.draw(st.permutations(range(len(records.weight))))
        permuted = national_estimate(
            PersonRecords(
                records.earnings[list(order)],
                records.marginal_tax_rate[list(order)],
                records.weight[list(order)],
            )
        )
        scale = abs(base["totals"]["private_regret"]) + 1
        for name in FIELDS:
            for a, b in zip(base["quintiles"], permuted["quintiles"]):
                assert _close(a[name], b[name], scale)
        # Splitting one record into two with the same total weight leaves
        # national totals unchanged.
        i = data.draw(st.integers(0, len(records.weight) - 1))
        share = data.draw(st.floats(0.05, 0.95))
        split = PersonRecords(
            np.append(records.earnings, records.earnings[i]),
            np.append(records.marginal_tax_rate, records.marginal_tax_rate[i]),
            np.append(records.weight, records.weight[i] * (1 - share)),
        )
        split.weight[i] *= share
        after = national_estimate(split)
        for name in FIELDS:
            assert _close(after["totals"][name], base["totals"][name], scale)

    def test_zero_weight_records_are_ignored(self):
        """Review counterexample: a zero-weight record crashed the quintile mean."""
        with_zero = national_estimate(
            PersonRecords(
                np.array([1.0, 2.0]), np.array([0.3, 0.3]), np.array([0, 1.0])
            )
        )
        without = national_estimate(
            PersonRecords(np.array([2.0]), np.array([0.3]), np.array([1.0]))
        )
        assert with_zero["zero_weight_records"] == 1
        for name in FIELDS:
            assert with_zero["totals"][name] == without["totals"][name]
        assert with_zero["mtr_percentiles"] == without["mtr_percentiles"]

    def test_quintiles_are_ordered_by_earnings(self):
        rng = np.random.default_rng(0)
        records = PersonRecords(
            rng.lognormal(10.5, 0.8, 300),
            rng.choice([0.1, 0.25, 0.3, 0.45], 300),
            rng.uniform(1, 10, 300),
        )
        est = national_estimate(records)
        quintiles = est["quintiles"]
        for low, high in zip(quintiles[:-1], quintiles[1:]):
            assert low["max_earnings"] <= high["min_earnings"]
        assert est["sensitivity"][4]["social_loss"] == est["totals"]["social_loss"]


class TestRepresentativeWorker:
    @given(in_domain_populations())
    @settings(max_examples=25, deadline=None)
    def test_decomposition_identity(self, records):
        if not (records.weight > 0).any():
            with pytest.raises(ValueError, match="positive-weight"):
                national_estimate(records)
            return
        est = national_estimate(records)
        for name in ("second_order", "social_loss"):
            d = est["representative_worker"][name]
            scale = abs(d["population"]) + abs(d["at_means"])
            assert _close(
                d["population"] - d["at_means"],
                d["rate_dispersion"] + d["covariance"],
                scale,
            )
            assert d["population"] == pytest.approx(est["totals"][name], rel=1e-9)
        # The second-order formula is convex in the rate, so rate dispersion
        # can only raise it; the covariance term can take either sign.
        second = est["representative_worker"]["second_order"]
        assert second["rate_dispersion"] >= -1e-9 * abs(second["population"])

    def test_population_below_means_under_negative_covariance(self):
        """Audit counterexample: earnings [1, 2] at rates [.25, 0]."""
        records = PersonRecords(np.array([1.0, 2.0]), np.array([0.25, 0.0]), np.ones(2))
        second = national_estimate(records)["representative_worker"]["second_order"]
        assert second["population"] < second["at_means"]
        assert second["covariance"] < 0 < second["rate_dispersion"]


class TestQuantilesAndPercentiles:
    @given(populations(), st.sampled_from([5, 10]))
    @settings(max_examples=40)
    def test_every_record_gets_one_label(self, records, n_groups):
        if records.weight.sum() <= 0:
            with pytest.raises(ValueError):
                quantile_labels(records, n_groups)
            return
        labels = quantile_labels(records, n_groups)
        assert labels.shape == records.weight.shape
        assert labels.min() >= 1 and labels.max() <= n_groups

    def test_review_tie_counterexample(self):
        """Same weighted distribution, different record order: same answer."""
        a = weighted_percentile([0, 0, 1], [1, 3, 1], 75)
        b = weighted_percentile([0, 0, 1], [3, 1, 1], 75)
        assert a == b == weighted_percentile([0, 1], [4, 1], 75)

    @given(
        st.lists(
            st.sampled_from([-0.2, 0.0, 0.1, 0.3, 0.3, 0.5]), min_size=1, max_size=20
        ),
        st.data(),
    )
    def test_invariant_to_order_and_splitting(self, values, data):
        n = len(values)
        weights = data.draw(
            st.lists(st.floats(0.01, 100, **finite), min_size=n, max_size=n)
        )
        p = data.draw(st.sampled_from([10, 25, 50, 75, 90]))
        base = weighted_percentile(values, weights, p)
        order = data.draw(st.permutations(range(n)))
        assert weighted_percentile(
            [values[i] for i in order], [weights[i] for i in order], p
        ) == pytest.approx(base)
        i = data.draw(st.integers(0, n - 1))
        share = data.draw(st.floats(0.05, 0.95))
        split_weights = weights[:i] + [weights[i] * share] + weights[i + 1 :]
        assert weighted_percentile(
            values + [values[i]], split_weights + [weights[i] * (1 - share)], p
        ) == pytest.approx(base)

    def test_verified_zero_weight_counterexamples(self):
        assert weighted_percentile([0.0, 0.5], [0.0, 1.0], 10) == 0.5
        assert weighted_percentile([0.0, 0.5], [1.0, 0.0], 90) == 0.0

    @given(
        st.lists(st.floats(-1, 2, **finite), min_size=1, max_size=30),
        st.data(),
    )
    def test_zero_weight_rows_are_ignored(self, values, data):
        n = len(values)
        weights = data.draw(
            st.lists(st.floats(0.01, 100, **finite), min_size=n, max_size=n)
        )
        extra = data.draw(st.lists(st.floats(-1, 2, **finite), min_size=1, max_size=5))
        p = data.draw(st.sampled_from([10, 25, 50, 75, 90]))
        base = weighted_percentile(values, weights, p)
        padded = weighted_percentile(values + extra, weights + [0.0] * len(extra), p)
        assert padded == pytest.approx(base)
        assert min(values) <= base <= max(values)

    @given(
        st.lists(st.floats(-1, 2, **finite), min_size=2, max_size=30),
        st.data(),
    )
    def test_monotone_in_percentile(self, values, data):
        n = len(values)
        weights = data.draw(
            st.lists(st.floats(0.01, 100, **finite), min_size=n, max_size=n)
        )
        results = [weighted_percentile(values, weights, p) for p in (10, 50, 90)]
        assert results == sorted(results)

    def test_rejects_invalid_weights(self):
        with pytest.raises(ValueError):
            weighted_percentile([0.1, 0.2], [1.0, -1.0], 50)
        with pytest.raises(ValueError):
            weighted_percentile([0.1, 0.2], [0.0, 0.0], 50)


def _fake_provenance():
    manifest = {
        "policyengine_version": "5.3.0",
        "data_releases": {
            "us": {
                "model_package": {"version": "1.764.6"},
                "certified_data_artifact": {"sha256": "a" * 64},
            }
        },
    }
    return {
        "dataset_bundle": {
            "runtime_dataset": "populace_us_2024",
            "runtime_dataset_uri": "hf://example",
            "runtime_dataset_sha256": "a" * 64,
            "certified_data_build_id": "example-build",
            "marginal_tax_rate_settings": {"adults": 2, "delta": 1000.0},
        },
        "bundle_manifest": manifest,
        "package_versions": {"policyengine": "5.3.0", "policyengine-us": "1.764.6"},
        "population_dataset_used": True,
        "records_sha256": "0" * 64,
        "person_records_eligible": 210,
        "person_records_used": 200,
        "rate_not_computed": {"records": 10},
    }


class TestArtifact:
    @pytest.fixture(scope="class")
    def artifact(self):
        rng = np.random.default_rng(1)
        records = PersonRecords(
            rng.lognormal(10.5, 0.8, 200),
            rng.choice([-0.2, 0.0, 0.2, 0.3, 0.5, 1.2], 200),
            rng.uniform(1, 10, 200),
        )
        return build_artifact(records, _fake_provenance())

    def test_round_trip_and_tamper_detection(self, artifact, tmp_path):
        path = tmp_path / "national.json"
        path.write_text(json.dumps(artifact))
        assert load_national_estimate(path) == artifact
        tampered = json.loads(json.dumps(artifact))
        tampered["totals"]["social_loss"] *= 2
        path.write_text(json.dumps(tampered))
        with pytest.raises(ValueError, match="hash"):
            load_national_estimate(path)

    def test_records_validation(self):
        with pytest.raises(ValueError):
            PersonRecords(np.array([0.0]), np.array([0.3]), np.array([1.0]))
        with pytest.raises(ValueError):
            PersonRecords(np.array([1.0]), np.array([np.nan]), np.array([1.0]))
        with pytest.raises(ValueError):
            PersonRecords(np.array([1.0]), np.array([0.3]), np.array([-1.0]))


class TestCommittedArtifact:
    """Identities on the committed aggregate that the paper quotes."""

    @pytest.fixture(scope="class")
    def committed(self):
        return load_national_estimate()

    def test_group_totals_add_up(self, committed):
        totals = committed["totals"]
        scale = abs(totals["private_regret"])
        for group in ("quintiles", "mtr_bands"):
            rows = [r for r in committed[group] if "private_regret" in r]
            for name in FIELDS:
                assert _close(sum(r[name] for r in rows), totals[name], scale)
        rows = [totals, committed["subsidy_inclusive"], *committed["quintiles"]]
        for row in rows:
            assert _close(
                row["social_loss"], row["private_regret"] - row["revenue_change"], scale
            )

    def test_domains_cover_every_record(self, committed):
        provenance = committed["provenance"]
        used = provenance["person_records_used"]
        assert sum(d["records"] for d in committed["domain"].values()) == used
        assert sum(b["records"] for b in committed["mtr_bands"]) == used
        assert (
            used + provenance["rate_not_computed"]["records"]
            == provenance["person_records_eligible"]
        )

    def test_representative_identity(self, committed):
        for name in ("second_order", "social_loss"):
            d = committed["representative_worker"][name]
            assert _close(
                d["population"] - d["at_means"],
                d["rate_dispersion"] + d["covariance"],
                abs(d["population"]),
            )

    def test_every_eligible_earner_has_a_computed_rate(self, committed):
        """The paper says the raised limit covers every earner in the sample."""
        provenance = committed["provenance"]
        settings = provenance["dataset_bundle"]["marginal_tax_rate_settings"]
        assert provenance["rate_not_computed"]["records"] == 0
        assert settings["adults"] > settings["default_adults"]
        assert (
            provenance["person_records_used"] == provenance["person_records_eligible"]
        )


@st.composite
def nations(draw):
    """People in households, with earnings ranks as PolicyEngine assigns them."""
    sizes = draw(st.lists(st.integers(1, 6), min_size=1, max_size=25))
    n = sum(sizes)
    rng = np.random.default_rng(draw(st.integers(0, 2**32 - 1)))
    household = np.repeat(rng.permutation(len(sizes)) + 100, sizes)
    age = rng.choice([10.0, 17.0, 18.0, 40.0, 64.0, 70.0], n)
    wages = rng.choice([0.0, 1e3, 3e4, 9e4], n)
    rank = np.zeros(n)
    for h in np.unique(household):
        adults = np.flatnonzero((household == h) & (age >= 18))
        rank[adults[np.argsort(-wages[adults], kind="stable")]] = 1 + np.arange(
            len(adults)
        )
    shuffle = rng.permutation(n)
    return {
        "person_id": (rng.permutation(n) + 1000)[shuffle],
        "household_id": household[shuffle],
        "employment_income": wages[shuffle],
        "self_employment_income": np.zeros(n),
        "sstb_self_employment_income": np.zeros(n),
        "person_weight": rng.uniform(0, 5, n)[shuffle],
        "age": age[shuffle],
        "adult_earnings_index": rank[shuffle],
    }


def _true_rate(person_id):
    return (np.asarray(person_id) % 97) / 100


def _solve(nation, households, adults):
    """A stand-in for one part's simulation, with a known rate per person."""
    rows = np.flatnonzero(np.isin(nation["household_id"], households))[::-1]
    part = {name: nation[name][rows] for name in national.NATIONAL_VARIABLES}
    part["person_id"] = nation["person_id"][rows]
    rank = part["adult_earnings_index"]
    computed = (rank >= 1) & (rank <= adults)
    part["marginal_tax_rate_computed"] = computed.astype(float)
    part["marginal_tax_rate"] = np.where(computed, _true_rate(part["person_id"]), 0.0)
    return part


def _plan(nation, size, raises=10**6):
    return plan_parts(
        nation["household_id"],
        nation["adult_earnings_index"],
        eligible_earners(nation),
        size,
        raises,
    )


class TestParts:
    """Running the population in household-closed parts changes nothing."""

    @settings(max_examples=60)
    @given(nations(), st.integers(1, 30), st.integers(1, 60))
    def test_each_needed_household_is_in_one_part(self, nation, size, raises):
        plan = _plan(nation, size, raises)
        eligible = eligible_earners(nation)
        planned = np.concatenate([h for h, _ in plan] or [np.array([], int)])
        assert sorted(planned) == sorted(set(nation["household_id"][eligible]))
        for households, adults in plan:
            assert 1 <= len(households) <= size
            assert len(households) == 1 or len(households) * adults <= raises
            inside = eligible & np.isin(nation["household_id"], households)
            assert nation["adult_earnings_index"][inside].max() == adults

    @settings(max_examples=60)
    @given(nations(), st.integers(1, 30), st.integers(1, 60))
    def test_every_eligible_earner_keeps_their_own_rate(self, nation, size, raises):
        plan = _plan(nation, size, raises)
        parts = [_solve(nation, h, adults) for h, adults in plan]
        raw = combine_parts(nation, parts)
        eligible = eligible_earners(nation)
        assert np.all(raw["marginal_tax_rate_computed"][eligible] == 1)
        assert np.array_equal(
            raw["marginal_tax_rate"][eligible],
            _true_rate(nation["person_id"][eligible]),
        )
        for name in national.NATIONAL_VARIABLES:
            assert np.array_equal(raw[name], nation[name])

    @pytest.fixture
    def split(self):
        nation = {
            "person_id": np.array([7, 3, 9, 4]),
            "household_id": np.array([1, 1, 2, 3]),
            "employment_income": np.array([5e4, 2e4, 3e4, 4e4]),
            "self_employment_income": np.zeros(4),
            "sstb_self_employment_income": np.zeros(4),
            "person_weight": np.ones(4),
            "age": np.full(4, 40.0),
            "adult_earnings_index": np.array([1.0, 2.0, 1.0, 1.0]),
        }
        parts = [_solve(nation, h, a) for h, a in _plan(nation, 1)]
        assert [len(p["person_id"]) for p in parts] == [1, 1, 2]
        return nation, parts

    def test_rejects_a_missing_part(self, split):
        nation, parts = split
        with pytest.raises(ValueError, match="in no part"):
            combine_parts(nation, parts[1:])

    def test_rejects_a_repeated_part(self, split):
        nation, parts = split
        with pytest.raises(ValueError, match="more than one part"):
            combine_parts(nation, [*parts, parts[0]])

    def test_rejects_a_stranger(self, split):
        nation, parts = split
        parts[0]["person_id"] = parts[0]["person_id"] + 500
        with pytest.raises(ValueError, match="does not"):
            combine_parts(nation, parts)

    def test_rejects_an_eligible_earner_without_a_computed_rate(self, split):
        """Review finding: a placeholder zero must never pass as a rate."""
        nation, parts = split
        parts[2] = _solve(nation, [1], 1)
        with pytest.raises(ValueError, match="no computed marginal rate"):
            combine_parts(nation, parts)

    def test_keeps_a_computed_rate_of_zero(self, split):
        nation, parts = split
        for part in parts:
            part["marginal_tax_rate"] = np.zeros(len(part["person_id"]))
        raw = combine_parts(nation, parts)
        assert np.all(raw["marginal_tax_rate_computed"] == 1)

    @pytest.mark.parametrize("name", national.RAW_VARIABLES)
    def test_rejects_a_value_that_would_be_repeated(self, split, name):
        """Review finding: one value must not be spread over several people."""
        nation, parts = split
        parts[2][name] = parts[2][name][:1]
        with pytest.raises(ValueError, match="one value per person"):
            combine_parts(nation, parts)

    def test_rejects_part_of_a_household(self, split):
        nation, parts = split
        parts[2] = {name: values[:1] for name, values in parts[2].items()}
        with pytest.raises(ValueError, match="some members"):
            combine_parts(nation, parts)

    @pytest.mark.parametrize("name", national.NATIONAL_VARIABLES)
    def test_rejects_changed_inputs(self, split, name):
        nation, parts = split
        parts[1][name] = parts[1][name] + 1
        with pytest.raises(ValueError, match=name):
            combine_parts(nation, parts)

    def test_a_part_runs_in_its_own_process(self):
        assert national._in_new_process(os.getpid) != os.getpid()
        with pytest.raises(ValueError, match="household"):
            national._in_new_process(plan_parts, [1], [1], [True], 0)

    def test_an_interrupted_run_reuses_finished_parts(self, monkeypatch, tmp_path):
        rng = np.random.default_rng(3)
        n = 12
        nation = {
            "person_id": np.arange(n),
            "household_id": np.arange(n),
            "employment_income": rng.uniform(1e3, 9e4, n),
            "self_employment_income": np.zeros(n),
            "sstb_self_employment_income": np.zeros(n),
            "person_weight": np.ones(n),
            "age": np.full(n, 40.0),
            "adult_earnings_index": np.ones(n),
        }
        calls = []

        def part(year, households, adults):
            calls.append(len(households))
            if len(calls) == 3:
                raise KeyboardInterrupt
            return _solve(nation, households, adults)

        def nation_and_bundle(year):
            settings = {"default_adults": 2, "delta": 1000.0}
            return nation, {
                "runtime_dataset_sha256": "a" * 64,
                "marginal_tax_rate_settings": settings,
            }

        monkeypatch.setattr(national, "_simulate_nation", nation_and_bundle)
        monkeypatch.setattr(national, "_simulate_part", part)
        monkeypatch.setattr(national, "_in_new_process", lambda f, *args: f(*args))
        provenance = {
            "package_versions": {"policyengine-us": "1"},
            "bundle_manifest_sha256": "b" * 64,
        }
        with pytest.raises(KeyboardInterrupt):
            national._simulate(2024, provenance, tmp_path, size=4)
        raw, bundle = national._simulate(2024, provenance, tmp_path, size=4)
        assert calls == [4, 4, 4, 4]  # Two finished, one interrupted, one rerun.
        assert np.array_equal(raw["marginal_tax_rate"], _true_rate(np.arange(n)))
        assert bundle["household_parts"]["parts"] == 3
        # Another model version or another extraction must not reuse them.
        provenance["package_versions"] = {"policyengine-us": "2"}
        national._simulate(2024, provenance, tmp_path, size=4)
        assert calls == [4] * 7
        monkeypatch.setattr(national, "EXTRACTION_VERSION", -1)
        national._simulate(2024, provenance, tmp_path, size=4)
        assert calls == [4] * 10


class TestExtraction:
    """The PolicyEngine path, with the simulation replaced by fixed arrays."""

    @pytest.fixture
    def fake_simulation(self, monkeypatch):
        calls = []
        raw = {
            "employment_income": np.array([0.0, 20e3, 50e3, 90e3, 30e3, 40e3, 0.0]),
            "self_employment_income": np.array([0.0, 5e3, -8e3, 0.0, 0, 0, 12e3]),
            "sstb_self_employment_income": np.array([0.0, 0, 0, 1e3, 0, 0, 0]),
            "marginal_tax_rate": np.array([0.0, -0.1, 0.25, 0.35, 1.2, 0.0, 0.4]),
            "person_weight": np.array([5.0, 2.0, 3.0, 1.0, 1.0, 4.0, 2.0]),
            "age": np.array([40.0, 30.0, 45.0, 50.0, 70.0, 22.0, 33.0]),
            "adult_earnings_index": np.array([1.0, 1.0, 2.0, 1.0, 1.0, 2.0, 1.0]),
            "marginal_tax_rate_computed": np.array([1.0, 1, 1, 1, 1, 1, 1]),
        }
        manifest = _fake_provenance()["bundle_manifest"]
        bundle = {
            **_fake_provenance()["dataset_bundle"],
            "marginal_tax_rate_settings": {
                "adults": 2,
                "default_adults": 2,
                "delta": 1000.0,
            },
        }

        def simulate(year, provenance, parts_directory=None):
            calls.append((year, raw))
            return {k: v.copy() for k, v in raw.items()}, bundle

        versions = _fake_provenance()["package_versions"]
        monkeypatch.setattr(national, "_simulate", simulate)
        monkeypatch.setattr(
            "taxuncertainty.analysis.policyengine_budgets._installed_provenance",
            lambda: {
                "bundle_manifest": manifest,
                "bundle_manifest_sha256": "c" * 64,
                "package_versions": versions,
                "population_dataset_used": False,
            },
        )
        return calls

    def test_filters_and_measures_earnings(self, fake_simulation, tmp_path):
        cache = tmp_path / "records.npz"
        records, provenance = national.extract_person_records(2024, cache)
        # Age 70 and zero earnings are dropped; a self-employed-only earner and
        # a computed rate of zero are kept.
        assert provenance["person_records_eligible"] == 5
        assert provenance["person_records_used"] == 5
        assert provenance["rate_not_computed"]["records"] == 0
        assert list(records.marginal_tax_rate) == [-0.1, 0.25, 0.35, 0.0, 0.4]
        # Earnings add positive self-employment income; losses are ignored.
        assert list(records.earnings) == [25e3, 50e3, 91e3, 40e3, 12e3]
        assert list(records.self_employment) == [5e3, 0, 1e3, 0, 12e3]
        # The comparison total counts losses: 2*5 - 3*8 + 1*1 + 2*12 thousand.
        assert provenance["net_self_employment_income"] == 11e3
        assert provenance["records_sha256"] == records.digest()
        # A second call reads the cache, with its own date, instead.
        again, second = national.extract_person_records(2024, cache)
        assert len(fake_simulation) == 1
        assert again.digest() == records.digest()
        os.utime(cache, (0, 0))
        _, touched = national.extract_person_records(2024, cache)
        for later in (second, touched):
            key = "microdata_extracted_at_utc"
            assert later[key] == provenance[key]

    def test_stops_when_an_earner_has_no_computed_rate(self, fake_simulation, tmp_path):
        cache = tmp_path / "records.npz"
        national.extract_person_records(2024, cache)
        fake_simulation[0][1]["marginal_tax_rate_computed"][5] = 0
        with pytest.raises(ValueError, match="1 eligible earners"):
            national.extract_person_records(2024)

    def test_rejects_cache_for_another_year(self, fake_simulation, tmp_path):
        """Review finding: a 2024 cache must not be relabeled as 2025."""
        cache = tmp_path / "records.npz"
        national.extract_person_records(2024, cache)
        with pytest.raises(ValueError, match="2025"):
            national.extract_person_records(2025, cache)

    @pytest.mark.parametrize("change", ["package", "bundle", "extraction", "arrays"])
    def test_rejects_cache_from_anything_else(
        self, fake_simulation, tmp_path, monkeypatch, change
    ):
        """Review finding: an old cache took on the installed model version."""
        cache = tmp_path / "records.npz"
        national.extract_person_records(2024, cache)
        module = "taxuncertainty.analysis.policyengine_budgets._installed_provenance"
        installed = policyengine_budgets._installed_provenance()
        if change == "package":
            versions = {**installed["package_versions"], "policyengine-us": "9.9.9"}
            installed = {**installed, "package_versions": versions}
        elif change == "bundle":
            installed = {**installed, "bundle_manifest_sha256": "d" * 64}
        elif change == "extraction":
            monkeypatch.setattr(national, "EXTRACTION_VERSION", -1)
        else:
            with np.load(cache) as data:
                raw = {name: data[name] for name in data.files}
            raw["marginal_tax_rate"][1] += 0.01
            np.savez_compressed(cache, **raw)
        monkeypatch.setattr(module, lambda: installed)
        with pytest.raises(ValueError, match="records.npz"):
            national.extract_person_records(2024, cache)

    def test_cli_writes_a_loadable_artifact(self, fake_simulation, tmp_path):
        output = tmp_path / "national.json"
        assert national.main(["--output", str(output)]) == 0
        artifact = load_national_estimate(output)
        assert artifact["domain"]["negative_rate"]["records"] == 1
        assert artifact["totals"]["weighted_workers"] == 10.0

    def test_rejects_uncertified_dataset(self, fake_simulation, tmp_path):
        output = tmp_path / "national.json"
        national.main(["--output", str(output)])
        artifact = json.loads(output.read_text())
        artifact["provenance"]["dataset_bundle"]["runtime_dataset_sha256"] = "b" * 64
        artifact["artifact_sha256"] = national.content_sha256(artifact)
        output.write_text(json.dumps(artifact))
        with pytest.raises(ValueError, match="certified"):
            load_national_estimate(output)


ordinary = populations(
    min_size=2, max_size=8, rates=[0.1, 0.25, 0.3, 0.45, 0.6]
).filter(lambda r: r.weight.any())


@given(ordinary)
@settings(max_examples=20, deadline=None)
def test_belief_accounting(records):
    estimate = national_estimate(records)
    rows = estimate["belief_scenarios"]
    bounds = national.load_replication()["study2"]["interval_bounds"]["author"]
    expected = [(m, 0.12) for m in (-0.06, -0.03, -0.01, 0, 0.03, 0.06)]
    expected.extend(zip(bounds["bias"], bounds["rmse"]))
    assert [(r["mean_error"], r["rmse"]) for r in rows] == expected
    for row in rows:
        assert row["private_regret"] >= 0
        assert row["social_loss"] == pytest.approx(
            row["private_regret"] - row["revenue_change"], rel=1e-12
        )
        if row["mean_error"] == 0:
            for name in FIELDS:
                assert row[name] == estimate["totals"][name]


def direct_outcomes(records, mean, rmse):
    beliefs = NormalBeliefs(mean, np.sqrt(rmse**2 - mean**2))
    totals = dict.fromkeys(OUTCOMES, 0.0)
    for rate, earnings, weight in zip(
        records.marginal_tax_rate, records.earnings, records.weight
    ):
        if 0 <= rate < 1:
            prefs = QuasilinearIsoelastic(1 - rate, 0.33)
            worker = evaluate_worker(1.0, rate, prefs, beliefs)
            for name in OUTCOMES:
                totals[name] += weight * earnings * getattr(worker, name)
    return totals


@given(ordinary)
@settings(max_examples=20, deadline=None)
def test_belief_direct_sum(records):
    mixed = PersonRecords(
        np.r_[records.earnings, 100, 200],
        np.r_[records.marginal_tax_rate, -0.1, 1.0],
        np.r_[records.weight, 100, 200],
    )
    for row in national_estimate(mixed)["belief_scenarios"]:
        mean, rmse = row["mean_error"], row["rmse"]
        assert np.hypot(mean, row["std_error"]) == pytest.approx(rmse, rel=1e-12)
        expected = direct_outcomes(mixed, mean, rmse)
        for name in OUTCOMES:
            assert row[name] == pytest.approx(expected[name], rel=1e-12)


@given(ordinary)
@settings(max_examples=25, deadline=None)
def test_break_even_root(records):
    root = national.break_even_bias(records)
    mean = root["mean_error"]
    assert root["bracket"][0] < mean < 0
    assert abs(direct_outcomes(records, mean, 0.12)["social_loss"]) <= root["tolerance"]
    for order, divisor in (
        (np.arange(len(records.weight))[::-1], 1),
        (np.repeat(np.arange(len(records.weight)), 2), 2),
    ):
        changed = PersonRecords(
            records.earnings[order],
            records.marginal_tax_rate[order],
            records.weight[order] / divisor,
        )
        assert national.break_even_bias(changed)["mean_error"] == mean


def test_break_even_requires_crossing():
    with pytest.raises(ValueError, match="does not change sign"):
        national.break_even_bias(PersonRecords([1], [0.3], [1]), (0, 0.05))


@given(
    st.lists(st.floats(0, 0.999999, **finite), min_size=1, max_size=20),
    st.sampled_from([-0.06, -0.03, -0.01, 0, 0.03, 0.06]),
    st.sampled_from([0.25, 0.33, 0.5]),
)
@settings(max_examples=50, deadline=None)
def test_batched_worker_matches_scalar(rates, mean, eps):
    beliefs = national.beliefs_with_rmse(mean)
    actual = national.unit_outcomes(np.array(rates), eps, beliefs)
    expected = per_dollar_outcomes(rates, eps, lambda rate: beliefs)
    for name in OUTCOMES:
        np.testing.assert_allclose(actual[name], expected[name], rtol=1e-12, atol=0)


def test_break_even_near_upper_bound():
    records = PersonRecords([100], [0.99], [1])
    root = national_estimate(records)["break_even_bias"]
    mean = root["mean_error"]
    assert 0 < mean < root["bracket"][1]
    assert abs(direct_outcomes(records, mean, 0.12)["social_loss"]) <= root["tolerance"]
