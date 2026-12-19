"""Descriptive quarter and center comparisons from source-backed audit data.

No model, network access, imputation, fuzzy center matching, or causal claims
are used. Missing records remain gaps rather than attendance counts of zero.
"""
from __future__ import annotations

from datetime import date, datetime

from report_summary import summarize_report

_ZONES = {
    "East": "East", "East zone": "East",
    "West": "West", "West zone": "West", "Canada": "Canada",
}
_STATUS_LABELS = {
    "ready": "Complete submitted counts",
    "no_matching_rows": "No approved entries",
    "needs_confirmation": "Counts pending",
    "duplicates_review": "Duplicate review",
    "blocked": "Source validation incomplete",
    "partial_quarter": "Partial quarter",
}


def _list(value):
    return value if isinstance(value, list) else []


def _integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _period(year, quarter):
    if (
        _integer(year) is None or not 1 <= year <= 9998
        or isinstance(quarter, bool) or quarter not in (1, 2, 3, 4)
    ):
        raise ValueError("Choose an explicit calendar year and quarter from 1 to 4.")
    return (year - 1) * 4 + quarter - 1


def _period_dict(index):
    year, zero_quarter = divmod(index, 4)
    return {
        "year": year + 1,
        "quarter": zero_quarter + 1,
        "label": f"{year + 1} Q{zero_quarter + 1}",
    }


def _identity(zone, center):
    zone = _ZONES.get(zone)
    if zone is None or not isinstance(center, str) or not center.strip():
        return None
    return zone, " ".join(center.split()).casefold()


def _source_identity(row):
    source = row.get("source", row)
    return source.get("sheet"), source.get("row_number", source.get("source_row"))


def _center_rows(audit):
    key = "center_rows" if audit.get("status") == "ready" else "provisional_center_rows"
    return (
        _list(audit.get(key))
        or _list(audit.get("center_rows"))
        or _list(audit.get("included_rows"))
    )


def _new_center(name):
    return {
        "center": " ".join(name.split()), "known": 0, "has_known": False,
        "counted_entries": 0, "pending_entries": 0, "duplicate": False,
    }


def _attendance_centers(audit):
    """Collect approved counts and review flags for each exact center identity."""
    centers = {}
    for row in _center_rows(audit):
        identity = _identity(row.get("zone"), row.get("center"))
        value = _integer(row.get("participants"))
        if identity is None or value is None:
            continue
        center = centers.setdefault(identity, _new_center(row["center"]))
        center["known"] += value
        center["has_known"] = True

    entry_sources = _list(audit.get("included_rows"))
    if entry_sources:
        for row in entry_sources:
            identity = _identity(row.get("zone"), row.get("center"))
            if identity in centers:
                centers[identity]["counted_entries"] += 1
    else:
        # Aggregated source links are an alternative to full included rows.
        identities = {}
        for row in _center_rows(audit):
            identity = _identity(row.get("zone"), row.get("center"))
            if identity in centers and isinstance(row.get("source_rows"), list):
                identities.setdefault(identity, set()).update(
                    _source_identity(source) for source in row["source_rows"]
                )
        for identity, sources in identities.items():
            centers[identity]["counted_entries"] = len(sources)

    seen = set()
    for row in _list(audit.get("review_items")):
        source = _source_identity(row)
        if source != (None, None) and source in seen:
            continue
        seen.add(source)
        identity = _identity(row.get("zone"), row.get("center"))
        if identity is not None:
            center = centers.setdefault(identity, _new_center(row["center"]))
            center["pending_entries"] += 1

    unplaced_duplicate = False
    for row in _list(audit.get("duplicates")):
        identity = _identity(row.get("zone"), row.get("center"))
        if identity in centers:
            centers[identity]["duplicate"] = True
        else:
            unplaced_duplicate = True
    return centers, unplaced_duplicate


def _coverage_centers(coverage):
    centers = {}
    for row in _list(coverage.get("centers")):
        identity = _identity(row.get("zone"), row.get("center"))
        if identity is None:
            continue
        center = centers.setdefault(identity, {
            "center": " ".join(row["center"].split()),
            "submission_rows": 0, "approved_activity_rows": 0,
        })
        center["submission_rows"] += _integer(row.get("submission_rows")) or 0
        center["approved_activity_rows"] += _integer(row.get("approved_activity_rows")) or 0
    return centers


