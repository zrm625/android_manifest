"""phone-qa: the QA harness for river batches (DESIGN.md)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import traceback
from pathlib import Path

from . import bootsig, evidence, fbmode, flashing, journal as jmod, reboots, regression, stage
from .bench import attempt_rows
from .core import (BENCH_HOME, CODENAME, QA_DIR, SCRIPTS_DIR, SERIAL, batch_dir, bench_path, log, new_id,
                   now_iso, read_json, sha256_file, write_json, append_jsonl)
from .controls import active as control_active
from .device import Device, GuardError
from .lock import DeviceLock, LockError
from .results import GROUPS
from .results import (FAIL, INFO, PASS, QUICK_REQUIRED, REQUIRED, UNVERIFIED, BASELINE_REQUIRED,
                      GateInputs, Result, eligibility, exit_code, fill_missing, low_ram_check, worst)

QA_HOME = bench_path("qa")
GROUPS_IDENTITY = GROUPS["identity"]
FIXTURES_JSON = QA_DIR / "fixtures.json"
THRESHOLDS_JSON = QA_DIR / "thresholds.json"
KNOWN_GOOD = QA_HOME / "known-good.json"
CONTROLS_FILE = QA_HOME / "controls.json"
CONTROL_OVERRIDE = QA_HOME / "control-override.json"
HISTORY = QA_HOME / "history.jsonl"
CALIBRATION_FILE = QA_HOME / "calibration.json"
TELEPHONY_RE = re.compile(r"feature:android\.hardware\.telephony")
BAD_DROPBOX = ("system_server_crash", "system_app_crash", "data_app_crash", "SYSTEM_TOMBSTONE",
               "system_server_native_crash", "system_app_native_crash", "data_app_native_crash")
WATCHED_PROCS = {
    "system_server": "system_server",
    "cameraserver": "cameraserver",
    "audioserver": "audioserver",
    # No camera_provider: the lazy camera HAL (sdm632-common #4) starts and
    # exits on demand. final.hal_deaths still catches a crashing HAL.
    "audio_hal": "android.hardware.audio.service",
    "fingerprint_hal": "android.hardware.biometrics.fingerprint@2.1-service-ets",
}


# --- harness version and controls ------------------------------------------------

def harness_version() -> str:
    """Content hash of phone-qa, the riverqa sources, the helper sources, the
    fixtures pins, the thresholds, the whole paths and chain blocks of
    boot-timing.json (the allowance A and its proofs) and the known-good
    calibration seed (B3). The seed is the immutable calibration_seed field,
    never ram_reference, so retiring the seed at the first tag doesn't change
    the version and silently disqualify the controls."""
    h = hashlib.sha256()
    files = [SCRIPTS_DIR / "phone-qa", THRESHOLDS_JSON, FIXTURES_JSON]
    files += sorted((QA_DIR / "lib" / "riverqa").rglob("*.py"))
    files += sorted(p for p in (QA_DIR / "helper").rglob("*") if p.is_file())
    for f in files:
        if f.exists():
            h.update(str(f.relative_to(QA_DIR.parent)).encode())
            h.update(f.read_bytes())
    timing = reboots.load_timing()
    h.update(json.dumps({"paths": timing.get("paths"), "chain": timing.get("chain")}, sort_keys=True).encode())
    kg = read_json(KNOWN_GOOD, {}) or {}
    h.update(json.dumps(kg.get("calibration_seed"), sort_keys=True).encode())
    return h.hexdigest()[:16]


def controls_status(version: str) -> tuple[bool, str]:
    from .controls import CONTROLS
    data = read_json(CONTROLS_FILE, {}) or {}
    got = (data.get(version) or {}).get("results") or {}
    missing = [c for c in CONTROLS if not (got.get(c) or {}).get("qualified")]
    if missing:
        return False, f"{len(missing)}/{len(CONTROLS)} controls not qualified for harness {version}"
    return True, ""


def calibration_runs(version: str) -> int:
    """Clean --calibrate runs recorded for this harness version."""
    data = read_json(CALIBRATION_FILE, {}) or {}
    return len((data.get(version) or {}).get("clean_runs") or [])


def record_calibration(run: "Run", code: int) -> None:
    """A full --calibrate run with exit 0 counts toward the 5 the gate needs."""
    if run.mode != "calibrate" or code != 0 or run.only or run.skip:
        return
    data = read_json(CALIBRATION_FILE, {}) or {}
    data.setdefault(run.version, {"clean_runs": []})["clean_runs"].append(
        {"run_id": run.run_id, "batch": run.batch_id, "at": now_iso()})
    write_json(CALIBRATION_FILE, data)


# RIVERQA_* variables that configure the host rather than break the run.
NOT_CONTROL_ENV = {"RIVERQA_KEYSTORE"}


def control_overrides() -> list[str]:
    found = [k for k in os.environ if k.startswith("RIVERQA_") and k not in NOT_CONTROL_ENV]
    if CONTROL_OVERRIDE.exists():
        found.append(str(CONTROL_OVERRIDE))
    return found


# --- the run -----------------------------------------------------------------------

class Run:
    def __init__(self, mode: str, batch_id: str | None, only: list[str], skip: list[str]):
        self.mode = mode
        self.batch_id = batch_id
        self.only, self.skip = only, skip
        self.run_id = new_id(f"qa-{mode}")
        self.dir = QA_HOME / "runs" / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dev = Device(SERIAL)
        self.results: dict[str, Result] = {}
        self.batch = stage.load(batch_id) if batch_id else None
        self.build_record: Path | None = None
        self.thresholds = read_json(THRESHOLDS_JSON, {}) or {}
        self.journal = jmod.Journal(QA_HOME / "journal.json", QA_HOME)
        self.snapshot: dict = {}
        self.started = time.time()
        self.version = harness_version()
        self.flash_attempt = self._flash_attempt()
        self.server = None
        self.helper = None
        self.halted: str | None = None
        self.logcat = None
        self.logcat_file = None
        self.logcat_dead: str | None = None
        self.logcat_restarts: list = []
        self.bootcount_expected: int | None = None

    def _flash_attempt(self) -> dict | None:
        if not self.batch_id:
            return None
        frec = read_json(batch_dir(self.batch_id) / "flash.json", {}) or {}
        atts = frec.get("attempts") or []
        # Only the latest attempt counts, and only if it booted: an earlier
        # attempt's boot is not the build on the phone.
        return atts[-1] if atts and atts[-1].get("result") == "booted" else None

    def add(self, r: Result) -> Result:
        self.results[r.id] = r
        mark = {"PASS": "PASS", "FAIL": "FAIL", "UNVERIFIED": "UNVR", "INFO": "INFO"}[r.state]
        print(f"  {mark:4}  {r.id:24} {r.summary}", flush=True)
        return r

    def wanted(self, cid: str) -> bool:
        grp = cid.split(".", 1)[0]
        if grp == "preflight":
            return True   # --only and --skip never drop preflight (C5)
        if self.only and cid not in self.only and grp not in self.only:
            return False
        if cid in self.skip or grp in self.skip:
            return False
        return True

    def guard(self) -> None:
        self.dev.guard()

    def attempt_id(self) -> str | None:
        return (self.flash_attempt or {}).get("attempt_id")


def run_check(run: Run, cid: str, fn, *args, **kw) -> None:
    """Run one check; exceptions become UNVERIFIED (never PASS)."""
    if not run.wanted(cid):
        return
    t0 = time.monotonic()
    try:
        out = fn(run, *args, **kw)
    except GuardError:
        raise
    except Exception as e:  # noqa: BLE001
        (run.dir / "errors.log").open("a").write(f"--- {cid}\n{traceback.format_exc()}\n")
        out = Result(cid, UNVERIFIED, f"check raised {type(e).__name__}: {e}")
    for r in out if isinstance(out, list) else [out]:
        r.seconds = round(time.monotonic() - t0, 1)
        run.add(r)


# --- preflight ---------------------------------------------------------------------

def check_fixtures(run: Run) -> Result:
    spec = read_json(FIXTURES_JSON)
    if not spec:
        return Result("preflight.fixtures", UNVERIFIED, "qa/fixtures.json missing")
    fdir = Path(os.path.expandvars(spec.get("dir", "$BENCH_HOME/qa/fixtures")).replace("$BENCH_HOME", str(BENCH_HOME)))
    bad = []
    for name, f in spec["files"].items():
        p = fdir / f["file"]
        if not p.exists():
            bad.append(f"{f['file']} missing")
        elif sha256_file(p) != f["sha256"]:
            bad.append(f"{f['file']} hash mismatch")
    if bad:
        return Result("preflight.fixtures", UNVERIFIED, "; ".join(bad))
    run.fixtures_dir = fdir
    run.fixtures = spec
    return Result("preflight.fixtures", PASS, f"{len(spec['files'])} fixtures, hashes match")


def check_controls(run: Run) -> Result:
    found = control_overrides()
    if run.mode != "control" and found:
        return Result("preflight.controls", FAIL, "control override present in a " + run.mode + " run: " +
                      ", ".join(found))
    if run.mode == "control":
        return Result("preflight.controls", PASS, f"control mode ({os.environ.get('RIVERQA_CONTROL')})")
    return Result("preflight.controls", PASS, "no control overrides")


def check_journal(run: Run) -> Result:
    from .restore import recover_journal
    before = {e["id"]: e for e in run.journal.entries}
    restored, dropped, failed = recover_journal(run)
    after = {e["id"] for e in run.journal.entries}
    gone = {e["id"] for e in dropped}
    entries = [{"run_id": e.get("run_id"), "kind": e["kind"], "key": e["key"]}
               for i, e in before.items() if i not in after and i not in gone]
    d = {"restored": len(entries), "restored_entries": entries, "dropped": len(dropped)}
    if failed:
        return Result("preflight.journal", FAIL, "journal recovery failed: " + "; ".join(failed), d)
    if control_active() == "killed-mid-check":
        killed = killed_runs({e["run_id"] for e in entries if e["run_id"] and e["run_id"] != run.run_id})
        d["killed_runs"] = killed
        if entries and killed:
            run.control_injected = "killed-mid-check"
    return Result("preflight.journal", PASS, f"restored {len(entries)}, dropped {len(dropped)} after a wipe", d)


def killed_runs(run_ids: set) -> list[str]:
    """Runs that left journal entries and never wrote results.json: they were
    killed, not finished."""
    return sorted(r for r in run_ids if not (QA_HOME / "runs" / r / "results.json").exists())


def proc_info(dev: Device) -> dict:
    """PID and start time (field 22 of /proc/<pid>/stat) of the watched processes."""
    out = {}
    for key, name in WATCHED_PROCS.items():
        pids = dev.sh(f"pidof {name}").split()
        if not pids:
            out[key] = None
            continue
        pid = pids[0]
        stat = dev.sh(f"cat /proc/{pid}/stat")
        try:
            start = stat.rsplit(")", 1)[1].split()[19]
        except IndexError:
            start = None
        out[key] = {"pid": pid, "start": start, "name": name}
    return out


def check_snapshot(run: Run) -> Result:
    dev = run.dev
    st = dev.boot_status()
    if st is None:
        return Result("preflight.snapshot", UNVERIFIED, "cannot read boot status")
    reads = diagnostic_reads(dev)
    bad = [f"{k}: {v[2]}" for k, v in reads.items() if not v[0]]
    if bad:
        return Result("preflight.snapshot", UNVERIFIED, "diagnostics unreadable at preflight: " + "; ".join(bad))
    run.snapshot = {
        "boot_id": st.boot_id, "uptime": st.uptime,
        "procs": proc_info(dev),
        "dropbox": bootsig.dropbox_tags(reads["dropbox"][1]),
        "tombstones": sorted(reads["tombstones"][1].split()),
        "pstore": hashlib.sha256(reads["pstore"][1]).hexdigest(),
        "crash": reads["crash"][1],
        "hal_deaths": hal_deaths(dev),
    }
    write_json(run.dir / "snapshot.json", run.snapshot)
    start_logcat(run)
    missing = [k for k, v in run.snapshot["procs"].items() if v is None]
    return Result("preflight.snapshot", PASS if not missing else UNVERIFIED,
                  f"boot_id {st.boot_id[:8]}, uptime {st.uptime:.0f} s" +
                  (f"; not running: {', '.join(missing)}" if missing else ""),
                  {"procs": run.snapshot["procs"]})


def diagnostic_reads(dev: Device) -> dict[str, tuple[bool, object, str]]:
    """The reads preflight snapshots and the final checks compare: each is
    (ok, content, why). Content is text, except pstore (bytes)."""
    out = {}
    for key, kind, cmd in (("dropbox", "dropbox", "dumpsys dropbox"), ("tombstones", "tombstones", "ls /data/tombstones"),
                           ("crash", "crash", "logcat -b crash -d")):
        ok, text, why = evidence.checked_read(dev, kind, cmd)
        out[key] = (ok, text, why)
    out["pstore"] = evidence.read_pstore(dev, "*")
    return out


# --- the streamed logcat (A3) -------------------------------------------------------
# The stream dies when USB re-enumerates (the USB check). It is restarted right
# after that check from the phone time taken before it, appending to the same
# file. A stream found dead at any other point was not restarted, and the
# final health check is then UNVERIFIED.

def logcat_since(dev: Device) -> str | None:
    """The phone's local time in logcat -T's 'MM-DD hh:mm:ss.mmm' form,
    rounded down to the second (an overlap only repeats lines)."""
    r = dev.read("date +'%m-%d %H:%M:%S'")
    t = r.out.strip()
    return t + ".000" if r.ok and re.match(r"^\d\d-\d\d \d\d:\d\d:\d\d$", t) else None


def start_logcat(run: Run, since: str | None = None) -> None:
    import subprocess
    fresh = since is None
    f = open(run.dir / "logcat.txt", "w" if fresh else "a")
    if not fresh:
        f.write(f"--------- phone-qa: stream restarted from {since}\n")
        f.flush()
    run.logcat_file = f
    run.logcat = subprocess.Popen(["adb", "-s", run.dev.serial, "logcat", "-b", "crash,kernel,main", "-v", "threadtime",
                                   "-T", since or "1"], stdout=f, stderr=subprocess.DEVNULL)


def logcat_alive(run: Run) -> bool:
    p = getattr(run, "logcat", None)
    return p is not None and p.poll() is None


def logcat_check(run: Run, where: str) -> None:
    """Record a stream that died where it wasn't expected to."""
    if getattr(run, "logcat", None) is not None and not logcat_alive(run):
        run.logcat_dead = run.logcat_dead or f"streamed logcat died before {where} and was not restarted"


