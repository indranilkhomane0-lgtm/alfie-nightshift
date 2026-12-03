#!/usr/bin/env python3
"""
Alfie Night Shift — tamper-evident record publisher.

Appends each nightly brief to reports/chain.jsonl as a hash-chained entry:
    entry_hash = sha256(prev_hash + canonical_json(payload))

Any edit to any historical entry breaks every hash after it.
Verification requires nothing but Python stdlib (see verify_chain.py).

Every entry also gets a best-effort OpenTimestamps stamp attempt at the
moment it's written (see _stamp_at_publish_time()) -- a calendar-server
miss here is never fatal and never blocks the entry; it defers to
nightshift/anchor_ots.py's backlog sweep, which retries across as many
subsequent runs as it takes. verify_chain.py reports receipt coverage;
it does not gate publishing on it.

Usage (called by the nightly pipeline as its final step):
    python3 nightshift/publish_chain.py --brief nightshift/briefs/brief_YYYYMMDD.txt

Honesty rules enforced here, not by discipline:
  - Losses are published identically to wins (no filtering hook exists).
  - If the pipeline failed, publish a FAILED entry — gaps are suspicious,
    failures are honest.
"""

import argparse
import functools
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

CHAIN_PATH = Path(__file__).resolve().parent.parent / "reports" / "chain.jsonl"
REPO_ROOT = Path(__file__).resolve().parent.parent
PREDICTIONS_PATH = Path(__file__).resolve().parent.parent / "reports" / "predictions.jsonl"
CORPUS_DELTA_PATH = Path(__file__).resolve().parent.parent / "reports" / "archive" / "corpus_delta.jsonl"
OHLCV_ARCHIVE_PATH = Path(__file__).resolve().parent.parent / "reports" / "archive" / "ohlcv.csv.gz"
GENESIS_HASH = "0" * 64

# Paths the nightly run itself writes and stages, mirrored from
# run_and_publish.sh's three `git add` lines (self-audit, --failed, and the
# final brief commit). _code_version()'s dirty check excludes exactly these
# -- see that function's docstring for why. Keep this list in sync with
# run_and_publish.sh if its `git add` targets ever change.
RUN_OUTPUT_PATHS = [
    "nightshift/briefs",
    "reports/chain.jsonl",
    "reports/predictions.jsonl",
    "reports/ots",
    "reports/audit",
    "reports/archive",
    "nightshift/models/candidates",
]

# This script runs two ways: directly (`python3 nightshift/publish_chain.py`,
# invoked by run_and_publish.sh with cwd=repo root -- sys.path[0] becomes
# nightshift/, not REPO_ROOT) and imported (`from nightshift.publish_chain
# import append_entry`, e.g. self_audit.py, which already puts REPO_ROOT on
# sys.path before importing). Inserting REPO_ROOT here makes the
# package-qualified import below resolve either way; a duplicate entry from
# the second case is harmless.
sys.path.insert(0, str(REPO_ROOT))
from nightshift.strategy_version import compute_strategy_version  # noqa: E402
from nightshift import anchor_ots as _anchor_ots  # noqa: E402

OTS_DIR = REPO_ROOT / "reports" / "ots"

# Written by run_nightshift.py's cmd_full() at the instant the cycle
# actually raises; read here moments later in the same run_and_publish.sh
# invocation. See run_nightshift.py for why this is a file handoff rather
# than an import into nightshift.cycle (frozen strategy_version surface).
FAILURE_SIDECAR_PATH = REPO_ROOT / "nightshift" / "logs" / "last_pipeline_failure.json"


