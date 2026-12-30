"""Conditional national aggregation of misperception effects.

This module applies the note's per-worker model to every working-age earner
in the managed PolicyEngine-US population microsimulation. It replaces the
retired clipped-MTR calculation (``analysis.empirical``) with these rules:

- Each person's marginal tax rate, as computed by PolicyEngine, is the slope
  of a locally linear budget; observed earnings are their informed earnings.
  PolicyEngine's ``marginal_tax_rate`` is one minus the change in household
  net income per dollar of added earnings (excluding Medicaid and other
  health benefits, but counting the premium tax credit), when
  the person's earnings rise by the ``marginal_tax_rate_delta`` parameter
  ($1,000), split between wages and
  self-employment in proportion to their positive amounts
  (``emp_self_emp_ratio``). Earnings here are therefore employment income
  plus positive self-employment income, the measure that rate perturbs. By default it
  is computed only for the ``marginal_tax_rate_adults`` (two) highest-earning
  adults in each household and is zero by construction for everyone else, so
  the extraction raises that limit to cover every eligible earner and
  reports any record still without a computed rate separately. The model
  does not see benefit cliffs or other nonlinearities beyond the local
  slope.
- Expected private regret, revenue change and social loss come from exact
  quadrature (``models.accounting.evaluate_worker``), never the Taylor
  formula. The Taylor value is reported only as a diagnostic.
- Marginal rates are never clipped. Rates outside the belief model's domain
  are counted and reported separately: a rate of at least one implies zero
  informed hours on a linear budget, which contradicts positive observed
  earnings; a negative rate lies below the default perceived-rate bounds.
  A sensitivity variant removes the lower belief bound for every worker,
  which lets negative-rate workers enter.
- Households are independent in PolicyEngine, so the extraction runs them in
  closed parts that need far less memory than one national run. Each part's
  inputs, weights and earnings ranks must equal the national calculation's.
- Zero-weight records carry no population mass and are dropped before any
  weighted statistic.
- Every group total is a sum of per-person amounts, so quintile and band
  totals add up to the national total.
- Only aggregates are stored. The microdata are not redistributed.

Results are conditional on the assumed elasticity and error distribution.
They are not an identified estimate of the welfare cost of misperception.

Run ``python -m taxuncertainty.analysis.national`` with the ``policyengine``
extra installed to rebuild ``data/national_estimate.json``.
"""

import argparse
import gc
import hashlib
import json
import multiprocessing
import resource
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from taxuncertainty.analysis.calibration import Illustration, beliefs_with_rmse
from taxuncertainty.analysis.rjt_replication import load_replication
from taxuncertainty.models.accounting import evaluate_worker, unit_outcomes
from taxuncertainty.models.beliefs import NormalBeliefs
from taxuncertainty.models.preferences import QuasilinearIsoelastic

SCHEMA_VERSION = 1
ARTIFACT_PATH = Path(__file__).parents[1] / "data/national_estimate.json"
YEAR = 2024
MIN_AGE, MAX_AGE = 18, 64
QUINTILES = 5
PERCENTILES = (10, 25, 50, 75, 90)
# Band edges for marginal rates; the outer bands hold out-of-domain records.
MTR_BAND_EDGES = (
    -np.inf,
    0.0,
    0.1,
    0.2,
    0.3,
    0.4,
    0.5,
    0.6,
    0.7,
    0.8,
    0.9,
    1.0,
    np.inf,
)
# What the paper says about a data build. A new build needs its own entry, so
# that it cannot inherit another build's limits.
BUILD_NOTES: dict[str, dict[str, Any]] = {
    "populace-us-2024-3b3de63-5f8ee819d241-20261216T170247Z": {
        # PolicyEngine/microcosm docs/us-asec-source-pins.md at 5f8ee819d241.
        "survey_income_years": "2023 to 2025",
        # irs_soi.ty2022.historic_table_2.us.all.schedule_c_income_amount@2024
        # in the build's calibration_diagnostics.json, in dollars.
        "self_employment_target": 472_289_642_161.95,
    },
}
SENSITIVITY_ELASTICITIES = (0.25, 0.33, 0.50)
SENSITIVITY_STD_ERRORS = (0.08, 0.12, 0.15)
OUTCOMES = ("private_regret", "revenue_change", "social_loss")


FIELDS = ("earnings", "marginal_tax_rate", "weight", "self_employment")


def _arrays_sha256(arrays):
    """SHA-256 of named arrays as little-endian float64, in the given order."""
    h = hashlib.sha256()
    for name, array in arrays.items():
        h.update(name.encode())
        h.update(np.ascontiguousarray(array, dtype="<f8").tobytes())
    return h.hexdigest()