def logcat_restart(run: Run, since: str | None, where: str) -> None:
    """After the USB check: restart the stream from ``since`` (phone time
    taken before the check). Without a start time the gap can't be covered."""
    if getattr(run, "logcat", None) is None:
        return
    if logcat_alive(run):
        return
    run.logcat_file.close()
    if since is None:
        run.logcat_dead = run.logcat_dead or f"streamed logcat died at {where}; no phone time to restart from"
        return
    start_logcat(run, since)
    run.logcat_restarts.append({"after": where, "since": since})


def stop_logcat(run: Run) -> None:
    """Terminate the stream (every exit path). Safe to call twice."""
    p = getattr(run, "logcat", None)
    if p is not None:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except Exception:  # noqa: BLE001
                p.kill()
        run.logcat = None
    f = getattr(run, "logcat_file", None)
    if f is not None and not f.closed:
        f.close()


def hal_deaths(dev: Device) -> str | None:
    m = re.search(r"HAL deaths since last reboot: (\d+)", dev.sh("dumpsys fingerprint"))
    return m.group(1) if m else None


def boot_count_verdict(n: int, expected: int) -> tuple[str, str]:
    if n == expected:
        return PASS, f"{n} SYSTEM_BOOT entries = first boot + {expected - 1} bench boots"
    if n > expected:
        return FAIL, f"{n} SYSTEM_BOOT entries, expected {expected}: the phone booted again after the last bench boot"
    return UNVERIFIED, f"{n} SYSTEM_BOOT entries, expected {expected}"


