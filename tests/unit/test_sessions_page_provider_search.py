"""The search box above a session's providers (sessions.html).

A session made from a NAP holds hundreds of providers, titled by a long name while
the documentation and the logs give the id (TDG83582). Each title line shows both,
and the box keeps the cards whose name or id holds every word typed. The page's
functions run in Node on a small fake form. Skipped where Node is not installed
(CI runners have it).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "app" / "templates" / "admin" / "sessions.html"

_START = "// ── Find a provider"
_END = "// ── end find a provider"

PROVIDERS = [
    ("TDG83582", "Réseau SNCF TGV, Intercités et TER"),
    ("TDG67595", "SNCF Transilien"),
    ("TDG80001", "Réseau urbain de Saint-Étienne"),
    ("CHGTFS", "Switzerland: national timetable, all modes (GTFS)"),
]

_FORM = """
const card = ([id, label]) => {
  const fields = {'.prov-id': {value: id}, '.prov-label': {value: label}};
  return {hidden: false, open: false, id, querySelector: sel => fields[sel] || null};
};
const cards = %(providers)s.map(card);
const search = {value: ''};
const count = {textContent: ''};
const toolbar = {hidden: true, querySelector: sel => (sel.includes('search') ? search : count)};
const form = {
  querySelector: sel => (sel.includes('toolbar') ? toolbar : cards[0] || null),
  querySelectorAll: () => cards,
};
const find = text => {
  search.value = text;
  filterProviderCards(form);
  return [cards.filter(c => !c.hidden).map(c => c.id), count.textContent];
};
"""


def _page() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _run(steps: str, providers: list[tuple[str, str]] | None = None) -> Any:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    page = _page()
    escape = page[page.index("function escHTML(") :]
    script = (
        escape[: escape.index("\n}\n") + 3]
        + page[page.index(_START) : page.index(_END)]
        + _FORM % {"providers": json.dumps(PROVIDERS if providers is None else providers)}
        + f"\nconsole.log(JSON.stringify((() => {{ {steps} }})()));\n"
    )
    done = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("TDG83582", ["TDG83582"]),
        ("83582", ["TDG83582"]),
        ("tdg83582 ", ["TDG83582"]),
        ("reseau sncf", ["TDG83582"]),  # no accent, any case
        ("sncf", ["TDG83582", "TDG67595"]),
        ("ter SNCF", ["TDG83582"]),  # any order
        ("saint etienne", ["TDG80001"]),  # a hyphen is a space
        ("Saint-Étienne", ["TDG80001"]),
        ("nothing like it", []),
    ],
)
def test_a_provider_is_found_by_any_part_of_its_name_or_id(typed: str, found: list[str]) -> None:
    assert _run(f"return find({json.dumps(typed)});") == [found, f"{len(found)} of 4 providers"]


def test_an_empty_search_shows_every_provider_again() -> None:
    everyone = [pid for pid, _ in PROVIDERS]
    assert _run("find('sncf'); return find('  ');") == [everyone, "4 providers"]


def test_a_card_just_added_stays_in_view() -> None:
    assert _run("return find('sncf');", [*PROVIDERS, ("", "")])[0] == ["TDG83582", "TDG67595", ""]


def test_the_toolbar_follows_the_list_and_keeps_the_search() -> None:
    steps = "search.value = 'transilien'; syncProvidersToolbar(form); return [toolbar.hidden, count.textContent];"
    assert _run(steps) == [False, "1 of 4 providers"]
    assert _run(steps, []) == [True, "0 of 0 providers"]


def test_the_title_line_shows_the_id_beside_the_name_as_text() -> None:
    steps = """return [providerTitleHTML('SNCF Transilien', 'TDG67595', 'FR'),
      providerTitleHTML('', 'SNCF', null), providerTitleHTML('', '', ''),
      providerTitleHTML('<img src=x>', 'A<B', '')];"""
    assert _run(steps) == [
        "SNCF Transilien — FR <code>TDG67595</code>",
        "SNCF",
        "(unnamed)",
        "&lt;img src=x&gt; <code>A&lt;B</code>",
    ]


def test_a_refused_field_brings_its_card_back_into_view() -> None:
    steps = """find('transilien');
      revealProviderCard(form, {closest: () => cards[0]});
      revealProviderCard(form, {closest: () => null});
      return [cards[0].hidden, cards[0].open, cards[2].hidden];"""
    assert _run(steps) == [False, True, True]


def test_the_search_is_no_part_of_the_saved_configuration() -> None:
    page = _page()
    box = re.search(r"<input[^>]*data-role=\"providers-search\"[^>]*>", page)
    assert box is not None
    assert " name=" not in box.group(0)
    assert "if (e.key === 'Enter') e.preventDefault();" in page  # Enter would save the config
    # Save config reads every card, hidden or not.
    assert "for (const card of form.querySelectorAll('.provider-card')) {" in page