def input_window(brief_name: str, archive_path: Path | None = None) -> dict:
    """The night's input window as the OHLCV archive holds it -- what
    core/reproduce.py replays -- not as the cycle believed it to be. Per
    asset: the last closed bar and bar count archived under this night's
    date, checked against the night's date minus one (a run after the UTC
    daily close sees bars up to the previous UTC day). A stale archive --
    e.g. an early run's short window kept because archive_closed_bars()
    skips a (cycle_date, asset) already on disk -- shows as matches=False.
    Never raises; an unreadable archive is recorded as such."""
    import gzip
    from datetime import date, timedelta
    from nightshift.config import ASSETS
    path = archive_path or OHLCV_ARCHIVE_PATH
    digits = "".join(c for c in brief_name if c.isdigit())[:8]
    night = date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    expected = (night - timedelta(days=1)).isoformat()
    found = {a: {"last_closed_bar": None, "n_bars": 0} for a in ASSETS}
    out = {"source": "reports/archive/ohlcv.csv.gz", "night": night.isoformat(),
           "expected_last_closed_bar": expected}
    try:
        with gzip.open(path, "rt", newline="") as f:
            for line in f:
                parts = line.split(",", 3)
                if len(parts) < 3 or parts[0] != night.isoformat() or parts[1] not in found:
                    continue
                rec, bar = found[parts[1]], parts[2][:10]
                rec["n_bars"] += 1
                if rec["last_closed_bar"] is None or bar > rec["last_closed_bar"]:
                    rec["last_closed_bar"] = bar
    except Exception as exc:
        out["error"] = f"could not read archive: {exc!r}"
    for rec in found.values():
        rec["matches"] = rec["last_closed_bar"] == expected
    out["assets"] = found
    out["all_match"] = all(r["matches"] for r in found.values())
    return out

# Written by nightshift/cycle.py's _write_graduation_sidecar(), only on
# the meta-model's one fallback -> trained transition; read here, same
# run_and_publish.sh invocation, same file-handoff reasoning as the
# failure sidecar above (meta_model.py is also on the frozen strategy
# surface).
GRADUATION_SIDECAR_PATH = REPO_ROOT / "nightshift" / "logs" / "meta_model_graduation.json"


def _read_and_clear_failure_sidecar() -> dict:
    """failure_class/exception_type for a PIPELINE_FAILURE payload --
    "unknown"/"unknown" if the sidecar is missing, unparseable, not from
    today (UTC), or not from this run. Never raises, never blocks the
    entry from being written: a --failed entry must always get chained
    even if this classification step can't say anything useful. The
    sidecar is always deleted before returning, success or not, so a
    stale file can never leak its category into a later entry.

    A same-day date match alone used to be treated as proof the sidecar
    described the failure being published right now -- it doesn't; it
    only proves something failed today. Chain entry 285 corrects the
    result of that gap: an unrelated same-day manual run's stale sidecar
    was read as if it described the real automated failure that
    followed it. run_and_publish.sh now exports ALFIE_RUN_ID once per
    invocation, inherited by both the run_nightshift.py call that would
    write this sidecar and this process reading it -- a real match
    proves same-run, not just same-day. Both sides must be a real,
    non-"unknown" id for this to count as a match; two runs that both
    lack an id are not treated as the same run just because neither has
    one -- see the deliberate rejection test for exactly this case."""
    info = {"failure_class": "unknown", "exception_type": "unknown"}
    try:
        raw = json.loads(FAILURE_SIDECAR_PATH.read_text())
        written = datetime.fromisoformat(raw["written_at_utc"])
        sidecar_run_id = raw.get("run_id", "unknown")
        current_run_id = os.environ.get("ALFIE_RUN_ID", "unknown")
        same_day = written.date() == datetime.now(timezone.utc).date()
        same_run = (
            sidecar_run_id != "unknown"
            and current_run_id != "unknown"
            and sidecar_run_id == current_run_id
        )
        if same_day and same_run:
            info["failure_class"] = raw.get("failure_class", "unknown")
            info["exception_type"] = raw.get("exception_type", "unknown")
    except Exception:
        pass
    finally:
        FAILURE_SIDECAR_PATH.unlink(missing_ok=True)
    return info