def _normalize_inputs(period_audits, selected_index):
    payload = period_audits if isinstance(period_audits, dict) else {"periods": period_audits}
    if not isinstance(payload.get("periods"), list):
        raise ValueError("Historical analysis requires a list of quarter audits.")
    audits, coverages = {}, {}
    for audit in payload["periods"]:
        if not isinstance(audit, dict):
            raise ValueError("Each quarter audit must be an object.")
        period = audit.get("period", {})
        index = _period(period.get("year"), period.get("quarter"))
        if index in audits:
            raise ValueError("More than one audit was supplied for the same quarter.")
        if index <= selected_index:
            audits[index] = audit
    for coverage in _list(payload.get("coverage")):
        if not isinstance(coverage, dict):
            raise ValueError("Each submission coverage record must be an object.")
        period = coverage.get("period", coverage)
        index = _period(period.get("year"), period.get("quarter"))
        if index in coverages:
            raise ValueError("More than one submission coverage record was supplied for the same quarter.")
        coverages[index] = coverage
    first = min(audits, default=max(0, selected_index - 7))
    if selected_index - first >= 32:
        raise ValueError("Historical analysis is limited to 32 calendar quarters.")
    return payload, audits, coverages, first


def _quarter_state(audit, coverage, index, current_index):
    calendar_complete = index < current_index
    state = {
        "summary": None, "centers": {},
        "coverage_centers": _coverage_centers(coverage or {}),
        "coverage": coverage, "complete": calendar_complete,
        "comparable": False, "center_comparable": False,
        "status": "Quarter audit unavailable", "known": None,
        "known_chart_eligible": False,
    }
    if audit is None:
        return state
    summary = summarize_report(audit)
    summary_status = summary["overall"]["status"]
    centers, unplaced_duplicate = _attendance_centers(audit)
    partial = not calendar_complete or summary["partial_quarter"]
    status = _STATUS_LABELS[summary_status]
    if partial:
        status = "Partial quarter" if index == current_index else "Quarter not complete"
    elif (
        summary_status == "no_matching_rows" and coverage is not None
        and not coverage.get("submission_rows")
    ):
        status = "No submissions"
    known = summary["overall"]["known_attendance"]
    # An explicit valid zero-count entry is different from no counted entry.
    if not summary["coverage"]["included"] and known == 0:
        known = None
    state.update({
        "summary": summary, "centers": centers, "complete": not partial,
        "comparable": not partial and summary_status == "ready",
        "center_comparable": (
            not partial and not unplaced_duplicate
            and summary_status in ("ready", "needs_confirmation", "duplicates_review", "no_matching_rows")
        ),
        "status": status, "known": known,
        "known_chart_eligible": (
            known is not None and summary["coverage"]["included"] > 0
            and index <= current_index
            and summary_status in ("ready", "needs_confirmation", "partial_quarter")
        ),
    })
    return state


def _trend_row(index, state):
    summary, known = state["summary"], state["known"]
    if state["comparable"]:
        display = str(known)
    elif summary and summary["overall"]["status"] == "no_matching_rows":
        display = "No approved entries"
    elif known is None:
        display = state["status"] if summary else "Unavailable"
    else:
        display = f"{known} known; {state['status'].lower()}"
    coverage = state["coverage"] or {}
    submitted = _integer(coverage.get("submission_rows"))
    approved = _integer(coverage.get("approved_activity_rows"))
    if approved is None and summary:
        approved = summary["coverage"]["included"] + summary["coverage"]["needs_confirmation"]
    submitting_centers = approved_centers = None
    if state["coverage"] is not None:
        submitting_centers = sum(
            row["submission_rows"] > 0 for row in state["coverage_centers"].values()
        )
        approved_centers = sum(
            row["approved_activity_rows"] > 0 for row in state["coverage_centers"].values()
        )
    elif summary:
        approved_centers = len(state["centers"])
    return {
        "Period": _period_dict(index)["label"], "Known attendance": known,
        "Report total": display, "Status": state["status"],
        "Submitted entries": submitted, "Approved entries": approved,
        "Submitting centers": submitting_centers,
        "Approved-program centers": approved_centers,
        "Comparable": state["comparable"],
    }


def _display_center(center, coverage, coverage_available):
    if center:
        value = str(center["known"])
        if center["pending_entries"]:
            return value + " + pending" if center["has_known"] else "Pending"
        if center["duplicate"]:
            return value + " (duplicate review)"
        return value
    if coverage and coverage["submission_rows"]:
        return "No approved entries"
    return "No submission" if coverage_available else "No approved entries; submission coverage unavailable"


def _center_pair_status(prior, selected, previous, current):
    if not previous or not current:
        return False, "Approved entries needed in both quarters"
    if previous["pending_entries"] or current["pending_entries"]:
        return False, "This center has pending counts"
    if previous["duplicate"] or current["duplicate"]:
        return False, "This center has duplicate flags"
    if not (
        prior and prior["center_comparable"] and selected["center_comparable"]
        and previous["has_known"] and current["has_known"]
    ):
        return False, "Quarter incomplete or source validation needs review"
    change = current["known"] - previous["known"]
    label = "Observed decrease" if change < 0 else "Observed increase" if change > 0 else "Same reported attendance"
    return True, label


