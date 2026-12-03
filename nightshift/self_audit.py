#!/usr/bin/env python3
"""
Alfie Night Shift — self-audit.

Eight checks against the pipeline's own historical record and current
source, chained as an AUDIT_RESULT entry every night — pass or fail,
never silently absent, same reasoning as PIPELINE_FAILURE: a missing
night is worse than a bad one. Full findings go to
reports/audit/audit_YYYYMMDD.json; the chain entry carries only a
per-check summary and a sha256 pointer to that file (same
reference-by-hash pattern publish_chain.py already uses for briefs).

WHAT THIS CANNOT CATCH — read this before trusting a green result:
  A passing audit means "no known regression shape reappeared." It does
  not mean the pipeline is correct. Concretely:
    - Reachability != correctness (check 4). Called code that computes
      the wrong thing is invisible to a call-graph check. The WFO
      look-ahead defect (train_all = full series, scored before the OOS
      split) is the standing counterexample: every line involved was
      reachable and called nightly. A dead-code audit finds zero on the
      worst defect found so far, by construction.
    - Populated != meaningful (check 5). Catches frozen constants like
      exchange_flow_7d. Does not catch a value that varies night to
      night but is mislabeled (e.g. a same-instant snapshot recorded as
      a 7-day delta) — variability is necessary, not sufficient, evidence
      a feature means what its name says.
    - Symbol existence != behavioral correctness (check 6). Confirms a
      strategy family exists in both the gate and the registry. A stub
      that always returns a zero-signal array would pass.
    - Proof-file presence != proof validity (check 3). Distinguishing
      "still pending, normal" from "structurally orphaned forever"
      requires the `ots` CLI and a grace window; without `ots` installed
      this check degrades to file-presence only and says so in its output.
    - A calendar gap (check 1) says a night is missing, not why. Crash,
      operator absence, and a correctly-triggered network guard all look
      identical to this check.
    - Scope is nightshift/ only, except check 4 (dead-code reachability,
      also scans core/ since verify_chain.py moved there -- see
      AST_SCAN_DIRS) and check 8 (documentation reference integrity,
      scoped specifically to README.md, run_and_publish.sh, and
      launchd/*.plist). The other six checks remain nightshift/-scoped.
      Check 8 itself is narrow -- see its own bullet below -- so most of
      what those three files claim is still unchecked by anything here.
    - No external ground truth. This checks internal consistency (does
      the code call the code, does the config match the registry) — it
      cannot tell you if a fetched price or a computed Sharpe is right.
    - Same-count corruption (check 7). Compares predictions_n across
      chain entries; a rewrite that preserves the row count while
      changing content (a same-length truncate-and-pad, or an edited
      row) changes predictions_sha256 but not predictions_n, and this
      check never re-reads predictions.jsonl to compare against
      predictions_sha256 -- it only compares the count already stamped
      into each entry.
    - Prose truth != prose citations (check 8). Verifies that a cited
      file path exists, that the quoted verify command resolves, and
      that a small allowlist of numeric constants cited as
      `NAME=NUMBER` in README prose (WFO_STEP_DAYS, WFO_EMBARGO_DAYS,
      HOLD_DAYS, and similar) matches the running code. It cannot verify
      that a narrative claim is still true -- "the meta-model has never
      trained on real data" could become false the day training
      succeeds, and nothing here would notice unless that sentence also
      happened to cite a now-wrong path or constant. Path matching is a
      single regex over free text/shell/XML, not a markdown/shell/plist
      parser; `NAME=NUMBER` is the only numeric citation style
      recognised, so prose forms like "a 7-day embargo
      (WFO_EMBARGO_DAYS)" are silently not checked -- a known
      false-negative, not a pass.

Publish-and-continue, always. Wrapped in the same outer try/except
anchor_ots.py uses: an audit failure is logged and chained, never
raised. This is a smoke detector, not a sprinkler system — nothing here
blocks the nightly cycle. Each of the eight checks also runs in its own
try/except so one crashing check doesn't blank out the other seven.

Usage (called by run_and_publish.sh FIRST, before every early-exit guard,
so it still runs on nights the cycle aborts -- the nights calendar-gap
coverage most needs to see):
    python3 nightshift/self_audit.py
"""

import ast
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NIGHTSHIFT_DIR = ROOT / "nightshift"
CHAIN_PATH = ROOT / "reports" / "chain.jsonl"
OTS_DIR = ROOT / "reports" / "ots"
AUDIT_DIR = ROOT / "reports" / "audit"
BRIEF_DIR = NIGHTSHIFT_DIR / "briefs"
LOG_PATH = NIGHTSHIFT_DIR / "logs" / "self_audit.log"
IST = timezone(timedelta(hours=5, minutes=30))

# Scripts launchd / run_and_publish.sh invoke as separate processes.
# Legitimately unreachable from NightShiftCycle.run()'s call graph by
# design, not a defect. Keep this in sync with run_and_publish.sh and
# the launchd/*.plist files.
# verify_chain.py: canonical implementation now lives at
# core/verify_chain.py, in scan scope via AST_SCAN_DIRS below. The name
# below matches both core/verify_chain.py and the nightshift/verify_chain.py
# backward-compat shim (filename-only matching) -- keep listed as long as
# either exists.
# run_nightshift.py: the actual nightly entry point -- run_and_publish.sh
# invokes it directly -- added 2026-10-09 alongside AST_SCAN_EXTRA_FILES
# below. It lives at the repo root, outside every directory AST_SCAN_DIRS
# names, so this check had never parsed it at all: two real, called
# functions (meta_model.py's top_features()/corpus_health(), both called
# only from here) were flagged dead for roughly ten weeks not because of
# any AST blind spot but because the scanner never looked at the one
# file that calls them. Disclosed on the chain.
ENTRY_POINT_SCRIPTS = {
    "cycle.py", "label_outcomes.py", "void_predictions.py", "watchdog.py",
    "anchor_ots.py", "verify_chain.py", "publish_chain.py",
    "stamp_prediction.py", "self_audit.py", "archive_corpus.py",
    "reproduce.py", "run_nightshift.py",
    # approve_model.py: run by hand only, never by run_and_publish.sh or
    # launchd -- the meta-model approval gate's one manual step.
    "approve_model.py",
}
# check_dead_code's source scope: directories that are part of the
# audited pipeline. core/ holds verify_chain.py, canonical since it moved
# out of nightshift/ (nightshift/verify_chain.py is now a compat shim).
AST_SCAN_DIRS = (NIGHTSHIFT_DIR, ROOT / "core")
# Standalone entry-point scripts that live OUTSIDE every AST_SCAN_DIRS
# directory -- by file, not by directory, deliberately: ROOT itself
# holds tests/, venv/, and other things this check has no business
# parsing (venv/ alone would pull in every third-party package). Only
# run_nightshift.py, named explicitly, is added this way.
AST_SCAN_EXTRA_FILES = (ROOT / "run_nightshift.py",)
AST_SCAN_EXCLUDE_DIRS = {"logs", "briefs", "__pycache__"}

OTS_ANCHORING_START = date(2026, 7, 28)  # before this, no proof is expected
OTS_GRACE_HOURS = 24                     # Bitcoin confirmation is hours, not days
FEATURE_MIN_ROWS_TO_JUDGE = 5            # below this, "constant" is unfalsifiable


