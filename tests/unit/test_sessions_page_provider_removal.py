"""The remove button of a provider card asks before it removes the provider (sessions.html).

The owner clicked it by mistake on the SNCF card, beside Refresh, and the provider
was gone with its settings. The page's functions run in Node on a small fake form.
Skipped where Node is not installed (CI runners have it).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "app" / "templates" / "admin" / "sessions.html"

_START = "// ── Remove a provider"
_END = "// ── end remove a provider"

_FORM = """
const asked = [];
let answer = true;
const confirm = question => { asked.push(question); return answer; };
let synced = 0;
const syncProvidersToolbar = () => { synced += 1; };
const savedProviderIds = sid => new Set(sid === 'zz' ? ['TDG83582', 'SNCF'] : []);
const makeCard = (id, label, dirty) => {
  const fields = {'.prov-id': {value: id}, '.prov-label': {value: label}};
  const card = {dataset: dirty ? {dirty: '1'} : {}, removed: false, querySelector: sel => fields[sel] || null};
  card.remove = () => { card.removed = true; };
  return card;
};
const click = card => { removeProviderCard({dataset: {sid: 'zz'}}, card); return [card.removed, asked.length, synced]; };
"""


def _page() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _run(steps: str) -> Any:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    page = _page()
    block = page[page.index(_START) : page.index(_END)]
    script = f"{_FORM}{block}\nconsole.log(JSON.stringify((() => {{ {steps} }})()));\n"
    done = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_provider_stays_when_the_question_is_refused() -> None:
    steps = "answer = false; return click(makeCard('TDG83582', 'SNCF TGV'));"
    assert _run(steps) == [False, 1, 0]


def test_a_provider_goes_once_the_question_is_accepted() -> None:
    assert _run("return click(makeCard('TDG83582', 'SNCF TGV'));") == [True, 1, 1]


@pytest.mark.parametrize(
    ("pid", "label", "named"),
    [
        ("TDG83582", " SNCF TGV ", "SNCF TGV (TDG83582)"),
        ("SNCF", "SNCF", "SNCF"),  # a card saved without a name has its id as name
        ("SNCF", "", "SNCF"),
    ],
)
def test_the_question_names_the_provider_and_says_how_to_undo(
    pid: str, label: str, named: str
) -> None:
    card = f"makeCard({json.dumps(pid)}, {json.dumps(label)})"
    question = _run(f"click({card}); return asked[0];")
    assert question.startswith(f"Remove {named} from the session?")
    assert "Save config" in question
    assert "reloading the page brings the provider back" in question


def test_a_card_never_filled_goes_without_a_question() -> None:
    assert _run("return click(makeCard('', ''));") == [True, 0, 1]


def test_a_new_card_with_anything_typed_asks() -> None:
    steps = "answer = false; return [click(makeCard('', '', true)), asked[0].split('?')[0]];"
    assert _run(steps) == [[False, 1, 0], "Remove this unnamed provider from the session"]


def test_a_card_not_saved_yet_does_not_promise_it_comes_back() -> None:
    question = _run("click(makeCard('NEW', 'New network', true)); return asked[0];")
    assert question.startswith("Remove New network (NEW) from the session?")
    assert "what it holds will be lost" in question
    assert "reloading" not in question


def test_the_button_is_the_only_way_a_card_leaves_the_form() -> None:
    page = _page()
    assert page.count("card.remove()") == 1
    assert "if (card) removeProviderCard(form, card);" in page