def continuity_verdict(rows: list[dict], live_boot_id: str | None, system_boots: int | None) -> tuple[str, str, int]:
    """Was there a reset between the last bench boot and this run (B2)? The
    live boot_id must be the last bench row's, and dropbox must hold exactly
    one SYSTEM_BOOT for the first boot plus one per bench boot of this flash
    attempt. Returns (state, summary, expected count)."""
    expected = 1 + len(rows)
    if not rows:
        return UNVERIFIED, "no bench rows for this flash attempt", expected
    if live_boot_id is None or system_boots is None:
        return UNVERIFIED, "cannot read the boot_id or dropbox", expected
    if live_boot_id != rows[-1].get("boot_id"):
        return FAIL, (f"boot_id {live_boot_id[:8]} is not the last bench boot's ({str(rows[-1].get('boot_id'))[:8]}): "
                      "the phone reset after the bench"), expected
    st, msg = boot_count_verdict(system_boots, expected)
    return st, f"boot_id is the last bench boot's; {msg}", expected


def system_boot_count(dev: Device) -> int | None:
    ok, dump, _ = evidence.checked_read(dev, "dropbox", "dumpsys dropbox")
    return bootsig.dropbox_tags(dump).count("SYSTEM_BOOT") if ok else None


def check_continuity(run: Run) -> Result:
    if run.batch is None:
        return Result("preflight.continuity", UNVERIFIED, NO_BATCH)
    st = run.dev.boot_status()
    state, msg, expected = continuity_verdict(batch_rows(run), st.boot_id if st else None,
                                              system_boot_count(run.dev))
    run.bootcount_expected = expected
    return Result("preflight.continuity", state, msg)


def check_boot_count_now(run: Run) -> tuple[str, str]:
    """The final re-check of the SYSTEM_BOOT count (B2)."""
    n = system_boot_count(run.dev)
    if n is None:
        return UNVERIFIED, "dropbox unreadable for the boot count"
    return boot_count_verdict(n, run.bootcount_expected)


def check_helper(run: Run) -> Result:
    from .helperapk import ensure_helper
    try:
        apk, key = ensure_helper()
    except Exception as e:  # noqa: BLE001
        return Result("preflight.helper", UNVERIFIED, f"helper build failed: {e}")
    run.helper_apk = apk
    return Result("preflight.helper", PASS, f"helper {apk.name} (cache key {key[:12]})")


def fb_mode_preflight(run: Run) -> bool:
    """A leftover fb_mode obligation (review round 4), before the guard: the
    phone may be sitting in fastboot. Recovery clears it and boots Android.
    That reboot is not one the batch planned, so the run stops with
    preflight.journal FAIL; run it again (the boot signals will show the
    extra boot). With nothing pending this does nothing; a phone merely
    sitting in fastboot fails the guard as before."""
    from . import fbmode
    if fbmode.pending(run.journal) is None:
        return True
    try:
        what = fbmode.recover(run.dev, 900, j=run.journal).what
    except Exception as e:  # noqa: BLE001 - any failure stops the run
        run.add(Result("preflight.journal", FAIL, f"fb_mode recovery failed: {e}"))
        return False
    run.add(Result("preflight.journal", FAIL, f"fb_mode recovery: {what}; the phone rebooted outside the "
                   "batch plan, so this run stops. Run phone-qa again.", {"fb_mode": what}))
    return False


def preflight(run: Run, lock_result: Result) -> bool:
    """False stops the run: nothing after preflight may run unless the
    guards, the controls check, the fixtures, journal recovery and the helper
    all passed (C5)."""
    run.add(lock_result)
    if not fb_mode_preflight(run):
        return False
    try:
        run.guard()
        run.add(Result("preflight.guards", PASS, f"{SERIAL} is {CODENAME} in adb device mode"))
    except GuardError as e:
        run.add(Result("preflight.guards", FAIL, str(e)))
        return False
    run.dev.root()

    def passed(cid: str) -> bool:
        r = run.results.get(cid)
        return r is not None and r.state == PASS

    run_check(run, "preflight.controls", check_controls)
    if not passed("preflight.controls"):
        return False
    if run.mode != "baseline":
        run_check(run, "preflight.fixtures", check_fixtures)
        if not passed("preflight.fixtures"):
            return False  # a missing fixture: nothing else runs
    run_check(run, "preflight.journal", check_journal)
    if not passed("preflight.journal"):
        return False      # an unresolved recovery: stop
    if run.mode != "baseline":
        run_check(run, "preflight.helper", check_helper)
        if not passed("preflight.helper"):
            return False
        run_check(run, "preflight.snapshot", check_snapshot)
    run_check(run, "preflight.continuity", check_continuity)
    return True


# --- identity ------------------------------------------------------------------------

def build_id_verdict(batch: dict, system: str | None, vendor: str | None) -> tuple[str, str, dict]:
    """identity.build_id from batch.json and the two partitions' stamps (A4).

    kind batch: batch.json must tie the build to the batch
    (stage.batch_identity_errors), and both partitions must carry that ID.
    An unstamped build is allowed only for a baseline, whose identity then
    rests on its dates, slot and boot hash (identity.props and
    identity.boot_hash, both required); other kinds need a stamp."""
    want = batch.get("build_id")
    kind = batch.get("kind")
    d = {"system": system, "vendor": vendor, "batch": want, "kind": kind}
    if kind == "batch":
        errs = stage.batch_identity_errors(batch)
        if errs:
            return FAIL, "batch.json does not tie the build to the batch: " + "; ".join(errs), d
    elif not want or want == stage.UNSTAMPED:
        if kind == "baseline" and system in (None, stage.UNSTAMPED) and vendor in (None, stage.UNSTAMPED):
            d["fallback"] = "dates, slot and boot hash"
            return PASS, ("unstamped baseline: identity rests on its dates, slot and boot hash "
                          "(identity.props, identity.boot_hash)"), d
        if kind == "baseline":
            return FAIL, f"batch.json says unstamped, but the phone says system {system}, vendor {vendor}", d
        return UNVERIFIED, f"a {kind} build must be stamped (batch.json build ID {want!r})", d
    if system == want and vendor == want and batch.get("vendor_build_id") == want:
        return PASS, f"system and vendor build.prop say {want}", d
    return FAIL, f"system {system}, vendor {vendor}, batch {want}", d


def check_build_id(run: Run) -> Result:
    s, v = fbmode.partition_build_ids(run.dev)
    st, msg, d = build_id_verdict(run.batch, s, v)
    return Result("identity.build_id", st, msg, d)


def check_boot_hash(run: Run) -> Result:
    img = run.batch["images"]["boot"]
    slot = (run.flash_attempt or {}).get("target") or run.dev.getprop("ro.boot.slot_suffix").lstrip("_")
    try:
        got = fbmode.boot_partition_sha(run.dev, slot, int(img["size"]))
    except RuntimeError as e:
        return Result("identity.boot_hash", FAIL, str(e))
    ok = got == img["sha256"]
    return Result("identity.boot_hash", PASS if ok else FAIL,
                  f"first {img['size']} bytes of boot_{slot}: {got[:12]} vs staged {img['sha256'][:12]}")


def check_props(run: Run) -> Result:
    dev = run.dev
    have = {"build": dev.getprop("ro.build.date.utc"), "vendor": dev.getprop("ro.vendor.build.date.utc"),
            "bootimage": dev.getprop("ro.bootimage.build.date.utc"),
            "slot": dev.getprop("ro.boot.slot_suffix").lstrip("_")}
    want = dict(run.batch["dates"])
    if not run.flash_attempt:
        return Result("identity.props", UNVERIFIED, "no successful flash record for this batch", have)
    want["slot"] = run.flash_attempt["target"]
    bad = [f"{k} {have[k]} != {want.get(k)}" for k in have if have[k] != want.get(k)]
    if any(want.get(k) in (None, "") for k in want):
        return Result("identity.props", UNVERIFIED, "batch.json lacks a date", {"have": have, "want": want})
    return Result("identity.props", FAIL if bad else PASS, "; ".join(bad) or
                  f"dates and slot {have['slot']} match batch.json and the flash record", {"have": have})


def read_low_ram(run: Run) -> str | None:
    """ro.config.low_ram, or None if the read failed (not the same as unset).
    The low-ram-flag control overrides the value read, nothing else."""
    if control_active() == "low-ram-flag":
        run.control_injected = "low-ram-flag"
        return "true"
    r = run.dev.read("getprop ro.config.low_ram")
    return r.out.strip() if r.ok else None


def check_low_ram(run: Run) -> Result:
    st, msg = low_ram_check(read_low_ram(run), (run.batch or {}).get("experiment"))
    return Result("identity.low_ram", st, msg)


