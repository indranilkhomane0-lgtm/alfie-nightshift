#!/usr/bin/env python3
"""
Tests for the meta-model approval gate (chain entries 552/553):

  - a retrain writes a CANDIDATE and never a live model; a candidate
    never ranks without approval;
  - a missing or bad approval falls back (no shadow ranking, GT-Score);
  - nightshift/approve_model.py refuses a hash that doesn't match, a
    non-terminal stdin, an unchained or tampered candidate, a run lock;
  - publish_chain.py --candidates chains each valid candidate once;
  - the watchdog pings once per pending candidate;
  - nothing in the pipeline can approve;
  - core/verify_chain.py reports candidates, approvals and, per night,
    which model ranked in shadow.

Every path the gate reads or writes is patched to a tmpdir. Run via
tests/run_isolated.py, or directly:

    python3 tests/test_approval_gate.py
"""
import ast
import json
import contextlib
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
# core/ on the path, nightshift/ NOT: `import verify_chain` must find
# core/verify_chain.py, never the nightshift/ shim (which runs the
# verifier and exits on import).
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "tests"))

try:
    import numpy  # noqa: F401
    import pandas  # noqa: F401
    import sklearn  # noqa: F401
    from nightshift import db as nsdb
    from nightshift import meta_model as mm
    from nightshift import publish_chain
    from nightshift import approve_model
    from nightshift import cycle
    from test_meta_model import _row
    HAVE_DEPS = True
except ImportError:
    HAVE_DEPS = False

from nightshift import watchdog  # noqa: E402  (stdlib only)
import verify_chain  # noqa: E402  (stdlib only)


class _TTY:
    def __init__(self, tty=True):
        self._tty = tty

    def isatty(self):
        return self._tty


