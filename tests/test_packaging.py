"""The installed distribution must carry its published result resources."""

import json
import re
from importlib.resources import files
from pathlib import Path


def test_published_data_resources_are_readable():
    resources = files("taxuncertainty.data")
    assert isinstance(json.loads(resources.joinpath("results.json").read_text()), dict)
    assert resources.joinpath("parameters.yaml").read_text().strip()


def test_national_estimate_resource_validates():
    from taxuncertainty.analysis.national import load_national_estimate

    resource = files("taxuncertainty.data").joinpath("national_estimate.json")
    assert load_national_estimate(resource)["schema_version"] == 1


def test_every_policyengine_result_uses_the_pinned_version():
    """The extra, both stored results and the paper's citation move together."""
    from taxuncertainty.analysis.national import load_national_estimate
    from taxuncertainty.analysis.policyengine_budgets import load_household_budget

    root = Path(__file__).parents[1]
    pin = re.search(
        r'"policyengine\[us\]==([\d.]+)"', (root / "pyproject.toml").read_text()
    ).group(1)
    data = root / "src/taxuncertainty/data"
    household = load_household_budget(data / "household_budget.json").provenance
    nation = load_national_estimate(data / "national_estimate.json")["provenance"]
    names = ("policyengine", "policyengine-us", "policyengine-core")
    versions = {name: household["package_versions"][name] for name in names}
    assert versions["policyengine"] == pin
    assert {name: nation["package_versions"][name] for name in names} == versions
    entry = (root / "paper/references.bib").read_text().split("@misc{policyengine2026")
    citation = entry[1].split("\n}")[0]
    assert f"version={{{pin}}}" in citation and f"/{pin}/" in citation
    for name in names[1:]:
        assert f"{name} {versions[name]}" in citation