def _entry_count(center):
    return center["counted_entries"] + center["pending_entries"] if center else 0


def _compare_centers(prior, selected):
    keys = set(selected["centers"]) | set(selected["coverage_centers"])
    if prior:
        keys |= set(prior["centers"]) | set(prior["coverage_centers"])
    rows, declines, eligible = [], [], 0
    for identity in sorted(keys):
        previous = prior["centers"].get(identity) if prior else None
        current = selected["centers"].get(identity)
        previous_coverage = prior["coverage_centers"].get(identity) if prior else None
        current_coverage = selected["coverage_centers"].get(identity)
        name = (current or current_coverage or previous or previous_coverage)["center"]
        can_compare, status = _center_pair_status(prior, selected, previous, current)
        change_display = "Not comparable"
        if can_compare:
            eligible += 1
            change = current["known"] - previous["known"]
            change_display = f"{change:+,}"
            if change < 0:
                percentage = f"{change / previous['known'] * 100:.1f}%" if previous["known"] else "Not applicable"
                declines.append({
                    "Zone": identity[0], "Center": name,
                    "Prior attendance": previous["known"],
                    "Selected attendance": current["known"],
                    "Change": change, "Change %": percentage,
                })
        rows.append({
            "Zone": identity[0], "Center": name,
            "Prior quarter": (
                _display_center(previous, previous_coverage, prior["coverage"] is not None)
                if prior else "Unavailable"
            ),
            "Selected quarter": _display_center(
                current, current_coverage, selected["coverage"] is not None
            ),
            "Prior activity entries": _entry_count(previous),
            "Selected activity entries": _entry_count(current),
            "Change": change_display, "Status": status, "Eligible": can_compare,
        })
    declines.sort(key=lambda row: (row["Change"], row["Zone"], row["Center"].casefold()))
    return rows, declines, eligible


def _roster(expected_centers):
    if expected_centers is None:
        return None
    if not isinstance(expected_centers, list):
        raise ValueError("Expected centers must be a list of zone and center names.")
    centers = {}
    for row in expected_centers:
        identity = _identity(row.get("zone"), row.get("center")) if isinstance(row, dict) else None
        if identity is None:
            raise ValueError("Every expected center needs a verified East, West, or Canada zone and a center name.")
        centers.setdefault(identity, " ".join(row["center"].split()))
    return centers


def _submission_followup(states, selected_index, payload, expected_centers):
    selected, roster = states[selected_index], _roster(expected_centers)
    selected_label = _period_dict(selected_index)["label"]
    last_seen, historical_names = {}, {}
    for index, state in states.items():
        if index >= selected_index:
            continue
        for identity, center in state["coverage_centers"].items():
            if center["submission_rows"]:
                last_seen[identity] = _period_dict(index)["label"]
                historical_names[identity] = center["center"]
    authoritative = roster is not None
    candidates = roster if authoritative else historical_names
    uncertain = bool(
        payload.get("coverage_uncertain") or payload.get("unassigned_source_rows")
        or (selected["coverage"] or {}).get("coverage_uncertain")
        or selected["coverage"] is None
    )
    rows, missing, followups, outstanding = [], 0, 0, 0
    for identity, name in sorted(candidates.items()):
        present = selected["coverage_centers"].get(identity, {})
        submissions = present.get("submission_rows", 0)
        approved = present.get("approved_activity_rows", 0)
        if submissions:
            status = "Submitted" if approved else "Submitted other activities; no approved entries"
        else:
            outstanding += 1
            if uncertain:
                status = "Not observed; verify source coverage"
                followups += 1
            elif authoritative and not selected["complete"]:
                status = "No submission yet (quarter incomplete)"
            elif authoritative:
                status = "Missing submission"
                missing += 1
            else:
                status = "Previously submitted; follow up"
                followups += 1
        rows.append({
            "Zone": identity[0], "Center": name, "Status": status,
            "Last submitted": (
                selected_label if submissions
                else last_seen.get(identity, "Not observed in this history")
            ),
            "Selected submissions": submissions,
            "Selected approved entries": approved,
        })
    notes = [
        "Submission coverage includes all dated activity types, including activities excluded from the attendance report."
    ]
    if authoritative:
        notes.append(
            "Missing submission means no matching dated submission was observed for a center on the supplied roster for this selected quarter. It does not establish that no activity occurred."
        )
    else:
        notes.append(
            "No expected roster was supplied. Previous submitters absent this quarter are follow-up candidates; never-seen centers and centers outside this history cannot be identified."
        )
    if uncertain:
        notes.append(
            "Unassigned or incomplete submission coverage prevents a definitive missing-submission finding; review those source rows first."
        )
    if not selected["complete"]:
        notes.append(
            "The selected quarter is not complete. Submission checks describe what has arrived so far, not a missed reporting deadline."
        )
    return {
        "basis": "expected_roster" if authoritative else "historical_observation",
        "label": "Expected-center submission check" if authoritative else "Historical submitter follow-up",
        "rows": rows, "expected_count": len(roster) if authoritative else None,
        "missing_count": (
            missing if authoritative and not uncertain and selected["complete"] else None
        ),
        "outstanding_count": outstanding, "followup_count": followups,
        "uncertain": uncertain, "quarter_complete": selected["complete"], "notes": notes,
    }


