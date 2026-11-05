"""Read-only comparison of an engine audit with the original dashboard table.

All source rows come from the engine's complete audit. Date and submission
timing observations are evidence to investigate, never automatic corrections
to the original reference. This module writes nothing; its CLI prints JSON.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import zipfile

from engine import (
    ACTIVITIES, ZONES, MAX_SOURCE_BYTES, MAX_ZIP_MEMBERS, MAX_MEMBER_BYTES,
    MAX_EXPANDED_BYTES, SourceError, _alias_map, _count, _key, _parse_date,
    _safe_xml, quarter_bounds,
)

TOPICS = ("Foundation", "Initiations", "Introspection 1", "Introspection 2", "Introspection 3")
DRAWING_NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
REFERENCE_HEADERS = {"East/US": "East zone", "West/US": "West zone", "Canada": "Canada", "Total": "Total", "Remarks": "Remarks"}
REFERENCE_LABELS = {"foundation course": "Foundation", "initiations": "Initiations", "introspection 1": "Introspection 1", "introspection 2": "Introspection 2", "introspection 3": "Introspection 3"}


def _json_input(value):
    if isinstance(value, dict):
        return value
    return json.loads(Path(value).read_text(encoding="utf-8"))


def _label(text):
    return _key(re.sub(r"[-–—]", " ", text))


def _numeric(text):
    try:
        return _count(text, "reference attendance")
    except SourceError:
        return None


def read_reference(path):
    """Extract exact native table cells and update-date text from a PPTX."""
    path = Path(path)
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise SourceError("Reference presentation exceeds the supported file size.")
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    candidates, all_text = [], []
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_MEMBERS or sum(member.file_size for member in members) > MAX_EXPANDED_BYTES:
            raise SourceError("Reference presentation archive exceeds the supported limits.")
        names = set()
        for member in members:
            name = member.filename
            if name in names or name.startswith(("/", "\\")) or ".." in name.split("/") or "\\" in name:
                raise SourceError("Reference contains duplicate or unsafe archive paths.")
            names.add(name)
            if member.file_size > MAX_MEMBER_BYTES or member.flag_bits & 1:
                raise SourceError("Reference contains an oversized or encrypted archive member.")
            if member.file_size > 1024 * 1024 and member.file_size > max(1, member.compress_size) * 500:
                raise SourceError("Reference archive has an excessive expansion ratio.")
        slides = sorted((name for name in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)), key=lambda name: int(re.search(r"slide(\d+)", name).group(1)))
        for name in slides:
            xml = _safe_xml(archive.read(name))
            # The original dashboard footer splits its label, month/day, and
            # year across paragraphs in one shape. Preserve run text order at
            # the shape level before searching for its complete date.
            presentation_ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", **DRAWING_NS}
            all_text.extend("".join(node.text or "" for node in shape.findall(".//a:t", DRAWING_NS)) for shape in xml.findall(".//p:sp", presentation_ns))
            all_text.extend("".join(node.itertext()) for node in xml.findall(".//a:p", DRAWING_NS))
            for table_number, table in enumerate(xml.findall(".//a:tbl", DRAWING_NS), 1):
                raw_rows = [["".join(node.text or "" for node in cell.findall(".//a:t", DRAWING_NS)) for cell in row.findall("a:tc", DRAWING_NS)] for row in table.findall("a:tr", DRAWING_NS)]
                columns = {}
                for row in raw_rows[:2]:
                    for index, text in enumerate(row):
                        if text in REFERENCE_HEADERS:
                            columns[REFERENCE_HEADERS[text]] = index
                if not all(zone in columns for zone in ZONES) or "Total" not in columns:
                    continue
                rows = {}
                for number, row in enumerate(raw_rows, 1):
                    activity = REFERENCE_LABELS.get(_label(row[1])) if len(row) > 1 else None
                    if not activity:
                        continue
                    if activity in rows:
                        raise SourceError(f"Reference repeats activity {activity!r}; select a unique dashboard table.")
                    cells = {}
                    for key, column in columns.items():
                        raw = row[column] if column < len(row) else ""
                        cells[key] = {"raw": raw, "value": _numeric(raw) if key != "Remarks" else None, "row_number": number, "column_number": column + 1}
                    rows[activity] = cells
                if rows:
                    candidates.append({"slide_part": name, "table_number": table_number, "rows": rows, "raw_rows": raw_rows})
    if len(candidates) != 1:
        raise SourceError(f"Expected one native dashboard table with the inspected East/US, West/US, Canada, and Total headers; found {len(candidates)}.")
    update_text = list(dict.fromkeys(text for text in all_text if re.search(r"last\s+updated", text, re.IGNORECASE)))
    update_date = None
    for text in update_text:
        iso = re.search(r"\d{4}-\d{2}-\d{2}", text)
        named = re.search(r"(\d{1,2})[- /]([A-Za-z]{3,9})(?:,\s*|[- /])(\d{4})", text)
        date_text = iso.group() if iso else "-".join(named.groups()) if named else None
        for date_format in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y"):
            try:
                update_date = datetime.strptime(date_text, date_format).date().isoformat() if date_text else None
                break
            except ValueError:
                pass
        if update_date:
            break
    return {"path": str(path.resolve()), "sha256": fingerprint, **candidates[0], "last_updated_text": update_text, "last_updated_date": update_date}


def _source_records(analysis, mapping, updated_date):
    columns = mapping.get("columns", {})
    headers = analysis.get("source", {}).get("headers", [])
    indices = {}
    for field in ("date", "zone", "center", "activity", "participants"):
        matches = [index for index, text in enumerate(headers) if text == columns.get(field)]
        if len(matches) != 1:
            raise SourceError(f"Audit source header for {field!r} is missing or not unique.")
        indices[field] = matches[0]
    timestamp_header = mapping.get("timestamp_column", "Timestamp")
    timestamp_indices = [index for index, text in enumerate(headers) if text == timestamp_header]
    if len(timestamp_indices) > 1:
        raise SourceError("Submission timestamp header is not unique.")
    aliases = _alias_map(mapping.get("activity_map"), ACTIVITIES, "activity_map")
    zones = _alias_map(mapping.get("zone_map"), ZONES, "zone_map")
    start, end = quarter_bounds(analysis["period"]["year"], analysis["period"]["quarter"])
    records, seen = [], set()
    audit_rows = [row for collection in ("included_rows", "excluded_rows", "rejected_rows") for row in analysis.get(collection, [])]
    if len(audit_rows) != analysis.get("counts", {}).get("read"):
        raise SourceError("Engine audit does not contain every source row; reconciliation would be incomplete.")
    for row in audit_rows:
        provenance = row.get("source", {})
        identity = (provenance.get("sheet"), provenance.get("row_number"))
        if identity in seen or provenance.get("file_sha256") != analysis.get("source", {}).get("sha256"):
            raise SourceError("Source audit rows have duplicate identities or mismatched file fingerprints.")
        seen.add(identity)
        raw_values = row.get("raw_values", [])
        interpreted_values = row.get("interpreted_values", raw_values)

        def value(field, interpreted=False):
            index = indices[field]
            values = interpreted_values if interpreted else raw_values
            return values[index] if index < len(values) else None

        raw_activity = value("activity")
        activity = aliases.get(_key(raw_activity))
        if activity not in TOPICS:
            continue
        raw_zone = value("zone")
        zone = zones.get(_key(raw_zone))
        record = {"source": provenance, "zone": zone, "raw_zone": raw_zone, "center": value("center"), "activity": activity, "raw_activity": raw_activity, "raw_date": value("date"), "raw_participants": value("participants"), "participants": None, "count_override": row.get("count_override")}
        try:
            event_date = _parse_date(row["date"], {}) if row.get("date") else _parse_date(value("date", interpreted=True), mapping)
            record.update({"date": event_date.isoformat(), "event_period": f"{event_date.year}-Q{(event_date.month - 1) // 3 + 1}", "in_reporting_quarter": start <= event_date < end})
        except SourceError as exc:
            record.update({"date": None, "event_period": "unknown", "in_reporting_quarter": None, "date_issue": str(exc)})
        try:
            record["participants"] = _count(value("participants"), "participants")
        except SourceError as exc:
            record["count_issue"] = str(exc)
        override = record["count_override"]
        if override:
            if (override.get("source_sha256") != provenance.get("file_sha256") or override.get("sheet") != identity[0] or override.get("row_number") != identity[1] or override.get("original_participants") != record["raw_participants"] or not override.get("reason")):
                raise SourceError("Applied count correction metadata does not match its source row.")
            corrected = _count(override.get("participants"), "approved override participants")
            if corrected != row.get("participants"):
                raise SourceError("Applied count correction does not match the engine's normalized count.")
            record["participants"] = corrected
            record["original_count_issue"] = record.pop("count_issue", None)
        timestamp = interpreted_values[timestamp_indices[0]] if timestamp_indices and timestamp_indices[0] < len(interpreted_values) else None
        record["submission_timestamp"] = timestamp
        try:
            submission_date = _parse_date(timestamp, {}) if timestamp else None
            record["submission_date"] = submission_date.isoformat() if submission_date else None
        except SourceError:
            record["submission_date"] = None
        record["submission_after_reference_update"] = bool(updated_date and record["submission_date"] and record["submission_date"] > updated_date)
        records.append(record)
    return sorted(records, key=lambda record: (record["source"].get("sheet", ""), record["source"].get("row_number", 0)))


def _summarize(records):
    return {"known_participants": sum(record["participants"] for record in records if record["participants"] is not None), "events": len(records), "unresolved_count_rows": [record["source"] for record in records if record["participants"] is None], "source_rows": [record["source"] for record in records]}


def reconcile(reference_path, analysis_path, mapping=None):
    """Compare the exact reference cells with current quarter source evidence."""
    result = {"status": "blocked", "blockers": [], "warnings": [], "comparisons": [], "reference_arithmetic": [], "source_records": [], "center_groups": [], "outside_quarter": [], "outstanding_questions": []}
    try:
        analysis = _json_input(analysis_path)
        mapping = _json_input(mapping if mapping is not None else Path(__file__).with_name("mapping.json"))
        reference = read_reference(reference_path)
        result["reference"] = reference
        result["source"] = analysis.get("source", {})
        result["period"] = analysis.get("period", {})
        result["audit_counts"] = analysis.get("counts", {})
        if not isinstance(analysis_path, dict):
            result["analysis"] = {"path": str(Path(analysis_path).resolve()), "sha256": hashlib.sha256(Path(analysis_path).read_bytes()).hexdigest(), "status": analysis.get("status")}
        else:
            result["analysis"] = {"status": analysis.get("status")}
        records = _source_records(analysis, mapping, reference["last_updated_date"])
        result["source_records"] = records
        totals = analysis.get("zone_totals") if analysis.get("status") == "ready" else analysis.get("provisional_zone_totals")
        if not isinstance(totals, list):
            raise SourceError("Engine audit has no validated or provisional zone totals to compare.")
        source_cells = defaultdict(int)
        for row in totals:
            if row["activity"] not in TOPICS or row["zone"] not in ZONES:
                raise SourceError("Engine totals contain an activity or zone outside the inspected reference comparison schema.")
            source_cells[(row["activity"], row["zone"])] += _count(row["participants"], "engine zone participants")
        for activity in TOPICS:
            if activity not in reference["rows"]:
                result["outstanding_questions"].append({"kind": "missing_reference_activity", "activity": activity, "question": f"Where does the original reference report {activity}?"})
                continue
            original_row = reference["rows"][activity]
            remarks = original_row.get("Remarks", {}).get("raw", "")
            reference_zone_values = [original_row.get(zone, {}).get("value") for zone in ZONES]
            reference_total = original_row.get("Total", {}).get("value")
            if reference_total is not None and all(value is not None for value in reference_zone_values):
                zone_sum = sum(reference_zone_values)
                result["reference_arithmetic"].append({"activity": activity, "zone_sum": zone_sum, "displayed_total": reference_total, "displayed_total_minus_zone_sum": reference_total - zone_sum, "remarks": remarks, "interpretation": "Arithmetic observation only; no event or central count has been added to the current source."})
            for zone in (*ZONES, "Total"):
                matches = [record for record in records if record["activity"] == activity and (zone == "Total" or record["zone"] == zone)]
                current = [record for record in matches if record["in_reporting_quarter"] is True]
                unknown_period = [record for record in matches if record["in_reporting_quarter"] is None]
                outside = [record for record in matches if record["in_reporting_quarter"] is False]
                current_summary = _summarize(current)
                known = sum(source_cells[(activity, source_zone)] for source_zone in ZONES) if zone == "Total" else source_cells[(activity, zone)]
                if known != current_summary["known_participants"]:
                    raise SourceError(f"Original-row evidence does not reconcile with engine totals for {activity}, {zone}.")
                pending = bool(unknown_period) or any(record["participants"] is None for record in current)
                original = original_row.get(zone, {"raw": "", "value": None})
                comparison = {"activity": activity, "zone": zone, "reference": original, "reference_remarks": remarks, "current_value": None if pending else known, "current_known_subtotal": known, "difference_current_minus_reference": known - original["value"] if original["value"] is not None and not pending else None, "current": current_summary, "unknown_period_source_rows": [record["source"] for record in unknown_period], "outside_quarter": _summarize(outside), "submissions_after_reference_update": _summarize([record for record in current if record["submission_after_reference_update"]]), "evidence": []}
                if outside:
                    comparison["evidence"].append({"kind": "outside_quarter_records", "fact": "The current source has matching program/zone records with event dates outside the selected quarter. Whether the original reference included them is unknown.", "rows": [record["source"] for record in outside]})
                if comparison["submissions_after_reference_update"]["events"]:
                    comparison["evidence"].append({"kind": "submission_after_update", "fact": "The source submission date is later than the date printed on the reference. A later submission may explain a difference, but does not prove which rows the original author included.", "certainty": "timing fact; explanation is an inference", "rows": comparison["submissions_after_reference_update"]["source_rows"]})
                if pending or (original["value"] is not None and known != original["value"]) or original["value"] is None:
                    result["outstanding_questions"].append({"kind": "cell_difference" if not pending else "unresolved_count", "activity": activity, "zone": zone, "question": f"Which source records and count definition support the original {activity} value for {zone}?", "reference_value": original["raw"], "current_known_subtotal": known, "unresolved_source_rows": current_summary["unresolved_count_rows"]})
                result["comparisons"].append(comparison)
            if remarks:
                result["outstanding_questions"].append({"kind": "reference_remark", "activity": activity, "remark": remarks, "question": "Does this reference remark describe additional centrally reported events or a different counting rule? Which source rows support it?"})
        grouped = defaultdict(list)
        periods = defaultdict(list)
        for record in records:
            grouped[(record["zone"], record["center"], record["activity"], record["event_period"])].append(record)
            if record["in_reporting_quarter"] is False:
                periods[record["event_period"]].append(record)
        result["center_groups"] = [{"zone": key[0], "center": key[1], "activity": key[2], "event_period": key[3], **_summarize(rows)} for key, rows in sorted(grouped.items(), key=lambda item: tuple(str(part) for part in item[0]))]
        result["outside_quarter"] = [{"event_period": period, **_summarize(rows)} for period, rows in sorted(periods.items())]
        result["confirmed_count_corrections"] = analysis.get("applied_count_overrides", [])
        result["warnings"].append("Source submission timestamps have no assumed timezone. Calendar-date ordering against the printed reference update date is evidence, not proof of the original snapshot contents.")
        result["warnings"].append("The reference contains aggregate cells and remarks, not row-level lineage. Matching arithmetic alone cannot establish why its author chose a count.")
        if not reference["last_updated_date"]:
            result["warnings"].append("No unambiguous full reference update date was found; no late-submission comparison was made.")
        result["status"] = "needs_review" if result["outstanding_questions"] else "reconciled"
    except (SourceError, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        result["blockers"].append({"message": str(exc)})
    return result


def format_reconciliation_text(result):
    """Return a compact reader report without inventing explanations for gaps."""
    period = result.get("period", {})
    lines = ["Gopal quarterly report reconciliation", f"Q{period.get('quarter', '?')} {period.get('year', '?')}"]
    reference = result.get("reference", {})
    if reference.get("last_updated_date"):
        lines.append(f"Original reference update date: {reference['last_updated_date']}")
    if result.get("status") == "blocked":
        lines.extend(["", "Reconciliation unavailable:"] + [f"- {item['message']}" for item in result.get("blockers", [])])
        return "\n".join(lines) + "\n"
    lines.extend(["", "Original reference compared with the selected-quarter source:"])

    def shown(value):
        return "unresolved" if value is None else str(value)

    def original_shown(item):
        return str(item["reference"]["raw"]).strip() or "blank"

    for activity in TOPICS:
        comparisons = [item for item in result.get("comparisons", []) if item["activity"] == activity]
        total = next((item for item in comparisons if item["zone"] == "Total"), None)
        changes = [item for item in comparisons if item["current_value"] is None or item["reference"]["value"] is None or item["difference_current_minus_reference"] not in (None, 0)]
        if not total or not changes:
            continue
        lines.append(f"- {activity}: original total {original_shown(total)}; current source {shown(total['current_value'])} (known subtotal {total['current_known_subtotal']}).")
        for item in changes:
            if item["zone"] == "Total":
                continue
            difference = item["difference_current_minus_reference"]
            delta = f"; difference {difference:+d}" if difference is not None else ""
            lines.append(f"  {item['zone']}: original {original_shown(item)}; current {shown(item['current_value'])}{delta}.")
    if result.get("outside_quarter"):
        lines.extend(["", "Relevant source rows outside the selected quarter:"])
        for item in result["outside_quarter"]:
            suffix = "; some counts unresolved" if item["unresolved_count_rows"] else ""
            lines.append(f"- {item['event_period']}: {item['events']} events; {item['known_participants']} known participants{suffix}.")
        for record in result.get("source_records", []):
            if record.get("in_reporting_quarter") is not False:
                continue
            provenance = record["source"]
            lines.append(f"  {provenance.get('sheet')} row {provenance.get('row_number')}: {record['activity']}, {record['zone']}, {record['center']}; event {record['date']}; raw count {record['raw_participants']!r}; known participants {shown(record['participants'])}.")
        lines.append("These event dates fall outside the selected quarter. This date-filter fact does not prove which rows the original reference author selected.")
    original_arithmetic = [item for item in result.get("reference_arithmetic", []) if item["displayed_total_minus_zone_sum"] != 0]
    if original_arithmetic:
        lines.extend(["", "Arithmetic within the original reference:"])
        for item in original_arithmetic:
            lines.append(f"- {item['activity']}: printed zone cells sum to {item['zone_sum']}; printed total is {item['displayed_total']}; difference {item['displayed_total_minus_zone_sum']:+d}. Original remark: {item['remarks'] or '(blank)'}. No additional current-source events have been assumed.")
    later = [record for record in result.get("source_records", []) if record.get("in_reporting_quarter") and record.get("submission_after_reference_update")]
    if later:
        lines.extend(["", "Submissions dated after the original reference update:"])
        for record in later:
            provenance = record["source"]
            lines.append(f"- {provenance.get('sheet')} row {provenance.get('row_number')}: {record['activity']}, {record['zone']}, {record['center']}; event {record['date']}; submitted {record['submission_date']}; count {record['raw_participants']}.")
        lines.append("This timing suggests possible later additions. It does not prove which entries the original author included.")
    corrections = result.get("confirmed_count_corrections", [])
    if corrections:
        lines.extend(["", "Approved source count interpretations:"])
        for item in corrections:
            lines.append(f"- {item['sheet']} row {item['row_number']}: original {item['original_participants']!r}; approved count {item['participants']}. {item['reason']}")
    questions = result.get("outstanding_questions", [])
    if questions:
        lines.extend(["", "Questions requiring source evidence:"])
        grouped = defaultdict(list)
        for question in questions:
            grouped[(question["kind"], question.get("activity"))].append(question)
        for (kind, activity), items in grouped.items():
            if kind == "reference_remark":
                lines.append(f"- {activity}: the original remark is {items[0]['remark']!r}. Confirm its supporting events and counting rule.")
            elif kind == "cell_difference":
                zones = ", ".join(item["zone"] for item in items if item.get("zone") != "Total") or "total"
                lines.append(f"- {activity}: confirm the rows and count definition behind the original {zones} figures.")
            elif kind == "unresolved_count":
                rows = sorted({f"{row.get('sheet')} row {row.get('row_number')}" for item in items for row in item.get("unresolved_source_rows", [])})
                lines.append(f"- {activity}: confirm the participant count for {', '.join(rows) or 'the source rows with an unresolved date/count'}.")
            else:
                lines.append(f"- {items[0]['question']}")
    lines.extend(["", "The original reference has aggregate cells and remarks, but no row-level lineage. Out-of-quarter rows and timing differences are investigation evidence, not confirmed reasons for a discrepancy."])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--analysis", required=True)
    parser.add_argument("--mapping")
    args = parser.parse_args(argv)
    result = reconcile(args.reference, args.analysis, args.mapping)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
