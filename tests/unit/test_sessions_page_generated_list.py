"""The "Generate providers from the NAPs" panel of the Sessions page (sessions.html).

Its functions run in Node on a small fake page:

- the request is what the operator ticked;
- a kept feed has a tick box carrying its provider id, a feed left out has none
  and shows why; a feed to review is marked and can be unticked in one click;
- text from the NAP (a feed's name, its licence) is written as text, never as markup;
- adding sends only the ticked provider ids, with the request the list was shown for.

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

_START = "// ── Provider list generated from the NAPs"
_END = "// ── end generated provider list"


def _panel_script() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    return text[text.index(_START) : text.index(_END)]


def _helper(name: str) -> str:
    """The source of the page's one-line or multi-line `function <name>(…)`."""
    text = TEMPLATE.read_text(encoding="utf-8")
    start = text.index(f"function {name}(")
    one_line_end = text.index("\n", start)
    if text[start:one_line_end].rstrip().endswith("}"):
        return text[start:one_line_end]
    return text[start : text.index("\n}\n", start) + 2]


_HARNESS = """
const sent = [];
const toasts = [];
let answer = %(answer)s;
const document = {addEventListener: () => {}};
const console = {warn: () => {}};
const CSS = {escape: s => s};
const MODE_GROUPS = [['rail', 'Rail'], ['urban', 'Metro and tram'], ['bus', 'Bus and coach']];
function showToast(kind, text) { toasts.push([kind, text]); }
function confirm() { return true; }
function forgetSessionList() {}
function napSyncSessionRow() {}
function napErrorText(body, status) { return (body && body.detail) || `Failed (${status})`; }
async function fetch(url, init) {
  sent.push({url, method: (init && init.method) || 'GET', body: init && init.body ? JSON.parse(init.body) : null});
  return {ok: true, status: 200, json: async () => answer};
}
%(helpers)s
%(panel)s
%(body)s
"""


def _node(body: str, answer: Any = None) -> Any:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "answer": json.dumps(answer),
        "helpers": _helper("escAttr") + "\n" + _helper("escHTML"),
        "panel": _panel_script(),
        "body": body,
    }
    out = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, encoding="utf-8"
    )
    return json.loads(out.stdout)


def _feed(**over: Any) -> dict[str, Any]:
    feed: dict[str, Any] = {
        "status": "kept",
        "reason": None,
        "reason_text": None,
        "country": "FR",
        "label": "Réseau urbain Tango",
        "groups": ["urban", "bus"],
        "licence": "lov2",
        "first_day": "2026-09-01",
        "last_day": "2027-07-04",
        "trips": 12345,
        "stops": 200,
        "aggregate": False,
        "shares_dataset": False,
        "provider_id": "TDG81234",
    }
    feed.update(over)
    return feed


def test_kept_feed_row_has_a_tick_box_with_its_provider_id() -> None:
    html = _node(f"process.stdout.write(JSON.stringify(genFeedRowHTML({json.dumps(_feed())})));")
    assert 'class="gen-pick" value="TDG81234"' in html
    assert "checked" in html
    assert "data-review" not in html
    assert "urban, bus" in html
    assert "12,345" in html


def test_feed_to_review_is_marked() -> None:
    feed = _feed(shares_dataset=True)
    html = _node(f"process.stdout.write(JSON.stringify(genFeedRowHTML({json.dumps(feed)})));")
    assert 'data-review="1"' in html
    assert "several files in its dataset" in html


def test_feed_left_out_has_no_tick_box_and_says_why() -> None:
    feed = _feed(
        status="skipped",
        reason="expired",
        reason_text="its last day of service is past",
        provider_id=None,
    )
    html = _node(f"process.stdout.write(JSON.stringify(genFeedRowHTML({json.dumps(feed)})));")
    assert "gen-pick" not in html
    assert "its last day of service is past" in html


def test_text_from_the_nap_is_written_as_text() -> None:
    feed = _feed(label="<img src=x onerror=alert(1)>", licence="<b>x</b>", groups=["<i>"])
    html = _node(f"process.stdout.write(JSON.stringify(genFeedRowHTML({json.dumps(feed)})));")
    assert "<img" not in html
    assert "<b>" not in html
    assert "<i>" not in html
    assert "&lt;img" in html