def analyze_history(period_audits, selected_year, selected_quarter, *, expected_centers=None, as_of=None):
    """Return descriptive trends, center comparisons, declines, and submission checks.

    Accept the service payload {periods: [...], coverage: [...]} or a list of
    audits. Coverage counts all dated activity submissions, including programs
    outside the approved attendance report. Without that coverage, absence
    cannot establish a missing submission.

    expected_centers is an optional authoritative roster for the selected
    quarter only: [{zone: 'East', center: 'Example Center'}]. Without a roster,
    absent historical submitters are follow-up candidates, not missing centers.
    Identity uses canonical zone plus case/whitespace-normalized center name;
    different spellings stay separate. as_of defaults to the local current date.
    """
    selected_index = _period(selected_year, selected_quarter)
    if as_of is None:
        as_of = date.today()
    elif isinstance(as_of, datetime):
        as_of = as_of.date()
    elif isinstance(as_of, str):
        as_of = date.fromisoformat(as_of)
    if not isinstance(as_of, date):
        raise ValueError("as_of must be a date or ISO YYYY-MM-DD.")
    payload, audits, coverages, first = _normalize_inputs(period_audits, selected_index)
    current_index = (as_of.year - 1) * 4 + (as_of.month - 1) // 3
    states = {
        index: _quarter_state(audits.get(index), coverages.get(index), index, current_index)
        for index in range(first, selected_index + 1)
    }
    trends = [_trend_row(index, state) for index, state in states.items()]
    chart_rows = [
        {
            "period": _period_dict(index)["label"],
            "attendance": state["known"] if state["comparable"] else None,
        }
        for index, state in states.items()
    ]
    known_chart_rows = [
        {
            "period": _period_dict(index)["label"],
            "attendance": state["known"], "status": state["status"],
        }
        for index, state in states.items()
        if state["known_chart_eligible"] and not state["comparable"]
    ]
    selected, prior = states[selected_index], states.get(selected_index - 1)
    prior_label = _period_dict(selected_index - 1)["label"] if selected_index else "Unavailable"
    selected_label = _period_dict(selected_index)["label"]
    comparable = bool(prior and prior["comparable"] and selected["comparable"])
    center_rows, declines, eligible = _compare_centers(prior, selected)
    reason = (
        "Both quarters have complete, validated submitted counts."
        if comparable else
        "Overall totals require two complete adjacent quarters with approved entries and no pending counts, duplicate flags, or validation errors."
    )
    notes = [
        "Attendance counts are instances, not unique people. Comparisons describe the submitted approved activities; changes in reporting coverage or program mix can change totals.",
        "Gaps, unresolved counts, duplicate flags, and incomplete quarters are not filled with zero. Center names are matched only by zone and normalized case/whitespace; spelling changes remain separate.",
    ]
    return {
        "schema": 1, "selected_period": _period_dict(selected_index),
        "trends": {
            "rows": trends, "chart_rows": chart_rows,
            "known_chart_rows": known_chart_rows,
            "notes": [
                "Chart gaps represent quarters without comparable complete totals. A reported zero requires an explicit valid zero-count entry.",
                notes[0],
            ],
        },
        "center_comparisons": {
            "rows": center_rows, "prior_period": prior_label,
            "selected_period": selected_label, "comparable": comparable,
            "eligible_pairs": eligible, "reason": reason,
        },
        "declines": {
            "rows": declines, "eligible_pairs": eligible,
            "comparison": f"{prior_label} to {selected_label}",
            "notes": [
                "Observed decreases compare the same center across the two adjacent complete quarters only. They do not establish a cause or a longer-term trend.",
                "A center can be eligible while another identified center awaits count confirmation; that center's own counts must be complete and free of duplicate flags.",
            ],
        },
        "submission_followup": _submission_followup(
            states, selected_index, payload, expected_centers
        ),
        "notes": notes,
    }