@dataclass(frozen=True)
class PersonRecords:
    """Person-level earnings, marginal tax rate and survey weight."""

    earnings: np.ndarray
    marginal_tax_rate: np.ndarray
    weight: np.ndarray
    # The part of earnings that is positive self-employment income.
    self_employment: np.ndarray | None = None

    def __post_init__(self):
        if self.self_employment is None:
            zeros = np.zeros(np.shape(self.earnings))
            object.__setattr__(self, "self_employment", zeros)
        arrays = [np.asarray(getattr(self, name), dtype=float) for name in FIELDS]
        if len({a.shape for a in arrays}) != 1 or arrays[0].ndim != 1:
            raise ValueError("records must be matching one-dimensional arrays")
        if not all(np.all(np.isfinite(a)) for a in arrays):
            raise ValueError("records must be finite")
        if np.any(arrays[0] <= 0):
            raise ValueError("earnings must be positive")
        if np.any(arrays[2] < 0):
            raise ValueError("weights must be nonnegative")
        if np.any(arrays[3] < 0) or np.any(arrays[3] > arrays[0] * (1 + 1e-6)):
            raise ValueError("self-employment income must be part of earnings")
        for name, array in zip(FIELDS, arrays):
            object.__setattr__(self, name, array)

    def subset(self, mask):
        return PersonRecords(*(getattr(self, name)[mask] for name in FIELDS))

    def digest(self):
        """SHA-256 of the float64 arrays, identifying the aggregated input."""
        return _arrays_sha256({name: getattr(self, name) for name in FIELDS})


def weighted_percentile(values, weights, percentile):
    """Weighted percentile by linear interpolation between weight midpoints.

    Zero-weight observations are dropped and tied values merged first, so
    the result depends only on the weighted distribution: reordering records
    or splitting one record's weight leaves it unchanged.
    """
    values = np.asarray(values, dtype=float)
    weights = np.asarray(weights, dtype=float)
    if values.shape != weights.shape or values.ndim != 1:
        raise ValueError("values and weights must be matching vectors")
    if np.any(weights < 0) or not np.all(np.isfinite(weights)):
        raise ValueError("weights must be finite and nonnegative")
    if not 0 <= percentile <= 100:
        raise ValueError("percentile must lie in [0, 100]")
    keep = weights > 0
    if not keep.any():
        raise ValueError("at least one weight must be positive")
    values, inverse = np.unique(values[keep], return_inverse=True)
    weights = np.bincount(inverse, weights=weights[keep])
    cumulative = np.cumsum(weights)
    midpoints = 100 * (cumulative - 0.5 * weights) / cumulative[-1]
    return float(np.interp(percentile, midpoints, values))


def quantile_labels(records, n_groups=QUINTILES):
    """Earnings-quantile label (1 to ``n_groups``) for every record.

    Records are ranked by earnings, then marginal rate, then weight, so tied
    records are ordered by their own values rather than by input position.
    A record belongs to group ``q`` when cumulative weight through it lies in
    ``((q - 1) / n, q / n]`` of the total. Every record gets exactly one label.
    """
    order = np.lexsort((records.weight, records.marginal_tax_rate, records.earnings))
    cumulative = np.cumsum(records.weight[order])
    if cumulative[-1] <= 0:
        raise ValueError("total weight must be positive")
    groups = np.ceil(cumulative / cumulative[-1] * n_groups).astype(int)
    labels = np.empty(len(order), dtype=int)
    labels[order] = np.clip(groups, 1, n_groups)
    return labels


def per_dollar_outcomes(tax_rates, elasticity, beliefs_for):
    """Expected outcomes per dollar of informed earnings, by marginal rate.

    ``beliefs_for(tax_rate)`` returns the ``NormalBeliefs`` for that rate.
    A worker with wage one and ``psi = 1 - tax_rate`` has informed earnings
    of exactly one, and every outcome scales with informed earnings, so each
    distinct rate needs one exact evaluation.
    """
    rates = np.asarray(tax_rates, dtype=float)
    if np.any(rates >= 1):
        raise ValueError("per-dollar outcomes require marginal rates below one")
    unique, inverse = np.unique(rates, return_inverse=True)
    table = {name: np.empty(len(unique)) for name in (*OUTCOMES, "second_order")}
    for i, rate in enumerate(unique):
        rate = float(rate)
        beliefs = beliefs_for(rate)
        prefs = QuasilinearIsoelastic(1.0 - rate, elasticity)
        outcome = evaluate_worker(1.0, rate, prefs, beliefs)
        for name in OUTCOMES:
            table[name][i] = getattr(outcome, name)
        # Historical interior approximation with the latent second moment.
        table["second_order"][i] = (
            0.5 * elasticity * beliefs.latent_rmse**2 / (1.0 - rate)
        )
    return {name: values[inverse] for name, values in table.items()}


def _sums(records, per_dollar, mask=None):
    mask = np.ones(len(records.weight), bool) if mask is None else mask
    dollars = records.weight[mask] * records.earnings[mask]
    out = {
        "weighted_workers": float(records.weight[mask].sum()),
        "total_earnings": float(dollars.sum()),
    }
    for name in (*OUTCOMES, "second_order"):
        out[name] = float(dollars @ per_dollar[name][mask])
    return out