def test_summary_sentence() -> None:
    totals = {
        "feeds_kept": 495,
        "feeds_skipped": 40,
        "trips_kept": 3177848,
        "kept_sharing_a_dataset": 109,
        "skipped_by_reason": {"aggregate": 7, "expired": 31, "already_in_session": 2},
    }
    text = _node(f"process.stdout.write(JSON.stringify(genSummaryText({json.dumps(totals)})));")
    assert text == (
        "495 feeds can be added (3,177,848 trips); 40 left out: 7 aggregate, 31 expired, "
        "2 already in session; 109 to review (⚠)"
    )
    nothing = {"feeds_kept": 0, "feeds_skipped": 0, "trips_kept": 0, "skipped_by_reason": {}}
    text = _node(f"process.stdout.write(JSON.stringify(genSummaryText({json.dumps(nothing)})));")
    assert text == "0 feeds can be added (0 trips)"


# A fake panel: the tick boxes the functions read, and the places they write.
_PAGE = """
function box(cls, value, checked, review, country, account) {
  return {cls, value, checked, dataset: {...(review ? {review: '1'} : {}),
    ...(country ? {country} : {}), ...(account ? {account} : {})}};
}
const boxes = %(boxes)s.map(b => box(...b));
const flags = {'gen-aggregates': {checked: %(aggregates)s}, 'gen-expired': {checked: false},
  'gen-netex-row': {hidden: %(netex_hidden)s}, 'gen-netex': {checked: %(netex)s}};
const places = {'gen-summary': {textContent: ''}, 'gen-result': {innerHTML: ''}};
const section = {
  dataset: {},
  querySelectorAll(sel) {
    const cls = sel.match(/\\.([a-z-]+)/)[1];
    return boxes.filter(b => b.cls === cls
      && (!sel.includes(':checked') || b.checked)
      && (!sel.includes('[data-review]') || b.dataset.review));
  },
  querySelector(sel) {
    const role = sel.match(/data-role="([a-z-]+)"/)[1];
    return flags[role] || places[role];
  },
};
document.querySelector = () => section;
"""


def _page(
    boxes: list[list[Any]],
    aggregates: bool = False,
    *,
    netex: bool = False,
    netex_hidden: bool = False,
) -> str:
    """`netex`: the "NeTEx first" box; `netex_hidden`: its row, hidden on a
    session whose engine is not MOTIS."""
    return _PAGE % {
        "boxes": json.dumps(boxes),
        "aggregates": json.dumps(aggregates),
        "netex": json.dumps(netex),
        "netex_hidden": json.dumps(netex_hidden),
    }


def test_request_is_what_the_operator_ticked() -> None:
    boxes = [
        ["gen-country", "FR", True, False],
        ["gen-country", "CH", False, False],
        ["gen-mode", "rail", True, False],
        ["gen-mode", "urban", True, False],
        ["gen-mode", "bus", False, False],
    ]
    request = _node(
        _page(boxes, aggregates=True) + "process.stdout.write(JSON.stringify(genRequest('s1')));"
    )
    assert request == {
        "countries": ["FR"],
        "modes": ["rail", "urban"],
        "include_aggregates": True,
        "include_expired": False,
        "prefer_netex": False,
        "credentials": {},
    }


def test_request_with_netex_first_and_the_accounts_of_the_ticked_countries() -> None:
    boxes = [
        ["gen-country", "SE", True, False],
        ["gen-country", "AT", False, False],
        ["gen-mode", "rail", True, False],
        # The account pickers: Sweden's NeTEx key and Austria's login chosen,
        # Sweden's GTFS key left on "none".
        ["gen-cred", "cred-se-netex", False, False, "SE", "SE-NETEX"],
        ["gen-cred", "", False, False, "SE", "SE-GTFS"],
        ["gen-cred", "cred-at", False, False, "AT", "AT"],
    ]
    script = "process.stdout.write(JSON.stringify(genRequest('s1')));"
    request = _node(_page(boxes, netex=True) + script)
    assert request["prefer_netex"] is True
    # Named by account, not by country. Austria is not ticked: its account is
    # not sent; neither is a picker left on "none".
    assert request["credentials"] == {"SE-NETEX": "cred-se-netex"}
    # On a session that is not MOTIS the row is hidden, and the box counts for nothing.
    hidden = _node(_page(boxes, netex=True, netex_hidden=True) + script)
    assert hidden["prefer_netex"] is False


