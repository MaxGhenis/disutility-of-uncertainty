"""Opt-in: the real model gives made-up households the same rates in any part.

These tests read no population data. Run them with ``make test-policyengine``.
"""

import numpy as np
import pandas as pd
import pytest

from taxuncertainty.analysis import national

pytestmark = pytest.mark.policyengine
YEAR = 2024

# State, then (age, wages, self-employment, specified-service, tax unit).
HOUSEHOLDS = (
    # Earnings low enough for cash assistance, which depends on each dollar.
    ("OH", (30, 6e3, 0, 0, 0), (4, 0, 0, 0, 0), (8, 0, 0, 0, 0)),
    # Three single earners: the third gets no rate by default.
    ("TX", (28, 9e4, 0, 0, 0), (29, 6e4, 0, 0, 1), (31, 3e4, 0, 0, 2)),
    # Four earners, two of them tied, and one with a business.
    (
        "CA",
        (45, 4e4, 0, 0, 0),
        (44, 4e4, 0, 0, 0),
        (22, 1.5e4, 0, 0, 1),
        (63, 0, 1.2e4, 0, 2),
    ),
    # A business loss beside wages, and a retired partner.
    ("NY", (64, 2e4, -5e3, 0, 0), (70, 0, 0, 0, 0)),
    # A dependent who works, and one who is too young to count.
    ("PA", (50, 0, 0, 8e4, 0), (19, 9e3, 0, 0, 0), (16, 3e3, 0, 0, 0)),
    ("WA", (25, 2.5e4, 0, 0, 0)),
)


def dataset(households=HOUSEHOLDS, raised=None):
    """Native tables for some households; ``raised`` earns $1,000 more."""
    from policyengine_us.data import USSingleYearDataset

    people = []
    for state, *members in households:
        number = HOUSEHOLDS.index((state, *members)) + 1
        for position, (age, wages, business, service, unit) in enumerate(members):
            person = number * 10 + position
            own = age >= 18 and not (state == "PA" and position)
            people.append(
                {
                    "person_id": person,
                    "person_household_id": number,
                    "person_tax_unit_id": number * 10 + unit,
                    "person_spm_unit_id": number,
                    "person_family_id": number,
                    "person_marital_unit_id": (
                        number * 10 if own and unit == 0 else person
                    ),
                    "age": age,
                    "employment_income": wages + 1e3 * (person == raised),
                    "self_employment_income": business,
                    "sstb_self_employment_income": service,
                    "is_tax_unit_dependent": not own,
                    "state": state,
                }
            )
    person = pd.DataFrame(people)
    tables = {
        entity: pd.DataFrame({f"{entity}_id": np.unique(person[f"person_{entity}_id"])})
        for entity in ("tax_unit", "spm_unit", "family", "marital_unit")
    }
    states = person.drop_duplicates("person_household_id")
    household = pd.DataFrame(
        {
            "household_id": states["person_household_id"].to_numpy(),
            "household_weight": 1.0,
            "state_code_str": states["state"].to_numpy(),
        }
    )
    return USSingleYearDataset(
        person=person.drop(columns="state"),
        household=household,
        time_period=YEAR,
        **tables,
    )


def simulation(*args, end_year=YEAR, **kwargs):
    from policyengine.core.spm import SPMSelection
    from policyengine_us import Microsimulation

    return Microsimulation(
        dataset=dataset(*args, **kwargs),
        dataset_end_year=end_year,
        spm=SPMSelection(geography_kind="national"),
    )


@pytest.fixture(scope="module")
def whole():
    return national.marginal_rates(simulation(), YEAR, 4)


def test_a_household_has_the_same_rates_in_any_part(whole):
    for chosen, adults in ((slice(0, 2), 3), (slice(2, 6), 4)):
        part = national.marginal_rates(simulation(HOUSEHOLDS[chosen]), YEAR, adults)
        rows = np.searchsorted(whole["person_id"], part["person_id"])
        for name in national.RAW_VARIABLES:
            assert np.array_equal(part[name], whole[name][rows]), name


def test_every_eligible_earner_has_a_computed_rate(whole):
    eligible = national.eligible_earners(whole)
    assert eligible.sum() == 11
    assert np.all(whole["marginal_tax_rate_computed"][eligible] == 1)
    assert whole["adult_earnings_index"][eligible].max() == 4


@pytest.mark.parametrize("person", [10, 22])
def test_a_rate_matches_calculating_the_raised_household_afresh(whole, person):
    """Person 10 receives cash assistance; person 22 is a third earner."""
    number = person // 10 - 1
    net = [
        simulation(HOUSEHOLDS[number : number + 1], raised=raised)
        .calculate("household_net_income", YEAR)
        .values[0]
        for raised in (None, person)
    ]
    rate = whole["marginal_tax_rate"][whole["person_id"] == person][0]
    assert rate == pytest.approx(1 - (net[1] - net[0]) / 1e3, abs=1e-4)


def test_projecting_later_years_changes_nothing(whole):
    """The extraction stores only its own year."""
    later = simulation(end_year=YEAR + 2).calculate("household_net_income", YEAR)
    alone = simulation().calculate("household_net_income", YEAR)
    assert np.array_equal(later.values, alone.values)