def _representative(records, per_dollar, at_mean, name):
    """Population total versus the per-dollar value at weighted means.

    With ``g`` the per-dollar outcome, ``N`` total weight and weighted means
    ``e_bar`` and ``tau_bar``, the identity
    ``population - at_means = rate_dispersion + covariance`` holds exactly,
    where ``rate_dispersion = N e_bar (E[g] - g(tau_bar))`` and
    ``covariance = N Cov(earnings, g)``.
    """
    w, e, g = records.weight, records.earnings, per_dollar[name]
    n = float(w.sum())
    e_bar = float(w @ e) / n
    mean_g = float(w @ g) / n
    mean_eg = float(w @ (e * g)) / n
    return {
        "population": n * mean_eg,
        "at_means": n * e_bar * at_mean,
        "rate_dispersion": n * e_bar * (mean_g - at_mean),
        "covariance": n * (mean_eg - e_bar * mean_g),
    }


def default_beliefs(std_error, mean_error=0.0):
    """Normal errors with perceived rates censored to [0, 1]."""
    return lambda rate: NormalBeliefs(mean_error, std_error)


def subsidy_beliefs(std_error, mean_error=0.0):
    """Sensitivity: no lower perceived-rate bound for anyone, so subsidies fit."""
    return lambda rate: NormalBeliefs(mean_error, std_error, lower_bound=None)


def _main_outcomes(rates, elasticity, beliefs):
    unique, inverse = np.unique(rates, return_inverse=True)
    center = unique + beliefs.mean_error
    limit = 12 * beliefs.std_error
    batch = (center <= limit) & (1 - center <= limit)
    if not hasattr(np, "vecdot"):
        batch[:] = False
    table = {name: np.empty(len(unique)) for name in OUTCOMES}
    if batch.any():
        values = unit_outcomes(unique[batch], elasticity, beliefs)
        for name in OUTCOMES:
            table[name][batch] = values[name]
    if not batch.all():
        values = per_dollar_outcomes(unique[~batch], elasticity, lambda rate: beliefs)
        for name in OUTCOMES:
            table[name][~batch] = values[name]
    table["second_order"] = 0.5 * elasticity * beliefs.latent_rmse**2 / (1 - unique)
    return {name: values[inverse] for name, values in table.items()}


def aggregate(records, elasticity, std_error, mean_error=0.0):
    """Aggregate per-person exact outcomes for one set of assumptions.

    Records with ``0 <= rate < 1`` form the main estimate under the note's
    default belief model. The ``subsidy_inclusive`` variant removes the lower
    perceived-rate bound for every record with a rate below one; this admits
    negative-rate records and also changes beliefs for the main records.
    """
    rates = records.marginal_tax_rate
    in_domain = (rates >= 0) & (rates < 1)
    main = records.subset(in_domain)
    per_dollar = _main_outcomes(
        main.marginal_tax_rate, elasticity, NormalBeliefs(mean_error, std_error)
    )
    below_one = rates < 1
    inclusive = records.subset(below_one)
    inclusive_per_dollar = per_dollar_outcomes(
        inclusive.marginal_tax_rate, elasticity, subsidy_beliefs(std_error, mean_error)
    )
    return (
        main,
        per_dollar,
        _sums(main, per_dollar),
        _sums(inclusive, inclusive_per_dollar),
    )


def belief_scenarios(main, elasticity, std_error, totals):
    """Fixed-RMSE scenarios followed by the two marginal Study 2 corners."""
    bounds = load_replication()["study2"]["interval_bounds"]["author"]
    pairs = [(m, 0.12) for m in (-0.06, -0.03, -0.01, 0.0, 0.03, 0.06)]
    pairs.extend(zip(bounds["bias"], bounds["rmse"], strict=True))
    rows = []
    for mean, rmse in pairs:
        beliefs = beliefs_with_rmse(mean, rmse)
        row = totals
        if mean != 0 or rmse != std_error:
            row = _sums(
                main, _main_outcomes(main.marginal_tax_rate, elasticity, beliefs)
            )
        rows.append(
            {
                "elasticity": elasticity,
                "mean_error": mean,
                "std_error": beliefs.std_error,
                "rmse": rmse,
                **{k: row[k] for k in (*OUTCOMES, "second_order")},
            }
        )
    return rows