_SHOW_ACCOUNTS = """
async function loadCredentialList() { return [{id: 'c"1', label: 'Key <one>'}]; }
function credentialOptionLabel(c) { return c.label; }
const row = {hidden: true, innerHTML: ''};
genShowAccounts({querySelector: () => row}, %s).then(
  () => process.stdout.write(JSON.stringify(row)));
"""


def test_one_picker_per_account_carrying_its_key_and_its_country() -> None:
    accounts = [
        {"key": "AT", "country": "AT", "label": "Austria's portal"},
        {"key": "SE-NETEX", "country": "SE", "label": 'Trafiklab: the key of "NeTEx Sweden"'},
        {"key": "SE-GTFS", "country": "SE", "label": "Trafiklab: the key of GTFS Sweden 3"},
    ]
    row = _node(_SHOW_ACCOUNTS % json.dumps(accounts))
    assert row["hidden"] is False
    html = row["innerHTML"]
    assert html.count('class="gen-cred"') == 3
    for key, country in (("AT", "AT"), ("SE-NETEX", "SE"), ("SE-GTFS", "SE")):
        assert f'data-account="{key}" data-country="{country}"' in html
    # What each one opens is the label's title; text is written as text.
    assert 'title="Trafiklab: the key of &quot;NeTEx Sweden&quot;"' in html
    assert 'value="c&quot;1"' in html
    assert "Key &lt;one&gt;" in html
    assert "<one>" not in html


def test_no_account_to_choose_hides_the_row() -> None:
    row = _node(_SHOW_ACCOUNTS % "[]")
    assert row == {"hidden": True, "innerHTML": ""}


def test_a_row_says_its_format_what_it_backs_up_and_the_account_it_needs() -> None:
    def _row(**over: Any) -> str:
        feed = json.dumps(_feed(**over))
        return _node(f"process.stdout.write(JSON.stringify(genFeedRowHTML({feed})));")

    assert "<td>GTFS</td>" in _row()  # an answer without the field: GTFS, as before
    assert "<td>NeTEx</td>" in _row(format="NeTEx")
    backup = _row(backup_for="TDG<2>")
    assert "backup of <code>TDG&lt;2&gt;</code>" in backup
    needs = _row(account="Trafiklab <key>", has_credential=False)
    assert "needs an account" in needs
    assert "<key>" not in needs
    assert "needs an account" not in _row(account="Trafiklab", has_credential=True)
    kept_in_session = _row(
        status="skipped",
        reason="already_in_session",
        reason_text="the session already has a provider for this feed",
        provider_id=None,
        backup_for="TDG2",
    )
    assert "it becomes the backup of <code>TDG2</code> when that one is added" in kept_in_session


def test_summary_sentence_with_netex_first() -> None:
    totals = {
        "feeds_kept": 115,
        "feeds_skipped": 587,
        "trips_kept": 1000,
        "kept_by_format": {"NeTEx": 115},
        "backups_kept": 0,
        "made_backup_in_session": 109,
        "kept_needing_an_account": 2,
        "skipped_by_reason": {"already_in_session": 431, "expired": 156},
    }
    text = _node(f"process.stdout.write(JSON.stringify(genSummaryText({json.dumps(totals)})));")
    assert text == (
        "115 feeds can be added (1,000 trips; 115 NeTEx); 109 providers of this session become "
        "backups; 587 left out: 431 already in session, 156 expired; 2 need an account"
    )
    pair = {
        "feeds_kept": 2,
        "trips_kept": 10,
        "kept_by_format": {"GTFS": 1, "NeTEx": 1},
        "backups_kept": 1,
    }
    text = _node(f"process.stdout.write(JSON.stringify(genSummaryText({json.dumps(pair)})));")
    assert text == "2 feeds can be added (10 trips; 1 GTFS, 1 NeTEx), 1 of them as a backup"


