#!/usr/bin/env python3
"""
nightshift/approve_model.py <hash> -- approve one meta-model candidate, by hand.

The only way a model becomes approved (chain entries 552/553). It:

  1. refuses unless stdin is an interactive terminal -- approval is a
     person typing, never a pipe, a cron job, launchd or another script;
  2. refuses while a nightly run holds nightshift/.run.lock;
  3. refuses unless nightshift/models/candidates/<hash>/ exists and its
     bytes still hash to <hash>, and a MODEL_CANDIDATE entry for <hash>
     is on the chain;
  4. prints the candidate's metrics and asks for the full hash again;
     anything but an exact match refuses and writes nothing;
  5. writes nightshift/approvals/<hash>.approved, then chains a
     MODEL_APPROVED entry. If the chain write fails, the approval file is
     removed again, so the two never disagree.

Approval permits the SHADOW ranking only. The published order stays
GT-Score (nightshift/cycle.py _published_and_shadow()); promoting a
model to the published order is a separate decision needing its own
disclosed entry (entry 553). The newest MODEL_APPROVED is the model the
next nightly run loads (nightshift/meta_model.py approved_model_hash()).

Nothing in the pipeline imports or calls this file
(tests/test_approval_gate.py checks that). Afterwards, anchor and
publish the entry the same way as any other hand-made entry:

    ./venv/bin/python nightshift/approve_model.py <hash>
    ./venv/bin/python nightshift/anchor_ots.py
    git add reports/chain.jsonl reports/ots/ && git commit && git push
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RUN_LOCK_PATH = ROOT / "nightshift" / ".run.lock"


def _refuse(msg: str) -> int:
    print(f"REFUSED: {msg}", file=sys.stderr)
    print("Nothing was written.", file=sys.stderr)
    return 1


def approved_payload(meta: dict, candidate_entry: int | None) -> dict:
    h = meta["hash"]
    return {
        "type": "MODEL_APPROVED",
        "description": (
            f"Meta-model candidate {h[:12]} approved by hand with "
            f"nightshift/approve_model.py (hash typed twice at a terminal). "
            f"n_train={meta.get('n_train')}, labeled dates="
            f"{meta.get('n_labeled_dates')}, cross-validated "
            f"AUC={meta.get('cv_auc', 0.0):.3f}, R²={meta.get('cv_r2', 0.0):.3f}. "
            f"Scope: the shadow ranking only, from the next nightly run. "
            f"The published order stays GT-Score."
        ),
        "data": {
            "hash": h,
            "candidate_entry": candidate_entry,
            "cv_auc": meta.get("cv_auc"),
            "cv_r2": meta.get("cv_r2"),
            "n_train": meta.get("n_train"),
            "n_labeled_dates": meta.get("n_labeled_dates"),
            "candidate_strategy_version": meta.get("strategy_version"),
            "candidate_code_version": meta.get("code_version"),
            "approval_file": f"nightshift/approvals/{h}.approved",
            "scope": "shadow ranking only; published order stays GT-Score",
        },
    }


def _candidate_entry_number(h: str, chain_path: Path) -> int | None:
    for n, line in enumerate(chain_path.read_text().splitlines(), 1):
        try:
            p = json.loads(line).get("payload", {})
        except Exception:
            continue
        if p.get("type") == "MODEL_CANDIDATE" and (p.get("data") or {}).get("hash") == h:
            return n
    return None


def main(argv=None, stdin=None, input_fn=input) -> int:
    from nightshift import meta_model as mm
    from nightshift import publish_chain

    argv = sys.argv[1:] if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    if len(argv) != 1:
        print("usage: approve_model.py <64-hex candidate hash>", file=sys.stderr)
        return 2
    h = argv[0].strip().lower()

    if not stdin.isatty():
        return _refuse("stdin is not an interactive terminal. Approval must "
                       "be typed by a person; it cannot be piped or scheduled.")
    if RUN_LOCK_PATH.exists():
        return _refuse(f"a nightly run holds {RUN_LOCK_PATH}; try after it ends.")
    if not mm.is_model_hash(h):
        return _refuse("not a full 64-character lowercase hex sha256.")
    meta = mm.verify_candidate(h)
    if meta is None:
        return _refuse(f"no valid candidate {h[:12]}: "
                       f"{mm.CANDIDATES_DIR / h} is missing, incomplete, or its "
                       f"bytes no longer hash to its name.")
    chain_path = publish_chain.CHAIN_PATH
    if h not in mm.chained_model_hashes("MODEL_CANDIDATE", chain_path):
        return _refuse(f"candidate {h[:12]} has no MODEL_CANDIDATE entry on the "
                       f"chain yet (publish_chain.py --candidates chains it).")
    approved = mm.chained_model_hashes("MODEL_APPROVED", chain_path)
    if approved and approved[-1] == h:
        return _refuse(f"{h[:12]} is already the most recently approved model.")

    print(f"candidate {h}")
    for k in ("n_train", "n_labeled_dates", "cv_auc", "cv_r2", "cycle_id",
              "created_at_utc", "strategy_version", "code_version", "code_dirty",
              "manifest_sha256"):
        print(f"  {k:18s} {meta.get(k)}")
    print("Approval lets this model rank in SHADOW from the next nightly run.")
    print("The published order stays GT-Score.")
    typed = input_fn("Type the full hash again to approve (anything else cancels): ")
    if typed.strip() != h:
        return _refuse("the hash you typed does not match.")

    approval_path = mm.APPROVALS_DIR / f"{h}.approved"
    mm.APPROVALS_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "hash": h,
        "approved_at_utc": datetime.now(timezone.utc).isoformat(),
        "approved_via": "nightshift/approve_model.py, hash retyped at a terminal",
        "candidate": meta,
    }
    try:
        with approval_path.open("x") as f:  # never overwrite an existing file
            f.write(json.dumps(record, sort_keys=True, indent=2) + "\n")
    except FileExistsError:
        return _refuse(f"{approval_path} already exists; inspect it by hand.")
    try:
        entry = publish_chain.append_entry(
            approved_payload(meta, _candidate_entry_number(h, chain_path)))
    except Exception as exc:
        approval_path.unlink(missing_ok=True)
        return _refuse(f"chaining MODEL_APPROVED failed ({exc!r}); the approval "
                       f"file was removed again.")
    print(f"approved: {approval_path}")
    print(f"chained MODEL_APPROVED {entry['entry_hash'][:16]}…  "
          f"(prev {entry['prev_hash'][:16]}…)")
    print("Next: ./venv/bin/python nightshift/anchor_ots.py, then commit "
          "reports/chain.jsonl reports/ots/ and push.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