def log(line: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    with LOG_PATH.open("a") as f:
        f.write(f"{stamp}  {line}\n")


def _load_chain() -> list[dict]:
    if not CHAIN_PATH.exists():
        return []
    entries = []
    with CHAIN_PATH.open() as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def _entry_date(entry: dict) -> str | None:
    ts = entry.get("published_at_utc")
    return ts[:10] if ts else None


def _run_check(fn, *args):
    """Isolate one check's crash from the other five -- a check that
    raises becomes an ERROR finding, not a blank audit."""
    name = fn.__name__.replace("check_", "")
    try:
        return fn(*args)
    except Exception as exc:
        log(f"check {name} raised: {exc}\n{traceback.format_exc()}")
        return {
            "name": name,
            "status": "ERROR",
            "detail": {"exception": str(exc), "traceback": traceback.format_exc()},
        }


# ── Check 1: calendar coverage ──────────────────────────────────────────

def check_calendar_coverage(entries: list[dict]) -> dict:
    """Every UTC date from the chain's own genesis through YESTERDAY must
    have >=1 entry of ANY type -- a PIPELINE_FAILURE is coverage, a
    silent gap is not. Genesis-relative, not hardcoded, so it never
    flags the pre-chain period as missing. Today is deliberately excluded;
    see the inline comment on `end` below."""
    finding = {"name": "calendar_coverage", "status": "PASS", "detail": {}}
    if not entries:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "chain is empty"
        return finding
    # AUDIT_RESULT entries do NOT count as coverage. self_audit runs first,
    # before every guard in run_and_publish.sh, and chains an entry whether
    # or not anything else succeeds -- so counting them would make this
    # check a tautology ("did the auditor run? yes, because it ran") and it
    # could never fail again. Observed on 2026-08-02: AUDIT_RESULT chained
    # at 00:00:10, then the network died and the cycle produced nothing.
    # Coverage must mean the PIPELINE emitted something -- a brief, or a
    # PIPELINE_FAILURE saying honestly that it couldn't.
    dates = {d for d in (_entry_date(e) for e in entries
                         if e.get("payload", {}).get("type") != "AUDIT_RESULT") if d}
    start = date.fromisoformat(min(dates))
    # Walk to YESTERDAY, not today. self_audit runs at the top of
    # run_and_publish.sh -- before tonight's brief is chained -- so that it
    # still runs on nights the cycle aborts early. Today therefore has no
    # entry yet by construction, and counting it would report a false gap
    # every single night. A genuinely missed night is caught one day later,
    # which is the honest cost of auditing before the night is finished.
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    gaps = []
    d = start
    while d <= end:
        if d.isoformat() not in dates:
            gaps.append(d.isoformat())
        d += timedelta(days=1)
    finding["detail"]["range"] = [start.isoformat(), end.isoformat()]
    finding["detail"]["gap_dates"] = gaps
    if gaps:
        finding["status"] = "FAIL"
    return finding


# ── Check 2: code_version presence ──────────────────────────────────────

def check_code_version_presence(entries: list[dict]) -> dict:
    """Cutoff = first entry whose payload carries code_version, derived
    dynamically (mirrors what verify_chain.py already does informally)
    rather than hardcoding an entry index. Flags entries after the
    cutoff missing it (regression in publish_chain.py) and entries
    before it that unexpectedly have it (the boundary assumption broke)."""
    finding = {"name": "code_version_presence", "status": "PASS", "detail": {}}
    cutoff_idx = None
    for i, e in enumerate(entries):
        if "code_version" in e.get("payload", {}):
            cutoff_idx = i
            break
    if cutoff_idx is None:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "no entry has ever carried code_version"
        return finding
    finding["detail"]["cutoff_index"] = cutoff_idx
    missing_after = [i for i, e in enumerate(entries)
                      if i >= cutoff_idx and "code_version" not in e.get("payload", {})]
    present_before = [i for i, e in enumerate(entries)
                       if i < cutoff_idx and "code_version" in e.get("payload", {})]
    finding["detail"]["missing_after_cutoff"] = missing_after
    finding["detail"]["unexpected_before_cutoff"] = present_before
    if missing_after or present_before:
        finding["status"] = "FAIL"
    return finding


# ── Check 3: .ots proof coverage ────────────────────────────────────────

def _find_ots_binary() -> str | None:
    sibling = Path(sys.executable).parent / "ots"
    if sibling.exists():
        return str(sibling)
    return shutil.which("ots")


def _ots_confirmed(ots_bin: str, ots_file: Path) -> bool | None:
    """True/False if `ots info` says confirmed/pending, None if it
    couldn't be determined (ots missing, timeout, parse failure) --
    None must never be silently treated as either PASS or FAIL upstream."""
    try:
        out = subprocess.run(
            [ots_bin, "info", str(ots_file)],
            capture_output=True, text=True, timeout=15,
        ).stdout.lower()
    except Exception:
        return None
    if "bitcoinblockheaderattestation" in out or "block " in out:
        return True
    if "pending" in out:
        return False
    return None


def check_ots_proof_coverage(entries: list[dict]) -> dict:
    """.hash with no .ots is flagged immediately, no grace period -- a
    healthy run never leaves that combination (this is the exact
    crash-mid-stamp signature the 701fe7d2/ceb08cda pair already
    demonstrated). .ots pending past OTS_GRACE_HOURS is flagged; within
    the window is fine. Neither file existing is only fine if the entry
    is younger than one anchoring cycle.

    no_proof_count is the plain headline number: every post-anchoring-start
    entry with no .ots file, full stop -- no grace period, no PASS/FAIL
    gating. The 08-31/09-01 stamping gap (anchor_ots.py hitting an
    unhandled TimeoutExpired and an upgrade-sweep-starves-stamping bug)
    went two days before anyone noticed, because the only record of it was
    anchor_ots.log -- a file nobody was reading. orphan_hash_no_ots and
    missing_entirely below still gate PASS/FAIL correctly (they're grace-
    aware, by design, so a young in-flight entry doesn't false-positive);
    no_proof_count exists so the raw count is visible in the audit output
    even on a night where every one of those still falls inside grace."""
    finding = {
        "name": "ots_proof_coverage", "status": "PASS",
        "detail": {
            "orphan_hash_no_ots": [], "pending_past_grace": [],
            "missing_entirely": [], "ots_binary_available": False,
            "no_proof_count": 0,
        },
    }
    ots_bin = _find_ots_binary()
    finding["detail"]["ots_binary_available"] = ots_bin is not None
    if ots_bin is None:
        finding["detail"]["note"] = (
            "ots CLI not found -- pending-vs-confirmed distinction skipped; "
            "this run only checks file presence, not proof validity"
        )
    now = datetime.now(timezone.utc)
    for e in entries:
        h = e.get("entry_hash")
        if not h:
            continue
        d = _entry_date(e)
        if not d or date.fromisoformat(d) < OTS_ANCHORING_START:
            continue
        hash_file = OTS_DIR / f"{h}.hash"
        ots_file = OTS_DIR / f"{h}.hash.ots"
        has_proof = ots_file.exists()
        if not has_proof:
            finding["detail"]["no_proof_count"] += 1
        try:
            published = datetime.fromisoformat(e["published_at_utc"])
        except Exception:
            published = now
        age_hours = (now - published).total_seconds() / 3600

        if hash_file.exists() and not has_proof:
            finding["detail"]["orphan_hash_no_ots"].append(h)
        elif hash_file.exists() and has_proof and ots_bin:
            confirmed = _ots_confirmed(ots_bin, ots_file)
            # Grace runs from when the PROOF was stamped, not when the entry
            # was published. A backfilled proof on an old entry is stamped
            # today and cannot possibly be confirmed yet; measuring from
            # publication would flag all six of them the instant the
            # 2026-08-02 backlog sweep completed, which says nothing about
            # whether anything is wrong.
            proof_age_h = (now.timestamp() - ots_file.stat().st_mtime) / 3600
            if confirmed is False and proof_age_h > OTS_GRACE_HOURS:
                finding["detail"]["pending_past_grace"].append(h)
        elif not hash_file.exists() and not has_proof and age_hours > OTS_GRACE_HOURS:
            finding["detail"]["missing_entirely"].append(h)

    if any(v for k, v in finding["detail"].items() if isinstance(v, list) and v):
        finding["status"] = "FAIL"
    return finding


# ── Check 4: dead code / reachability ───────────────────────────────────

class _DefCollector(ast.NodeVisitor):
    """Collects every function/method def name -> (file, lineno, is_property,
    is_dunder) and, per def, the set of names it calls (unqualified --
    attribute calls like self.foo()/obj.foo() reduce to 'foo'). This is
    name-based, not type-resolved: Python's dynamism (dict dispatch,
    getattr, decorators) means real false positives and false negatives
    are expected here, in both directions. Treat findings as leads, not
    verdicts."""

    def __init__(self, path: Path):
        self.path = path
        self.defs: dict[str, dict] = {}
        self._stack: list[str] = []

    def visit_FunctionDef(self, node):
        self._visit_def(node)

    def visit_AsyncFunctionDef(self, node):
        self._visit_def(node)

    def _visit_def(self, node):
        is_property = any(
            (isinstance(d, ast.Name) and d.id == "property")
            or (isinstance(d, ast.Attribute) and d.attr == "property")
            for d in node.decorator_list
        )
        is_dunder = node.name.startswith("__") and node.name.endswith("__")
        key = node.name
        self.defs.setdefault(key, {
            "file": str(self.path), "lineno": node.lineno,
            "is_property": is_property, "is_dunder": is_dunder,
            "calls": set(),
        })
        self._stack.append(key)
        self.generic_visit(node)
        self._stack.pop()

    def visit_Call(self, node):
        target = None
        if isinstance(node.func, ast.Name):
            target = node.func.id
        elif isinstance(node.func, ast.Attribute):
            target = node.func.attr
        if target and self._stack:
            self.defs[self._stack[-1]]["calls"].add(target)
        elif target:
            # module-level call (e.g. a top-level script body) -- record
            # under a synthetic '<module>' root so entry-point scripts
            # seed the reachable set from their own top-level statements.
            self.defs.setdefault("<module>", {
                "file": str(self.path), "lineno": 0,
                "is_property": False, "is_dunder": False, "calls": set(),
            })
            self.defs["<module>"]["calls"].add(target)
        self.generic_visit(node)


# Dead-code suppression table, triaged 2026-10-09 (disclosed on the
# chain). Two categories that are different CLAIMS and must stay
# visibly distinct to a reader -- "category" below, not just a free-text
# reason:
#   AST_BLIND_SPOT   -- this is real, live code, called every night.
#                       The checker cannot see the call, for a specific,
#                       named mechanism (dict dispatch, or a function
#                       passed by reference to library code). Not dead.
#   DELIBERATELY_DEAD -- this really is unreachable right now, kept on
#                       purpose because it's the correct piece of a
#                       live-deployment pipeline that was never wired up
#                       (see nightshift/meta_model.py's should_retrain()
#                       docstring and chain entries 381/382). If that
#                       pipeline is ever built, this symbol is exactly
#                       what should start being called again.
#
# This table is audited against the checker's own output every run (see
# _audit_suppression_table() below), not trusted blindly -- a suppression
# table that nothing ever rechecks is the next place a real regression
# goes to hide, which is the exact failure this task exists to fix.
DEAD_CODE_CATEGORY_AST_BLIND_SPOT = "ast_blind_spot_confirmed_live"
DEAD_CODE_CATEGORY_DELIBERATELY_DEAD = "deliberately_dead_pending_pipeline"

DEAD_CODE_SUPPRESSED: dict[str, dict] = {
    "momentum_strategy": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['momentum']['fn'] "
                  "(nightshift/strategies/__init__.py), called from "
                  "nightshift/cycle.py as spec['fn'](...) -- a subscript, "
                  "not an ast.Call node",
    },
    "momentum_params": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['momentum']['param_space'], "
                  "same mechanism as momentum_strategy",
    },
    "mean_rev_strategy": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['mean_rev']['fn'], "
                  "same mechanism as momentum_strategy",
    },
    "mean_rev_params": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['mean_rev']['param_space'], "
                  "same mechanism as momentum_strategy",
    },
    "relative_strategy": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['relative']['fn'], "
                  "same mechanism as momentum_strategy",
    },
    "relative_params": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['relative']['param_space'], "
                  "same mechanism as momentum_strategy",
    },
    "breakout_strategy": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['breakout']['fn'], "
                  "same mechanism as momentum_strategy",
    },
    "breakout_params": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "dict-dispatched via STRATEGY_REGISTRY['breakout']['param_space'], "
                  "same mechanism as momentum_strategy",
    },
    "_safe_ret": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "called only from within the four dict-dispatched "
                  "*_strategy functions above (nightshift/strategies/__init__.py) "
                  "-- unreachable here only because its own callers are, "
                  "for the same reason",
    },
    "objective": {
        "category": DEAD_CODE_CATEGORY_AST_BLIND_SPOT,
        "reason": "nightshift/wfo_engine.py -- a nested function passed BY "
                  "REFERENCE to optuna's study.optimize(objective, ...), "
                  "which invokes it internally. Never appears as an "
                  "ast.Call node's func, only as a Call's argument -- a "
                  "different AST blind spot than dict dispatch, same "
                  "conclusion (real, live, not dead)",
    },
    "labeled_date_count": {
        "category": DEAD_CODE_CATEGORY_DELIBERATELY_DEAD,
        "reason": "nightshift/db.py -- the correct gate for a "
                  "live-deployment pipeline that doesn't exist yet "
                  "(LiveMonitor.register() has zero callers anywhere); "
                  "disclosed on the chain",
    },
    "get_labelled_corpus": {
        "category": DEAD_CODE_CATEGORY_DELIBERATELY_DEAD,
        "reason": "nightshift/db.py -- same corpus.survived dependency "
                  "and same not-yet-built live-deployment pipeline as "
                  "labeled_date_count()",
    },
    "register": {
        "category": DEAD_CODE_CATEGORY_DELIBERATELY_DEAD,
        "reason": "nightshift/live_monitor.py LiveMonitor.register() -- "
                  "zero callers anywhere; the live-deployment pipeline "
                  "this would wire up was never built",
    },
    "add_return": {
        "category": DEAD_CODE_CATEGORY_DELIBERATELY_DEAD,
        "reason": "nightshift/live_monitor.py LiveMonitor.add_return() -- "
                  "feeds self._active, which register() never populates; "
                  "same unwired pipeline as register()",
    },
}


