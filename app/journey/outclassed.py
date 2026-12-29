"""Which journeys of a search another one makes useless to the traveller.

An engine answers with every journey that no other beats on all of its
criteria: departure, arrival **and the number of changes**. MOTIS therefore
gives, beside a journey of 9 h with 6 changes, the one of 20 h with 4: it
leaves at the same time and arrives the next morning, and stays in the answer
for the two changes it saves.

A journey is *outclassed* when another one of the same session leaves no
earlier, arrives no later, and is faster by more than the saved changes are
worth (`WORTH_OF_A_CHANGE` each). The search page folds these away; nothing is
removed from the answer, from the comparisons or from the database.

Never outclassed: a journey without a change, and one with a night train. Both
are chosen for what they are, not for their duration.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import timedelta

from .canonical import CanonicalJourney

# How much longer a journey may take for each change it saves.
WORTH_OF_A_CHANGE = timedelta(hours=1)


def _chosen_for_itself(journey: CanonicalJourney) -> bool:
    """No change, or a night train (MOTIS's `NIGHT_RAIL`; OTP says `RAIL`)."""
    return journey.transfer_count == 0 or any(
        "NIGHT" in (leg.source_mode or "").upper() for leg in journey.timed_legs
    )


def outclasses(better: CanonicalJourney, journey: CanonicalJourney) -> bool:
    """Whether `better` makes `journey` useless (see the module's rule)."""
    if (
        better.departure is None
        or better.arrival is None
        or journey.departure is None
        or journey.arrival is None
    ):
        return False
    later_start = better.departure.timetabled - journey.departure.timetabled
    earlier_end = journey.arrival.timetabled - better.arrival.timetabled
    if later_start < timedelta(0) or earlier_end < timedelta(0):
        return False
    saved = max(0, better.transfer_count - journey.transfer_count)
    return later_start + earlier_end > saved * WORTH_OF_A_CHANGE


def is_outclassed(journey: CanonicalJourney, others: Iterable[CanonicalJourney]) -> bool:
    """Whether one of `others` outclasses `journey`."""
    if _chosen_for_itself(journey):
        return False
    return any(outclasses(other, journey) for other in others)


def outclassed_slots(slots: list[Mapping[str, CanonicalJourney]]) -> list[bool]:
    """For each merged journey, given as {session id: that session's journey},
    whether every session that found it also found one that outclasses it.

    Judged within each session: a search over several sessions compares them,
    so one session's better answer never folds away another's."""
    by_session: dict[str, list[CanonicalJourney]] = {}
    for slot in slots:
        for session_id, journey in slot.items():
            by_session.setdefault(session_id, []).append(journey)
    return [
        bool(slot) and all(is_outclassed(journey, by_session[sid]) for sid, journey in slot.items())
        for slot in slots
    ]