def batch_rows(run: Run) -> list[dict]:
    """Bench rows of this batch's current flash attempt only (B1)."""
    if run.batch.get("flash_attempt") != run.attempt_id():
        return []
    return attempt_rows(run.batch)


def check_bench_rows(run: Run) -> Result:
    rows = batch_rows(run)
    if control_active() == "stale-csv-row" and rows:
        # Control: a run-local copy of a row from another build, added to
        # this run's view only (device.csv is never touched).
        stale = dict(rows[0], run_id=rows[0]["run_id"] + "-stale",
                     build_date_utc=str(int(rows[0].get("build_date_utc") or 0) - 86400),
                     build_id="stale-" + str(rows[0].get("build_id")))
        rows = rows + [stale]
        run.control_injected = "stale-csv-row"
    if not rows:
        return Result("identity.bench_rows", UNVERIFIED, "no device-bench rows for this batch")
    want = run.batch["dates"]
    slot = (run.flash_attempt or {}).get("target")
    bad = []
    for r in rows:
        k = f"{r['run_id']}#{r['boot']}"
        if r.get("batch") != run.batch_id:
            bad.append(f"{k}: batch {r.get('batch')!r}")
        if (r.get("build_date_utc"), r.get("vendor_date_utc"), r.get("bootimage_date_utc")) != \
                (want["build"], want["vendor"], want["bootimage"]):
            bad.append(f"{k}: dates differ")
        if r.get("slot") != slot:
            bad.append(f"{k}: slot {r.get('slot')} != {slot}")
        if r.get("flash_attempt") != run.attempt_id():
            bad.append(f"{k}: flash attempt {r.get('flash_attempt')!r} is not {run.attempt_id()}")
        if run.batch.get("build_id") and r.get("build_id") != run.batch["build_id"]:
            bad.append(f"{k}: build ID {r.get('build_id')}")
        comp = read_json(BENCH_HOME / (r.get("evidence") or "none") / "completion.json")
        if not comp or comp.get("boot_id") != r.get("boot_id"):
            bad.append(f"{k}: boot_id not bound to its completion record")
    if bad:
        return Result("identity.bench_rows", FAIL, "; ".join(bad[:6]), {"bad": bad})
    return Result("identity.bench_rows", PASS, f"{len(rows)} rows match batch, dates, slot and build ID")


def check_image_hashes(run: Run) -> Result:
    if not run.flash_attempt:
        return Result("identity.image_hashes", UNVERIFIED, "no successful flash record")
    rec = run.flash_attempt.get("image_sha256") or {}
    want = {k: v["sha256"] for k, v in run.batch["images"].items()}
    if rec != want or not run.flash_attempt.get("hashes_checked"):
        return Result("identity.image_hashes", FAIL, "flash record hashes differ from batch.json")
    return Result("identity.image_hashes", PASS, "flash checked and wrote exactly the staged images")


NO_BATCH = "no batch (probe run): nothing to compare against"


def identity(run: Run) -> None:
    run.guard()
    if run.batch is None:
        for cid in GROUPS_IDENTITY:
            if run.wanted(cid):
                run.add(Result(cid, UNVERIFIED, NO_BATCH))
        return
    for cid, fn in (("identity.build_id", check_build_id), ("identity.boot_hash", check_boot_hash),
                    ("identity.props", check_props), ("identity.low_ram", check_low_ram),
                    ("identity.bench_rows", check_bench_rows), ("identity.image_hashes", check_image_hashes)):
        run_check(run, cid, fn)


# --- health ----------------------------------------------------------------------------

def check_boot(run: Run) -> Result:
    st = run.dev.boot_status()
    ok = bool(st and st.completed)
    return Result("health.boot", PASS if ok else FAIL,
                  f"boot completed (uptime {st.uptime:.0f} s)" if ok else "sys.boot_completed is not 1")


def check_selinux(run: Run) -> Result:
    mode = run.dev.sh("getenforce").strip()
    return Result("health.selinux", PASS if mode == "Enforcing" else FAIL, mode or "unreadable")


def evidence_dirs(run: Run) -> list[tuple[str, Path, str | None, bool]]:
    """(label, dir, reboot path, first boot) for the first boot after the wipe
    and every measured boot. A bench boot's path ("adb" or "sysrq",
    amendment A2) is the one its device.csv row records, None if it has
    none."""
    out = []
    bdir = batch_dir(run.batch_id)
    if run.flash_attempt and (run.flash_attempt.get("first_boot") or {}).get("evidence"):
        out.append(("first boot", bdir / run.flash_attempt["first_boot"]["evidence"], "fastboot", True))
    else:
        out.append(("first boot", bdir / "boots" / "missing-first-boot", "fastboot", True))
    for r in batch_rows(run):
        out.append((f"bench {r['run_id']}#{r['boot']}", BENCH_HOME / (r.get("evidence") or "missing"),
                    r.get("reboot_path") or None, False))
    return out


def check_boot_evidence(run: Run) -> Result:
    if run.batch is None:
        return Result("health.boot_evidence", UNVERIFIED, NO_BATCH)
    states, notes, det = [], [], {}
    dirs = evidence_dirs(run)
    if control_active() == "planted-crash":
        dirs = plant_crash(run, dirs)
    for label, d, _path, first in dirs:
        st, msg, details = evidence.judge(d, first_boot=first)
        # judge() binds collection boot_id to the completion boot_id it was
        # given; for bench boots also check completion.json.
        if not first and st == PASS:
            comp = read_json(d / "completion.json")
            meta = read_json(d / "meta.json") or {}
            if not comp or comp.get("boot_id") != meta.get("boot_id_at_collection"):
                st, msg = UNVERIFIED, "boot_id differs from the one recorded at completion"
        if first and st == PASS:
            meta = read_json(d / "meta.json") or {}
            want = ((run.flash_attempt or {}).get("first_boot") or {}).get("boot_id")
            if meta.get("boot_id_at_collection") != want or meta.get("flash_attempt") != run.attempt_id():
                st, msg = UNVERIFIED, "first-boot evidence not bound to the flash record's boot_id and attempt"
        states.append(st)
        notes.append(f"{label}: {st} {msg}" if st != PASS else f"{label}: clean")
        det[label] = {"state": st, "summary": msg, **details}
    return Result("health.boot_evidence", worst(states), "; ".join(notes), det)


def plant_crash(run: Run, dirs: list) -> list:
    """Control: copy one earlier measured boot's evidence into the run
    directory, plant a FATAL line in its crash log, and judge the copy in its
    place. The batch's own evidence is never touched."""
    import shutil
    for i, (label, d, path, first) in enumerate(dirs):
        if first or not (d / "meta.json").exists():
            continue
        copy = run.dir / "control-evidence" / d.name
        shutil.copytree(d, copy, dirs_exist_ok=True)
        with open(copy / "crash.txt", "a") as f:
            f.write("--------- beginning of crash\n"
                    "E AndroidRuntime: FATAL EXCEPTION: main\n"
                    "E AndroidRuntime: Process: river.qa.planted, PID: 4242\n")
        run.control_injected = "planted-crash"
        return dirs[:i] + [(label + " (planted crash)", copy, path, first)] + dirs[i + 1:]
    return dirs


def injection_for(run: Run, name: str) -> dict | None:
    """The batch.json record of a control fault that really went in during
    this flash attempt: ``injected`` is True, the run has an attempt ID and
    the record names that same attempt. A missed injection never matches."""
    aid = run.attempt_id()
    if not aid:
        return None
    for i in (run.batch or {}).get("control_injections") or []:
        if i.get("control") == name and i.get("injected") is True and i.get("flash_attempt") == aid:
            return i
    return None


def injected_boot_label(inj: dict, dirs: list) -> str | None:
    """The evidence row of the boot an extra-reboot fault went into: the
    first boot, or the bench row with the recorded run ID and boot number."""
    if inj.get("where") == "first boot":
        return next((label for label, _d, _p, first in dirs if first), None)
    want = f"bench {inj.get('run_id')}#{inj.get('boot')}"
    return next((label for label, _d, _p, first in dirs if not first and label == want), None)