def break_even_bias(records, bracket=(-0.12, 0.12)):
    """Bisect exact aggregate loss to one part per trillion of earnings.

    Use the full feasible mean range at fixed RMSE. Near confiscatory
    rates the root can be positive. A population with only zero rates
    breaks even exactly at the lower endpoint.
    """
    rates = records.marginal_tax_rate
    keep = (rates >= 0) & (rates < 1) & (records.weight > 0)
    if not keep.any():
        raise ValueError("no positive-weight records with rates in [0, 1)")
    unique, inverse = np.unique(rates[keep], return_inverse=True)
    dollars = np.bincount(
        inverse, weights=records.weight[keep] * records.earnings[keep]
    )
    tolerance = float(dollars.sum()) * 1e-12

    def loss(mean):
        beliefs = beliefs_with_rmse(mean, 0.12)
        values = _main_outcomes(unique, 0.33, beliefs)
        return float(np.sum(dollars * values["social_loss"]))

    lo, hi = bracket
    left, right = loss(lo), loss(hi)
    if lo >= hi or (left != 0 and right != 0 and (left < 0) == (right < 0)):
        raise ValueError(f"social loss does not change sign in bracket {bracket}")
    mean, residual = (lo, left) if left == 0 else (hi, right)
    for _ in range(64):
        if abs(residual) <= tolerance:
            return {
                "mean_error": mean,
                "elasticity": 0.33,
                "rmse": 0.12,
                "bracket": list(bracket),
                "tolerance": tolerance,
                "social_loss": residual,
            }
        mean = (lo + hi) / 2
        residual = loss(mean)
        if (residual < 0) == (left < 0):
            lo = mean
        else:
            hi = mean
    raise ValueError("break-even social loss did not converge within tolerance")


def national_estimate(records, elasticity=None, std_error=None):
    """Build every aggregate for the committed artifact from person records."""
    illustration = Illustration()
    elasticity = illustration.elasticity if elasticity is None else elasticity
    std_error = illustration.error_rmse if std_error is None else std_error
    zero_weight_records = int(np.sum(records.weight == 0))
    records = records.subset(records.weight > 0)
    rates = records.marginal_tax_rate
    if not np.any((rates >= 0) & (rates < 1)):
        raise ValueError("no positive-weight records with rates in [0, 1)")
    main, per_dollar, totals, inclusive = aggregate(records, elasticity, std_error)

    domain = {}
    for key, mask in (
        ("negative_rate", rates < 0),
        ("in_domain", (rates >= 0) & (rates < 1)),
        ("rate_at_least_one", rates >= 1),
    ):
        domain[key] = {
            "records": int(mask.sum()),
            "weighted_workers": float(records.weight[mask].sum()),
            "total_earnings": float(records.weight[mask] @ records.earnings[mask]),
        }

    labels = quantile_labels(main)
    quintiles = []
    for q in range(1, QUINTILES + 1):
        mask = labels == q
        row = _sums(main, per_dollar, mask)
        # A group is empty only when there are fewer records than groups.
        row.update(
            {
                "quintile": q,
                "records": int(mask.sum()),
                "min_earnings": (
                    float(main.earnings[mask].min()) if mask.any() else None
                ),
                "max_earnings": (
                    float(main.earnings[mask].max()) if mask.any() else None
                ),
                "mean_marginal_rate": (
                    float(main.weight[mask] @ main.marginal_tax_rate[mask])
                    / row["weighted_workers"]
                    if row["weighted_workers"] > 0
                    else None
                ),
            }
        )
        quintiles.append(row)

    bands = []
    for lo, hi in zip(MTR_BAND_EDGES[:-1], MTR_BAND_EDGES[1:]):
        mask = (rates >= lo) & (rates < hi)
        row = {
            "rate_min": None if lo == -np.inf else lo,
            "rate_max_exclusive": None if hi == np.inf else hi,
            "records": int(mask.sum()),
            "weighted_workers": float(records.weight[mask].sum()),
            "total_earnings": float(records.weight[mask] @ records.earnings[mask]),
        }
        if lo >= 0 and hi <= 1:
            sub = (main.marginal_tax_rate >= lo) & (main.marginal_tax_rate < hi)
            row.update(
                {
                    k: v
                    for k, v in _sums(main, per_dollar, sub).items()
                    if k in (*OUTCOMES, "second_order")
                }
            )
        bands.append(row)

    # How much rests on self-employment income, with each person's rate held.
    dollars = main.weight * main.self_employment
    self_employment = {
        "earnings": float(dollars.sum()),
        **{name: float(dollars @ per_dollar[name]) for name in OUTCOMES},
    }

    n = float(main.weight.sum())
    mean_rate = float(main.weight @ main.marginal_tax_rate) / n
    at_mean = per_dollar_outcomes([mean_rate], elasticity, default_beliefs(std_error))
    representative = {
        "mean_earnings": float(main.weight @ main.earnings) / n,
        "mean_marginal_rate": mean_rate,
        "weighted_workers": n,
        "second_order": _representative(
            main, per_dollar, float(at_mean["second_order"][0]), "second_order"
        ),
        "social_loss": _representative(
            main, per_dollar, float(at_mean["social_loss"][0]), "social_loss"
        ),
    }

    sensitivity = []
    for eps in SENSITIVITY_ELASTICITIES:
        for sd in SENSITIVITY_STD_ERRORS:
            if (eps, sd) == (elasticity, std_error):
                row = totals
            else:
                row = _sums(
                    main,
                    _main_outcomes(main.marginal_tax_rate, eps, NormalBeliefs(0, sd)),
                )
            sensitivity.append(
                {
                    "elasticity": eps,
                    "std_error": sd,
                    **{k: row[k] for k in (*OUTCOMES, "second_order")},
                }
            )

    return {
        "assumptions": {
            "elasticity": elasticity,
            "latent_error_mean": 0.0,
            "latent_error_std": std_error,
            "perception_bounds": [0.0, 1.0],
            "fiscal_closure": (
                "revenue changes rebated lump sum; private utility and revenue "
                "valued equally"
            ),
            "budget": (
                "locally linear with slope one minus each person's PolicyEngine "
                "marginal tax rate; observed earnings (employment plus positive "
                "self-employment income) are informed earnings"
            ),
            "population": (
                f"people aged {MIN_AGE}-{MAX_AGE} with positive earnings "
                "(employment plus positive self-employment income)"
            ),
            "status": (
                "conditional on assumed elasticity and error distribution; not an "
                "identified welfare estimate"
            ),
        },
        "zero_weight_records": zero_weight_records,
        "domain": domain,
        "totals": totals,
        "subsidy_inclusive": inclusive,
        "quintiles": quintiles,
        "mtr_bands": bands,
        "mtr_percentiles": {
            "in_domain": {
                f"p{p}": weighted_percentile(main.marginal_tax_rate, main.weight, p)
                for p in PERCENTILES
            },
            "all_records": {
                f"p{p}": weighted_percentile(rates, records.weight, p)
                for p in PERCENTILES
            },
        },
        "representative_worker": representative,
        "self_employment": self_employment,
        "sensitivity": sensitivity,
        "belief_scenarios": belief_scenarios(main, elasticity, std_error, totals),
        "break_even_bias": break_even_bias(main),
    }


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_sha256(artifact):
    """Hash of everything except the hash field itself."""
    body = {k: v for k, v in artifact.items() if k != "artifact_sha256"}
    return hashlib.sha256(_canonical(body).encode()).hexdigest()


