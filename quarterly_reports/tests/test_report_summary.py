"""Pure, synthetic audit-summary tests; no files, network, or personal data."""
import copy
import unittest

from report_summary import PROGRAMS, summarize_report


def source(number):
    return {"sheet": "Fixture", "row_number": number}


def ready_audit():
    entries = [
        {"zone": "East zone", "center": "Example A", "activity": "Foundation", "participants": 6, "sessions": 3, "source": source(2)},
        {"zone": "West zone", "center": "Example B", "activity": "Foundation", "participants": 3, "sessions": 1, "source": source(3)},
        {"zone": "West zone", "center": "Example B", "activity": "Initiations", "participants": 5, "sessions": 1, "source": source(4)},
        {"zone": "Canada", "center": "Example C", "activity": "Introspection 1", "participants": 2, "sessions": 1, "source": source(5)},
    ]
    centers = [{**{key: value for key, value in row.items() if key != "source"}, "source_rows": [row["source"]]} for row in entries]
    zones = [{"zone": row["zone"], "activity": row["activity"], "participants": row["participants"], "sessions": row["sessions"], "source_rows": [row["source"]]} for row in entries]
    return {"status": "ready", "counts": {"read": 6, "included": 4, "excluded": 2, "rejected": 0}, "included_rows": entries, "center_rows": centers, "zone_totals": zones, "totals": {"participants": 16, "sessions": 6}, "blockers": [], "review_items": [], "ignored_row_count": 2, "conservation": {"passed": True}}


def pending_audit():
    audit = ready_audit()
    audit.update({"status": "blocked", "review": True, "provisional_center_rows": audit.pop("center_rows"), "provisional_zone_totals": audit.pop("zone_totals"), "provisional_totals": audit.pop("totals"), "center_rows": [], "zone_totals": [], "totals": None})
    audit["counts"].update({"read": 7, "rejected": 1})
    audit["review_items"] = [{"source_row": 6, "sheet": "Fixture", "center": "Example C", "zone": "Canada", "activity": "Introspection 2", "raw_count": "Needs confirmation"}]
    audit["blockers"] = [{"code": "invalid_source_row", "message": "Invalid participants: text", "source": source(6)}]
    return audit