def check_boot_signals(run: Run) -> Result:
    if run.batch is None:
        return Result("health.boot_signals", UNVERIFIED, NO_BATCH)
    timing = reboots.load_timing()
    name = control_active()
    dirs = evidence_dirs(run)
    states, notes, per = [], [], {}
    for label, d, path, first in dirs:
        sig = read_json(d / "signals.json")
        if sig is None:
            states.append(UNVERIFIED)
            notes.append(f"{label}: no signals recorded")
            per[label] = (UNVERIFIED, None, None)
            continue
        if not first and sig.get("path") != path:
            states.append(UNVERIFIED)
            notes.append(f"{label}: signals.json path {sig.get('path')} differs from the row's {path}")
            per[label] = (UNVERIFIED, None, None)
            continue
        st, msg = reboots.combined_verdict(sig, path, timing)
        states.append(st)
        notes.append(f"{label}: {st} ({msg})")
        per[label] = (st, (sig.get("reboot") or {}).get("boot_id"), (sig.get("uptime") or [None])[0])
    # Amendment A2: bench boot 1 is the adb reboot (the charter's boot time),
    # and every batch performs at least one sysrq bench boot, the bench boot
    # with an uptime gate.
    bench_paths = [path for _label, _d, path, first in dirs if not first]
    if bench_paths and bench_paths[0] != "adb":
        states.append(UNVERIFIED)
        notes.append(f"bench boot 1 used the {bench_paths[0]} path, not adb (amendment A2)")
    need, need_why = stage.sysrq_boots_required(run.batch, read_json(KNOWN_GOOD))
    have = bench_paths.count("sysrq")
    if have < need:
        states.append(UNVERIFIED)
        notes.append(f"{have} sysrq bench boot(s), need {need} after bench boot 1 ({need_why}; amendment A2, "
                     "review round 4)")
    details: dict = {}
    if name in ("extra-reboot-first-boot", "extra-reboot-bench"):
        # The fault went in during flash or device-bench; batch.json records
        # it against this flash attempt. It qualifies only if the injected
        # boot's own signal record is rejected, matched by row key and
        # boot_id, never by the aggregate (review round 2). On the sysrq
        # bench boot the rejection must come from its uptime gate (A2).
        inj = injection_for(run, name)
        label = injected_boot_label(inj, dirs) if inj else None
        st, bid, up = per.get(label, (None, None, None)) if label else (None, None, None)
        # The injection must name the boot it went into, and that boot_id
        # must be the row's (review round 3): a missing one never matches.
        bid_ok = bool(inj and inj.get("boot_id") and bid and inj.get("boot_id") == bid)
        gate_ok = name != "extra-reboot-bench" or up == FAIL
        details["injected_boot"] = {"record": inj, "row": label, "state": st, "uptime": up,
                                    "boot_id_matches": bid_ok}
        if inj and label and bid_ok and st == FAIL and gate_ok:
            run.control_injected = name
    return Result("health.boot_signals", worst(states), " | ".join(notes), details)


def check_dropbox(run: Run, since: list[str] | None = None) -> Result:
    dev = run.dev
    cid = "health.dropbox" if since is None else "final.dropbox"
    ok, dump, why = evidence.checked_read(dev, "dropbox", "dumpsys dropbox")
    if not ok:
        return Result(cid, UNVERIFIED, f"dumpsys dropbox unreadable: {why}")
    tags = bootsig.dropbox_tags(dump)
    pool = list(tags)
    if since is not None:
        # Entries compared by name and count, never by timestamp.
        for t in since:
            if t in pool:
                pool.remove(t)
    bad = [t for t in pool if t in BAD_DROPBOX or t.endswith("_anr")]
    kmsg = [t for t in pool if t == "SYSTEM_LAST_KMSG"]
    panic = False
    if kmsg:
        r = dev.read("dumpsys dropbox --print SYSTEM_LAST_KMSG", timeout=120)
        if not r.ok:
            return Result(cid, UNVERIFIED, f"cannot print SYSTEM_LAST_KMSG (exit {r.rc})")
        panic = bool(re.search(r"Kernel panic|Internal error: Oops", r.out))
    if bad or panic:
        return Result(cid, FAIL, "dropbox: " + ", ".join(sorted(set(bad)) + (["SYSTEM_LAST_KMSG panic"] if panic else [])),
                      {"tags": tags})
    return Result(cid, PASS, f"{len(pool)} entries{' new' if since is not None else ''}, no crashes, ANRs or panics")


def check_tombstones(run: Run) -> Result:
    rc, out, err = run.dev.sh_rc("ls /data/tombstones")
    if rc != 0:
        return Result("health.tombstones", UNVERIFIED, f"cannot list /data/tombstones: {err.strip()}")
    files = [f for f in out.split() if f.startswith("tombstone")]
    return Result("health.tombstones", FAIL if files else PASS,
                  f"{len(files)} tombstones" if files else "/data/tombstones is empty")


def check_pstore(run: Run) -> Result:
    rc, out, err = run.dev.sh_rc("ls /sys/fs/pstore")
    if rc != 0:
        return Result("health.pstore", UNVERIFIED, "cannot read /sys/fs/pstore")
    ok, data, why = evidence.read_pstore(run.dev, "*")
    if not ok:
        return Result("health.pstore", UNVERIFIED, why)
    files = out.split()
    hit = re.search(rb"Kernel panic|Internal error: Oops|Unable to handle kernel", data)
    if hit or any(f.startswith("dmesg-ramoops") for f in files):
        return Result("health.pstore", FAIL, f"pstore shows a panic or oops ({', '.join(files)})")
    return Result("health.pstore", PASS, f"no panic or oops ({', '.join(files) or 'empty'})")


def check_services(run: Run) -> Result:
    ok, dmesg, why = evidence.checked_read(run.dev, "dmesg", "dmesg")
    if not ok:
        return Result("health.services", UNVERIFIED, f"dmesg unreadable: {why}")
    crashed, loops = evidence.service_problems(dmesg)
    if crashed:
        return Result("health.services", FAIL, "crashed: " + ", ".join(crashed))
    if loops:
        return Result("health.services", FAIL, "restarting: " + ", ".join(loops))
    return Result("health.services", PASS, "no crashes or restart loops in dmesg")


def check_telephony(run: Run) -> Result:
    ok, text, why = evidence.checked_read(run.dev, "features", "pm list features")
    if not ok:
        return Result("health.telephony", UNVERIFIED, f"pm list features unreadable: {why}")
    feats = TELEPHONY_RE.findall(text)
    return Result("health.telephony", FAIL if feats else PASS,
                  f"{len(feats)} telephony features" if feats else "no telephony features (Wi-Fi only)")


def check_regression(run: Run) -> Result:
    if run.batch is None:
        return Result("health.regression", UNVERIFIED, NO_BATCH)
    rows = batch_rows(run)
    if control_active() == "missing-median" and len(rows) > 1:
        rows = rows[:1]
        run.control_injected = "missing-median"
    if run.mode in ("calibrate", "baseline"):
        b1 = rows[0] if rows else None
        if len(rows) < 3 or not b1:
            return Result("health.regression", UNVERIFIED, f"record mode needs 3 measured boots, have {len(rows)}")
        rams = [regression.mb(r["used_ram_kb"]) for r in rows[:3]]
        return Result("health.regression", PASS,
                      f"recorded: boot 1 {float(b1['host_boot_seconds']):.1f} s, RAM median "
                      f"{regression.median3(rams):.1f} MB, /system {b1['system_used_kb']} KB, "
                      f"/vendor {b1['vendor_used_kb']} KB, cameras {run.batch['cameras']['set']}",
                      {"rows": [r["run_id"] + "#" + r["boot"] for r in rows]})
    v = regression.evaluate(rows, read_json(KNOWN_GOOD))
    return Result("health.regression", v.state, v.summary, v.details)


def health(run: Run) -> None:
    run.guard()
    for cid, fn in (("health.boot", check_boot), ("health.selinux", check_selinux),
                    ("health.boot_evidence", check_boot_evidence), ("health.boot_signals", check_boot_signals),
                    ("health.dropbox", check_dropbox), ("health.tombstones", check_tombstones),
                    ("health.pstore", check_pstore), ("health.services", check_services),
                    ("health.telephony", check_telephony), ("health.regression", check_regression)):
        run_check(run, cid, fn)


# --- quick mode --------------------------------------------------------------------------