def _read_and_clear_graduation_sidecar() -> dict | None:
    """The graduation sidecar's parsed content if, and only if, it's
    both from today (UTC) and from this exact run (ALFIE_RUN_ID match)
    -- same same-day-is-not-enough binding as
    _read_and_clear_failure_sidecar(), built in from the start here
    rather than added after an incident. Returns None on any failure
    to validate (missing, unparseable, stale date, run_id mismatch,
    both sides "unknown") -- unlike the failure sidecar, there is no
    fallback payload to publish: a graduation entry only makes sense
    when the sidecar genuinely proves graduation happened THIS run, so
    the caller's job is to publish nothing at all rather than publish
    something with unknown fields. Always deletes the sidecar if it
    exists, success or not, so a stale or rejected file never leaks
    into a later run's check."""
    try:
        raw = json.loads(GRADUATION_SIDECAR_PATH.read_text())
        written = datetime.fromisoformat(raw["written_at_utc"])
        sidecar_run_id = raw.get("run_id", "unknown")
        current_run_id = os.environ.get("ALFIE_RUN_ID", "unknown")
        same_day = written.date() == datetime.now(timezone.utc).date()
        same_run = (
            sidecar_run_id != "unknown"
            and current_run_id != "unknown"
            and sidecar_run_id == current_run_id
        )
        if same_day and same_run:
            return raw
        return None
    except Exception:
        return None
    finally:
        GRADUATION_SIDECAR_PATH.unlink(missing_ok=True)