def _chain_lines(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


@unittest.skipUnless(HAVE_DEPS, "pandas/numpy/sklearn not importable")
class _GateFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self.root = Path(self._tmp.name)
        self.chain = root / "chain.jsonl"
        self.pred_path = root / "predictions.jsonl"
        self.pred_path.write_text("")
        self.cand_dir = root / "candidates"
        self.appr_dir = root / "approvals"
        self._patches = [
            mock.patch.object(nsdb, "DB_PATH", root / "corpus.db"),
            mock.patch.object(nsdb, "PREDICTIONS_PATH", self.pred_path),
            mock.patch.object(mm, "CANDIDATES_DIR", self.cand_dir),
            mock.patch.object(mm, "APPROVALS_DIR", self.appr_dir),
            mock.patch.object(mm, "CHAIN_PATH", self.chain),
            mock.patch.object(publish_chain, "CHAIN_PATH", self.chain),
            mock.patch.object(publish_chain, "_stamp_at_publish_time",
                              lambda h: False),
            mock.patch.object(approve_model, "RUN_LOCK_PATH", root / ".run.lock"),
        ]
        for p in self._patches:
            p.start()
        nsdb.init_db()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _seed(self, n_dates):
        preds = []
        for i in range(n_dates):
            cfg, pred = _row(i, "WIN" if i % 2 == 0 else "LOSS")
            nsdb.insert_config_entry(20260101 + i, cfg)
            preds.append(pred)
        self.pred_path.write_text("".join(json.dumps(p) + "\n" for p in preds))

    def _candidate(self, n_dates=30, chain_it=True):
        self._seed(n_dates)
        h = mm.MetaModel().train(cycle_id=1)
        self.assertTrue(mm.is_model_hash(h))
        if chain_it:
            publish_chain.publish_candidates()
        return h

    def _approve(self, h, typed=None):
        prompts = []

        def fake_input(prompt):
            prompts.append(prompt)
            return h if typed is None else typed

        rc = approve_model.main([h], stdin=_TTY(True), input_fn=fake_input)
        return rc, prompts

    def _loaded(self):
        meta = mm.MetaModel()
        return meta, meta.load()


class CandidateNeverLiveTest(_GateFixture):

    def test_retrain_writes_a_candidate_only(self):
        h = self._candidate(chain_it=False)
        self.assertEqual(sorted(p.name for p in (self.cand_dir / h).iterdir()),
                         ["manifest.json", "meta.json", "model.pkl"])
        self.assertFalse(self.appr_dir.exists())

    def test_candidate_without_approval_never_ranks(self):
        self._candidate()  # chained as MODEL_CANDIDATE, not approved
        meta, ok = self._loaded()
        self.assertFalse(ok)
        self.assertFalse(meta._trained)
        published, shadow = cycle._published_and_shadow(
            meta, [{"config_id": "a"}, {"config_id": "b"}], 0, [1.0, 2.0])
        self.assertIsNone(shadow, "no shadow ranking without an approved model")
        self.assertEqual([r.index for r in published], [1, 0])
        ranked = meta.rank([{"config_id": "a"}], 0, [0.42])
        self.assertFalse(ranked[0].score.model_active)

    def test_training_never_activates_the_in_memory_model(self):
        self._seed(30)
        meta = mm.MetaModel()
        meta.train()
        self.assertFalse(meta._trained)
        self.assertIsNone(meta._model_hash)

    def test_retrain_does_not_replace_the_approved_model(self):
        h1 = self._candidate(30)
        self.assertEqual(self._approve(h1)[0], 0)
        meta, ok = self._loaded()
        self.assertTrue(ok)
        self.assertEqual(meta._model_hash, h1)
        # More data, a retrain: a new candidate, and the model in use stays h1.
        self._seed(40)
        h2 = meta.train(cycle_id=2)
        self.assertNotEqual(h1, h2)
        self.assertEqual(meta._model_hash, h1)
        publish_chain.publish_candidates()
        meta2, ok2 = self._loaded()
        self.assertTrue(ok2)
        self.assertEqual(meta2._model_hash, h1, "an unapproved retrain never becomes live")


class BadApprovalFallsBackTest(_GateFixture):

    def setUp(self):
        super().setUp()
        self.h = self._candidate()
        rc, _ = self._approve(self.h)
        self.assertEqual(rc, 0)
        self.appr = self.appr_dir / f"{self.h}.approved"

    def test_valid_approval_loads_the_model(self):
        meta, ok = self._loaded()
        self.assertTrue(ok)
        self.assertEqual(meta._model_hash, self.h)
        _, shadow = cycle._published_and_shadow(meta, [{"config_id": "a"}], 0, [1.0])
        self.assertIsNotNone(shadow)
        self.assertEqual(cycle._model_info(meta)["hash"], self.h)

    def test_missing_approval_file_falls_back(self):
        self.appr.unlink()
        self.assertFalse(self._loaded()[1])

    def test_unparseable_approval_file_falls_back(self):
        self.appr.write_text("approved, trust me")
        self.assertFalse(self._loaded()[1])

    def test_approval_file_naming_another_hash_falls_back(self):
        rec = json.loads(self.appr.read_text())
        rec["hash"] = "0" * 64
        self.appr.write_text(json.dumps(rec))
        self.assertFalse(self._loaded()[1])

    def test_tampered_candidate_falls_back(self):
        pkl = self.cand_dir / self.h / "model.pkl"
        pkl.write_bytes(pkl.read_bytes() + b"x")
        self.assertFalse(self._loaded()[1])

    def test_load_unpickles_the_bytes_it_verified(self):
        """model.pkl swapped after approved_model_hash() verified it: load()
        checks the bytes it actually reads, so it refuses."""
        pkl = self.cand_dir / self.h / "model.pkl"
        real = mm.approved_model_hash

        def verify_then_swap(*a, **k):
            h = real(*a, **k)
            pkl.write_bytes(pkl.read_bytes() + b"x")
            return h

        with mock.patch.object(mm, "approved_model_hash", side_effect=verify_then_swap):
            meta, ok = self._loaded()
        self.assertFalse(ok)
        self.assertIsNone(meta._model_hash)

    def test_hand_made_approval_file_without_chain_entry_falls_back(self):
        h2 = self._candidate(40)
        (self.appr_dir / f"{h2}.approved").write_text(json.dumps({"hash": h2}))
        meta, ok = self._loaded()
        # the latest MODEL_APPROVED is still self.h; h2 has no chain entry
        self.assertEqual(meta._model_hash, self.h)
        self.assertFalse(mm.approval_is_valid(h2))

    def test_broken_latest_approval_does_not_fall_back_to_an_older_one(self):
        h2 = self._candidate(40)
        self.assertEqual(self._approve(h2)[0], 0)
        self.assertEqual(self._loaded()[0]._model_hash, h2)
        (self.appr_dir / f"{h2}.approved").unlink()
        meta, ok = self._loaded()
        self.assertFalse(ok, "a broken newest approval means fallback, not the older model")
        self.assertIsNone(meta._model_hash)


class ApproveModelRefusesTest(_GateFixture):

    def setUp(self):
        super().setUp()
        self.h = self._candidate()

    def _assert_nothing_written(self, before):
        self.assertEqual(_chain_lines(self.chain), before)
        self.assertFalse((self.appr_dir / f"{self.h}.approved").exists())

    def test_mismatched_hash_is_refused(self):
        before = _chain_lines(self.chain)
        rc, prompts = self._approve(self.h, typed=self.h[:-1] + ("0" if self.h[-1] != "0" else "1"))
        self.assertEqual(rc, 1)
        self.assertEqual(len(prompts), 1)
        self._assert_nothing_written(before)
        self.assertFalse(self._loaded()[1])

    def test_short_prefix_is_refused(self):
        before = _chain_lines(self.chain)
        self.assertEqual(self._approve(self.h, typed=self.h[:12])[0], 1)
        self._assert_nothing_written(before)

    def test_non_terminal_stdin_is_refused_before_prompting(self):
        before = _chain_lines(self.chain)
        asked = []
        rc = approve_model.main([self.h], stdin=_TTY(False),
                                input_fn=lambda p: asked.append(p) or self.h)
        self.assertEqual(rc, 1)
        self.assertEqual(asked, [], "must refuse before asking anything")
        self._assert_nothing_written(before)

    def test_run_lock_is_refused(self):
        (self.root / ".run.lock").mkdir()
        before = _chain_lines(self.chain)
        self.assertEqual(self._approve(self.h)[0], 1)
        self._assert_nothing_written(before)

    def test_unchained_candidate_is_refused(self):
        self._seed(40)
        h2 = mm.MetaModel().train()
        before = _chain_lines(self.chain)
        self.assertEqual(self._approve(h2)[0], 1)
        self.assertEqual(_chain_lines(self.chain), before)
        self.assertFalse((self.appr_dir / f"{h2}.approved").exists())

    def test_tampered_candidate_is_refused(self):
        meta_path = self.cand_dir / self.h / "manifest.json"
        meta_path.write_text(meta_path.read_text() + " ")
        before = _chain_lines(self.chain)
        self.assertEqual(self._approve(self.h)[0], 1)
        self._assert_nothing_written(before)

    def test_matching_hash_writes_file_and_chains_model_approved(self):
        before = _chain_lines(self.chain)
        self.assertEqual(self._approve(self.h)[0], 0)
        after = _chain_lines(self.chain)
        self.assertEqual(len(after), len(before) + 1)
        p = after[-1]["payload"]
        self.assertEqual(p["type"], "MODEL_APPROVED")
        self.assertEqual(p["data"]["hash"], self.h)
        self.assertIn("shadow", p["data"]["scope"])
        self.assertTrue((self.appr_dir / f"{self.h}.approved").exists())
        # approving the current one again is refused
        self.assertEqual(self._approve(self.h)[0], 1)

    def test_failed_chain_write_removes_the_approval_file(self):
        before = _chain_lines(self.chain)
        err = io.StringIO()
        with mock.patch.object(publish_chain, "append_entry",
                               side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self._approve(self.h)[0], 1)
        self._assert_nothing_written(before)
        self.assertIn("No MODEL_APPROVED entry", err.getvalue())
        self.assertIn(f"{len(before)} entries before, {len(before)} now", err.getvalue())

    def test_entry_written_then_error_keeps_the_file_and_says_so(self):
        """append_entry() wrote the line, then raised (e.g. while stamping).
        The chain is re-read: the entry is there, so the approval file is
        kept and file and chain agree -- and the model loads."""
        real = publish_chain.append_entry

        def write_then_fail(payload):
            real(payload)
            raise OSError("stamp failed after write")

        before = _chain_lines(self.chain)
        err = io.StringIO()
        with mock.patch.object(publish_chain, "append_entry",
                               side_effect=write_then_fail), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self._approve(self.h)[0], 1)
        after = _chain_lines(self.chain)
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[-1]["payload"]["type"], "MODEL_APPROVED")
        self.assertIn(f"WAS written (entry {len(after)})", err.getvalue())
        self.assertTrue((self.appr_dir / f"{self.h}.approved").exists())
        self.assertEqual(self._loaded()[0]._model_hash, self.h)


