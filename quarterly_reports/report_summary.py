"""Deterministic, source-scoped summaries of quarterly reporting audits."""
from __future__ import annotations

PROGRAMS = ("Foundation", "Initiations", "Introspection 1", "Introspection 2", "Introspection 3")
ZONES = ("East", "West", "Canada")
_PROGRAM_ALIASES = {name: name for name in PROGRAMS}
_PROGRAM_ALIASES.update({name: "Initiations" for name in ("Initiation - Anna", "Initiation - Shanthi", "Initiation - Thuriam")})
_ZONE_ALIASES = {"East zone": "East", "East": "East", "West zone": "West", "West": "West", "Canada": "Canada"}


def _integer(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _list(value):
    return value if isinstance(value, list) else []


def _rows(audit, field):
    if audit.get("status") == "ready":
        return _list(audit.get(field))
    return _list(audit.get("provisional_" + field)) or _list(audit.get(field))


def _identity(row):
    source = row.get("source", row)
    return (source.get("sheet"), source.get("row_number", source.get("source_row")))


def _entry_count(audit):
    explicit = _integer(audit.get("counts", {}).get("included"))
    if explicit is not None:
        return explicit
    if isinstance(audit.get("included_rows"), list):
        return len(audit["included_rows"])
    rows = _rows(audit, "center_rows") or _rows(audit, "zone_totals")
    identities, unlinked = set(), 0
    for row in rows:
        linked = row.get("source_rows")
        if isinstance(linked, list):
            identities.update(_identity(item) for item in linked if isinstance(item, dict))
        elif _integer(linked) is not None:
            unlinked += linked
    # A session count can describe several sessions for one submitted entry.
    # It is deliberately not substituted for source-row coverage.
    return len(identities) + unlinked


def summarize_report(audit):
    """Return factual highlights, five program rows, and source coverage.

    Display columns use strings consistently; numeric known values and pending
    flags are also exposed separately. Unknown counts are never replaced by
    zero and unrelated validation errors never produce final report totals.
    """
    known = {program: {zone: 0 for zone in ZONES} for program in PROGRAMS}
    pending = {program: {zone: 0 for zone in ZONES} for program in PROGRAMS}
    problems = []
    source_rows = _rows(audit, "zone_totals")
    if not source_rows:
        source_rows = _rows(audit, "center_rows") or _list(audit.get("included_rows"))
    for row in source_rows:
        program = _PROGRAM_ALIASES.get(row.get("activity"))
        zone = _ZONE_ALIASES.get(row.get("zone"))
        value = _integer(row.get("participants"))
        if program is None or zone is None or value is None:
            problems.append("Some known source rows could not be placed in the approved program and zone totals.")
            continue
        known[program][zone] += value
    seen_pending, review_items = set(), []
    for item in _list(audit.get("review_items")):
        identity = _identity(item)
        # Source-linked items are unique; retain otherwise-unidentified items
        # separately rather than silently treating several issues as one.
        if identity != (None, None) and identity in seen_pending:
            continue
        if identity != (None, None):
            seen_pending.add(identity)
        review_items.append(item)
        program = _PROGRAM_ALIASES.get(item.get("activity"))
        zone = _ZONE_ALIASES.get(item.get("zone"))
        if program is None or zone is None:
            problems.append("An unresolved attendance entry could not be placed in a program and zone.")
        else:
            pending[program][zone] += 1
    known_total = sum(value for program in known.values() for value in program.values())
    expected_totals = audit.get("totals") if audit.get("status") == "ready" else audit.get("provisional_totals")
    if isinstance(expected_totals, dict) and "participants" in expected_totals:
        expected = _integer(expected_totals["participants"])
        if expected is None or expected != known_total:
            problems.append("The program subtotals do not match the audit's known attendance total.")
    if audit.get("conservation", {}).get("passed") is False:
        problems.append("The audit's source-to-total checks have not passed.")

    counts = audit.get("counts", {})
    included = _entry_count(audit)
    excluded = _integer(counts.get("excluded"))
    excluded = excluded if excluded is not None else len(_list(audit.get("excluded_rows")))
    rejected = _integer(counts.get("rejected"))
    rejected = rejected if rejected is not None else len(_list(audit.get("rejected_rows")))
    ignored = _integer(audit.get("ignored_row_count"))
    ignored = ignored if ignored is not None else len(_list(audit.get("ignored_rows")))
    read = _integer(counts.get("read"))
    read = read if read is not None else included + excluded + rejected
    centers = set()
    center_sources = _list(audit.get("included_rows")) or _rows(audit, "center_rows")
    for row in center_sources + review_items:
        center = row.get("center")
        if isinstance(center, str) and center.strip():
            centers.add((row.get("zone"), center.strip()))
    coverage = {"source_rows": read, "included": included, "needs_confirmation": len(review_items), "excluded": excluded, "rejected": rejected, "ignored_non_reporting": ignored, "centers": len(centers)}
    duplicates = bool(audit.get("duplicates"))
    partial = audit.get("incomplete_current_quarter") is True
    blockers = _list(audit.get("blockers"))
    no_matching = (included == 0 and not review_items and known_total == 0 and bool(blockers)
                   and all(item.get("code") == "no_matching_records" for item in blockers))
    count_only_review = audit.get("review") is True and bool(review_items)
    unrelated_blockers = False
    for item in blockers:
        if item.get("code") == "no_matching_records":
            continue
        if count_only_review and _identity(item) in seen_pending:
            continue
        unrelated_blockers = True
    incomplete = bool(problems or unrelated_blockers or audit.get("stale_decisions"))
    if audit.get("status") != "ready" and not count_only_review and not no_matching:
        incomplete = True
    if no_matching and not incomplete:
        status = "no_matching_rows"
    elif incomplete:
        status = "blocked"
    elif duplicates:
        status = "duplicates_review"
    elif review_items:
        status = "needs_confirmation"
    elif partial:
        status = "partial_quarter"
    else:
        status = "ready"
    final = status == "ready"

    program_rows, program_metrics = [], []
    for program in PROGRAMS:
        subtotal = sum(known[program].values())
        uncertain = any(pending[program].values())
        display = {}
        for zone in ZONES:
            number = known[program][zone]
            display[zone] = (f"{number} + pending" if number else "Pending") if pending[program][zone] else f"{number} (known)" if incomplete else str(number)
        if incomplete:
            report_total = "Incomplete"
        elif duplicates:
            report_total = "Review needed"
        elif uncertain:
            report_total = "Pending"
        elif no_matching:
            report_total = "No submitted rows"
        elif partial:
            report_total = f"{subtotal} (partial)"
        else:
            report_total = str(subtotal)
        program_rows.append({"Program": program, **display, "Known attendance": subtotal, "Report total": report_total})
        program_metrics.append({"program": program, "known_attendance": subtotal, "known_by_zone": dict(known[program]), "pending_by_zone": dict(pending[program]), "needs_confirmation": uncertain, "report_total": subtotal if not (incomplete or duplicates or uncertain or no_matching or partial) else None})
    display_total = ("Incomplete" if incomplete else "Review needed" if duplicates else "Pending" if review_items else "0 reported" if no_matching else f"{known_total} (partial quarter)" if partial else str(known_total))
    overall = {"known_attendance": known_total, "report_total": known_total if final else None, "display_total": display_total, "status": status}

    attendance_label = "attendance instance" if known_total == 1 else "attendance instances"
    entry_label = "included activity entry" if included == 1 else "included activity entries"
    center_label = "center" if len(centers) == 1 else "centers"
    if no_matching and not incomplete:
        first = "No matching submitted activity entries were found for this quarter."
    elif final:
        first = f"{known_total:,} {attendance_label} across {included:,} {entry_label} at {len(centers):,} {center_label}."
    elif review_items:
        first = (f"{known_total:,} known {attendance_label} from {included:,} {entry_label}. "
                 f"{len(centers):,} {center_label} {'is' if len(centers) == 1 else 'are'} represented across included and pending entries.")
    else:
        first = f"{known_total:,} known {attendance_label} across {included:,} {entry_label} at {len(centers):,} {center_label}."
    program_totals = {program: sum(known[program].values()) for program in PROGRAMS}
    largest = max(program_totals.values())
    leaders = [program for program, value in program_totals.items() if value == largest]
    if largest and len(leaders) == 1:
        second = f"{leaders[0]} has the largest known attendance: {largest:,} {'instance' if largest == 1 else 'instances'}."
    elif largest:
        second = f"{', '.join(leaders)} share the largest known attendance at {largest:,} {'instance' if largest == 1 else 'instances'} each."
    else:
        second = "The selected submitted rows contain no positive known attendance count."
    zone_values = []
    for zone in ZONES:
        number = sum(known[program][zone] for program in PROGRAMS)
        label = f"{number:,} + pending" if any(pending[program][zone] for program in PROGRAMS) else f"{number:,}"
        zone_values.append(f"{zone} {label}")
    third = "Known attendance by zone: " + ", ".join(zone_values) + "."
    if incomplete:
        fourth = "Source validation is incomplete; these known subtotals are not final report totals."
    elif duplicates:
        fourth = "Possible duplicate entries remain in the known subtotals and need review before finalizing."
    elif review_items:
        amount = len(review_items)
        fourth = f"{amount} attendance {'entry needs' if amount == 1 else 'entries need'} confirmation; affected program and overall totals remain pending."
    elif partial:
        fourth = "This quarter is still in progress; the figures describe submitted activities so far."
    else:
        fourth = (f"{excluded:,} source {'row was' if excluded == 1 else 'rows were'} excluded by the report filters. "
                  f"{ignored:,} non-reporting {'row was' if ignored == 1 else 'rows were'} ignored.")
    note = ("Attendance counts are instances, not unique people. Figures cover only submitted entries for the selected quarter and approved activities. "
            "Zero means no matching known attendance in those rows, not confirmed absence of organizational activity.")
    if partial:
        note += " This is a partial-quarter report; the quarter is still in progress."
    if incomplete or duplicates or review_items:
        note += " Known subtotals must not be presented as a final overall attendance total while review remains open."
    return {"highlights": [first, second, third, fourth], "program_rows": program_rows, "program_metrics": program_metrics, "coverage": coverage, "overall": overall, "partial_quarter": partial, "source_scope_note": note, "validation_notes": list(dict.fromkeys(problems)), "has_duplicates": duplicates}