RAW_VARIABLES = (
    "employment_income",
    "self_employment_income",
    "sstb_self_employment_income",
    "marginal_tax_rate",
    "person_weight",
    "age",
    "adult_earnings_index",
    "marginal_tax_rate_computed",
)
# Read once for everyone, then compared with every part's own calculation.
NATIONAL_VARIABLES = tuple(
    name
    for name in RAW_VARIABLES
    if name not in ("marginal_tax_rate", "marginal_tax_rate_computed")
)
# Raise this when a change here could change the extracted arrays; stored parts
# and caches from another version are then not reused.
EXTRACTION_VERSION = 2
HOUSEHOLDS_PER_PART = 5_000
# A part's memory grows with its households and with the adults raised in each.
RAISES_PER_PART = 3 * HOUSEHOLDS_PER_PART


def total_earnings(raw):
    """Employment plus positive self-employment income.

    PolicyEngine splits the marginal-rate perturbation across these in
    proportion to their positive amounts, so the rate is a slope with
    respect to this total.
    """
    return (
        raw["employment_income"]
        + np.maximum(0.0, raw["self_employment_income"])
        + np.maximum(0.0, raw["sstb_self_employment_income"])
    )


def eligible_earners(raw):
    """People of working age with positive total earnings."""
    return (raw["age"] >= MIN_AGE) & (raw["age"] <= MAX_AGE) & (total_earnings(raw) > 0)


def plan_parts(
    household,
    adult_rank,
    eligible,
    size=HOUSEHOLDS_PER_PART,
    raises=RAISES_PER_PART,
):
    """Split the households with an eligible earner into closed parts.

    PolicyEngine finds a marginal rate by raising one adult's earnings in
    every household and re-simulating, once per adult rank. Households are
    independent, so each part can stop at the highest rank that its own
    eligible earners hold. Sorting households by that rank keeps the few that
    need many re-simulations together. A part holds at most ``size``
    households, and fewer when households times rank would pass ``raises``.

    Returns ``(household ids, highest rank)`` for each part. Every household
    with an eligible earner is in exactly one part.
    """
    if size < 1:
        raise ValueError("a part needs at least one household")
    ids, inverse = np.unique(np.asarray(household)[eligible], return_inverse=True)
    needed = np.zeros(len(ids), dtype=int)
    np.maximum.at(needed, inverse, np.asarray(adult_rank)[eligible].astype(int))
    if np.any(needed < 1):
        raise ValueError("every eligible earner needs an adult earnings rank")
    order = np.lexsort((ids, needed))
    parts = []
    start = 0
    while start < len(order):
        chunk = order[start : start + size]
        within = np.arange(1, len(chunk) + 1) * needed[chunk] <= raises
        # A household that needs more than the limit alone still gets a part.
        chunk = chunk[: max(1, int(within.sum()))]
        parts.append((ids[chunk], int(needed[chunk[-1]])))
        start += len(chunk)
    return parts