def _audit_suppression_table(all_defs: dict, reachable: set) -> list[dict]:
    """Checks the suppression table against the checker's own output,
    rather than trusting it blindly. Two ways it can go stale:
      - a suppressed symbol no longer exists in the codebase at all
        (renamed, deleted, moved) -- the entry is now about nothing;
      - a DELIBERATELY_DEAD symbol is now actually reachable (it gained
        a real caller) -- the justification ("kept for a pipeline that
        doesn't exist yet") is no longer true, and leaving it suppressed
        would hide a real change instead of a non-finding.
    AST_BLIND_SPOT entries are not re-checked for reachability -- the
    whole point of that category is that the AST will never see the
    call that makes them live, so "not reachable by this checker" is
    permanently expected and not itself informative for them."""
    issues = []
    for name, info in DEAD_CODE_SUPPRESSED.items():
        if name not in all_defs:
            issues.append({
                "symbol": name, "problem": "suppressed_symbol_not_found",
                "detail": "no def with this name exists in the scanned "
                          "source anymore -- the suppression entry is stale",
            })
            continue
        if (info["category"] == DEAD_CODE_CATEGORY_DELIBERATELY_DEAD
                and name in reachable):
            issues.append({
                "symbol": name, "problem": "deliberately_dead_symbol_now_reachable",
                "detail": "this symbol is suppressed as deliberately dead, "
                          "but the checker now finds it reachable -- it may "
                          "have gained a real caller; the suppression entry "
                          "needs re-justifying, not just left in place",
            })
    return issues