def quick_crashes(run: Run) -> Result:
    ok, text, why = evidence.checked_read(run.dev, "crash", "logcat -b crash -d")
    if not ok:
        return Result("health.crashes", UNVERIFIED, f"logcat -b crash unreadable: {why}")
    procs = evidence.crash_processes(text)
    return Result("health.crashes", FAIL if procs else PASS,
                  ("crashes since boot: " + ", ".join(procs)) if procs else "none since boot")


def quick_tombstones(run: Run) -> Result:
    up = float(run.dev.sh("cat /proc/uptime").split()[0])
    now = int(run.dev.sh("date +%s").strip())
    boot = now - up
    rc, listing, err = run.dev.sh_rc("ls /data/tombstones")
    if rc != 0:
        return Result("health.tombstones", UNVERIFIED, f"cannot list /data/tombstones: {err.strip()}")
    out = ""
    names = [f for f in listing.split() if f.startswith("tombstone")]
    if names:
        rc, out, err = run.dev.sh_rc("stat -c '%Y %n' " + " ".join(f"/data/tombstones/{n}" for n in names))
        if rc != 0:
            return Result("health.tombstones", UNVERIFIED, f"cannot stat tombstones: {err.strip()}")
    new, old = [], []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            (new if int(parts[0]) >= boot else old).append(parts[1])
    if new:
        return Result("health.tombstones", FAIL, f"{len(new)} tombstones since boot")
    return Result("health.tombstones", PASS, "none since boot" + (f" ({len(old)} older)" if old else ""))


def quick_presence(run: Run) -> list[Result]:
    """phone-check's presence lines, reported as INFO (the health group gates)."""
    dev, out = run.dev, []
    built = stage.read_prop(BENCH_HOME / "out-stripped/target/product/river/system/build.prop", "ro.build.date.utc")
    have = dev.getprop("ro.build.date.utc")
    out.append(Result("info.build", INFO, "runs the latest out-stripped build" if built == have else
                      f"phone build {have}, out-stripped {built or 'none'}"))
    wifi = dev.sh("cmd wifi status")
    m = re.search(r'Wifi is connected to "([^"]*)"', wifi)
    out.append(Result("info.wifi", INFO, f"connected to {m.group(1)}" if m else "not connected"))
    bt = dev.sh("dumpsys bluetooth_manager")
    out.append(Result("info.bluetooth", INFO, "on" if re.search(r"^\s*state: ON", bt, re.M) else "off"))
    m = re.search(r"GNSS Hardware Model Name: (.*)", dev.sh("dumpsys location", timeout=60))
    out.append(Result("info.gps", INFO, f"GNSS HAL up ({m.group(1).strip()})" if m else "no GNSS HAL"))
    m = re.search(r"Number of camera devices: (\d+)", dev.sh("dumpsys media.camera", timeout=60))
    out.append(Result("info.cameras", INFO, f"{m.group(1) if m else 0} cameras"))
    m = re.search(r"Total (\d+) h/w sensors", dev.sh("dumpsys sensorservice", timeout=60))
    out.append(Result("info.sensors", INFO, f"{m.group(1) if m else 0} hardware sensors"))
    out.append(Result("info.fingerprint", INFO, "HAL up" if "FingerprintProvider" in dev.sh("dumpsys fingerprint")
                      else "no fingerprint HAL"))
    out.append(Result("info.audio", INFO, "output streams open" if "Output thread" in
                      dev.sh("dumpsys media.audio_flinger", timeout=60) else "no audio output"))
    return out


def quick(run: Run, wait: bool) -> int:
    dev = run.dev
    from . import fbmode
    from .features import check_quick_nfc
    if fbmode.pending(run.journal) is not None:
        # A leftover fb_mode obligation (review round 4): the dev loop just
        # clears it and boots Android, verified against the identity it was
        # armed with (R8-1). A failure halts (exit 3), obligation pending.
        try:
            fbmode.recover(dev, 900, j=run.journal)
        except Exception as e:  # noqa: BLE001
            log(f"error: fb_mode recovery failed: {e}")
            log("HALT: the fb_mode obligation stays pending (phone-qa journal); notify Zak.")
            return 3
    st = dev.state()
    if st != "device":
        log(f"error: {SERIAL} is not connected in adb device mode (state: {st or 'none'})")
        return 1
    if wait:
        try:
            dev.wait_boot_completed(900)
        except TimeoutError:
            pass
    try:
        run.guard()
        run.add(Result("preflight.guards", PASS, f"{SERIAL} is {CODENAME}"))
    except GuardError as e:
        run.add(Result("preflight.guards", FAIL, str(e)))
        return finish(run, QUICK_REQUIRED)
    dev.root()
    print(f"Phone {SERIAL}: {dev.getprop('ro.lineage.display.version')}, slot {dev.getprop('ro.boot.slot_suffix')}, "
          f"build ID {fbmode.partition_build_ids(dev)[0] or 'unstamped'}")
    for cid, fn in (("health.boot", check_boot), ("health.selinux", check_selinux),
                    ("health.crashes", quick_crashes), ("health.tombstones", quick_tombstones),
                    ("health.services", check_services), ("health.telephony", check_telephony),
                    ("radios.nfc", check_quick_nfc)):
        run_check(run, cid, fn)
    run_check(run, "info", quick_presence)
    return finish(run, QUICK_REQUIRED)


# --- baseline ------------------------------------------------------------------------------

def baseline_close(run: Run) -> None:
    """Write known-good.json and close the baseline's pair, only if every
    required baseline check passed."""
    from .results import BASELINE_REQUIRED as req
    bad = [c for c in req if (run.results.get(c) is None or run.results[c].state != PASS)]
    if bad:
        log("Baseline not clean (" + ", ".join(bad) + "): known-good.json not written. "
            "Roll back with: flash --rollback, then run the baseline again.")
        return
    rows = batch_rows(run)
    kg = regression.baseline_record(None, run.batch_id, run.batch.get("commit_set") or {},
                                    [r["run_id"] for r in rows], rows[:3], run.batch["cameras"]["set"],
                                    existing=read_json(KNOWN_GOOD))      # H14
    st = flashing.load_state()
    target = run.flash_attempt["target"]
    if flashing.running_slot(run.dev) != target:
        log(f"Baseline not closed: the phone is not running slot {target}.")
        return
    sha = fbmode.boot_partition_sha(run.dev, target)
    bid = run.batch.get("build_id")
    stamped = bool(bid) and bid != stage.UNSTAMPED
    identity = None if stamped else {"dates": dict(run.batch["dates"]), "slot": target, "boot_sha256": sha}
    # One atomic slot-state write carries the promotion and the seed; then
    # known-good.json is written and the checkpoint marked done (C2).
    flashing.slots.close_baseline(st, run.batch_id, bid if stamped else None, sha, now_iso(), seed=kg,
                                  identity=identity)
    flashing.save_state(st)
    flashing.finish_checkpoint(st)
    log(f"Baseline closed: known_good_slot {st['known_good_slot']} ("
        f"{'build ID ' + bid if stamped else 'unstamped: dates, slot and boot hash'}), RAM reference "
        f"{kg['ram_reference']['median_mb']:.1f} MB ({'seed' if kg['ram_reference'].get('seed') else 'kept from ' + str(kg['ram_reference'].get('batch'))}), known-good.json written.")
    run.add(Result("baseline.closed", INFO, f"known-good.json written; slot {st['known_good_slot']} is known-good"))


# --- reports ---------------------------------------------------------------------------------

