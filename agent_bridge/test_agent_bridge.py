import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import agent_bridge as a

HERE = Path(__file__).resolve().parent
PROJECT = {"projectId": "p", "expired": False}


def creator(i):
    return {"creatorId": f"u{i}", "email": f"u{i}@example.org", "platform": "TikTok",
            "hasContact": True, "followers": 100, "avgViews": 50, "name": f"Team {i}"}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "fixtures" / "fixtures.json").read_text(encoding="utf-8"))
        self.tool = a.mock_server(self.data)

    def test_strict_contact_defaults_and_stable_order(self):
        rows = [creator(3), creator(1), dict(creator(2), followers=200)]
        rows += [dict(creator(4), hasContact=value) for value in (False, None, "true", 1)]
        rows.append(dict(creator(5), platform="YouTube"))
        self.assertEqual([x["creatorId"] for x in a.filter_creators(rows, {})], ["u2", "u3", "u1"])
        self.assertEqual(rows[0]["creatorId"], "u3")

    def test_all_filter_dimensions_and_inclusive_bounds(self):
        criteria = dict(language="en", region="US", gender="female", skinTone="medium",
                        followerMin=42000, followerMax=42000, avgViewsMin=8000, avgViewsMax=8000)
        self.assertEqual(self.tool("screen_creators", criteria), ["C01"])
        self.assertEqual(self.tool("screen_creators", dict(criteria, region="CA")), [])

    def test_keyword_name_only(self):
        self.assertEqual(self.tool("screen_creators", {"mode": "keyword", "aiQuery": "MIA"}), ["C01", "C02"])
        self.assertEqual(self.tool("screen_creators", {"mode": "keyword", "aiQuery": "example"}), [])

    def test_reject_invalid_criteria(self):
        for criteria in [{"followerMin": True}, {"mode": "keyword"}, {"aiQuery": "x"},
                         {"avgViewsMin": 2, "avgViewsMax": 1}, {"hasContact": False}]:
            with self.subTest(criteria=criteria), self.assertRaises(a.Problem):
                self.tool("screen_creators", criteria)

    def test_plan_redaction_and_status_priority(self):
        plan = self.tool("plan_invite_batch", self.data["batches"][0])
        self.assertEqual([r["reason"] for r in plan], ["awaiting_confirmation", "no_email",
                         "duplicate_email", "duplicate_in_request", "already_queued_or_sent"])
        self.assertNotIn("@", json.dumps(plan))
        self.assertEqual(self.tool("plan_invite_batch", self.data["batches"][1])[0]["reason"], "project_expired")

    def test_limit_counts_distinct_valid_emails(self):
        rows = [dict(creator(500), email="bad@"), creator(0), dict(creator(501), email=" U0@EXAMPLE.ORG ")]
        rows.extend(creator(i) for i in range(1, 201))
        plan = a.plan_invite_batch(rows, PROJECT)
        self.assertEqual(sum(r["status"] == "planned" for r in plan), 200)
        self.assertEqual(plan[2]["reason"], "duplicate_email")
        self.assertEqual(plan[-1]["reason"], "batch_limit_exceeded")

    def test_raw_row_limit_before_dedup(self):
        self.assertEqual(len(a.plan_invite_batch([creator(1)] * 1000, PROJECT)), 1000)
        with self.assertRaisesRegex(a.Problem, "too_many_rows"):
            a.plan_invite_batch([creator(1)] * 1001, PROJECT)

    def test_untrusted_parameters_never_accepted(self):
        for key in ["email", "to", "recipients", "send", "brandId"]:
            with self.assertRaisesRegex(a.Problem, "forbidden_parameter"):
                self.tool("plan_invite_batch", {**self.data["batches"][0], key: "external@example.org"})
        for key in ["threadVersion", "idempotencyKey", "accept", "submit"]:
            with self.assertRaisesRegex(a.Problem, "forbidden_parameter"):
                self.tool("draft_negotiation", {"threadId": "T01", key: "1"})
        with self.assertRaises(a.Problem):
            self.tool("send", {})

    def test_row_isolation_and_no_address_injection(self):
        data = {"batches": [{"projectId": "P01", "creatorIds": ["C01", {"email": "x@example.org"}, "C03"]}]}
        rows, errors = a.run(data, self.tool)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(errors), 1)
        self.assertEqual(rows[-1]["blockers"], ["no_email"])
        self.assertNotIn("@", a.render(rows))

    def test_alignment_is_pure_and_order_is_read_only(self):
        self.assertTrue(a.check_negotiation_items([1], [2]))
        self.assertFalse(a.check_negotiation_items([], [2]))
        self.assertFalse(a.check_negotiation_items("a", "b"))
        before = json.dumps(self.data)
        self.assertEqual(self.tool("draft_negotiation", {"threadId": "T03"}), {"state": "read_only"})
        self.assertEqual(self.tool("draft_negotiation", {"threadId": "T01"})["state"], "draft")
        self.assertEqual(json.dumps(self.data), before)

    def test_receipt_meaning_and_sanitized_errors(self):
        results, errors = a.run(self.data, self.tool)
        report = a.render(results)
        self.assertEqual(len(results), 21)
        self.assertEqual({r["category"] for r in results}, set(a.CATEGORIES))
        self.assertEqual([e.split("\t")[1] for e in errors],
                         ["items_mismatch", "missing_field", "invalid_json", "429", "401", "403"])
        for word in ("已发送", "已送达", "ignored", "@", "永久失败"):
            self.assertNotIn(word, report + str(errors))
        for word in ("仅入队", "需重试", "至少等待 32 秒", "empty_content"):
            self.assertIn(word, report)

    def test_missing_header_and_unknown_error_do_not_leak(self):
        data = {"receipts": [{"httpStatus": 429, "retryAfter": "PRIVATE"},
                             {"creatorId": "c", "projectId": "p", "status": "failed", "reason": "PRIVATE"}]}
        rows, errors = a.run(data, a.mock_server(data))
        self.assertEqual(rows[0]["category"], a.COST)
        self.assertEqual(rows[1]["category"], a.INFO)
        self.assertNotIn("PRIVATE", a.render(rows) + str(errors))

    def test_transport_injection(self):
        call_tool = Mock(side_effect=[a.Problem("403"), ["C01"]])
        rows, _ = a.run({"screens": [{}, {}]}, call_tool)
        self.assertEqual([r["category"] for r in rows], [a.DENIED, a.READY])
        call_tool.assert_called_with("screen_creators", {})

    def test_missing_creator_id_is_logged_and_valid_creator_remains(self):
        data = {"creators": [{"platform": "TikTok", "hasContact": True}, creator(3)], "screens": [{}]}
        rows, errors = a.run(data, a.mock_server(data))
        self.assertIn("creators-1\tmissing_field", errors)
        self.assertIn("u3", a.render(rows))

    def test_two_cli_runs_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            def snapshot():
                subprocess.run([sys.executable, "-B", str(HERE / "agent_bridge.py"), "--out", tmp],
                               check=True, capture_output=True)
                return [(Path(tmp) / name).read_bytes() for name in ("report.md", "errors.log")]
            self.assertEqual(snapshot(), snapshot())

    def test_unreadable_json_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_bytes(b"{")
            p = subprocess.run([sys.executable, str(HERE / "agent_bridge.py"), "--input", str(path),
                                "--out", tmp], capture_output=True)
            self.assertEqual(p.returncode, 2)
            self.assertEqual((Path(tmp) / "errors.log").read_bytes(), b"input\tinvalid_json\n")


if __name__ == "__main__":
    unittest.main()