def combine_parts(national, parts):
    """Put each part's marginal rates back into national person order.

    ``national`` and every part map variable names to person arrays, with
    ``person_id``. The parts' inputs, weights and adult ranks must equal the
    national calculation exactly, which shows that dividing the population
    changed nothing they depend on. People outside every part keep a rate of
    zero and ``marginal_tax_rate_computed`` false. Every eligible earner must
    have a computed rate, which may itself be zero.
    """
    household = national["household_id"]
    order = np.argsort(national["person_id"], kind="stable")
    sorted_ids = national["person_id"][order]
    if np.any(sorted_ids[1:] == sorted_ids[:-1]):
        raise ValueError("national person ids are not unique")
    raw = {name: national[name].copy() for name in NATIONAL_VARIABLES}
    rate = np.zeros(len(order))
    computed = np.zeros(len(order))
    seen = np.zeros(len(order), dtype=bool)
    for part in parts:
        for name in RAW_VARIABLES:
            if np.shape(part[name]) != np.shape(part["person_id"]):
                raise ValueError(f"{name} does not hold one value per person")
        found = np.searchsorted(sorted_ids, part["person_id"])
        if np.any(found == len(order)) or np.any(
            sorted_ids[found] != part["person_id"]
        ):
            raise ValueError("a part holds a person the national file does not")
        rows = order[found]
        if len(np.unique(rows)) != len(rows) or seen[rows].any():
            raise ValueError("a person is in more than one part")
        seen[rows] = True
        if np.isin(household, household[rows]).sum() != len(rows):
            raise ValueError("a part holds only some members of a household")
        for name in NATIONAL_VARIABLES:
            if not np.array_equal(raw[name][rows], part[name]):
                raise ValueError(f"{name} differs between a part and the nation")
        rate[rows] = part["marginal_tax_rate"]
        computed[rows] = part["marginal_tax_rate_computed"]
    if np.any(eligible_earners(raw) & ~seen):
        raise ValueError("an eligible earner is in no part")
    if np.any(eligible_earners(raw) & ~(computed > 0)):
        raise ValueError("an eligible earner has no computed marginal rate")
    return {**raw, "marginal_tax_rate": rate, "marginal_tax_rate_computed": computed}


def _microsimulation(year, households=None):
    """The managed microsimulation, for everyone or a closed set of households.

    The dataset is already in ``year``'s terms, so no later year is projected.
    """
    import policyengine as pe
    from policyengine.core.scoping_strategy import RowFilterStrategy

    options = {"dataset_end_year": year}
    if households is not None:
        options["scoping_strategy"] = RowFilterStrategy(
            variable_name="household_id",
            variable_value=[int(i) for i in households],
        )
    return pe.us.managed_microsimulation(**options)


def _person_values(sim, names, year):
    out = {
        name: np.asarray(sim.calculate(name, year).values, dtype=float)
        for name in names
    }
    out["person_id"] = np.asarray(sim.calculate("person_id", year).values).astype(int)
    return out


def _simulate_nation(year):
    """Everything but marginal rates, for everyone, with the data bundle."""
    from policyengine_us.tools.calculate_chunked import _household_positions

    sim = _microsimulation(year)
    # PolicyEngine's own conditions for calculating households separately: no
    # unit and no Medicaid claiming link may join two households.
    for tables in sim.dataset.datasets.values():
        _household_positions(tables)
    national = _person_values(sim, NATIONAL_VARIABLES, year)
    national["household_id"] = np.asarray(
        sim.calculate("household_id", year, map_to="person").values
    ).astype(int)
    settings = sim.tax_benefit_system.parameters(year).simulation
    bundle = json.loads(json.dumps(sim.policyengine_bundle, default=str))
    bundle["marginal_tax_rate_settings"] = {
        "default_adults": int(settings.marginal_tax_rate_adults),
        "delta": float(settings.marginal_tax_rate_delta),
    }
    return national, bundle


def marginal_rates(sim, year, adults):
    """Person values with rates for the ``adults`` highest earners per household.

    ``sim`` holds a closed set of households and has calculated nothing yet.
    PolicyEngine's guard for such sets stops the calculation if any formula
    reads a total or ranking across households, in a re-simulation too.
    """
    from policyengine_us.tools.calculate_chunked import _guard

    period = f"{year}-01-01.{year}-12-31"
    sim.apply_reform({"simulation.marginal_tax_rate_adults": {period: adults}})
    _guard(sim)
    # Finished re-simulations are reference cycles, freed only by a full
    # collection. Python delays those while the model's own objects dominate,
    # so set these aside.
    gc.collect()
    gc.freeze()
    return _person_values(sim, RAW_VARIABLES, year)


