"""Trial verdicts distinguish a failed feature from a probe-only gap."""

import json
import tempfile
import unittest
from pathlib import Path

import _path  # noqa: F401
from riverqa.results import REQUIRED
from riverqa.trial_verdict import qa_verdict


class TrialProbeVerdict(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)

    def probe(self, changes, code):
        skip = ["hardware.audio"]
        checks = {cid: {"state": "PASS", "summary": ""} for cid in REQUIRED if cid not in skip}
        checks.update({cid: {"state": state, "summary": reason} for cid, (state, reason) in changes.items()})
        report = self.out / "results.json"
        receipt = {"run_id": "qa-probe-test", "results": str(report), "exit_code": code}
        report.write_text(json.dumps({
            **receipt, "mode": "probe", "required": REQUIRED, "only": [], "skip": skip,
            "halted": None, "results": checks,
        }))
        (self.out / "probe.log").write_text("QA output\n" + json.dumps(receipt) + "\n")
        return qa_verdict(self.out, "probe", code, skip)

    def test_probe_without_batch_passes_with_reported_gap_and_speaker_skip(self):
        result = self.probe({"preflight.continuity": ("UNVERIFIED", "no batch (probe run)")}, 2)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["unverified"], ["preflight.continuity"])
        self.assertEqual(result["probe_only_unverified"], ["preflight.continuity"])
        self.assertEqual(result["skipped"], ["hardware.audio"])

    def test_probe_failure_wins_over_unverified(self):
        result = self.probe({
            "preflight.continuity": ("UNVERIFIED", "no batch (probe run)"),
            "radios.bluetooth": ("FAIL", "target absent"),
        }, 1)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["failed"], ["radios.bluetooth"])

    def test_probe_coverage_gap_remains_unverified(self):
        result = self.probe({
            "preflight.continuity": ("UNVERIFIED", "no batch (probe run)"),
            "health.boot_evidence": ("UNVERIFIED", "no result (check did not run)"),
            "radios.gps": ("UNVERIFIED", "missing callback receipt"),
        }, 2)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["probe_only_unverified"], ["preflight.continuity"])

    def test_missing_receipt_and_unstarted_report_differ(self):
        result = qa_verdict(self.out, "probe", 1, ["hardware.audio"])
        self.assertEqual(result["status"], "unverified")
        self.assertIn("radios.bluetooth", result["unverified"])
        self.assertNotIn("hardware.audio", result["unverified"])
        self.assertEqual(qa_verdict(self.out, "probe", None, [])["status"], "skipped")
