"""Source-scoped historical comparisons using synthetic quarterly audits."""
import copy
import unittest
from collections import defaultdict

from history_analysis import analyze_history


def audit(year, quarter, rows=(), *, pending=(), duplicates=(), partial=False, blocked=False):
    included, review, center_totals, zone_totals = [], [], defaultdict(int), defaultdict(int)
    for number, (zone, center, amount) in enumerate(rows, 2):
        source = {"sheet": "Records", "row_number": number}
        included.append({"zone": zone, "center": center, "activity": "Foundation", "participants": amount, "sessions": 1, "source": source})
        center_totals[zone, center] += amount
        zone_totals[zone] += amount
    for number, (zone, center) in enumerate(pending, len(included) + 2):
        review.append({"zone": zone, "center": center, "activity": "Foundation", "source_row": number, "sheet": "Records"})
    blockers = [{"code": "invalid_source_row", "message": "Missing participants", "source": {"sheet": item["sheet"], "row_number": item["source_row"]}} for item in review]
    if blocked:
        blockers.append({"code": "configuration_or_source_error", "message": "Date mapping requires review"})
    if not included and not review and not blocked:
        blockers.append({"code": "no_matching_records", "message": "No matching approved entries"})
    centers = [{"zone": zone, "center": center, "activity": "Foundation", "participants": amount} for (zone, center), amount in center_totals.items()]
    zones = [{"zone": zone, "activity": "Foundation", "participants": amount} for zone, amount in zone_totals.items()]
    totals = {"participants": sum(row["participants"] for row in included), "source_rows": len(included)}
    result = {"status": "blocked" if blockers else "ready", "period": {"year": year, "quarter": quarter}, "counts": {"read": len(included) + len(review), "included": len(included), "excluded": 0, "rejected": len(review)}, "included_rows": included, "review_items": review, "review": bool(review) and not blocked, "blockers": blockers, "duplicates": [{"zone": zone, "center": center} for zone, center in duplicates], "conservation": {"passed": True}, "incomplete_current_quarter": partial}
    prefix = "provisional_" if blockers else ""
    result.update({prefix + "center_rows": centers, prefix + "zone_totals": zones, prefix + "totals": totals})
    return result


def coverage(year, quarter, centers=(), **kwargs):
    rows = [{"zone": zone, "center": center, "submission_rows": submissions, "approved_activity_rows": approved} for zone, center, submissions, approved in centers]
    return {"year": year, "quarter": quarter, "submission_rows": sum(row["submission_rows"] for row in rows), "approved_activity_rows": sum(row["approved_activity_rows"] for row in rows), "centers": rows, **kwargs}


def history(periods, coverages=(), **kwargs):
    return {"periods": periods, "coverage": list(coverages), **kwargs}