class PublishCandidatesTest(_GateFixture):

    def test_chains_each_candidate_once_with_the_required_fields(self):
        h = self._candidate(chain_it=False)
        publish_chain.publish_candidates()
        publish_chain.publish_candidates()
        entries = [e for e in _chain_lines(self.chain)
                   if e["payload"]["type"] == "MODEL_CANDIDATE"]
        self.assertEqual(len(entries), 1, "idempotent")
        p = entries[0]["payload"]
        self.assertEqual(p["status"], "PENDING_APPROVAL")
        d = p["data"]
        self.assertEqual(d["hash"], h)
        for k in ("cv_auc", "cv_r2", "n_train", "n_labeled_dates",
                  "code_version", "strategy_version"):
            self.assertIn(k, d)
        self.assertEqual(d["n_train"], 30)
        self.assertEqual(d["n_labeled_dates"], 30)
        self.assertIn("code_version", p)
        self.assertIn("strategy_version", p)

    def test_tampered_candidate_is_never_chained(self):
        h = self._candidate(chain_it=False)
        pkl = self.cand_dir / h / "model.pkl"
        pkl.write_bytes(b"not the model")
        publish_chain.publish_candidates()
        self.assertEqual(_chain_lines(self.chain), [])

    def test_candidate_records_the_sklearn_version(self):
        import sklearn
        h = self._candidate()
        self.assertEqual(mm.verify_candidate(h)["sklearn_version"], sklearn.__version__)

    def test_approve_model_is_on_the_frozen_surface(self):
        from nightshift.strategy_version import STRATEGY_VERSION_FILES
        self.assertIn("nightshift/approve_model.py", STRATEGY_VERSION_FILES)
        self.assertIn("nightshift/meta_model.py", STRATEGY_VERSION_FILES)
        self.assertIn("nightshift/cycle.py", STRATEGY_VERSION_FILES)
        # stated exclusions (generation-14 entry): reporting/chaining only
        self.assertNotIn("nightshift/publish_chain.py", STRATEGY_VERSION_FILES)
        self.assertNotIn("core/verify_chain.py", STRATEGY_VERSION_FILES)

    def test_hash_covers_model_bytes_and_manifest(self):
        h = self._candidate(chain_it=False)
        d = self.cand_dir / h
        self.assertEqual(mm.candidate_hash((d / "model.pkl").read_bytes(),
                                           (d / "manifest.json").read_bytes()), h)
        rows = json.loads((d / "manifest.json").read_text())["rows"]
        self.assertEqual(len(rows), 30)
        self.assertEqual(len(rows[0]), 3)  # [corpus row id, config_id, deployment_date]


