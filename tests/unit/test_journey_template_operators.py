"""The operators of a search, on the search page: the line above the results and
the chips of a trip card. Told apart by operator name, never by feed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "app" / "templates" / "journey.html"


def _leg(feed: str | None, operator: str | None, mode: str = "BUS") -> dict:
    return {"mode": mode, "feed_id": feed, "agency_name": operator}


@pytest.fixture(scope="module")
def script() -> str:
    """The page's own code for the operators, and what it calls."""
    text = TEMPLATE.read_text(encoding="utf-8")
    functions = []
    for name in ("_operatorsOf", "_operatorChip", "operatorsForTrip", "_operatorSummaryHtml"):
        match = re.search(rf"^function {name}\(.*?^}}$", text, re.S | re.M)
        assert match, f"{name} not found in journey.html"
        functions.append(match.group(0))
    escape = re.search(r"^function escHTML\(.*}$", text, re.M)
    assert escape
    return "\n".join([*functions, escape.group(0)])


def _run(script: str, expression: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    program = f"{script}\nprocess.stdout.write(JSON.stringify({expression}));"
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=False, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _summary(script: str, *trips: list[dict]) -> str:
    return _run(
        script, f"_operatorSummaryHtml({json.dumps([{'best': {'legs': t}} for t in trips])})"
    )


def _card(script: str, legs: list[dict] | None) -> str:
    return _run(script, f"operatorsForTrip({json.dumps(legs)})")


def _text(html: str) -> list[str]:
    """What each chip shows, the multiplication sign of a count as an x."""
    chips = re.findall(
        r'<span class="op-badge".*?>(.*?)</span>(?= <span class="op-|</div>|$)', html
    )
    return [re.sub(r"<[^>]+>", "", chip).replace("\u00d7", "x") for chip in chips]


def test_a_national_feed_shows_each_of_its_operators(script: str) -> None:
    legs = [
        _leg("degtfs", "DB Fernverkehr AG", "HIGHSPEED_RAIL"),
        _leg("degtfs", "S-Bahn Berlin GmbH", "SUBURBAN"),
        _leg("degtfs", "Berliner Verkehrsbetriebe", "SUBWAY"),
    ]
    names = ["DB Fernverkehr AG", "S-Bahn Berlin GmbH", "Berliner Verkehrsbetriebe"]
    assert _text(_card(script, legs)) == names
    assert _text(_summary(script, legs)) == [f"{name} x1" for name in names]


def test_an_operator_two_feeds_give_is_one_chip(script: str) -> None:
    html = _summary(script, [_leg("tdg83634", "STAN Nancy")], [_leg("tdg83710", "Stan Nancy ")])
    assert _text(html) == ["STAN Nancy x2"]
    assert 'title="feed_id: tdg83634, tdg83710"' in html


def test_the_line_counts_legs_and_starts_with_the_most_frequent(script: str) -> None:
    first = [_leg("chgtfs", "SBB"), _leg(None, None, "WALK"), _leg("tdg83582", "SNCF")]
    second = [_leg("tdg83582", "SNCF"), _leg("chgtfs", "BERNMOBIL")]
    assert _text(_summary(script, first, second)) == ["SNCF x2", "SBB x1", "BERNMOBIL x1"]


@pytest.mark.parametrize("unnamed", [None, "", "  "])
def test_a_leg_without_an_operator_name_shows_its_feed(script: str, unnamed: str | None) -> None:
    assert _text(_card(script, [_leg("tdg81026", unnamed)])) == ["tdg81026"]


def test_a_leg_with_neither_is_still_counted(script: str) -> None:
    assert _text(_card(script, [_leg(None, None)])) == ["?"]


@pytest.mark.parametrize("legs", [None, [], [_leg(None, None, "WALK")]])
def test_no_vehicle_no_chip(script: str, legs: list[dict] | None) -> None:
    assert _card(script, legs) == ""
    assert _summary(script, legs or []) == ""


def test_names_and_feeds_are_escaped(script: str) -> None:
    html = _summary(script, [_leg('a"><b>', "<img src=x> & Co")])
    assert "<img" not in html
    assert "<b>" not in html
    assert "&lt;img src=x&gt; &amp; Co" in html


def test_the_results_use_the_summary() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "const opSummary = _operatorSummaryHtml(payload.trips);" in text