def finish(run: Run, required: list[str], gate: GateInputs | None = None) -> int:
    results = fill_missing(run.results, [c for c in required if run.wanted(c)])
    for cid in required:
        if cid in results and cid not in run.results:
            print(f"  UNVR  {cid:24} {results[cid].summary}")
    code = exit_code(results, [c for c in required if run.wanted(c)])
    eligible, reasons = False, ["not a batch run"]
    if gate is not None:
        eligible, reasons = eligibility(results, gate)
        if eligible and code != 0:
            eligible, reasons = False, ["exit code not 0"]
    if run.mode == "quick":
        eligible, reasons = False, ["--quick is never merge-eligible"]
    doc = {
        "run_id": run.run_id, "mode": run.mode, "batch": run.batch_id, "harness_version": run.version,
        "started": run.started, "finished": time.time(), "exit_code": code,
        "eligible": eligible, "not_eligible_because": reasons, "required": required,
        "only": run.only, "skip": run.skip, "halted": run.halted,
        "results": {k: v.to_json() for k, v in results.items()},
        "flash_attempt": run.attempt_id(), "serial": SERIAL,
    }
    write_json(run.dir / "results.json", doc)
    from .report import write_html
    write_html(run.dir / "report.html", doc, run.batch)
    if run.mode == "batch":
        append_jsonl(HISTORY, {"run_id": run.run_id, "batch": run.batch_id, "exit_code": code,
                               "eligible": eligible, "at": now_iso(),
                               "states": {k: v.state for k, v in results.items()}})
    counts = {s: sum(1 for r in results.values() if r.state == s) for s in (PASS, FAIL, UNVERIFIED, INFO)}
    print(f"\n{counts[PASS]} passed, {counts[FAIL]} failed, {counts[UNVERIFIED]} unverified, {counts[INFO]} info. "
          f"Exit {code}. eligible: {str(eligible).lower()}")
    if not eligible and run.mode in ("batch", "calibrate", "control"):
        print("Not eligible: " + "; ".join(reasons[:8]) + (" ..." if len(reasons) > 8 else ""))
    print(f"Report: {run.dir / 'report.html'}")
    # H6: the last stdout line is this JSON object; the batch runner binds
    # the run by it (run_id) and reads the verdict from results.json.
    print(json.dumps({"run_id": run.run_id, "results": str(run.dir / "results.json"), "exit_code": code,
                      "eligible": eligible, "halted": run.halted}), flush=True)
    return code


# --- full runs -------------------------------------------------------------------------------

def full_run(run: Run, lock_result: Result) -> int:
    from .features import cleanup_and_final, run_features
    try:
        ok = preflight(run, lock_result)
        if run.mode == "baseline":
            if ok:
                try:
                    identity(run)
                    health(run)
                except GuardError as e:
                    run.halted = f"guard failed: {e}"
                    log(f"HALT: {e}")
                if not run.halted:
                    baseline_close(run)
            return finish(run, BASELINE_REQUIRED)
        if ok:
            try:
                identity(run)
                health(run)
                run_features(run)
            except GuardError as e:
                run.halted = f"guard failed: {e}"
                log(f"HALT: {e}")
            finally:
                cleanup_and_final(run)
    finally:
        stop_logcat(run)   # every exit path (C5)
    ctrl_ok, ctrl_reason = controls_status(run.version)
    gate = GateInputs(mode=run.mode, full_set=not run.only and not run.skip,
                      experiment=(run.batch or {}).get("experiment"),
                      low_ram=read_low_ram(run) if run.dev.state() == "device" else None,
                      controls_qualified=ctrl_ok, controls_reason=ctrl_reason, batch_id=run.batch_id,
                      kind=(run.batch or {}).get("kind"),
                      thresholds_calibrated=run.thresholds.get("calibrated") is True,
                      calibration_runs=calibration_runs(run.version),
                      camera_set_change=(run.batch or {}).get("camera_set_change"))
    code = finish(run, REQUIRED, gate)
    record_calibration(run, code)
    if run.mode == "control":
        from .controls import record_control
        record_control(run, code)
    return code


USAGE = """\
phone-qa: QA for river batches on the Moto G7 test phone (serial ZY225DPT7F,
fixed in the code). Design: qa/DESIGN.md. Usage notes: qa/README.md.

Usage:
  phone-qa --quick [--wait] [--build-record PATH]
                                       Health and NFC contents on the running build.
                                       Never merge-eligible.
  phone-qa --batch ID [--only IDS] [--skip IDS]
                                       Full QA of a staged, flashed, benched batch.
  phone-qa --calibrate --batch ID      Every check; regression only records. Never eligible.
  phone-qa --probe [--only IDS] [--skip IDS]
                                       Functional checks on the running build with no batch:
                                       batch-bound checks are UNVERIFIED. Never eligible.
  phone-qa --baseline --batch ID       Identity and health only; on a clean run writes
                                       known-good.json and closes the baseline pair.
  phone-qa --control NAME --batch ID   Run one deliberately broken control (qa/README.md).
  phone-qa stage ID [--product DIR] [--kind batch|baseline|calibration|experiment] [--experiment]
                                       Copy a build's images into $BENCH_HOME/batches/ID.
  phone-qa boot-timing [--normal N]    Calibration step 1: the allowance A for the fastboot
                                       and sysrq reboot paths, their proofs, and the adb
                                       chain control.
  phone-qa controls                    Show which controls are qualified for this harness.
  phone-qa controls --boot-timing      Run the step-1 proofs again with the recorded A;
                                       records the boot-timing controls under the current
                                       harness version.
  phone-qa recover                     Clear a leftover fastboot oem fb_mode (a pending
                                       obligation, or the phone sitting in fastboot) and
                                       boot Android. The obligation is settled only once
                                       the booted phone matches the slot and build IDs it
                                       was armed on; otherwise exit 3 (HALT), still pending.
                                       An obligation with a recorded slot but no usable
                                       build IDs (unstamped): its slot is booted, exit 0,
                                       and it stays pending until a dev flash settles it.
  phone-qa journal                     Show leftovers in the state journal.
  phone-qa journal --restore           Restore the journal's leftovers (preflight's journal
                                       recovery only). Exit 0 if the journal is then empty, 3
                                       on a guard failure or an fb_mode obligation still
                                       pending, else 1.
  phone-qa qualified                   Host-only: is the gate qualified for this harness
                                       version? One JSON line; exit 0 only if it is.
  phone-qa helper                      Build (or verify) the river-qa helper APK.
  phone-qa version                     Print the harness version.

IDS is a comma-separated list of check IDs or groups (preflight, identity, health,
radios, hardware, system, apps). Results: $BENCH_HOME/qa/runs/<run-id>/results.json
and report.html. Exit: 1 if any check FAILed, else 2 if any is UNVERIFIED, else 0.
The tester merges only on exit 0, eligible: true, mode batch, matching batch ID.
"""


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 1
    sub = argv[0]
    if sub == "version":
        print(harness_version())
        return 0
    if sub == "stage":
        return cmd_stage(argv[1:])
    if sub == "boot-timing":
        from .calibrate import boot_timing_main
        return boot_timing_main(argv[1:])
    if sub == "controls":
        if argv[1:] == ["--boot-timing"]:
            from .calibrate import prove_main
            return prove_main()
        if argv[1:]:
            print("usage: phone-qa controls [--boot-timing]")
            return 1
        from .controls import show_controls
        return show_controls(harness_version())
    if sub == "recover":
        return cmd_recover(argv[1:])
    if sub == "journal":
        if argv[1:] == ["--restore"]:
            return cmd_journal_restore()
        if argv[1:]:
            print("usage: phone-qa journal [--restore]")
            return 1
        j = jmod.Journal(QA_HOME / "journal.json", QA_HOME)
        print(json.dumps(j.entries, indent=2) if j.entries else "Journal is empty.")
        return 0
    if sub == "qualified":
        if argv[1:]:
            print("usage: phone-qa qualified")
            return 1
        return cmd_qualified()
    if sub == "helper":
        from .helperapk import ensure_helper
        apk, key = ensure_helper(verbose=True)
        print(f"{apk} (cache key {key})")
        return 0
    mode, batch_id, only, skip, wait, control = None, None, [], [], False, None
    build_record = None
    it = iter(argv)
    for a in it:
        if a == "--quick":
            mode = "quick"
        elif a == "--batch":
            batch_id = next(it)
            mode = mode or "batch"
        elif a == "--probe":
            mode = "probe"
        elif a == "--calibrate":
            mode = "calibrate"
        elif a == "--baseline":
            mode = "baseline"
        elif a == "--control":
            mode, control = "control", next(it)
        elif a == "--only":
            only += [x for x in next(it).split(",") if x]
        elif a == "--skip":
            skip += [x for x in next(it).split(",") if x]
            if any(x == "preflight" or x.startswith("preflight.") for x in skip):
                log("error: preflight cannot be skipped")
                return 1
        elif a == "--wait":
            wait = True
        elif a == "--build-record":
            record_arg = next(it, None)
            if record_arg is None:
                log("error: --build-record needs a file")
                return 1
            build_record = Path(record_arg)
        else:
            log(f"unknown option: {a}")
            print(USAGE)
            return 1
    if mode is None:
        print(USAGE)
        return 1
    if mode not in ("quick", "probe") and not batch_id:
        log(f"error: --{mode} needs --batch ID")
        return 1
    if build_record is not None and mode != "quick":
        log("error: --build-record applies only to --quick")
        return 1
    if mode == "control":
        from .controls import CONTROLS
        if control not in CONTROLS:
            log(f"error: unknown control {control!r}; see phone-qa controls")
            return 1
        os.environ["RIVERQA_CONTROL"] = control
    elif control_overrides() and mode == "batch":
        pass  # preflight.controls reports it as a FAIL
    try:
        lock = DeviceLock().acquire()
    except LockError as e:
        log(f"error: {e}")
        return 1
    try:
        run = Run(mode, batch_id, only, skip)
        run.build_record = build_record
        if mode == "baseline" and run.batch.get("nfc_enabled") is False:
            log("error: an NFC-off experiment cannot seed a RAM reference")
            return 1
        print(f"phone-qa {mode} run {run.run_id}" + (f", batch {batch_id}" if batch_id else "") +
              f", harness {run.version}")
        if mode == "quick":
            return quick(run, wait)
        lock_result = Result("preflight.lock", PASS, "holding the device lock" +
                             (" (token mode)" if not lock.owned else ""))
        if mode == "control":
            from .controls import run_control
            return run_control(run, control, lock_result)
        return full_run(run, lock_result)
    finally:
        lock.release()


