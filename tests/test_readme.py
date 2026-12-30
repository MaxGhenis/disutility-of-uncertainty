"""The README quotes the national aggregate; keep it tied to the artifact."""

import json
import re
from importlib.resources import files
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"


def _national():
    text = files("taxuncertainty.data").joinpath("national_estimate.json").read_text()
    return json.loads(text)


def test_readme_national_figures_match_the_committed_aggregate():
    national = _national()
    totals = national["totals"]
    versions = national["provenance"]["package_versions"]
    match = re.search(
        r"to (\d+) million workers.*?social loss of about \$(\d+) billion a year, "
        r"of which \$(\d+) billion is private regret \(.*?policyengine ([\d.]+) and "
        r"policyengine-us ([\d.]+);",
        README.read_text(),
    )
    assert match, "README no longer states the national aggregate in the tested form"
    workers, social, private, wrapper, country = match.groups()
    assert int(workers) == round(totals["weighted_workers"] / 1e6)
    assert int(social) == round(totals["social_loss"] / 1e9)
    assert int(private) == round(totals["private_regret"] / 1e9)
    assert wrapper == versions["policyengine"]
    assert country == versions["policyengine-us"]