def canonical(obj) -> bytes:
    """Deterministic JSON serialization — key order and separators fixed."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _stamp_at_publish_time(entry_hash: str) -> bool:
    """Best-effort, single-attempt OpenTimestamps stamp for the entry just
    written -- reuses nightshift/anchor_ots.py's own find_ots()/stamp()
    rather than duplicating the ots-CLI-invocation logic.

    Deliberately not a retry loop: one attempt, same per-call timeout
    anchor_ots.stamp() already enforces (STAMP_TIMEOUT_S). If the calendar
    is unreachable, `ots` isn't installed, or anything else goes wrong,
    this defers silently -- the chain entry is written either way, just
    without a receipt yet. Nothing here blocks or fails the publish.

    That deferred entry doesn't wait on anything special to get swept up:
    anchor_ots.py's own unanchored_entries() re-scans the WHOLE chain for
    hashes missing a .hash.ots on every single run (moments later in the
    same run_and_publish.sh invocation, and again every subsequent night),
    so a publish-time miss here is retried indefinitely until it succeeds
    -- the same defer-and-sweep shape as push_or_defer() in
    run_and_publish.sh, just architected as "retry via the next sweep"
    rather than "retry N times in this call," because anchor_ots.py's
    sweep already retries across as many nights as it takes.

    Never raises. Return value is informational only -- callers don't
    need to act on it, since a False here is exactly what the backlog
    sweep exists to fix."""
    try:
        ots_bin = _anchor_ots.find_ots()
        if ots_bin is None:
            return False
        OTS_DIR.mkdir(parents=True, exist_ok=True)
        hash_file = OTS_DIR / f"{entry_hash}.hash"
        hash_file.write_text(entry_hash)
        if _anchor_ots.stamp(ots_bin, hash_file):
            return True
        # Never leave a .hash without a .ots -- see anchor_ots.py's own
        # comment on this exact invariant (it's what self_audit's
        # orphan_hash_no_ots check flags). unanchored_entries() only
        # re-attempts entries with NEITHER file present.
        hash_file.unlink(missing_ok=True)
        return False
    except Exception:
        return False


def last_hash() -> str:
    if not CHAIN_PATH.exists() or CHAIN_PATH.stat().st_size == 0:
        return GENESIS_HASH
    with CHAIN_PATH.open("rb") as f:
        last_line = f.read().splitlines()[-1]
    return json.loads(last_line)["entry_hash"]


@functools.lru_cache(maxsize=1)
def _code_version():
    """(git HEAD sha, working-tree-dirty) for the code that wrote this entry.
    Cached per-process — the answer can't change mid-run. Never raises: if
    git is unavailable or the calls fail, both fields become "unknown" so
    the entry still gets written rather than claiming a fact we don't have.

    dirty is scoped to exclude RUN_OUTPUT_PATHS (git status --porcelain
    with a `:!<path>` exclude pathspec per entry). Without that exclusion
    this was `git status --porcelain` over the whole tree, sampled by
    append_entry() at publish time -- after cycle.py/label_outcomes.py/
    void_predictions.py have already written tonight's brief,
    predictions.jsonl, chain.jsonl and OTS receipts, but before
    run_and_publish.sh's end-of-run `git add`/`commit` stages any of it
    (see run_and_publish.sh's three git-add lines, mirrored into
    RUN_OUTPUT_PATHS above). That ordering means the unscoped check was
    reporting "a publish is in progress" -- true at that instant on
    essentially every run -- not "this entry was produced by uncommitted
    *code*", which is what a reader of the chain takes code_dirty to mean.
    Chain entries 288-332 (every entry in that range, no exceptions) were
    published with the unscoped check and carry code_dirty: true as a
    result; see the METHODOLOGY_CHANGE entry disclosing this for the full
    account. Those entries are not corrected retroactively -- the chain
    is append-only -- this fixes the check going forward.

    A change to a tracked file outside RUN_OUTPUT_PATHS, or a genuinely
    uncommitted edit to this script itself, still trips dirty=True: the
    exclusion is scoped to the run's own output, not a blanket pass."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        status_args = ["git", "status", "--porcelain", "--", "."]
        status_args += [f":!{p}" for p in RUN_OUTPUT_PATHS]
        dirty = bool(subprocess.run(
            status_args, cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip())
        return sha, dirty
    except Exception:
        return "unknown", "unknown"


@functools.lru_cache(maxsize=1)
def _strategy_version():
    """Content hash over the call-determining surface (nightshift/
    strategy_version.py) -- what actually changed to produce tonight's
    signal, as opposed to code_version's git HEAD sha, which moves on
    every commit including ones that touch none of it. Cached per-process
    like _code_version(): none of the surface files are rewritten mid-run.

    Never raises: a missing/unreadable surface file (corrupted checkout,
    file moved) must not block the entry from being written -- same
    fail-safe philosophy as _code_version(). "unknown" here is the same
    honest placeholder as _code_version()'s "unknown", not a fabricated
    hash and not an omission."""
    try:
        return compute_strategy_version()
    except Exception:
        return "unknown"


def _predictions_snapshot():
    """(row count, sha256, read_error) for reports/predictions.jsonl at
    the moment this entry is chained -- makes deletion or truncation of
    the predictions file detectable against the chain instead of
    silently unnoticed (the gap disclosed in chain entry 70). Same
    fail-safe philosophy as _code_version(): never raises. Missing or
    unreadable file -> (None, None, "<reason>"); an entry must still get
    written, never blocked by this.

    Deliberately NOT cached, unlike _code_version() -- void_predictions.py
    rewrites predictions.jsonl and then calls append_entry() in the same
    process; a cached snapshot from before that rewrite would silently
    chain a stale hash for the very VOID_DECISION entry meant to cover
    it."""
    try:
        data = PREDICTIONS_PATH.read_bytes()
    except FileNotFoundError:
        return None, None, "predictions.jsonl does not exist yet"
    except Exception as exc:
        return None, None, f"could not read predictions.jsonl: {exc!r}"
    n = sum(1 for line in data.splitlines() if line.strip())
    return n, hashlib.sha256(data).hexdigest(), None


def _corpus_delta_snapshot():
    """(line count, sha256, read_error) for reports/archive/corpus_delta.jsonl
    at the moment this entry is chained -- same reference-by-hash pattern
    as _predictions_snapshot(), applied to the corpus-delta archive
    nightshift/archive_corpus.py writes (every mc_passed candidate the
    cycle inserted into corpus.db that night, not just the published
    one -- see that module's docstring for the full design and its
    honest limits).

    Missing file -> (None, None, "<reason>"), never raises, entry still
    gets written -- same fail-safe shape as every other snapshot here.
    A missing file is the EXPECTED state for every entry chained before
    this feature existed (no backfill: those entries simply lack these
    fields, exactly like predictions_n/predictions_sha256 are absent on
    chain entries before entry 13) and is equally expected for a few
    hours after a disk-full or permission failure on the archiver's own
    write, before its next self-healing sweep catches up -- both cases
    read identically here by design; nightshift/archive_corpus.py's own
    log is where that distinction, if it matters, gets resolved."""
    try:
        data = CORPUS_DELTA_PATH.read_bytes()
    except FileNotFoundError:
        return None, None, "corpus_delta.jsonl does not exist yet"
    except Exception as exc:
        return None, None, f"could not read corpus_delta.jsonl: {exc!r}"
    n = sum(1 for line in data.splitlines() if line.strip())
    return n, hashlib.sha256(data).hexdigest(), None


def _ohlcv_archive_snapshot():
    """(decompressed row count, sha256-of-raw-file, read_error) for
    reports/archive/ohlcv.csv.gz -- same reference-by-hash pattern as
    _predictions_snapshot()/_corpus_delta_snapshot(), applied to the raw
    OHLCV archive nightshift/archive_ohlcv.py writes from
    nightshift/stamp_prediction.py's stamp() (the exact closed-bar
    window each prediction's context_hash was computed from, not a
    re-fetch -- see that module's docstring).

    The sha256 is over the file's raw bytes on disk -- the gzip stream
    actually committed to git and actually verified by a third party --
    not the decompressed content; gzip permits appending a new member
    per night (see archive_ohlcv.py), so the raw bytes change every
    night new bars are archived even though old members are never
    touched. The row count IS over the decompressed content (one row
    per archived closed bar, across every asset and night so far) --
    decompression cost stays bounded by the archive's own small size
    (tens of MB even after years at this cadence), same tradeoff
    self_audit.py's OTS checks already accept for a deeper-than-byte
    answer.

    Missing file -> (None, None, "<reason>"), never raises -- same
    fail-safe shape and same "no backfill" meaning as
    _corpus_delta_snapshot(): expected on every entry before this
    feature existed, and expected for a window after a write failure
    before the only recovery this archive has (see archive_ohlcv.py's
    documented limit: unlike corpus_delta/OTS, a full night's failure
    here cannot be swept later)."""
    try:
        data = OHLCV_ARCHIVE_PATH.read_bytes()
    except FileNotFoundError:
        return None, None, "ohlcv.csv.gz does not exist yet"
    except Exception as exc:
        return None, None, f"could not read ohlcv.csv.gz: {exc!r}"
    try:
        import gzip
        decompressed = gzip.decompress(data)
        n = sum(1 for line in decompressed.splitlines() if line.strip())
    except Exception as exc:
        return None, None, f"could not decompress ohlcv.csv.gz: {exc!r}"
    return n, hashlib.sha256(data).hexdigest(), None


def append_entry(payload: dict) -> dict:
    prev = last_hash()
    sha, dirty = _code_version()
    n, preds_sha256, read_error = _predictions_snapshot()
    cdn, cd_sha256, cd_read_error = _corpus_delta_snapshot()
    on, oh_sha256, oh_read_error = _ohlcv_archive_snapshot()
    payload = {
        **payload,
        "code_version": sha, "code_dirty": dirty,
        "strategy_version": _strategy_version(),
        "predictions_n": n, "predictions_sha256": preds_sha256,
        "ohlcv_archive_n": on, "ohlcv_archive_sha256": oh_sha256,
        "corpus_delta_n": cdn, "corpus_delta_sha256": cd_sha256,
    }
    if read_error:
        payload["predictions_read_error"] = read_error
    if oh_read_error:
        payload["ohlcv_archive_read_error"] = oh_read_error
    if cd_read_error:
        payload["corpus_delta_read_error"] = cd_read_error
    entry = {
        "published_at_utc": datetime.now(timezone.utc).isoformat(),
        "prev_hash": prev,
        "payload": payload,
    }
    entry["entry_hash"] = hashlib.sha256(
        prev.encode() + canonical(payload)
    ).hexdigest()
    CHAIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CHAIN_PATH.open("a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    # At publish time, not as an afterthought: best-effort, deferred to
    # anchor_ots.py's backlog sweep on any failure -- see
    # _stamp_at_publish_time()'s docstring. Only after the chain write
    # above, and never allowed to affect it: an entry that exists but
    # isn't yet stamped is normal and expected; an entry that's stamped
    # but was never chained would be backwards.
    _stamp_at_publish_time(entry["entry_hash"])
    return entry


def candidate_payload(meta: dict) -> dict:
    """MODEL_CANDIDATE payload for one candidate's meta.json. The
    top-level code_version/strategy_version append_entry() adds are the
    publish-time values; the training-time ones are in data."""
    h = meta["hash"]
    return {
        "type": "MODEL_CANDIDATE",
        "status": "PENDING_APPROVAL",
        "description": (
            f"Meta-model candidate {h[:12]} written by an automatic retrain "
            f"(cycle {meta.get('cycle_id')}): n_train={meta.get('n_train')}, "
            f"labeled dates={meta.get('n_labeled_dates')}, cross-validated "
            f"AUC={meta.get('cv_auc', 0.0):.3f}, R²={meta.get('cv_r2', 0.0):.3f}. "
            f"Not in use: it ranks (in shadow only) only after a person "
            f"approves it with nightshift/approve_model.py, which chains "
            f"MODEL_APPROVED. The published order is GT-Score regardless."
        ),
        "data": {
            "hash": h,
            "cv_auc": meta.get("cv_auc"),
            "cv_r2": meta.get("cv_r2"),
            "n_train": meta.get("n_train"),
            "n_labeled_dates": meta.get("n_labeled_dates"),
            "code_version": meta.get("code_version"),
            "code_dirty": meta.get("code_dirty"),
            "strategy_version": meta.get("strategy_version"),
            "cycle_id": meta.get("cycle_id"),
            "manifest_sha256": meta.get("manifest_sha256"),
            "created_at_utc": meta.get("created_at_utc"),
        },
    }


def publish_candidates() -> int:
    from nightshift.meta_model import (CANDIDATES_DIR, chained_model_hashes,
                                       list_candidates, verify_candidate)
    chained = set(chained_model_hashes("MODEL_CANDIDATE", CHAIN_PATH))
    if CANDIDATES_DIR.is_dir():
        for d in sorted(CANDIDATES_DIR.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and verify_candidate(d.name) is None:
                print(f"candidate {d.name[:12]}: does not verify (bytes do not "
                      f"hash to its name, or files missing) -- NOT chained")
    n = 0
    for meta in list_candidates():
        if meta["hash"] in chained:
            continue
        entry = append_entry(candidate_payload(meta))
        n += 1
        print(f"chained MODEL_CANDIDATE {meta['hash'][:12]}: "
              f"{entry['entry_hash'][:16]}…  (prev {entry['prev_hash'][:16]}…)")
    if n == 0:
        print("no new meta-model candidates -- nothing to publish")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", help="Path to tonight's signal/brief JSON")
    ap.add_argument("--brief", help="Path to tonight's brief .txt (nightshift/briefs/)")
    ap.add_argument(
        "--failed",
        action="store_true",
        help="Publish a pipeline-failure entry instead of a report",
    )
    ap.add_argument(
        "--methodology",
        metavar="DESCRIPTION",
        help="Publish a METHODOLOGY_CHANGE entry: a short description of a "
             "deliberate change to how the system produces or grades its "
             "record, so the change is part of the record instead of an "
             "unexplained discontinuity in it",
    )
    ap.add_argument(
        "--graduation",
        action="store_true",
        help="Publish a METHODOLOGY_CHANGE entry for the meta-model's "
             "fallback-to-trained transition, reading "
             "nightshift/logs/meta_model_graduation.json. Conditioned "
             "entirely on finding a valid (same-day, same-run) sidecar -- "
             "if none exists, publishes nothing and exits 0, same as "
             "there being no corresponding entry type when nothing "
             "happened this run.",
    )
    ap.add_argument(
        "--candidates",
        action="store_true",
        help="Chain a MODEL_CANDIDATE entry (status PENDING_APPROVAL) for "
             "every valid meta-model candidate in nightshift/models/"
             "candidates/ not yet on the chain. Idempotent: a candidate is "
             "chained once. A directory whose bytes no longer hash to its "
             "name is reported and never chained. Approves nothing.",
    )
    ap.add_argument(
        "--data",
        metavar="JSON",
        help="Optional structured data for a --methodology entry, as a JSON "
             "object string (e.g. '{\"criteria\": {\"min_calls_per_month\": 4, "
             "\"sustained_days\": 90, \"graduation_n\": 30}}'). Stored under "
             "payload[\"data\"] and hashed with everything else. Only valid "
             "alongside --methodology.",
    )
    args = ap.parse_args()

    if args.data and not args.methodology:
        print("error: --data is only valid alongside --methodology", file=sys.stderr)
        return 2

    if args.candidates:
        return publish_candidates()

    if args.methodology:
        payload = {
            "type": "METHODOLOGY_CHANGE",
            "description": args.methodology,
            "changed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        if args.data:
            try:
                payload["data"] = json.loads(args.data)
            except json.JSONDecodeError as exc:
                print(f"error: --data is not valid JSON: {exc}", file=sys.stderr)
                return 2
    elif args.graduation:
        grad = _read_and_clear_graduation_sidecar()
        if grad is None:
            print("no valid graduation sidecar for this run -- nothing to publish")
            return 0
        payload = {
            "type": "METHODOLOGY_CHANGE",
            "description": (
                f"Meta-model graduated from fallback (plain GT-score sort) "
                f"to trained (gradient-boosted classifier + regressor) for "
                f"the first time, cycle {grad.get('cycle_id')} "
                f"({grad.get('date')}). Gate: {grad.get('gate_counter_name')}"
                f"()={grad.get('gate_counter_value')} "
                f">= META_MIN_SAMPLES (30). Trained on n={grad.get('n_train')} "
                f"rows; cross-validated AUC={grad.get('cv_auc'):.3f}, "
                f"R²={grad.get('cv_r2'):.3f}."
            ),
            "changed_at_utc": datetime.now(timezone.utc).isoformat(),
            "data": {
                "cycle_id": grad.get("cycle_id"),
                "date": grad.get("date"),
                "first_training": grad.get("first_training"),
                "n_train": grad.get("n_train"),
                "cv_auc": grad.get("cv_auc"),
                "cv_r2": grad.get("cv_r2"),
                "gate_counter_name": grad.get("gate_counter_name"),
                "gate_counter_value": grad.get("gate_counter_value"),
                "feature_importances": grad.get("feature_importances"),
            },
        }
    elif args.failed:
        failure_info = _read_and_clear_failure_sidecar()
        payload = {
            "type": "PIPELINE_FAILURE",
            "note": "Nightly run did not complete. Published for record continuity.",
            "cycle_date": datetime.now(timezone.utc).strftime("%Y%m%d"),
            "failure_class": failure_info["failure_class"],
            "exception_type": failure_info["exception_type"],
        }
    elif args.brief:
        text = Path(args.brief).read_text()
        payload = {
            "type": "NIGHTLY_BRIEF",
            "brief_file": Path(args.brief).name,
            "brief_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        # data-completeness sidecar written by cycle.py next to the brief:
        # which data sources were real tonight vs. fell back to a default.
        # Older briefs (before this existed) simply have no sidecar and the
        # field is omitted rather than guessed.
        completeness_path = Path(args.brief).with_suffix(".completeness.json")
        if completeness_path.exists():
            payload["data_completeness"] = json.loads(completeness_path.read_text())
        # Published (GT-Score) and shadow (meta-model) orderings, written by
        # cycle.py. Absent on briefs from before the shadow split.
        ranking_path = Path(args.brief).with_suffix(".ranking.json")
        if ranking_path.exists():
            payload["ranking"] = json.loads(ranking_path.read_text())
        # Run instant, written by run_nightshift.py (brief_<id>.run.json):
        # when the cycle started relative to the UTC daily close, and the
        # UTC and local dates it saw. Absent on briefs from before it existed.
        run_path = Path(args.brief).with_suffix(".run.json")
        if run_path.exists():
            payload["run"] = json.loads(run_path.read_text())
        # The input window as archived, so it is part of the record rather
        # than inferred from cycle_id. nightshift/self_audit.py check 13.
        payload["input_window"] = input_window(Path(args.brief).name)
    else:
        if not args.report:
            print("error: --report, --brief, --failed, --methodology, "
                  "--graduation, or --candidates required", file=sys.stderr)
            return 2
        payload = json.loads(Path(args.report).read_text())
        payload["type"] = payload.get("type", "NIGHTLY_BRIEF")

    entry = append_entry(payload)
    print(f"chained: {entry['entry_hash'][:16]}…  (prev {entry['prev_hash'][:16]}…)")
    if args.brief:
        # Now chained: the file is final. Read-only so no other writer can
        # replace it (nightshift/brief_guard.py).
        from nightshift.brief_guard import mark_read_only
        mark_read_only(args.brief)
    return 0


if __name__ == "__main__":
    sys.exit(main())