def qualification_missing(version: str) -> list[str]:
    """H3: what the gate still lacks for this harness version, from the
    host's files only (README "Order of qualification")."""
    missing = []
    thr = read_json(THRESHOLDS_JSON, {}) or {}
    if thr.get("calibrated") is not True:
        missing.append("thresholds.json: calibrated is not true")
    n = calibration_runs(version)
    if n < 5:
        missing.append(f"{n}/5 clean --calibrate runs for harness {version}")
    ok, why = controls_status(version)
    if not ok:
        missing.append(why)
    kg = read_json(KNOWN_GOOD)
    if not isinstance(kg, dict):
        missing.append("no known-good.json")
    else:
        for k in ("latest", "ram_reference", "calibration_seed"):
            if not kg.get(k):
                missing.append(f"known-good.json has no {k}")
    st = flashing.load_state()
    if not st or not st.get("baseline_closed"):
        missing.append("slot-state.json has no closed baseline")
    elif flashing.slots.checkpoint_pending(st) is not None:
        missing.append("an interrupted baseline checkpoint is pending (flash --recover)")
    return missing


def cmd_qualified() -> int:
    """phone-qa qualified (H3): host-only. One JSON line; exit 0 only if the
    gate is qualified for the current harness version."""
    version = harness_version()
    missing = qualification_missing(version)
    print(json.dumps({"qualified": not missing, "harness_version": version, "missing": missing}))
    return 0 if not missing else 1


def cmd_journal_restore() -> int:
    """phone-qa journal --restore (H10): under the device lock, only the
    preflight's journal recovery (fb_mode included), with dev.guard() before
    any dev.root(). Exit 0 if the journal is then empty; 3 on a guard
    failure, a halting failure or an fb_mode obligation still pending; 1
    otherwise."""
    from . import fbmode
    from .device import Unreachable
    from .restore import recover_journal
    try:
        lock = DeviceLock().acquire()
    except LockError as e:
        log(f"error: {e}")
        return 1
    try:
        run = Run("restore", None, [], [])
        if fbmode.pending(run.journal) is not None:
            try:
                fbmode.recover(run.dev, 900, boot=True, j=run.journal)
            except (RuntimeError, TimeoutError) as e:
                log(f"HALT: fb_mode recovery failed: {e}")
                return 3
        if fbmode.pending(jmod.Journal(run.journal.path, run.journal.qa_home)) is not None:
            log("HALT: the fb_mode obligation stays pending (phone-qa journal); notify Zak.")
            return 3
        try:
            run.dev.guard()
        except GuardError as e:
            log(f"HALT: {e}")
            return 3
        run.dev.root()
        try:
            done, dropped, failed = recover_journal(run)
        except Unreachable as e:
            log(f"HALT: {e}")
            return 3
        for m in done:
            log(f"restored: {m}")
        if dropped:
            log(f"dropped {len(dropped)} entries older than the last wipe")
        for m in failed:
            log(f"error: {m}")
        j = jmod.Journal(run.journal.path, run.journal.qa_home)
        if fbmode.pending(j) is not None:
            log("HALT: the fb_mode obligation stays pending (phone-qa journal); notify Zak.")
            return 3
        return 0 if not j.entries else 1
    except (RuntimeError, TimeoutError) as e:
        log(f"error: {e}")
        return 1
    finally:
        lock.release()


def cmd_recover(argv: list[str]) -> int:
    """phone-qa recover: under the device lock, clear a leftover fb_mode
    (a pending obligation, or the phone found in fastboot) and boot Android
    (review round 4). The obligation is settled only once the booted phone
    is verified against the slot and build IDs it was armed with (R8-1);
    otherwise it halts (exit 3) with the obligation pending. An obligation
    with a recorded slot but no usable build IDs (the unstamped sentinel)
    is cleared and its slot booted to completion, and it stays pending
    with exit 0: only a dev flash's verified boot settles it (R13-2). The
    rest of the journal is restored by the next phone-qa run's preflight."""
    from . import fbmode
    if argv:
        print("usage: phone-qa recover")
        return 1
    try:
        with DeviceLock():
            what = fbmode.recover(Device(SERIAL), 900, boot=True, boot_only_ok=True).what
    except LockError as e:
        log(f"error: {e}")
        return 1
    except (RuntimeError, TimeoutError) as e:
        log(f"error: {e}")
        if fbmode.pending() is None:
            return 1
        log("HALT: the fb_mode obligation stays pending (phone-qa journal); notify Zak.")
        return 3
    if what is None:     # fbmode.recover logs what it did
        log("Nothing to recover: no fb_mode obligation and the phone is not in fastboot.")
    elif fbmode.pending() is not None:
        # R13-2: booted, but the obligation has no build IDs to verify.
        log("Next: a dev flash (flash stripped, with --wipe if the phone ran a build signed with other keys) "
            "writes its target slot (the other slot, or with a known-good slot the non-known-good one) and "
            "settles the obligation once that boot is verified.")
    return 0


RUNNER_ID_RE = re.compile(r"^[bq][0-9]{4,}$")


def stage_refusal(batch_id: str, lock) -> str | None:
    """I16: the runner's IDs (bNNNN, qNNNN) are staged only by the runner:
    RIVER_BATCH_ID names the ID and the build lock is reused through the
    runner's token (``not lock.owned``)."""
    if RUNNER_ID_RE.match(batch_id) and not (os.environ.get("RIVER_BATCH_ID") == batch_id and not lock.owned):
        return (f"{batch_id} is a batch-runner ID (bNNNN, qNNNN); only the runner stages it. Pick another ID "
                "(batch stage --kind calibration|baseline --id ID builds and stages one for you)")
    return None


def cmd_stage(argv: list[str]) -> int:
    import argparse
    from .lock import BuildLock
    ap = argparse.ArgumentParser(prog="phone-qa stage")
    ap.add_argument("batch_id")
    ap.add_argument("--product", type=Path, default=BENCH_HOME / "out-stripped/target/product/river")
    ap.add_argument("--kind", default="batch")
    ap.add_argument("--experiment", action="store_true")
    a = ap.parse_args(argv)
    # I16: no build may replace the images while they are copied: take the
    # build lock (or reuse the runner's) across staging.
    try:
        lock = BuildLock().acquire()
    except LockError as e:
        log(f"error: {e}")
        return 1
    try:
        why = stage_refusal(a.batch_id, lock)
        if why:
            log(f"error: {why}")
            return 1
        b = stage.stage(a.batch_id, a.product, a.kind, a.experiment or a.kind == "experiment")
    finally:
        lock.release()
    print(json.dumps({k: b[k] for k in ("batch", "kind", "build_id", "dates", "cameras")}, indent=2))
    print(f"Staged in {batch_dir(a.batch_id)}")
    return 0