def check_dead_code(root_name: str = "run") -> dict:
    """Union of two roots: (a) NightShiftCycle.run()'s transitive call
    graph via AST name matching, (b) every ENTRY_POINT_SCRIPTS module's
    own top-level calls, since those are invoked directly as separate
    processes and are legitimately unreachable from cycle.py by design.
    Anything defined in nightshift/ or core/ and reachable from neither is
    flagged. @property and dunder methods are exempted -- attribute
    access doesn't show up as an ast.Call node, so this check cannot see
    them either way and would otherwise false-positive on every one."""
    finding = {
        "name": "dead_code_reachability", "status": "PASS",
        "detail": {"flagged": [], "suppressed": [],
                   "suppression_table_issues": [],
                   "known_limitation": (
            "AST name-matching only, not type-resolved: dict dispatch, "
            "getattr, and decorator-wrapped calls will not be seen as "
            "calls and can produce false positives here."
        )},
    }
    all_defs: dict[str, dict] = {}
    per_file_defs: dict[str, _DefCollector] = {}

    py_files = [p for d in AST_SCAN_DIRS for p in d.rglob("*.py")
                if not any(part in AST_SCAN_EXCLUDE_DIRS for part in p.parts)]
    py_files += [p for p in AST_SCAN_EXTRA_FILES if p.exists()]
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except SyntaxError as exc:
            finding["detail"].setdefault("parse_errors", []).append(
                {"file": str(path), "error": str(exc)})
            continue
        collector = _DefCollector(path)
        collector.visit(tree)
        per_file_defs[str(path)] = collector
        for name, info in collector.defs.items():
            if name == "<module>":
                continue
            # first definition wins for candidate tracking; calls unioned
            all_defs.setdefault(name, {**info, "calls": set()})
            all_defs[name]["calls"] |= info["calls"]

    # union of call-sets from every def with a given name, across files --
    # deliberately name-based/not-scope-resolved (see known_limitation)
    calls_by_name: dict[str, set] = {}
    module_calls: set = set()
    for collector in per_file_defs.values():
        for name, info in collector.defs.items():
            if name == "<module>":
                module_calls |= info["calls"]
            else:
                calls_by_name.setdefault(name, set())
                calls_by_name[name] |= info["calls"]

    reachable: set = set()

    def bfs(seed_names: set):
        frontier = set(seed_names)
        while frontier:
            name = frontier.pop()
            if name in reachable:
                continue
            reachable.add(name)
            for called in calls_by_name.get(name, set()):
                if called not in reachable:
                    frontier.add(called)

    # root (a): NightShiftCycle.run()
    bfs({root_name})
    # root (b): every whitelisted entry-point script's own top-level calls
    bfs(module_calls)
    for path_str, collector in per_file_defs.items():
        if Path(path_str).name in ENTRY_POINT_SCRIPTS:
            bfs(set(collector.defs.keys()) - {"<module>"})
            bfs(collector.defs.get("<module>", {}).get("calls", set()))

    for name, info in all_defs.items():
        if info["is_dunder"] or info["is_property"]:
            continue
        if name in reachable:
            continue
        if name in DEAD_CODE_SUPPRESSED:
            sup = DEAD_CODE_SUPPRESSED[name]
            finding["detail"]["suppressed"].append({
                "name": name, "file": info["file"], "lineno": info["lineno"],
                "category": sup["category"], "reason": sup["reason"],
            })
            continue
        finding["detail"]["flagged"].append(
            {"name": name, "file": info["file"], "lineno": info["lineno"]})

    finding["detail"]["suppression_table_issues"] = _audit_suppression_table(
        all_defs, reachable)

    if finding["detail"]["flagged"] or finding["detail"]["suppression_table_issues"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 5: FEATURE_COLS populated ─────────────────────────────────────

def check_feature_cols_populated() -> dict:
    """Two complementary signals -- (a) per-source completeness sidecars
    for self-reporting sources (price, derivatives), which catch a field
    like exchange_flow_7d by the mechanism the code already uses to
    self-report it; (b) a distinct-value count over corpus.db for
    everything else, which catches a frozen placeholder but NOT a
    varying-but-mislabeled field (btc_dominance_delta will pass and
    should not be read as cleared -- see module docstring)."""
    finding = {
        "name": "feature_cols_populated", "status": "PASS",
        "detail": {"sidecar_flags": [], "constant_columns": [],
                   "note": "constant-column check catches frozen placeholders, "
                           "not varying-but-mislabeled features"},
    }
    try:
        sys.path.insert(0, str(ROOT))
        from nightshift.meta_model import FEATURE_COLS
        from nightshift.config import DB_PATH
    except Exception as exc:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = f"could not import FEATURE_COLS/DB_PATH: {exc}"
        return finding

    # (a) completeness sidecars, most recent 14 nights
    sidecars = sorted(BRIEF_DIR.glob("*.completeness.json"))[-14:]
    for sc in sidecars:
        try:
            data = json.loads(sc.read_text())
        except Exception:
            continue
        for source_name, status in data.items():
            values = status.values() if isinstance(status, dict) else [status]
            for v in values:
                bad = (v is False) or (isinstance(v, str) and
                       any(k in v.lower() for k in ("fallback", "default", "synthetic", "stale")))
                if bad:
                    finding["detail"]["sidecar_flags"].append(
                        {"file": sc.name, "source": source_name, "value": v})

    # (b) distinct-value count over corpus.db for everything else
    if not Path(DB_PATH).exists():
        finding["detail"]["corpus_note"] = "corpus.db not found -- skipped (b)"
    else:
        try:
            conn = sqlite3.connect(str(DB_PATH))
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM corpus")
            n_rows = cur.fetchone()[0]
            for col in FEATURE_COLS:
                try:
                    cur.execute(
                        f"SELECT COUNT(DISTINCT {col}) FROM corpus "
                        f"WHERE {col} IS NOT NULL "
                        f"ORDER BY id DESC LIMIT 200"  # noqa: ordering on a
                        # COUNT query is a no-op but harmless; kept simple
                    )
                    n_distinct = cur.fetchone()[0]
                except sqlite3.OperationalError:
                    continue
                if n_rows >= FEATURE_MIN_ROWS_TO_JUDGE and n_distinct <= 1:
                    finding["detail"]["constant_columns"].append(
                        {"column": col, "n_rows": n_rows, "n_distinct": n_distinct})
            conn.close()
        except Exception as exc:
            finding["detail"]["corpus_note"] = f"corpus.db query failed: {exc}"

    if finding["detail"]["sidecar_flags"] or finding["detail"]["constant_columns"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 6: gate/registry match ────────────────────────────────────────

def check_gate_registry_match() -> dict:
    """Pure symbol-set comparison, no timing or semantic ambiguity --
    lowest blind-spot risk among these checks. Flags both directions: families
    gate-eligible but unimplemented, and families implemented but never
    referenced by any regime (structurally unselectable)."""
    finding = {"name": "gate_registry_match", "status": "PASS", "detail": {}}
    try:
        sys.path.insert(0, str(ROOT))
        from nightshift.config import REGIME_FAMILY_GATE
        from nightshift.strategies import STRATEGY_REGISTRY
    except Exception as exc:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = f"could not import registry/gate: {exc}"
        return finding

    gated_families = set()
    for regime_map in REGIME_FAMILY_GATE.values():
        gated_families |= set(regime_map.keys())
    registered_families = set(STRATEGY_REGISTRY.keys())

    gated_not_implemented = sorted(gated_families - registered_families)
    implemented_not_gated = sorted(registered_families - gated_families)
    finding["detail"]["gated_but_unimplemented"] = gated_not_implemented
    finding["detail"]["implemented_but_never_gated"] = implemented_not_gated
    if gated_not_implemented or implemented_not_gated:
        finding["status"] = "FAIL"
    return finding


# ── Check 7: predictions.jsonl row count is monotonic ──────────────────

def check_predictions_row_count_monotonic(entries: list[dict]) -> dict:
    """predictions.jsonl is append-only in practice, not just in name --
    stamp_prediction.py only ever appends; label_outcomes.py and
    void_predictions.py both rewrite the SAME parsed row list back to
    disk (grading or voiding rows in place), never dropping one. Read
    both before relying on this: neither ever produces a shorter output
    than its input. So predictions_n (publish_chain.append_entry, see
    _predictions_snapshot) should never decrease from one chain entry to
    the next -- a decrease means the file was deleted or truncated
    between those two published moments, the gap disclosed in chain
    entry 70 and previously undetectable.

    Entries published before predictions_n existed carry no such field
    ("predates" this check, same convention verify_chain.py already uses
    for code_version) and are skipped entirely -- as both a "previous"
    and a "current" value -- so comparison only ever happens between two
    entries that both actually carry it.

    See the module docstring's WHAT THIS CANNOT CATCH for what this
    specific check misses (same-count corruption)."""
    finding = {"name": "predictions_row_count_monotonic", "status": "PASS",
               "detail": {"decreases": []}}
    prev_n, prev_hash = None, None
    for e in entries:
        n = e.get("payload", {}).get("predictions_n")
        if n is None:
            continue  # predates this field, or a read_error entry -- not comparable
        if prev_n is not None and n < prev_n:
            finding["detail"]["decreases"].append({
                "from_entry_hash": prev_hash, "from_n": prev_n,
                "to_entry_hash": e.get("entry_hash"), "to_n": n,
            })
        prev_n, prev_hash = n, e.get("entry_hash")
    if finding["detail"]["decreases"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 8: documentation reference integrity ──────────────────────────

# Matches a repo-relative-looking path with >=1 '/' and a dotted
# extension, e.g. nightshift/verify_chain.py or reports/chain.jsonl.
# Deliberately requires a dotted final segment so it doesn't fire on
# bare module names (WFOEngine), dotted Python refs
# (nightshift.config.WFO_STEP_DAYS -- no '/'), or directory-only
# mentions (reports/ots/) with no filename to check.
_DOC_PATH_RE = re.compile(r'/?(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_\-]+\.[A-Za-z0-9]+')
# Matches the literal citation style `NAME=NUMBER` in backticks -- the
# only numeric-constant citation form this check recognises; see the
# module docstring's WHAT THIS CANNOT CATCH for the forms it misses.
_DOC_CONST_RE = re.compile(r'`([A-Za-z_][A-Za-z0-9_]*)=(-?\d+(?:\.\d+)?)`')
# Matches a "python3 <path>" invocation as quoted in README.md's verify
# instructions.
_DOC_VERIFY_CMD_RE = re.compile(r'^\s*python3\s+(\S+)', re.MULTILINE)

# Runtime artifacts: sidecars written by one process and read-and-deleted
# by another within the same run_and_publish.sh invocation (see
# publish_chain.py's FAILURE_SIDECAR_PATH/GRADUATION_SIDECAR_PATH and the
# ALFIE_RUN_ID-binding discipline on both). Legitimately absent most of
# the time -- a comment citing one of these is not a broken reference
# just because the file isn't on disk at audit time; the previous
# behavior (flagging nightshift/logs/last_pipeline_failure.json as
# "missing" every single night it wasn't mid-failure) was permanent
# known-noise in this check, which teaches a reader to stop trusting it
# at all. Only the exact path string is exempted, and only when its
# parent directory exists -- a real typo in the cited path (wrong
# directory) still gets flagged, same as any other missing_paths entry.
KNOWN_TRANSIENT_ARTIFACT_PATHS = {
    "nightshift/logs/last_pipeline_failure.json",
    "nightshift/logs/meta_model_graduation.json",
}


def check_doc_reference_integrity() -> dict:
    """Scoped to exactly the three places the docstring above names as
    uncovered by every other check: README.md, run_and_publish.sh, and
    launchd/*.plist. Three things, all structural, none semantic:
    (a) every path-looking token in those files resolves to a real file
    -- core/verify_chain.py moving out of nightshift/ is exactly the
    failure shape this exists to catch; (b) numeric constants cited in
    README prose as `NAME=NUMBER` match the live value in
    nightshift/config.py (or, for HOLD_DAYS specifically, in
    nightshift/stamp_prediction.py -- not every constant a reader would
    call "config" lives in config.py, and HOLD_DAYS is exactly that
    case); (c) every `python3 <path>` command quoted in README.md
    resolves, checked separately from (a) because a broken verify
    command breaks this project's central claim ("verify it yourself"),
    not just a stray reference.

    Absolute paths are only checked when they fall under this repo's own
    ROOT (the launchd plists' ProgramArguments, for instance); an
    absolute path elsewhere on the machine (/usr/bin/python3, an
    interpreter path) is out of scope for a documentation check and is
    skipped, not flagged."""
    finding = {
        "name": "doc_reference_integrity", "status": "PASS",
        "detail": {
            "missing_paths": [], "broken_verify_commands": [],
            "constant_mismatches": [],
            "known_limitation": (
                "Path extraction is one regex over free text/shell/XML, not "
                "a real markdown/shell/plist parser -- URLs and '...'-"
                "truncated example hashes are explicitly excluded, "
                "everything else matching word/word.ext is checked. "
                "Numeric-constant checking only recognises the literal "
                "`NAME=NUMBER` citation style."
            ),
        },
    }

    scan_files = [ROOT / "README.md", ROOT / "run_and_publish.sh"]
    launchd_dir = ROOT / "launchd"
    if launchd_dir.exists():
        scan_files += sorted(launchd_dir.glob("*.plist"))

    readme_text = None
    for path in scan_files:
        try:
            text = path.read_text()
        except Exception as exc:
            finding["detail"].setdefault("unreadable_files", []).append(
                {"file": str(path.name), "error": str(exc)})
            continue
        if path.name == "README.md":
            readme_text = text

            for m in _DOC_VERIFY_CMD_RE.finditer(text):
                cited = m.group(1)
                target = Path(cited) if cited.startswith("/") else ROOT / cited
                if not target.exists():
                    finding["detail"]["broken_verify_commands"].append(
                        {"file": path.name, "cited": cited})

        for m in _DOC_PATH_RE.finditer(text):
            token = m.group(0)
            if "..." in token:
                continue  # truncated/illustrative example, not a real path
            if text[max(0, m.start() - 3):m.start()] == "://":
                continue  # URL, not a repo file
            if token.startswith(str(ROOT)):
                target = Path(token)
            elif token.startswith("/"):
                continue  # absolute path outside this repo -- not in scope
            else:
                target = ROOT / token
            if not target.exists():
                if token in KNOWN_TRANSIENT_ARTIFACT_PATHS and target.parent.exists():
                    continue  # transient sidecar, absent is normal -- see KNOWN_TRANSIENT_ARTIFACT_PATHS
                finding["detail"]["missing_paths"].append(
                    {"file": path.name, "cited": token})

    try:
        sys.path.insert(0, str(ROOT))
        from nightshift.config import (WFO_MIN_TRAIN_DAYS, WFO_TEST_DAYS,
            WFO_STEP_DAYS, WFO_EMBARGO_DAYS, OPTUNA_TRIALS, MIN_OOS_SHARPE,
            OHLCV_DAYS)
        from nightshift.stamp_prediction import HOLD_DAYS
        known = {
            "WFO_MIN_TRAIN_DAYS": WFO_MIN_TRAIN_DAYS, "WFO_TEST_DAYS": WFO_TEST_DAYS,
            "WFO_STEP_DAYS": WFO_STEP_DAYS, "WFO_EMBARGO_DAYS": WFO_EMBARGO_DAYS,
            "OPTUNA_TRIALS": OPTUNA_TRIALS, "MIN_OOS_SHARPE": MIN_OOS_SHARPE,
            "OHLCV_DAYS": OHLCV_DAYS, "HOLD_DAYS": HOLD_DAYS,
        }
        if readme_text is not None:
            for m in _DOC_CONST_RE.finditer(readme_text):
                name, cited_str = m.group(1), m.group(2)
                if name not in known:
                    continue
                cited, actual = float(cited_str), float(known[name])
                if cited != actual:
                    finding["detail"]["constant_mismatches"].append(
                        {"name": name, "cited_in_readme": cited, "actual_in_code": actual})
    except Exception as exc:
        finding["detail"]["constant_check_note"] = f"could not verify constants: {exc}"

    if any(finding["detail"][k] for k in
           ("missing_paths", "broken_verify_commands", "constant_mismatches")):
        finding["status"] = "FAIL"
    return finding


# ── Check 9: test-isolation guard presence ──────────────────────────────

TEST_ISOLATION_GUARD_PATH = ROOT / "tests" / "run_isolated.py"
# Structural proxies that a real lockdown+manifest implementation would
# contain -- not proof of correctness, just proof the file hasn't been
# gutted into a no-op passthrough. The actual behavioral proof (does it
# really catch a real write) was done once by hand: temporarily
# reverting tests/test_meta_model.py's MODEL_PATH patch and confirming
# run_isolated.py failed loudly and named the offending test, then
# restoring it -- not something to re-run nightly, which is exactly why
# this check exists to confirm the machinery is still *present*.
_GUARD_REQUIRED_SNIPPETS = ("chmod", "nightshift", "reports", "core", "_manifest", "_lockdown")


def check_test_isolation_guard() -> dict:
    """Structural check that tests/run_isolated.py -- the fix for four
    confirmed instances of a test writing to a real production path
    (nightshift/meta_model.pkl, nightshift/logs/watchdog.log, both
    gitignored, so git itself never showed either happening) -- is
    actually in place and actually documented as the way to run this
    suite, not just present once in history. Three distinct ways this
    can go stale, checked separately so the finding says exactly what
    broke:
      - the guard script is missing entirely
      - the guard script exists but looks gutted (none of the
        structural markers a real chmod-lockdown + hash-manifest
        implementation would contain)
      - the documented entry point has drifted: README.md no longer
        mentions it, or something in the same narrow doc-citation scope
        doc_reference_integrity already uses (run_and_publish.sh,
        launchd/*.plist) invokes `unittest discover` directly --
        bypassing the guard in exactly the place a reader would
        actually run tests from

    Routes to the watchdog like every other audit finding now (see
    watchdog.py's check_audit_regressions()) -- a guard nobody runs is
    the fifth instance of this pattern waiting to happen, and this is
    what gives that fact somewhere to land before it does."""
    finding = {
        "name": "test_isolation_guard", "status": "PASS",
        "detail": {"missing": [], "bypassed": []},
    }
    if not TEST_ISOLATION_GUARD_PATH.exists():
        finding["detail"]["missing"].append("tests/run_isolated.py does not exist")
    else:
        try:
            text = TEST_ISOLATION_GUARD_PATH.read_text()
            missing_markers = [s for s in _GUARD_REQUIRED_SNIPPETS if s not in text]
            if missing_markers:
                finding["detail"]["missing"].append(
                    f"tests/run_isolated.py exists but is missing expected "
                    f"markers {missing_markers} -- may have been gutted")
        except Exception as exc:
            finding["detail"]["missing"].append(
                f"could not read tests/run_isolated.py: {exc}")

    readme_path = ROOT / "README.md"
    if readme_path.exists():
        try:
            readme_text = readme_path.read_text()
            if "tests/run_isolated.py" not in readme_text:
                finding["detail"]["bypassed"].append(
                    "README.md no longer documents tests/run_isolated.py "
                    "as the test entry point")
        except Exception as exc:
            finding["detail"]["bypassed"].append(f"could not read README.md: {exc}")
    else:
        finding["detail"]["bypassed"].append("README.md not found -- cannot confirm it's documented")

    for path in [ROOT / "run_and_publish.sh"] + sorted((ROOT / "launchd").glob("*.plist")):
        try:
            text = path.read_text()
        except Exception:
            continue
        if "unittest" in text and "discover" in text and "run_isolated.py" not in text:
            finding["detail"]["bypassed"].append(
                f"{path.name} invokes unittest discover directly, bypassing the guard")

    if finding["detail"]["missing"] or finding["detail"]["bypassed"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 10: system timezone drift ─────────────────────────────────────

# Gitignored, like the OTS confirmed-index -- a performance/detection
# hint, never a source of truth. Rebuildable if lost: a missing baseline
# just re-anchors silently on the next run rather than false-alarming,
# the same standard that index is held to.
TIMEZONE_BASELINE_PATH = NIGHTSHIFT_DIR / "logs" / ".last_known_timezone"


def _current_system_timezone() -> str | None:
    """This machine's real current local timezone, read from where it
    actually lives (/etc/localtime's symlink target), not from a
    shell's TZ env var or anything Python's own tzset() might have
    cached at import time -- this is literally how the IST -> Asia/
    Bangkok move (disclosed 2026-10-18) was confirmed by hand during
    that investigation. None if undeterminable (not macOS, unreadable,
    not a symlink) -- the caller must treat that as "can't tell," not
    as "no timezone configured."
    """
    try:
        target = Path("/etc/localtime").resolve()
        parts = target.parts
        if "zoneinfo" in parts:
            idx = parts.index("zoneinfo")
            return "/".join(parts[idx + 1:])
        return str(target)
    except Exception:
        return None


def check_system_timezone() -> dict:
    """Flags a change in this machine's local timezone since the last
    time this check ran. A silent tz drift is otherwise invisible until
    something schedule- or local-time-dependent (launchd's
    StartCalendarInterval, cycle.py's date.today()-based cycle_id/
    deployment_date) starts behaving strangely -- which is exactly what
    happened: the IST -> Asia/Bangkok move went unnoticed for days and
    took a multi-day forensic investigation (watchdog firing hours
    "late," relative to a schedule that had quietly stopped meaning what
    it used to) before anyone connected it to the tz change at all. This
    check exists so that connection is immediate and automatic the next
    time, not something a reader has to rediscover by hand."""
    finding = {
        "name": "system_timezone", "status": "PASS",
        "detail": {"changed": []},
    }
    current = _current_system_timezone()
    if current is None:
        finding["detail"]["note"] = (
            "could not determine system timezone (not macOS, or "
            "/etc/localtime unreadable)"
        )
        return finding
    try:
        if TIMEZONE_BASELINE_PATH.exists():
            previous = TIMEZONE_BASELINE_PATH.read_text().strip()
            if previous and previous != current:
                finding["detail"]["changed"].append({"from": previous, "to": current})
        TIMEZONE_BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
        TIMEZONE_BASELINE_PATH.write_text(current)
    except Exception as exc:
        finding["detail"]["note"] = f"could not read/write timezone baseline: {exc}"
        return finding

    if finding["detail"]["changed"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 11: stamped strategy_version ──────────────────────────────────

PREDICTIONS_PATH = ROOT / "reports" / "predictions.jsonl"
# data key of the METHODOLOGY_CHANGE introducing stamp-time attribution.
# Keep in sync with core/verify_chain.py's ATTRIBUTION_MARKER_KEY.
ATTRIBUTION_MARKER_KEY = "stamp_time_attribution"


def _brief_strategy_versions(entries: list[dict]) -> tuple[dict, dict]:
    """cycle_date -> set of strategy_version values on that night's
    NIGHTLY_BRIEF entries, and cycle_date -> index of the first such
    entry. brief_YYYYMMDD.txt is named from the same in-process date
    stamp_prediction.py writes as cycle_date."""
    versions, first_idx = {}, {}
    for i, e in enumerate(entries):
        p = e.get("payload", {})
        if p.get("type") != "NIGHTLY_BRIEF":
            continue
        m = re.search(r"(\d{4})(\d{2})(\d{2})", p.get("brief_file", ""))
        if not m:
            continue
        d = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        versions.setdefault(d, set()).add(p.get("strategy_version"))
        first_idx.setdefault(d, i)
    return versions, first_idx


def check_stamped_strategy_version(entries: list[dict]) -> dict:
    """Every predictions.jsonl row stamped on or after the cutoff must
    carry strategy_version, and it must equal that night's NIGHTLY_BRIEF
    strategy_version. That brief is chained by the same run minutes
    after stamping, by a different process computing the same hash
    independently -- the two can only disagree if the stamp path stopped
    writing the field, wrote the wrong value, or the frozen surface moved
    mid-run. Built after grading-time misattribution sat in every
    per-freeze slice for six weeks with nothing to catch it.

    Cutoff, derived, not hardcoded: a row is subject if it carries the
    field, or if its night's first NIGHTLY_BRIEF was chained after the
    ATTRIBUTION_MARKER_KEY METHODOLOGY_CHANGE (which catches the stamp
    path silently dropping the field altogether -- a first-row-carrying
    cutoff alone would SKIP forever in that case). A subject row whose
    night has no NIGHTLY_BRIEF to compare against is its own finding:
    the claim is unverifiable, not passed. Runs before the night's own
    cycle in run_and_publish.sh, so tonight's rows are never judged
    against a brief not yet chained."""
    finding = {
        "name": "stamped_strategy_version", "status": "PASS",
        "detail": {"missing_after_cutoff": [], "version_mismatches": [],
                   "no_brief_for_night": []},
    }
    if not PREDICTIONS_PATH.exists():
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "no predictions file"
        return finding
    rows = [json.loads(l) for l in PREDICTIONS_PATH.read_text().splitlines() if l.strip()]
    marker_idx = next(
        (i for i, e in enumerate(entries)
         if e.get("payload", {}).get("type") == "METHODOLOGY_CHANGE"
         and ATTRIBUTION_MARKER_KEY in (e.get("payload", {}).get("data") or {})),
        None)
    versions, first_idx = _brief_strategy_versions(entries)
    finding["detail"]["marker_index"] = marker_idx

    for r in rows:
        d = r.get("cycle_date")
        has_field = "strategy_version" in r
        after_marker = (marker_idx is not None and d in first_idx
                        and first_idx[d] > marker_idx)
        if not has_field and not after_marker:
            continue  # stamped before the field existed -- exempt, not inferred
        pid = r.get("prediction_id")
        if not has_field:
            finding["detail"]["missing_after_cutoff"].append(pid)
            continue
        if d not in versions:
            finding["detail"]["no_brief_for_night"].append(pid)
            continue
        if versions[d] != {r["strategy_version"]}:
            finding["detail"]["version_mismatches"].append({
                "prediction_id": pid, "row": r["strategy_version"],
                "brief": sorted(str(v) for v in versions[d]),
            })

    if marker_idx is None and not any("strategy_version" in r for r in rows):
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = (
            "no row carries strategy_version and the introducing "
            "METHODOLOGY_CHANGE is not on the chain yet")
        return finding
    d = finding["detail"]
    if d["missing_after_cutoff"] or d["version_mismatches"] or d["no_brief_for_night"]:
        finding["status"] = "FAIL"
    return finding


# ── Check 12: published ranking order ───────────────────────────────────

# data key of the METHODOLOGY_CHANGE that fixed the rank()/cycle.py
# pairing bug and added scored=<config_id> to every META line.
RANKING_MARKER_KEY = "ranking_pairing_fix"

_BRIEF_CFG_RE = re.compile(r"^\s*\[(\d+)\]\s+(\S+)\s*$")
_BRIEF_GT_RE = re.compile(r"^\s*GT=(-?[\d.]+)")
_BRIEF_META_RE = re.compile(
    r"^\s*(?:META|RANK)\s+(?P<body>.*?)(?:\s+scored=(?P<scored>\S+))?\s*$")
_META_SCORE_RE = re.compile(r"(?:GT-Score=|rank=)(-?[\d.]+)")


def brief_ranking_findings(text: str) -> dict:
    """Parses a brief's TOP CONFIGURATIONS block and returns findings:
    `identity` -- a META line scoring a config other than the one it
    sits beside (scored=<id> differs, or a [FALLBACK] GT-Score differs
    from that config's own GT=); `order` -- printed scores not
    non-increasing from [1] down (the published order must be the one
    the published scores imply); `unlabelled` -- META lines without
    scored=<id>. Rounded printed values preserve order, so comparing
    them is exact enough for a non-increasing check."""
    blocks, cur = [], None
    section = text.split("── TOP CONFIGURATIONS", 1)[-1].split("\n", 1)[-1]
    section = re.split(r"^\s*──", section, maxsplit=1, flags=re.MULTILINE)[0]
    for line in section.splitlines():
        m = _BRIEF_CFG_RE.match(line)
        if m:
            cur = {"pos": int(m.group(1)), "config_id": m.group(2)}
            blocks.append(cur)
            continue
        if cur is None:
            continue
        m = _BRIEF_GT_RE.match(line)
        if m:
            cur["gt"] = m.group(1)
            continue
        m = _BRIEF_META_RE.match(line)
        if m:
            body = m.group("body")
            s = _META_SCORE_RE.search(body)
            cur["score"] = s.group(1) if s else None
            # GT-Score lines (pre-fix [FALLBACK], and every published RANK
            # line since the shadow split) must carry that config's own GT.
            cur["fallback"] = "GT-Score=" in body
            cur["scored"] = m.group("scored")
    out = {"identity": [], "order": [], "unlabelled": [], "n_configs": len(blocks)}
    for b in blocks:
        if b.get("scored") is None:
            out["unlabelled"].append(b["pos"])
        elif b["scored"] != b["config_id"]:
            out["identity"].append({"pos": b["pos"], "config_id": b["config_id"],
                                    "scored": b["scored"]})
            continue
        if b.get("fallback") and b.get("score") is not None and b.get("gt") != b["score"]:
            out["identity"].append({"pos": b["pos"], "config_id": b["config_id"],
                                    "gt": b.get("gt"), "meta_gt_score": b["score"]})
    scores = [float(b["score"]) for b in blocks if b.get("score") is not None]
    for k in range(1, len(scores)):
        if scores[k] > scores[k - 1]:
            out["order"].append({"pos": k + 1, "score": scores[k], "above": scores[k - 1]})
    return out


def check_published_ranking_order(entries: list[dict]) -> dict:
    """Every NIGHTLY_BRIEF chained after the RANKING_MARKER_KEY
    METHODOLOGY_CHANGE must list its configs in the order its own
    printed scores imply, and every META line must score the config it
    sits beside (scored=<config_id>). The brief is read from
    nightshift/briefs/ and checked against the chained brief_sha256
    first, so what's audited is what was published. Briefs before the
    marker were produced with the pairing bug (cycle.py reordered by
    position into an already-sorted list -- the identity) and are not
    findings here; they stand as published."""
    finding = {"name": "published_ranking_order", "status": "PASS",
               "detail": {"ranking_identity_mismatches": [],
                          "ranking_order_violations": [],
                          "meta_lines_unlabelled": [], "briefs_unverifiable": []}}
    marker_idx = next(
        (i for i, e in enumerate(entries)
         if e.get("payload", {}).get("type") == "METHODOLOGY_CHANGE"
         and RANKING_MARKER_KEY in (e.get("payload", {}).get("data") or {})),
        None)
    finding["detail"]["marker_index"] = marker_idx
    if marker_idx is None:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "ranking fix METHODOLOGY_CHANGE not on the chain yet"
        return finding
    d = finding["detail"]
    for e in entries[marker_idx + 1:]:
        p = e.get("payload", {})
        if p.get("type") != "NIGHTLY_BRIEF":
            continue
        name = p.get("brief_file", "")
        path = BRIEF_DIR / name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            d["briefs_unverifiable"].append({"brief": name, "reason": str(exc)})
            continue
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != p.get("brief_sha256"):
            d["briefs_unverifiable"].append({"brief": name, "reason": "sha256 differs from chain"})
            continue
        f = brief_ranking_findings(text)
        d["ranking_identity_mismatches"] += [{"brief": name, **x} for x in f["identity"]]
        d["ranking_order_violations"] += [{"brief": name, **x} for x in f["order"]]
        d["meta_lines_unlabelled"] += [{"brief": name, "pos": x} for x in f["unlabelled"]]
    if any(d[k] for k in ("ranking_identity_mismatches", "ranking_order_violations",
                          "meta_lines_unlabelled", "briefs_unverifiable")):
        finding["status"] = "FAIL"
    return finding


# ── Check 13: run instant and input window ──────────────────────────────

# data key of the METHODOLOGY_CHANGE that added payload["run"] and
# payload["input_window"] to NIGHTLY_BRIEF and the run-instant preflight.
INPUT_WINDOW_MARKER_KEY = "input_window_recording"
# Keep in sync with run_nightshift.py's MIN_SECONDS_AFTER_UTC_CLOSE.
MIN_SECONDS_AFTER_UTC_CLOSE = 30


def check_run_instant_and_input_window(entries: list[dict]) -> dict:
    """Every NIGHTLY_BRIEF chained after the INPUT_WINDOW_MARKER_KEY
    METHODOLOGY_CHANGE must show, from its own payload: the run started
    at least MIN_SECONDS_AFTER_UTC_CLOSE past the UTC daily close; the
    UTC date at start is the brief's date; and every asset's archived
    last closed bar is the brief's date minus one. The expected bar date
    is recomputed here from brief_file, not read from input_window's own
    matches flag. run_nightshift.py's preflight refuses a run that would
    fail the first two; this is the after-the-fact backstop, and the only
    check on the third (a stale archive). Briefs before the marker carry
    neither field and are not findings."""
    from datetime import date, timedelta
    from nightshift.config import ASSETS
    finding = {"name": "run_instant_and_input_window", "status": "PASS",
               "detail": {"missing_run_record": [], "missing_input_window": [],
                          "margin_violations": [], "utc_date_mismatches": [],
                          "window_mismatches": []}}
    marker_idx = next(
        (i for i, e in enumerate(entries)
         if e.get("payload", {}).get("type") == "METHODOLOGY_CHANGE"
         and INPUT_WINDOW_MARKER_KEY in (e.get("payload", {}).get("data") or {})),
        None)
    finding["detail"]["marker_index"] = marker_idx
    if marker_idx is None:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "input-window METHODOLOGY_CHANGE not on the chain yet"
        return finding
    d = finding["detail"]
    checked = 0
    for e in entries[marker_idx + 1:]:
        p = e.get("payload", {})
        if p.get("type") != "NIGHTLY_BRIEF":
            continue
        name = p.get("brief_file", "")
        m = re.search(r"(\d{4})(\d{2})(\d{2})", name)
        if not m:
            continue
        checked += 1
        night = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        expected = (night - timedelta(days=1)).isoformat()
        run = p.get("run")
        if not isinstance(run, dict):
            d["missing_run_record"].append(name)
        else:
            margin = run.get("seconds_after_utc_close")
            if not isinstance(margin, (int, float)) or margin < MIN_SECONDS_AFTER_UTC_CLOSE:
                d["margin_violations"].append({"brief": name, "seconds_after_utc_close": margin})
            if run.get("utc_date_at_start") != night.isoformat():
                d["utc_date_mismatches"].append({"brief": name,
                                                 "utc_date_at_start": run.get("utc_date_at_start")})
        window = p.get("input_window")
        if not isinstance(window, dict):
            d["missing_input_window"].append(name)
            continue
        assets = window.get("assets") or {}
        for a in ASSETS:
            last = (assets.get(a) or {}).get("last_closed_bar")
            if last != expected:
                d["window_mismatches"].append({"brief": name, "asset": a,
                                               "last_closed_bar": last, "expected": expected})
    d["briefs_checked"] = checked
    if any(d[k] for k in ("missing_run_record", "missing_input_window", "margin_violations",
                          "utc_date_mismatches", "window_mismatches")):
        finding["status"] = "FAIL"
    return finding


# ── Check 14: launchd schedule agreement ────────────────────────────────

# The repo's launchd/ is the source; ~/Library/LaunchAgents/ holds the
# installed copies macOS loads at login; launchctl holds what is loaded
# now. Until 2026-10-28 the jobs had been bootstrapped by hand from the
# repo while LaunchAgents still held July copies under the same Labels
# (05:30/05:50/06:10, watchdog 06:30) -- a reboot would have silently
# reverted the schedule.
LAUNCHD_REPO_DIR = ROOT / "launchd"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
_LAUNCHD_LABEL_PREFIX = "com.alfie."


def _calendar_intervals(value) -> list:
    """StartCalendarInterval (a dict or a list of dicts) as a sorted list
    of sorted (key, value) tuples, so order in the plist doesn't matter."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return sorted(tuple(sorted((str(k), int(v)) for k, v in d.items())) for d in items)


def _loaded_calendar_intervals(label: str) -> list | None:
    """Calendar intervals of the job launchd has loaded under label, read
    from `launchctl print gui/<uid>/<label>`. None if not loaded or
    launchctl is unavailable."""
    import os
    try:
        out = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                             capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    blocks = re.findall(
        r"stream = com\.apple\.launchd\.calendarinterval.*?descriptor = \{(.*?)\}",
        out.stdout, flags=re.S)
    return _calendar_intervals(
        [{k: int(v) for k, v in re.findall(r'"(\w+)" => (\d+)', b)} for b in blocks])


def check_launchd_schedule() -> dict:
    """For every job plist in the repo's launchd/: the copy installed in
    ~/Library/LaunchAgents/ and the job launchd has loaded must carry the
    same StartCalendarInterval as the repo, and the installed copy must
    otherwise equal the repo's. Also flags any other com.alfie.* file in
    LaunchAgents (a leftover .bak, a renamed job). FAIL carries the diff.
    SKIP off macOS. Same shape as check_system_timezone: a schedule that
    quietly stopped meaning what the repo says is otherwise found only
    after a night goes missing."""
    import plistlib
    finding = {"name": "launchd_schedule", "status": "PASS",
               "detail": {"schedule_divergences": [], "installed_copy_differs": [],
                          "not_installed": [], "not_loaded": [], "unexpected_files": []}}
    if not LAUNCH_AGENTS_DIR.is_dir() or shutil.which("launchctl") is None:
        finding["status"] = "SKIP"
        finding["detail"]["reason"] = "no ~/Library/LaunchAgents or launchctl (not macOS)"
        return finding
    d = finding["detail"]
    repo_files = sorted(LAUNCHD_REPO_DIR.glob("*.plist"))
    for repo_path in repo_files:
        repo = plistlib.loads(repo_path.read_bytes())
        label = repo.get("Label", repo_path.stem)
        want = _calendar_intervals(repo.get("StartCalendarInterval"))
        row = {"label": label, "repo": want}
        installed_path = LAUNCH_AGENTS_DIR / repo_path.name
        if not installed_path.exists():
            d["not_installed"].append(label)
            installed = None
        else:
            installed = plistlib.loads(installed_path.read_bytes())
            row["installed"] = _calendar_intervals(installed.get("StartCalendarInterval"))
            differing = sorted(k for k in set(repo) | set(installed)
                               if k != "StartCalendarInterval" and repo.get(k) != installed.get(k))
            if differing:
                d["installed_copy_differs"].append({"label": label, "keys": differing})
        loaded = _loaded_calendar_intervals(label)
        if loaded is None:
            d["not_loaded"].append(label)
        else:
            row["loaded"] = loaded
        if any(row.get(k, want) != want for k in ("installed", "loaded")):
            d["schedule_divergences"].append(row)
    repo_names = {p.name for p in repo_files}
    d["unexpected_files"] = sorted(
        p.name for p in LAUNCH_AGENTS_DIR.glob(_LAUNCHD_LABEL_PREFIX + "*")
        if p.name not in repo_names)
    if any(d[k] for k in ("schedule_divergences", "installed_copy_differs",
                          "not_installed", "not_loaded", "unexpected_files")):
        finding["status"] = "FAIL"
    return finding


# ── main ──────────────────────────────────────────────────────────────

def main() -> int:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    report_path = AUDIT_DIR / f"audit_{today}.json"

    try:
        if report_path.exists():
            log(f"audit already ran today ({report_path.name}) -- skipping")
            return 0

        entries = _load_chain()
        checks = [
            _run_check(check_calendar_coverage, entries),
            _run_check(check_code_version_presence, entries),
            _run_check(check_ots_proof_coverage, entries),
            _run_check(check_dead_code),
            _run_check(check_feature_cols_populated),
            _run_check(check_gate_registry_match),
            _run_check(check_predictions_row_count_monotonic, entries),
            _run_check(check_doc_reference_integrity),
            _run_check(check_test_isolation_guard),
            _run_check(check_system_timezone),
            _run_check(check_stamped_strategy_version, entries),
            _run_check(check_published_ranking_order, entries),
            _run_check(check_run_instant_and_input_window, entries),
            _run_check(check_launchd_schedule),
        ]

        overall = "FAIL" if any(c["status"] in ("FAIL", "ERROR") for c in checks) else "PASS"
        report = {
            "date_utc": today,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "overall_status": overall,
            "checks": checks,
            "known_limitations": (
                "A passing audit means 'no known regression shape reappeared,' "
                "not 'the pipeline is correct.' See module docstring: this "
                "checklist cannot see the WFO look-ahead class of bug "
                "(reachability != correctness), mislabeled-but-varying "
                "features (populated != meaningful), stub implementations "
                "(symbol existence != behavior), or anything outside "
                "nightshift/."
            ),
        }

        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        report_text = json.dumps(report, sort_keys=True, indent=2, default=str)
        report_path.write_text(report_text)
        report_sha256 = hashlib.sha256(report_text.encode()).hexdigest()

        summary = {c["name"]: {"status": c["status"],
                                "finding_count": _finding_count(c)} for c in checks}

        # Headline number, not buried in a per-check detail{} a reader has to
        # know to open: how many post-anchoring-start chain entries have no
        # .ots proof right now, full stop. This is what would have surfaced
        # the 08-31/09-01 stamping gap on night one instead of night three --
        # anchor_ots.log recorded the same failures, but nobody reads it.
        ots_check = next(c for c in checks if c["name"] == "ots_proof_coverage")
        unanchored = ots_check["detail"].get("no_proof_count", 0)

        try:
            sys.path.insert(0, str(ROOT))
            from nightshift.publish_chain import append_entry
            entry = append_entry({
                "type": "AUDIT_RESULT",
                "status": overall,
                "checks": summary,
                "entries_without_ots_proof": unanchored,
                "report_file": report_path.name,
                "report_sha256": report_sha256,
            })
            log(f"chained AUDIT_RESULT ({overall}): {entry['entry_hash'][:16]}…")
        except Exception as exc:
            log(f"could not chain AUDIT_RESULT (report still written to disk): {exc}\n"
                f"{traceback.format_exc()}")

        print(f"self_audit: {overall} -- {report_path}")
        print(f"self_audit: {unanchored} entry(s) since {OTS_ANCHORING_START} "
              f"have no .ots proof")
        return 0

    except Exception as exc:
        log(f"self_audit crashed entirely: {exc}\n{traceback.format_exc()}")
        print(f"self_audit: CRASHED ({exc}) -- see {LOG_PATH}", file=sys.stderr)
        return 0  # never block the nightly cycle -- smoke detector, not sprinkler


# Only these detail keys hold actual findings. Counting every list in
# detail{} is wrong -- metadata like calendar_coverage's two-element
# "range" would inflate a clean PASS to "finding_count: 2", which is
# exactly the kind of number that quietly erodes trust in a record.
# A key not listed here contributes zero to the count, by design.
FINDING_KEYS = {
    "gap_dates",
    "missing_after_cutoff", "unexpected_before_cutoff",
    "orphan_hash_no_ots", "pending_past_grace", "missing_entirely",
    "flagged", "parse_errors", "suppression_table_issues",
    "sidecar_flags", "constant_columns",
    "gated_but_unimplemented", "implemented_but_never_gated",
    "decreases",
    "missing_paths", "broken_verify_commands", "constant_mismatches",
    "missing", "bypassed", "changed",
    "version_mismatches", "no_brief_for_night",
    "ranking_identity_mismatches", "ranking_order_violations",
    "meta_lines_unlabelled", "briefs_unverifiable",
    "missing_run_record", "missing_input_window", "margin_violations",
    "utc_date_mismatches", "window_mismatches",
    "schedule_divergences", "installed_copy_differs", "not_installed",
    "not_loaded", "unexpected_files",
}


def _finding_count(check: dict) -> int:
    detail = check.get("detail", {})
    return sum(len(v) for k, v in detail.items()
               if k in FINDING_KEYS and isinstance(v, list))


if __name__ == "__main__":
    sys.exit(main())