class CycleRecordsModelStateTest(_GateFixture):

    def test_ranking_record_and_brief_without_an_approved_model(self):
        h = self._candidate()
        meta = mm.MetaModel(); meta.load()
        un = cycle._unapproved_candidates()
        self.assertEqual(un, [h])
        rec = cycle._ranking_record([], None, cycle._model_info(meta), un)
        self.assertEqual(rec["model_gate"]["approved_model_hash"], None)
        self.assertEqual(rec["model_gate"]["unapproved_candidates"], [h])
        self.assertIsNone(rec["shadow_order"])
        regime = NS(state=0, name="x", probability=1, days_in_state=0, transition_p=0,
                    size_mult=1, vol_target=0.1, eligible_families={})
        text = cycle._brief(1, regime, [], [], [], 30, 1.0, shadow=None,
                            model_info=None, unapproved=un)
        self.assertIn("No approved model: shadow ranking off.", text)
        self.assertIn(h[:12], text)


@unittest.skipUnless(HAVE_DEPS, "pandas/numpy/sklearn not importable")
class NothingAutomatedCanApproveTest(unittest.TestCase):
    """approve_model.py is the only writer of approvals, and nothing the
    pipeline runs imports or invokes it."""

    def test_no_python_file_imports_approve_model(self):
        files = [p for d in ("nightshift", "core") for p in (ROOT / d).rglob("*.py")]
        files += [ROOT / "run_nightshift.py", ROOT / "orchestrator.py"]
        offenders = []
        for f in files:
            if f.name == "approve_model.py" or not f.exists():
                continue
            tree = ast.parse(f.read_text())
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                if any("approve_model" in n for n in names):
                    offenders.append(str(f))
        self.assertEqual(offenders, [])

    def test_no_script_or_launchd_job_runs_approve_model(self):
        texts = [ROOT / "run_and_publish.sh"] + list((ROOT / "launchd").glob("*.plist"))
        pat = re.compile(r'(\$PY|python[0-9.]*|<string>[^<]*)\s*\S*approve_model\.py')
        for f in texts:
            for line in f.read_text().splitlines():
                if line.lstrip().startswith("#"):
                    continue
                self.assertIsNone(pat.search(line), f"{f.name}: {line.strip()}")
            self.assertNotIn("approve_model", "\n".join(
                l for l in f.read_text().splitlines() if not l.lstrip().startswith("#")))

    def test_only_approve_model_writes_approvals(self):
        users = []
        for f in (ROOT / "nightshift").rglob("*.py"):
            if "APPROVALS_DIR" in f.read_text() and f.name not in ("meta_model.py",
                                                                   "approve_model.py"):
                users.append(f.name)
        self.assertEqual(users, [])
        src = (ROOT / "nightshift" / "meta_model.py").read_text()
        self.assertNotRegex(src, r"APPROVALS_DIR[^\n]*\.(write|mkdir|open)")


class WatchdogPendingCandidateTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.marker = Path(self._tmp.name) / ".candidate_notified"
        self._patches = [
            mock.patch.object(watchdog, "CANDIDATE_NOTIFIED_PATH", self.marker),
            mock.patch.object(watchdog, "LOG_PATH", Path(self._tmp.name) / "wd.log"),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    @staticmethod
    def _e(t, h):
        return {"payload": {"type": t, "data": {"hash": h, "n_train": 174,
                                                 "cv_auc": 0.514, "cv_r2": -2.547}}}

    def test_pings_once_per_pending_candidate(self):
        entries = [self._e("MODEL_CANDIDATE", "a" * 64)]
        with mock.patch.object(watchdog, "notify_offmachine",
                               return_value=(True, "ok")) as n:
            watchdog._report_pending_candidates(entries)
            watchdog._report_pending_candidates(entries)
        self.assertEqual(n.call_count, 1)
        self.assertEqual(n.call_args.kwargs.get("priority"), "urgent")
        self.assertIn("a" * 12, n.call_args.args[1])

    def test_failed_delivery_retries_next_run(self):
        entries = [self._e("MODEL_CANDIDATE", "b" * 64)]
        with mock.patch.object(watchdog, "notify_offmachine",
                               return_value=(False, "dns")) as n:
            watchdog._report_pending_candidates(entries)
        self.assertFalse(self.marker.exists())
        with mock.patch.object(watchdog, "notify_offmachine",
                               return_value=(True, "ok")) as n:
            watchdog._report_pending_candidates(entries)
        self.assertEqual(n.call_count, 1)

    def test_approved_candidate_is_not_pinged(self):
        entries = [self._e("MODEL_CANDIDATE", "c" * 64), self._e("MODEL_APPROVED", "c" * 64)]
        with mock.patch.object(watchdog, "notify_offmachine",
                               return_value=(True, "ok")) as n:
            watchdog._report_pending_candidates(entries)
        n.assert_not_called()

    def test_a_fault_never_raises(self):
        with mock.patch.object(watchdog, "notify_offmachine", side_effect=RuntimeError):
            watchdog._report_pending_candidates([self._e("MODEL_CANDIDATE", "d" * 64)])


class VerifyChainModelGateTest(unittest.TestCase):

    def test_reports_candidates_approvals_and_the_model_per_night(self):
        a, b = "a" * 64, "b" * 64
        rows = [
            {"type": "NIGHTLY_BRIEF", "brief_file": "brief_1.txt"},
            {"type": "NIGHTLY_BRIEF", "brief_file": "brief_2.txt",
             "ranking": {"shadow_order": {"model": {"n_train": 174}}}},
            {"type": "MODEL_CANDIDATE", "data": {"hash": a, "n_train": 174}},
            {"type": "NIGHTLY_BRIEF", "brief_file": "brief_3.txt",
             "ranking": {"shadow_order": None,
                         "model_gate": {"approved_model_hash": None}}},
            {"type": "MODEL_CANDIDATE", "data": {"hash": b, "n_train": 180}},
            {"type": "MODEL_APPROVED", "data": {"hash": a}},
            {"type": "NIGHTLY_BRIEF", "brief_file": "brief_4.txt",
             "ranking": {"shadow_order": {"model": {"hash": a}},
                         "model_gate": {"approved_model_hash": a}}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "chain.jsonl"
            p.write_text("".join(json.dumps({"payload": r}) + "\n" for r in rows))
            g = verify_chain.model_gate_record(p)
        self.assertEqual(set(g["candidates"]), {a, b})
        self.assertEqual(g["pending"], [b])
        self.assertEqual(g["latest_approved"], a)
        self.assertEqual(g["orphan_approvals"], [])
        self.assertEqual([lbl for _, _, lbl in g["nights"]],
                         ["pre-shadow", "unidentified", "none", a])

    def test_approval_without_candidate_is_an_anomaly(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "chain.jsonl"
            p.write_text(json.dumps({"payload": {"type": "MODEL_APPROVED",
                                                 "data": {"hash": "e" * 64}}}) + "\n")
            g = verify_chain.model_gate_record(p)
        self.assertEqual(g["orphan_approvals"], [(1, "e" * 64)])


if __name__ == "__main__":
    unittest.main()
