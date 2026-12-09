"""Summarize the evidence produced by a single try-test invocation."""

import csv
import json
import math
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from riverqa.core import write_json
from riverqa.regression import BOOT_LIMIT_S
from riverqa.results import GROUPS, QUICK_REQUIRED, REQUIRED, STATES, group_of
from riverqa.trial_ram import build_record

# The probe has no batch record. Quick QA verifies the staged NFC expectation.
NO_BATCH_CHECKS = {
    "preflight.continuity", *GROUPS["identity"], "health.boot_evidence",
    "health.boot_signals", "health.regression", "radios.nfc",
}


def qa_verdict(out, mode, process_exit, requested_skip):
    required = QUICK_REQUIRED if mode == "quick" else REQUIRED
    skipped = [cid for cid in required if cid in requested_skip or group_of(cid) in requested_skip]
    verdict = {
        "status": "skipped" if process_exit is None else "unverified",
        "exit_code": process_exit, "run_id": None, "report": None,
        "failed": [], "skipped": required if process_exit is None else skipped,
        "unverified": [], "probe_only_unverified": [],
    }
    if process_exit is None:
        return verdict

    try:
        receipt = json.loads((out / f"{mode}.log").read_text().splitlines()[-1])
        report = Path(receipt["results"])
        doc = json.loads(report.read_text())
        checks = doc["results"]
        halted = doc["halted"]
        if (doc["mode"] != mode or doc["run_id"] != receipt["run_id"]
                or doc["exit_code"] != receipt["exit_code"] or doc["exit_code"] != process_exit
                or process_exit not in (0, 1, 2) or doc["required"] != required
                or doc["only"] or doc["skip"] != requested_skip
                or not all(result["state"] in STATES and isinstance(result["summary"], str)
                           for result in checks.values())):
            raise ValueError("QA receipt, results and process exit do not agree")
    except (OSError, IndexError, KeyError, ValueError, TypeError, AttributeError) as exc:
        verdict["unverified"] = [cid for cid in required if cid not in skipped]
        verdict["error"] = str(exc)
        return verdict

    failed = [cid for cid, result in checks.items() if result["state"] == "FAIL"]
    unverified = [cid for cid in required if cid not in skipped and
                  checks.get(cid, {}).get("state") not in ("PASS", "FAIL")]
    unverified.extend(cid for cid, result in checks.items()
                      if cid not in required and result["state"] == "UNVERIFIED")
    probe_only = [
        cid for cid in unverified if mode == "probe" and cid in NO_BATCH_CHECKS
        and checks.get(cid, {}).get("state") == "UNVERIFIED"
        and checks[cid]["summary"].startswith("no batch")
    ]
    if failed:
        status = "fail"
    elif halted or set(unverified) - set(probe_only) or (process_exit != 0 and not probe_only):
        status = "unverified"
    else:
        status = "pass"
    verdict.update(status=status, run_id=doc["run_id"], report=str(report), failed=failed,
                   unverified=unverified, probe_only_unverified=probe_only, halted=halted)
    return verdict


def boot_verdict(out, build_id):
    path = out / "pre-setup-boots.csv"
    if not path.exists():
        return {"status": "skipped"}
    with path.open() as data:
        row = next(csv.DictReader(data), {})
    try:
        seconds = float(row["host_boot_seconds"])
        if row["boot"] != "1" or row["build_id"] != build_id or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except (KeyError, ValueError):
        return {"status": "unverified"}
    return {"status": "pass" if seconds <= BOOT_LIMIT_S else "fail",
            "host_seconds": seconds, "limit_seconds": BOOT_LIMIT_S}


def main():
    directory, record, phase, rc, ram_status, quick_rc, probe_rc, rollback_rc, skip_audio = sys.argv[1:]
    out = Path(directory)
    build = build_record(Path(record))
    quick = qa_verdict(out, "quick", int(quick_rc) if quick_rc else None, [])
    probe = qa_verdict(out, "probe", int(probe_rc) if probe_rc else None,
                       ["hardware.audio"] if skip_audio == "yes" else [])
    ram_path = out / "trial-ram.json"
    if ram_status == "measured":
        ram = json.loads(ram_path.read_text())
        ram_status = ram["gate"] if ram["build_id"] == build["build_id"] else "unverified"
    boot = boot_verdict(out, build["build_id"])
    statuses = {ram_status, boot["status"], quick["status"], probe["status"]}
    if "fail" in statuses or int(rc) or (rollback_rc and int(rollback_rc)):
        status = "fail"
    elif statuses == {"pass"}:
        status = "pass"
    else:
        status = "unverified"
    code = {"pass": 0, "fail": 1, "unverified": 2}[status]
    path = out / "trial-verdict.json"
    write_json(path, {
        "build_id": build["build_id"], "status": status, "exit_code": code,
        "last_phase": phase, "pipeline_exit_code": int(rc),
        "rollback_exit_code": int(rollback_rc) if rollback_rc else None,
        "boot": boot,
        "ram": {"status": ram_status, "report": str(ram_path) if ram_path.exists() else None},
        "qa": {"quick": quick, "probe": probe},
    })
    print(json.dumps({"build_id": build["build_id"], "status": status, "exit_code": code,
                      "results": str(path)}), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