def test_show_the_list_asks_for_a_preview_and_draws_it() -> None:
    boxes = [["gen-country", "FR", True, False], ["gen-mode", "rail", True, False]]
    answer = {
        "feeds": [_feed(), _feed(status="skipped", reason="expired", provider_id=None)],
        "totals": {"feeds_kept": 1, "feeds_skipped": 1, "trips_kept": 12345},
        "added": [],
        "warnings": [],
        "preview": True,
    }
    result = _node(
        _page(boxes)
        + """
(async () => {
  await previewGeneratedList('s1', {});
  process.stdout.write(JSON.stringify({sent, toasts, html: places['gen-result'].innerHTML,
    summary: places['gen-summary'].textContent}));
})();
""",
        answer,
    )
    assert result["toasts"] == []
    assert result["sent"] == [
        {
            "url": "/api/sessions/s1/providers/generate",
            "method": "POST",
            "body": {
                "countries": ["FR"],
                "modes": ["rail"],
                "include_aggregates": False,
                "include_expired": False,
                "prefer_netex": False,
                "credentials": {},
                "preview": True,
            },
        }
    ]
    assert 'data-action="gen-add"' in result["html"]
    assert "1 feeds left out, and why" in result["html"]
    assert result["summary"].startswith("1 feeds can be added")


@pytest.mark.parametrize(
    ("boxes", "message"),
    [
        ([["gen-mode", "rail", True, False]], "Tick at least one country."),
        ([["gen-country", "FR", True, False]], "Tick at least one mode."),
    ],
)
def test_nothing_is_asked_without_a_country_or_a_mode(boxes: list[list[Any]], message: str) -> None:
    result = _node(
        _page(boxes)
        + """
(async () => {
  await previewGeneratedList('s1', {});
  process.stdout.write(JSON.stringify({sent, toasts}));
})();
"""
    )
    assert result == {"sent": [], "toasts": [["error", message]]}


def test_adding_sends_only_the_ticked_feeds_with_the_request_of_the_list_shown() -> None:
    boxes = [
        ["gen-country", "FR", True, False],
        ["gen-mode", "rail", True, False],
        ["gen-pick", "TDG1", True, False],
        ["gen-pick", "TDG2", True, True],
        ["gen-pick", "TDG3", False, False],
    ]
    answer = {
        "feeds": [],
        "totals": {"feeds_kept": 0, "feeds_skipped": 0, "trips_kept": 0},
        "added": ["TDG1"],
        "warnings": [],
        "preview": False,
        "config": {"sources": {"providers": []}},
    }
    result = _node(
        _page(boxes)
        + """
(async () => {
  await previewGeneratedList('s1', {});
  // The operator unticks the feeds to review, then changes a tick box above
  // the list without showing it again: the add still uses the list shown.
  boxes.filter(b => b.cls === 'gen-pick' && b.dataset.review).forEach(b => { b.checked = false; });
  boxes.find(b => b.cls === 'gen-mode').checked = false;
  await addGeneratedFeeds('s1', {});
  process.stdout.write(JSON.stringify({add: sent[1].body, toasts}));
})();
""",
        answer,
    )
    assert result["add"] == {
        "countries": ["FR"],
        "modes": ["rail"],
        "include_aggregates": False,
        "include_expired": False,
        "prefer_netex": False,
        "credentials": {},
        "preview": False,
        "provider_ids": ["TDG1"],
    }
    assert result["toasts"] == [["success", "Added 1 provider(s). Next: Refresh providers."]]


def test_add_without_a_list_or_a_tick_asks_nothing() -> None:
    result = _node(
        _page([["gen-country", "FR", True, False]])
        + """
(async () => {
  await addGeneratedFeeds('s1', {});
  process.stdout.write(JSON.stringify({sent, toasts}));
})();
"""
    )
    assert result == {"sent": [], "toasts": [["error", "Tick at least one feed."]]}