class ReportSummaryTests(unittest.TestCase):
    @staticmethod
    def program(summary, name):
        return next(row for row in summary["program_rows"] if row["Program"] == name)

    def test_ready_totals_program_conservation_and_arrow_safe_columns(self):
        audit = ready_audit()
        before = copy.deepcopy(audit)
        summary = summarize_report(audit)
        self.assertEqual(audit, before)
        self.assertEqual(summary["overall"]["report_total"], 16)
        self.assertEqual(sum(row["Known attendance"] for row in summary["program_rows"]), 16)
        self.assertEqual([row["Program"] for row in summary["program_rows"]], list(PROGRAMS))
        self.assertEqual(self.program(summary, "Foundation")["East"], "6")
        self.assertEqual(self.program(summary, "Foundation")["Report total"], "9")
        for row in summary["program_rows"]:
            self.assertIsInstance(row["Known attendance"], int)
            for column in ("East", "West", "Canada", "Report total"):
                self.assertIsInstance(row[column], str)
        self.assertEqual(summary["coverage"], {"source_rows": 6, "included": 4, "needs_confirmation": 0, "excluded": 2, "rejected": 0, "ignored_non_reporting": 2, "centers": 3})
        self.assertLessEqual(len(summary["highlights"]), 4)
        self.assertIn("not unique people", summary["source_scope_note"])

    def test_pending_attendance_does_not_become_zero_or_final_overall_total(self):
        summary = summarize_report(pending_audit())
        self.assertIsNone(summary["overall"]["report_total"])
        self.assertEqual(summary["overall"]["display_total"], "Pending")
        self.assertEqual(summary["overall"]["known_attendance"], 16)
        self.assertEqual(self.program(summary, "Introspection 2")["Canada"], "Pending")
        self.assertEqual(self.program(summary, "Introspection 2")["Report total"], "Pending")
        self.assertEqual(self.program(summary, "Foundation")["Report total"], "9")
        self.assertEqual(summary["coverage"]["needs_confirmation"], 1)
        self.assertEqual(summary["coverage"]["centers"], 3)

    def test_pending_only_center_is_not_attributed_to_known_attendance_entries(self):
        audit = pending_audit()
        audit["review_items"][0]["center"] = "Example pending-only center"
        summary = summarize_report(audit)
        self.assertEqual(summary["coverage"]["centers"], 4)
        self.assertIn("16 known attendance instances from 4 included activity entries.", summary["highlights"][0])
        self.assertIn("4 centers are represented across included and pending entries.", summary["highlights"][0])
        self.assertNotIn("4 included activity entries at 4 centers", summary["highlights"][0])

    def test_pending_zone_keeps_parallel_known_value_and_duplicate_review_item_is_one_entry(self):
        audit = pending_audit()
        audit["review_items"].append(copy.deepcopy(audit["review_items"][0]))
        audit["provisional_zone_totals"].append({"zone": "Canada", "activity": "Introspection 2", "participants": 4, "source_rows": [source(7)]})
        audit["provisional_totals"]["participants"] = 20
        summary = summarize_report(audit)
        self.assertEqual(self.program(summary, "Introspection 2")["Canada"], "4 + pending")
        metrics = next(row for row in summary["program_metrics"] if row["program"] == "Introspection 2")
        self.assertEqual(metrics["known_by_zone"]["Canada"], 4)
        self.assertEqual(metrics["pending_by_zone"]["Canada"], 1)
        self.assertIsNone(metrics["report_total"])
        self.assertEqual(summary["coverage"]["needs_confirmation"], 1)
        self.assertEqual(sum(row["Known attendance"] for row in summary["program_rows"]), summary["overall"]["known_attendance"])

    def test_ready_current_quarter_stays_explicitly_partial(self):
        audit = ready_audit()
        audit["incomplete_current_quarter"] = True
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["status"], "partial_quarter")
        self.assertIsNone(summary["overall"]["report_total"])
        self.assertEqual(self.program(summary, "Foundation")["Report total"], "9 (partial)")
        self.assertTrue(any("still in progress" in line for line in summary["highlights"]))
        self.assertIn("partial-quarter", summary["source_scope_note"])

    def test_unrelated_validation_errors_never_look_like_complete_counts(self):
        audit = pending_audit()
        audit.update({"review": False, "review_items": []})
        audit["blockers"] = [{"code": "invalid_source_row", "message": "Unknown zone", "source": source(6)}]
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["status"], "blocked")
        self.assertEqual(self.program(summary, "Foundation")["Report total"], "Incomplete")
        self.assertEqual(self.program(summary, "Foundation")["East"], "6 (known)")
        self.assertIsNone(summary["overall"]["report_total"])
        self.assertTrue(any("not final" in line for line in summary["highlights"]))

    def test_duplicate_warnings_preserve_known_values_without_claiming_reconciliation(self):
        audit = ready_audit()
        audit["duplicates"] = [{"source_rows": [source(2), source(3)]}]
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["known_attendance"], 16)
        self.assertEqual(summary["overall"]["status"], "duplicates_review")
        self.assertIsNone(summary["overall"]["report_total"])
        self.assertEqual(self.program(summary, "Foundation")["Report total"], "Review needed")
        self.assertTrue(any("duplicate" in line.lower() for line in summary["highlights"]))
        self.assertFalse(any("reconciled" in line.lower() for line in summary["highlights"]))

    def test_no_matching_rows_does_not_claim_no_organizational_activity(self):
        audit = {"status": "blocked", "counts": {"read": 5, "included": 0, "excluded": 5, "rejected": 0}, "included_rows": [], "provisional_zone_totals": [], "provisional_center_rows": [], "provisional_totals": {"participants": 0}, "blockers": [{"code": "no_matching_records", "message": "No matches"}], "conservation": {"passed": True}}
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["status"], "no_matching_rows")
        self.assertEqual(summary["overall"]["known_attendance"], 0)
        self.assertIsNone(summary["overall"]["report_total"])
        self.assertEqual(self.program(summary, "Foundation")["East"], "0")
        self.assertIn("No matching submitted", summary["highlights"][0])
        self.assertIn("not confirmed absence", summary["source_scope_note"])

    def test_source_rows_count_entries_instead_of_sessions(self):
        linked = [source(2), source(3), source(4)]
        audit = {"status": "ready", "zone_totals": [{"zone": "East zone", "activity": "Foundation", "participants": 6, "sessions": 12, "source_rows": linked}], "center_rows": [{"zone": "East zone", "center": "Example A", "activity": "Foundation", "participants": 6, "sessions": 12, "source_rows": linked}], "totals": {"participants": 6}, "blockers": []}
        summary = summarize_report(audit)
        self.assertEqual(summary["coverage"]["included"], 3)
        self.assertEqual(summary["coverage"]["centers"], 1)
        self.assertIn("3 included activity entries", summary["highlights"][0])

    def test_singular_entry_center_and_attendance_grammar(self):
        audit = {"status": "ready", "counts": {"read": 2, "included": 1, "excluded": 1, "rejected": 0}, "zone_totals": [{"zone": "East zone", "activity": "Foundation", "participants": 1, "source_rows": [source(2)]}], "center_rows": [{"zone": "East zone", "center": "Example A", "activity": "Foundation", "participants": 1, "source_rows": [source(2)]}], "totals": {"participants": 1}, "ignored_row_count": 1, "blockers": []}
        summary = summarize_report(audit)
        self.assertEqual(summary["highlights"][0], "1 attendance instance across 1 included activity entry at 1 center.")
        self.assertIn("1 instance.", summary["highlights"][1])
        self.assertEqual(summary["highlights"][3], "1 source row was excluded by the report filters. 1 non-reporting row was ignored.")
        audit["incomplete_current_quarter"] = True
        partial = summarize_report(audit)
        self.assertIn("1 known attendance instance", partial["highlights"][0])
        self.assertNotIn("1 centers", partial["highlights"][0])

    def test_mismatched_totals_and_unapproved_rows_are_not_silently_presented_as_final(self):
        audit = ready_audit()
        audit["totals"]["participants"] = 99
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["status"], "blocked")
        self.assertTrue(summary["validation_notes"])
        audit = ready_audit()
        audit["zone_totals"].append({"zone": "East zone", "activity": "Other activity", "participants": 10})
        audit["totals"]["participants"] = 26
        summary = summarize_report(audit)
        self.assertEqual(summary["overall"]["status"], "blocked")
        self.assertIsNone(summary["overall"]["report_total"])


if __name__ == "__main__":
    unittest.main()