def _simulate_part(year, households, adults):
    sim = _microsimulation(year, households)
    if len(sim.calculate("marital_unit_id", year)) == 1:
        # SSI can then read a different spouse than in the full population.
        raise ValueError("a part needs more than one marital unit")
    part = marginal_rates(sim, year, adults)
    unit = 2**20 if sys.platform == "darwin" else 2**10
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit
    print(f"peak resident memory {peak:,.0f} MB", file=sys.stderr, flush=True)
    return part


def _part_path(directory, provenance, bundle, year, households, adults):
    """Name a stored part after everything that determines its contents."""
    key = {
        "adults": adults,
        "bundle_manifest_sha256": provenance["bundle_manifest_sha256"],
        "extraction_version": EXTRACTION_VERSION,
        "dataset_sha256": bundle["runtime_dataset_sha256"],
        "households_sha256": hashlib.sha256(
            np.asarray(households, dtype="<i8").tobytes()
        ).hexdigest(),
        "package_versions": provenance["package_versions"],
        "variables": list(RAW_VARIABLES),
        "year": year,
    }
    digest = hashlib.sha256(_canonical(key).encode()).hexdigest()
    return Path(directory) / f"part-{digest[:24]}.npz"


def _in_new_process(function, *args):
    """Run one simulation in its own process, which gives all its memory back."""
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
        return pool.submit(function, *args).result()


def _simulate(year, provenance, parts_directory=None, size=HOUSEHOLDS_PER_PART):
    """Raw person variables with a marginal rate for every eligible earner.

    With ``parts_directory``, finished parts are kept there and reused, so an
    interrupted run goes on from where it stopped.
    """
    national, bundle = _in_new_process(_simulate_nation, year)
    plan = plan_parts(
        national["household_id"],
        national["adult_earnings_index"],
        eligible_earners(national),
        size,
    )
    parts = []
    # The parts with the most re-simulations need the most memory: go first.
    for number, (households, adults) in enumerate(reversed(plan), 1):
        path = None
        if parts_directory is not None:
            path = _part_path(
                parts_directory, provenance, bundle, year, households, adults
            )
        if path is not None and path.exists():
            with np.load(path) as data:
                parts.append({name: data[name] for name in data.files})
        else:
            part = _in_new_process(_simulate_part, year, households, adults)
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                partial = path.with_suffix(".partial.npz")
                np.savez_compressed(partial, **part)
                partial.replace(path)
            parts.append(part)
        print(
            f"part {number}/{len(plan)}: {len(households):,} households, "
            f"{adults} adult(s) each",
            file=sys.stderr,
            flush=True,
        )
    bundle["marginal_tax_rate_settings"]["adults"] = max(a for _, a in plan)
    bundle["household_parts"] = {
        "households_per_part": size,
        "parts": len(plan),
        "households": sum(len(h) for h, _ in plan),
        "adults_by_part": [a for _, a in plan],
    }
    return combine_parts(national, parts), bundle


def _cache_identity(year, provenance):
    """What a stored extraction must match to stand in for a new one."""
    return {
        "extraction_version": EXTRACTION_VERSION,
        "year": year,
        "variables": list(RAW_VARIABLES),
        "package_versions": provenance["package_versions"],
        "bundle_manifest_sha256": provenance["bundle_manifest_sha256"],
    }


def _read_cache(cache, year, provenance):
    bundle = json.loads(Path(f"{cache}.bundle.json").read_text())
    stored = bundle.get("cache", {})
    for name, value in _cache_identity(year, provenance).items():
        if stored.get(name) != value:
            raise ValueError(f"{cache} has {name} {stored.get(name)}, not {value}")
    with np.load(cache) as data:
        raw = {name: np.asarray(data[name], dtype=float) for name in RAW_VARIABLES}
    if _arrays_sha256(raw) != stored["raw_sha256"]:
        raise ValueError(f"{cache} does not hold the arrays its record describes")
    return raw, bundle