class HistoryAnalysisTests(unittest.TestCase):
    def analyze(self, payload, quarter=3, **kwargs):
        return analyze_history(payload, 2026, quarter, as_of="2027-01-02", **kwargs)

    def test_adjacent_complete_quarters_support_descriptive_center_decrease(self):
        payload = history([audit(2026, 3, [("East zone", "Example Center", 6)]), audit(2026, 2, [("East zone", "Example Center", 10)])], [coverage(2026, 2, [("East zone", "Example Center", 1, 1)]), coverage(2026, 3, [("East zone", "Example Center", 1, 1)])])
        before = copy.deepcopy(payload)
        result = self.analyze(payload)
        self.assertEqual([row["Period"] for row in result["trends"]["rows"]], ["2026 Q2", "2026 Q3"])
        self.assertEqual(result["trends"]["chart_rows"], [{"period": "2026 Q2", "attendance": 10}, {"period": "2026 Q3", "attendance": 6}])
        self.assertEqual(result["center_comparisons"]["eligible_pairs"], 1)
        self.assertEqual(result["center_comparisons"]["rows"][0]["Selected activity entries"], 1)
        self.assertEqual(result["declines"]["rows"][0]["Change"], -4)
        self.assertEqual(result["declines"]["rows"][0]["Change %"], "-40.0%")
        self.assertEqual(result["trends"]["rows"][1]["Submitting centers"], 1)
        self.assertEqual(payload, before)

    def test_calendar_gap_is_not_bridged_or_filled_with_zero(self):
        result = self.analyze([audit(2026, 1, [("East zone", "A", 12)]), audit(2026, 3, [("East zone", "A", 3)])])
        self.assertEqual([row["attendance"] for row in result["trends"]["chart_rows"]], [12, None, 3])
        self.assertEqual(result["trends"]["rows"][1]["Status"], "Quarter audit unavailable")
        self.assertEqual(result["declines"]["rows"], [])
        self.assertFalse(result["center_comparisons"]["comparable"])

    def test_explicit_zero_differs_from_no_submissions_and_no_approved_entries(self):
        periods = [audit(2026, 1, [("East zone", "A", 0)]), audit(2026, 2), audit(2026, 3)]
        result = self.analyze(history(periods, [coverage(2026, 1, [("East zone", "A", 1, 1)]), coverage(2026, 2), coverage(2026, 3, [("East zone", "A", 2, 0)])]))
        self.assertEqual([row["attendance"] for row in result["trends"]["chart_rows"]], [0, None, None])
        self.assertEqual([row["Status"] for row in result["trends"]["rows"]], ["Complete submitted counts", "No submissions", "No approved entries"])
        self.assertEqual([row["Known attendance"] for row in result["trends"]["rows"]], [0, None, None])
        self.assertEqual(result["trends"]["rows"][2]["Submitting centers"], 1)
        self.assertEqual(result["trends"]["rows"][2]["Approved-program centers"], 0)

    def test_unrelated_center_pending_does_not_hide_eligible_center_pair(self):
        prior = audit(2026, 2, [("East zone", "A", 10), ("West zone", "B", 5)])
        current = audit(2026, 3, [("East zone", "A", 6)], pending=[("West zone", "B")])
        result = self.analyze([prior, current])
        self.assertIsNone(result["trends"]["chart_rows"][-1]["attendance"])
        self.assertFalse(result["center_comparisons"]["comparable"])
        self.assertEqual(result["center_comparisons"]["eligible_pairs"], 1)
        by_name = {row["Center"]: row for row in result["center_comparisons"]["rows"]}
        self.assertTrue(by_name["A"]["Eligible"])
        self.assertEqual(by_name["B"]["Selected quarter"], "Pending")
        self.assertEqual(by_name["B"]["Selected activity entries"], 1)
        self.assertEqual([row["Center"] for row in result["declines"]["rows"]], ["A"])

    def test_duplicates_block_that_center_and_overall_total(self):
        prior = audit(2026, 2, [("East zone", "A", 10), ("West zone", "B", 8)])
        current = audit(2026, 3, [("East zone", "A", 6), ("West zone", "B", 4)], duplicates=[("West zone", "b")])
        result = self.analyze([prior, current])
        self.assertIsNone(result["trends"]["chart_rows"][-1]["attendance"])
        self.assertEqual(result["center_comparisons"]["eligible_pairs"], 1)
        self.assertEqual([row["Center"] for row in result["declines"]["rows"]], ["A"])
        self.assertIn("duplicate", result["center_comparisons"]["rows"][1]["Selected quarter"])

    def test_global_validation_and_conservation_errors_block_all_center_changes(self):
        prior = audit(2026, 2, [("East zone", "A", 10)])
        for current in (audit(2026, 3, [("East zone", "A", 6)], blocked=True), audit(2026, 3, [("East zone", "A", 6)])):
            if current["status"] == "ready":
                current["totals"]["participants"] = 99
            result = self.analyze([prior, current])
            self.assertEqual(result["center_comparisons"]["eligible_pairs"], 0)
            self.assertEqual(result["declines"]["rows"], [])

    def test_known_chart_points_only_use_valid_counted_pending_or_partial_subtotals(self):
        periods = [
            audit(2026, 1, [("East zone", "A", 12)]),
            audit(2026, 2, [("East zone", "A", 9)], pending=[("West zone", "B")]),
            audit(2026, 3, [("East zone", "A", 6)]),
        ]
        result = analyze_history(periods, 2026, 3, as_of="2026-08-01")
        self.assertEqual(result["trends"]["known_chart_rows"], [
            {"period": "2026 Q2", "attendance": 9, "status": "Counts pending"},
            {"period": "2026 Q3", "attendance": 6, "status": "Partial quarter"},
        ])
        for current in (
            audit(2026, 3, pending=[("West zone", "B")]),
            audit(2026, 3, [("East zone", "A", 6)], blocked=True),
            audit(2026, 3, [("East zone", "A", 6)], duplicates=[("East zone", "A")]),
            audit(2026, 3),
        ):
            result = analyze_history([current], 2026, 3, as_of="2026-08-01")
            self.assertEqual(result["trends"]["known_chart_rows"], [])

    def test_calendar_current_quarter_and_flagged_partial_are_not_compared(self):
        periods = [audit(2026, 2, [("East zone", "A", 10)]), audit(2026, 3, [("East zone", "A", 6)])]
        result = analyze_history(periods, 2026, 3, as_of="2026-09-30")
        self.assertEqual(result["trends"]["rows"][-1]["Status"], "Partial quarter")
        self.assertEqual(result["declines"]["eligible_pairs"], 0)
        periods[-1]["incomplete_current_quarter"] = True
        self.assertIsNone(self.analyze(periods)["trends"]["chart_rows"][-1]["attendance"])
        periods[-1]["incomplete_current_quarter"] = False
        self.assertEqual(analyze_history(periods, 2026, 3, as_of="2026-10-01")["declines"]["eligible_pairs"], 1)

    def test_center_identity_ignores_case_and_whitespace_but_keeps_zone_and_spelling(self):
        prior = audit(2026, 2, [("East zone", " Example   Center ", 10), ("West zone", "Example Center", 20)])
        current = audit(2026, 3, [("East", "example center", 5), ("West zone", "Example Centre", 9)])
        result = self.analyze([prior, current])
        self.assertEqual(len(result["center_comparisons"]["rows"]), 3)
        self.assertEqual(result["center_comparisons"]["eligible_pairs"], 1)
        self.assertEqual(result["declines"]["rows"][0]["Zone"], "East")

    def test_roster_detects_never_seen_center_but_other_activity_is_a_submission(self):
        payload = history([audit(2026, 2, [("East zone", "A", 5)]), audit(2026, 3)], [coverage(2026, 2, [("East zone", "A", 1, 1)]), coverage(2026, 3, [("East zone", "A", 2, 0)])])
        roster = [{"zone": "East", "center": "a"}, {"zone": "Canada", "center": "New Center"}]
        result = self.analyze(payload, expected_centers=roster)["submission_followup"]
        self.assertEqual(result["basis"], "expected_roster")
        self.assertEqual(result["missing_count"], 1)
        by_name = {row["Center"]: row for row in result["rows"]}
        self.assertEqual(by_name["a"]["Status"], "Submitted other activities; no approved entries")
        self.assertEqual(by_name["New Center"]["Status"], "Missing submission")
        self.assertEqual(by_name["New Center"]["Last submitted"], "Not observed in this history")

    def test_without_roster_historical_absence_is_only_followup(self):
        payload = history([audit(2026, 2), audit(2026, 3)], [coverage(2026, 2, [("East zone", "Prior Center", 1, 0)]), coverage(2026, 3)])
        result = self.analyze(payload)["submission_followup"]
        self.assertEqual(result["basis"], "historical_observation")
        self.assertIsNone(result["missing_count"])
        self.assertEqual(result["followup_count"], 1)
        self.assertEqual(result["rows"][0]["Status"], "Previously submitted; follow up")
        self.assertIn("never-seen", " ".join(result["notes"]))

    def test_uncertain_coverage_prevents_definitive_missing_roster_finding(self):
        roster = [{"zone": "Canada", "center": "Expected Center"}]
        for payload in (history([audit(2026, 3)], [coverage(2026, 3, coverage_uncertain=True)]), history([audit(2026, 3)], [coverage(2026, 3)], unassigned_source_rows=[{"row_number": 4}]), [audit(2026, 3)]):
            with self.subTest(payload=payload):
                result = self.analyze(payload, expected_centers=roster)["submission_followup"]
                self.assertTrue(result["uncertain"])
                self.assertIsNone(result["missing_count"])
                self.assertEqual(result["outstanding_count"], 1)
                self.assertEqual(result["rows"][0]["Status"], "Not observed; verify source coverage")

    def test_partial_roster_check_does_not_claim_reporting_deadline_was_missed(self):
        payload = history([audit(2026, 3)], [coverage(2026, 3)])
        result = analyze_history(payload, 2026, 3, as_of="2026-08-01", expected_centers=[{"zone": "East", "center": "Expected Center"}])
        self.assertEqual(result["submission_followup"]["rows"][0]["Status"], "No submission yet (quarter incomplete)")
        self.assertIsNone(result["submission_followup"]["missing_count"])
        self.assertEqual(result["submission_followup"]["outstanding_count"], 1)
        self.assertIn("not a missed reporting deadline", " ".join(result["submission_followup"]["notes"]))

    def test_roster_validation_deduplication_and_quarter_validation(self):
        payload = history([audit(2026, 3)], [coverage(2026, 3)])
        result = self.analyze(payload, expected_centers=[{"zone": "East", "center": "A"}, {"zone": "East zone", "center": " a "}])
        self.assertEqual(result["submission_followup"]["expected_count"], 1)
        with self.assertRaisesRegex(ValueError, "verified"):
            self.analyze(payload, expected_centers=[{"zone": "Unknown", "center": "A"}])
        with self.assertRaises(ValueError):
            analyze_history(payload, 2026, True)
        with self.assertRaisesRegex(ValueError, "same quarter"):
            self.analyze([audit(2026, 3), audit(2026, 3)])


if __name__ == "__main__":
    unittest.main()