def extract_person_records(year=YEAR, cache=None):
    """Run the managed PolicyEngine-US microsimulation for one year.

    Returns ``(records, provenance)``. Requires the ``policyengine`` extra.
    ``cache`` names a local ``.npz`` of the raw person variables (with a
    ``.bundle.json`` sidecar) that is reused when present and written when
    absent, so rebuilding aggregates need not rerun the simulation. A cache
    from other package versions, another bundle or another extraction version
    is refused. Keep it outside the repository: it is microdata.
    """
    from taxuncertainty.analysis.policyengine_budgets import _installed_provenance

    provenance = _installed_provenance()
    cache = None if cache is None else Path(cache)
    if cache is not None and cache.exists():
        raw, bundle = _read_cache(cache, year, provenance)
    else:
        raw, bundle = _simulate(
            year, provenance, None if cache is None else Path(f"{cache}.parts")
        )
        bundle["cache"] = {
            **_cache_identity(year, provenance),
            "extracted_at_utc": datetime.now(timezone.utc).isoformat(),
            "raw_sha256": _arrays_sha256({name: raw[name] for name in RAW_VARIABLES}),
        }
        if cache is not None:
            np.savez_compressed(cache, **raw)
            Path(f"{cache}.bundle.json").write_text(json.dumps(bundle, indent=1))
    earnings = total_earnings(raw)
    eligible = eligible_earners(raw)
    computed = raw["marginal_tax_rate_computed"] > 0
    keep = eligible & computed
    skipped = eligible & ~computed
    if skipped.any():
        raise ValueError(f"{skipped.sum()} eligible earners have no computed rate")
    weight = raw["person_weight"]
    net_self_employment = (
        raw["self_employment_income"] + raw["sstb_self_employment_income"]
    )
    records = PersonRecords(
        earnings[keep],
        raw["marginal_tax_rate"][keep],
        weight[keep],
        (earnings - raw["employment_income"])[keep],
    )
    provenance.update(
        {
            "source": "policyengine.us.managed_microsimulation()",
            "population_dataset_used": True,
            "dataset_bundle": bundle,
            "year": year,
            "variables": {
                "earnings": (
                    "employment_income + max(0, self_employment_income) + "
                    "max(0, sstb_self_employment_income)"
                ),
                "marginal_tax_rate": "marginal_tax_rate (unclipped)",
                "weight": "person_weight",
                "filter": f"age {MIN_AGE}-{MAX_AGE} and earnings > 0",
                "rate_computed": (
                    "marginal_tax_rate_computed; PolicyEngine sets "
                    "marginal_tax_rate to zero for other people"
                ),
            },
            "person_records_total": int(len(keep)),
            "person_records_eligible": int(eligible.sum()),
            "person_records_used": int(keep.sum()),
            "rate_not_computed": {
                "records": int(skipped.sum()),
                "weighted_workers": float(weight[skipped].sum()),
                "total_earnings": float(weight[skipped] @ earnings[skipped]),
            },
            # Net of losses and for everyone, to compare with tax statistics.
            "net_self_employment_income": float(weight @ net_self_employment),
            "records_sha256": records.digest(),
            "microdata_extracted_at_utc": bundle["cache"]["extracted_at_utc"],
        }
    )
    return records, provenance


def build_artifact(records, provenance):
    artifact = {
        "schema_version": SCHEMA_VERSION,
        "status": (
            "conditional national aggregation of the illustrative model; "
            "not an identified welfare estimate"
        ),
        "provenance": provenance,
        **national_estimate(records),
    }
    artifact = json.loads(_canonical(artifact))
    artifact["artifact_sha256"] = content_sha256(artifact)
    return artifact


def national_dataset(provenance):
    """The dataset identity and rate settings recorded with the simulation."""
    bundle = provenance["dataset_bundle"]
    return {
        "name": bundle["runtime_dataset"],
        "uri": bundle["runtime_dataset_uri"],
        "sha256": bundle["runtime_dataset_sha256"],
        "build_id": bundle["certified_data_build_id"],
        "marginal_tax_rate_settings": bundle["marginal_tax_rate_settings"],
    }


def load_national_estimate(path=ARTIFACT_PATH):
    """Load the committed aggregate artifact, failing closed on tampering."""
    artifact = json.loads(Path(path).read_text())

    def require(condition, message):
        if not condition:
            raise ValueError(f"Invalid national estimate: {message}")

    require(artifact.get("schema_version") == SCHEMA_VERSION, "schema version")
    require(artifact.get("artifact_sha256") == content_sha256(artifact), "hash")
    provenance = artifact["provenance"]
    require(provenance.get("population_dataset_used") is True, "dataset flag")
    require(len(provenance.get("records_sha256", "")) == 64, "records hash")
    require(
        provenance["person_records_eligible"]
        == provenance["person_records_used"]
        + provenance["rate_not_computed"]["records"],
        "record counts",
    )
    manifest = provenance["bundle_manifest"]
    versions = provenance["package_versions"]
    require(
        versions["policyengine"] == manifest["policyengine_version"],
        "policyengine version",
    )
    require(
        versions["policyengine-us"]
        == manifest["data_releases"]["us"]["model_package"]["version"],
        "country model version",
    )
    certified = manifest["data_releases"]["us"]["certified_data_artifact"]
    dataset = national_dataset(provenance)
    require(dataset["sha256"] == certified["sha256"], "dataset not certified")
    return artifact


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=ARTIFACT_PATH)
    parser.add_argument("--year", type=int, default=YEAR)
    parser.add_argument(
        "--records-cache",
        type=Path,
        help="local .npz of raw person variables to reuse or create",
    )
    args = parser.parse_args(argv)
    records, provenance = extract_person_records(args.year, args.records_cache)
    artifact = build_artifact(records, provenance)
    args.output.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n")
    print(f"Wrote {args.output} ({provenance['person_records_used']:,} records)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
