#!/usr/bin/env python3
"""
Alfie Night Shift — chain verifier.

Anyone can run this against reports/chain.jsonl with zero dependencies:

    python3 verify_chain.py                  # one screen: validity, record, receipts
    python3 verify_chain.py --all-slices     # every per-version slice as a full block
    python3 verify_chain.py --code-versions  # every code_version and its first entry
    python3 verify_chain.py --full           # both

The default output prints every number the record carries, but names
per-version slices with zero graded calls on one line per section
instead of printing an empty block for each, and prints the count of
code versions rather than the list. Nothing is dropped: the flags above
restore the full blocks and the full list.

It recomputes every hash from genesis. If any historical entry was edited,
deleted, or reordered, verification fails at that exact line.
This script is the product's honesty claim, made executable.

Also reports the numbers a win/loss count alone hides: average and median
return per graded call (separately for wins and losses -- a 47% win rate
means nothing without knowing what winning and losing are each worth),
distinct labeled dates against the meta-model's graduation threshold, and
the same return numbers again restricted to the current frozen strategy
version -- that slice is the only one not mixing multiple code versions
into one win/loss tally; everything else on this record combines over a
hundred different versions into a single count.

Fourteen freeze generations are tracked, not one -- see FROZEN_CODE_VERSION,
FROZEN_STRATEGY_VERSION_V1 through FROZEN_STRATEGY_VERSION_V12, and
FROZEN_STRATEGY_VERSION below. The first
freeze (chain entry 234) was declared against code_version, the git HEAD
sha at chain time. That conflates strategy changes with every
tooling/infra commit made under the freeze, silently: an anchoring fix or
a logging tweak moves code_version exactly as much as a change to signal
logic would, so code_version cannot actually tell the two apart. The
first correction (the entry immediately after 234) repointed the freeze
to strategy_version -- a content hash over only the files that can change
what signal gets emitted (see nightshift/strategy_version.py), computed
independently of git history. That hash is now FROZEN_STRATEGY_VERSION_V1:
its surface excluded nightshift/meta_model.py, traced and confirmed
non-causal (it gates nothing today -- see that module's docstring). The
second correction added meta_model.py back as a conservative buffer
against a future wiring change moving the system without moving the
hash, which produced FROZEN_STRATEGY_VERSION_V2. The third correction
(2026-09-23) fixed a frozen-surface file (cycle.py) directly rather than
repointing which files are hashed: the nightly brief's meta-model
progress line called corpus_size() -- a permanently-zero,
LiveMonitor-dependent counter disclosed as dead in the 2026-08-01
METHODOLOGY_CHANGE -- where it should have called
labeled_prediction_date_count(), the counter the meta-model's own
training gate actually uses. A permitted display/logging fix (entry 234's
permitted-during-freeze terms), but cycle.py is hashed whole with no
carve-out for non-causal spans (see strategy_version.py: "glue code is as
signal-determining as the logic it calls"), so fixing it moved the hash
regardless of the change being cosmetic. That produced
FROZEN_STRATEGY_VERSION_V3. The fourth correction added
nightshift/stamp_prediction.py's raw-OHLCV archiving call (archiving the
exact closed-bar window _context_hash() hashes, into
reports/archive/ohlcv.csv.gz, so a third party can verify a call instead
of trusting context_hash alone) -- again a change to a frozen-surface
file with zero effect on what signal gets computed or which call gets
published, and again moving the hash regardless, for the same
no-carve-out reason as the third correction. That produced
FROZEN_STRATEGY_VERSION_V4. The fifth correction (2026-10-09) fixed
should_retrain()'s graduation gate in nightshift/meta_model.py: its
pre-training branch checked labeled_date_count()/corpus_size(), both
dependent on corpus.survived -- written only via a call chain ending at
LiveMonitor.register(), which has zero callers anywhere in this
codebase, making both counters permanently zero against the real
corpus. The gate sat above two layers that were already correct:
train()'s own internal n_dates gate and _df()'s training rows both
already used labeled_prediction_date_count()/get_prediction_labeled_
corpus(). should_retrain() is now repointed to that same source, both
branches (the post-training 20% growth trigger had the identical
corpus_size() dependency and was fixed in the same pass -- fixing only
the pre-training branch would have graduated the model once and then
never retrained on growth again). This is a gating fix, not a change
to how a call is made: nightshift/cycle.py also moved, for the
graduation-sidecar write that now feeds a dedicated chain entry on the
fallback-to-trained transition. Both files are on the frozen surface
and are hashed whole with no carve-out, so both moving the hash
regardless of causal relevance is the same no-carve-out reason as the
third and fourth corrections. That produced FROZEN_STRATEGY_VERSION_V5.
The sixth correction (2026-10-26) moved the hash for an attribution
fix, not a strategy change: nightshift/stamp_prediction.py now writes
strategy_version into each stamped row, so a graded call can be
attributed to the version that MADE it. That produced
FROZEN_STRATEGY_VERSION_V6. The seventh correction (2026-10-26) fixed
the ranking pairing: MetaModel.rank() returned scores already sorted and
nightshift/cycle.py re-sorted them by position, so the published order
was MC-gate order and every META line described another config. That
produced FROZEN_STRATEGY_VERSION_V7. The eighth correction (2026-10-26)
made a chained brief write-once (nightshift/brief_guard.py), producing
FROZEN_STRATEGY_VERSION_V8. The ninth (2026-10-26) reverted the
published order to GT-Score with the meta-model in shadow, producing
FROZEN_STRATEGY_VERSION_V9. The tenth (2026-10-26) added
nightshift/brief_guard.py to the hashed set, producing
FROZEN_STRATEGY_VERSION_V10. The eleventh (2026-10-26) archived every
asset's OHLCV every night, producing FROZEN_STRATEGY_VERSION_V11. The
twelfth (2026-11-27) gave the breakout family its entry signal, on
closed bars only, and added core/bar_calendar.py to the hashed set,
producing FROZEN_STRATEGY_VERSION_V12. The thirteenth (2026-12-04) put
the meta-model behind a hand approval gate and added
nightshift/approve_model.py to the hashed set, producing the current
value, FROZEN_STRATEGY_VERSION. All fourteen
constants and all fourteen filtered
sections stay (GRADING_SLICES below; empty ones collapse to one line
unless --all-slices): each slice is real history that already happened under
those terms and does not get erased by the next correction.

ATTRIBUTION -- READ THIS BEFORE TRUSTING ANY PER-VERSION NUMBER. The
filtered sections above key on the strategy_version carried by each
LABELED_OUTCOME entry, which publish_chain.py stamps at GRADING time,
a full hold period after the call was made. Every one of them is
therefore known-misattributed and is printed as GRADING-TIME
attribution, pointing at the METHODOLOGY_CHANGE that disclosed it (found
by its data key ATTRIBUTION_MARKER_KEY, not by a hardcoded index). They
are kept, not dropped, so the defect stays visible here and not only in
the chain. The STAMP-TIME section is the correct attribution: it keys on
stamped_strategy_version (the row's own stamp-time strategy_version,
carried onto LABELED_OUTCOME by nightshift/label_outcomes.py). A graded
call without that key goes to an explicit "unattributable" bucket --
never inferred, never backfilled -- whose label is derived from the
earliest cycle_date of any graded call that does carry it. Note what
does NOT reset here, since it's easy to conflate with what does:
LABELED_DATES_TARGET progress (below) counts distinct settle dates across
the whole predictions record, unfiltered by strategy_version -- changing
the frozen surface starts a new performance slice, it does not zero the
graduation count.
"""

import csv
import gzip
import hashlib
import json
import statistics
import sys
import time
from pathlib import Path

CHAIN_PATH = Path(__file__).resolve().parent.parent / "reports" / "chain.jsonl"
ARCHIVE_DIR = Path(__file__).resolve().parent.parent / "reports" / "archive"
# Mirrors nightshift/config.py's ASSETS, literally, for the same
# zero-repo-imports reason as every other mirrored constant here.
ASSETS = ("BTC/USDT", "ETH/USDT", "SOL/USDT")
OTS_DIR = Path(__file__).resolve().parent.parent / "reports" / "ots"
GENESIS_HASH = "0" * 64

# Entries published before this date predate anchoring and are covered by
# the hash chain alone -- no receipt is expected, and none is backfilled.
# Keep in sync with nightshift/anchor_ots.py's ANCHORING_START and
# nightshift/self_audit.py's OTS_ANCHORING_START.
ANCHORING_START = "2026-07-28"

# First 32 bytes of every well-formed OpenTimestamps proof file (the
# literal ASCII "\x00OpenTimestamps\x00\x00Proof\x00" header plus its
# fixed magic suffix) -- confirmed against a real .hash.ots in this
# repo's reports/ots/, not taken on faith from the spec. A structural
# check only: this confirms the file at least looks like a real OTS
# proof, not that Bitcoin has attested to it. That deeper check needs
# the `ots` CLI plus either a local Bitcoin node or a block explorer to
# query -- exactly the dependency this script exists to avoid (see
# README's Bitcoin anchoring section, "the honest limit"). Run
# `ots verify <file>` yourself for that.
OTS_MAGIC = bytes.fromhex(
    "004f70656e54696d657374616d7073000050726f6f6600bf89e2e884e89294"
)

# Attestation tag bytes from python-opentimestamps's own TimeAttestation
# subclasses (opentimestamps/core/notary.py: PendingAttestation.TAG,
# BitcoinBlockHeaderAttestation.TAG) -- a proof file contains one of
# these as the leaf of each calendar's branch in its operation tree.
# PENDING_TAG is written at stamp time and is NEVER removed by a later
# `ots upgrade` -- an upgrade adds a CONFIRMED_TAG leaf alongside it, it
# doesn't replace it. So PENDING_TAG's presence says nothing about
# whether the proof is still pending; only CONFIRMED_TAG's presence (at
# least one calendar's branch resolved to an actual Bitcoin block) means
# that. Cross-checked against `ots info` on a random 40-file sample of
# this repo's real reports/ots/ -- 0 mismatches between this raw-byte
# search and the CLI's own classification. Structural only, like
# OTS_MAGIC above: confirms the proof file EMBEDS a confirmed-attestation
# structure, not that that structure's Bitcoin block header and merkle
# path actually check out -- `ots verify <file>` against a real node (or
# nightshift/anchor_ots.py's own opportunistic_upgrade(), which calls
# `ots upgrade`, the same deeper check) is still the honest ceiling. The
# anchor_ots.py bug these same two tags were pulled from fixing is
# disclosed on the chain: self_audit.py's independent ots_proof_coverage
# check (different code, same underlying tags) had failed every day
# since 2026-08-01 while this file's single "receipted" number stayed
# silent about it.
PENDING_ATTESTATION_TAG = bytes.fromhex("83dfe30d2ef90c8e")
CONFIRMED_ATTESTATION_TAG = bytes.fromhex("0588960d73d71901")

# Mirrors nightshift/self_audit.py's OTS_GRACE_HOURS -- Bitcoin
# confirmation is hours, not days, so a proof still pending past this
# age is a real anchoring gap, not normal lag. Kept as the same value,
# literally, for the same zero-repo-imports reason as every other
# constant mirrored from elsewhere in this file.
PENDING_GRACE_HOURS = 24

# Original freeze, declared 2026-09-14 (chain entry 234, METHODOLOGY_CHANGE):
# code frozen at this exact code_version (git HEAD sha at chain time), first
# seen at entry 223. Repointed to FROZEN_STRATEGY_VERSION_V1 below (see
# that constant for why) -- kept, filter and all, because the calls
# chained under this version between entries 224 and the repoint are real
# history, not an error to be erased. Literal, not imported from
# nightshift.config: this file intentionally has zero repo imports so it
# keeps running with nothing but the stdlib.
FROZEN_CODE_VERSION = "0632a1ddb5e989b1725d2f29bb80b02eb3903b8b"

# First repoint, declared 2026-09-16 (the METHODOLOGY_CHANGE entry
# immediately following 234): strategy frozen at this exact
# strategy_version -- a sha256 over the sorted contents of the 7 files
# that then made up nightshift/strategy_version.py:STRATEGY_VERSION_FILES
# (excluding meta_model.py -- see FROZEN_STRATEGY_VERSION below), not the
# git commit. Superseded by FROZEN_STRATEGY_VERSION -- kept, filter and
# all, for the same real-history reason FROZEN_CODE_VERSION was kept
# rather than dropped when this one superseded it.
FROZEN_STRATEGY_VERSION_V1 = "a7bdda9ce2654c0d24810b86c27c6e427b9f9aac7258ce98b5b8289acf3e79fb"

# Second repoint, declared 2026-09-16 (the METHODOLOGY_CHANGE entry after
# that): meta_model.py added to the 7-file surface as a conservative
# buffer -- it gates nothing today (LiveMonitor.register() is still never
# called from cycle.py), but a future wiring change that made it start
# gating deployment would otherwise move the system without moving the
# hash. Governed the freeze from that correction until the third below.
# Superseded -- kept, filter and all, for the same real-history reason
# the constants above were kept rather than dropped.
FROZEN_STRATEGY_VERSION_V2 = "e66ce4f8754a4445b21d5a1c1c0b166afc36e856b588814c719bfa4918e835e8"

# Third correction, declared 2026-09-23: not a repoint of which files are
# hashed (the 8-file surface is unchanged), but a permitted fix made
# directly to one of those files. cycle.py's brief-rendering call passed
# corpus_size() -- disclosed 2026-08-01 as permanently zero, dependent on
# LiveMonitor.register(), which is never called -- where it should have
# passed labeled_prediction_date_count(), the counter
# nightshift/meta_model.py's own training gate actually uses. A checked
# alternative -- moving the brief-rendering call off the frozen surface
# entirely, the way failure classification was routed through
# run_nightshift.py rather than argued as exempt -- was not available
# here: the brief is written to disk from inside cycle.py's own Stage 7,
# interleaved with prediction-stamping that depends on the same local
# state, and strategy_version.py hashes cycle.py whole with no carve-out
# for non-causal spans ("glue code is as signal-determining as the logic
# it calls"). The fix was made in place and disclosed. Governed the
# freeze from that correction until the fourth below. Superseded --
# kept, filter and all, for the same real-history reason the constants
# above were kept rather than dropped.
FROZEN_STRATEGY_VERSION_V3 = "06d869d35c9922053016cd0b316ea5ceffc6b58906239dbbe2e12e65359887e5"

# Fourth correction, declared 2026-10-06/07: approved explicitly as an
# archiving-only freeze reset ("breaking a freeze while the slice is
# n=18 costs less than breaking one that has become the headline
# number" -- the meta-model graduates at n=30 labeled dates and this
# landed ahead of that on purpose). nightshift/stamp_prediction.py
# gained one import and one call (archive_closed_bars(), see
# nightshift/archive_ohlcv.py) at the exact point `closed` -- the window
# _context_hash() is about to hash -- is already in hand, so the
# archived bytes are provably the same ones a call's context_hash
# commits to, not an independent re-fetch. No change to entry_signal(),
# direction, entry_price, or which config gets ranked/selected -- this
# moves the hash for the same no-carve-out reason the third correction
# did (cycle.py/stamp_prediction.py are hashed whole), not because
# anything about how a call is made, changed. Governed the freeze from
# this correction until the fifth below. Superseded -- kept, filter and
# all, for the same real-history reason the constants above were kept
# rather than dropped.
FROZEN_STRATEGY_VERSION_V4 = "2dd2221ce744f26e5dad3367a080a118329f22c9020860a0e950c2797985fee0"

# Fifth correction, declared 2026-10-09: should_retrain()'s graduation
# gate (nightshift/meta_model.py) repointed from the permanently-zero,
# LiveMonitor-dependent labeled_date_count()/corpus_size() pair to
# labeled_prediction_date_count()/get_prediction_labeled_corpus() -- the
# same source train()'s own internal gate and _df()'s training rows
# already used, so the broken gate sat above two layers that were
# already correct. Both the pre-training branch and the post-training
# 20% growth trigger were fixed in the same pass (same dead dependency,
# via corpus_size()); fixing only the first would have graduated the
# model once and then never retrained on growth again.
# nightshift/cycle.py also moved, for the graduation-sidecar write that
# now feeds a dedicated METHODOLOGY_CHANGE chain entry on the
# fallback-to-trained transition. This is a gating fix, not a change to
# how a call is made -- no change to entry_signal(), direction,
# entry_price, or which config gets ranked/selected -- but moves the
# hash for the same no-carve-out reason the third and fourth
# corrections did (meta_model.py/cycle.py are hashed whole). Governed the
# freeze from this correction until the sixth below. Superseded -- kept,
# filter and all, for the same real-history reason as the constants above.
FROZEN_STRATEGY_VERSION_V5 = "0abecbf74ce81a865c95aa45e3859582558292110d451c648ceabb50007fed8e"

# Sixth correction, declared 2026-10-26: nightshift/stamp_prediction.py
# now records strategy_version on every stamped row, computed once per
# process, so a graded call can be attributed to the version that made
# it instead of the version in force when it was graded (see the module
# docstring's ATTRIBUTION section). No change to entry_signal(),
# direction, entry_price, _context_hash() or its inputs, or which config
# gets ranked/selected -- moves the hash for the same no-carve-out reason
# as the third through fifth corrections. Governed the freeze from this
# correction until the seventh below. Superseded -- kept, filter and all.
FROZEN_STRATEGY_VERSION_V6 = "fd8806aa47e4b5710157a6e3f510813ef23d1af27d7068d776b92175da8029ca"

# Seventh correction, declared 2026-10-26: ranking pairing fix.
# MetaModel.rank() (nightshift/meta_model.py) returned its scores already
# sorted, and nightshift/cycle.py then reordered mc_passed by
# meta_scores[i] as if that list were still in input order -- always the
# identity. From the first cycle (2026-06-18) the published #1 was MC-gate
# output order, and each brief's META line described a different config
# from the one it sat beside. rank() now returns RankedConfig(index,
# score) and cycle._apply_ranking() reorders every parallel list from the
# same element. This DOES change what a call's ranking is -- which config
# is published #1 -- though not which configs get stamped (all mc_passed
# configs with a live entry signal, as before). Governed the freeze
# until the eighth correction below. Superseded -- kept, filter and all.
FROZEN_STRATEGY_VERSION_V7 = "16c9e3a7b356dd6c8e02d5af333177d6c54b8f876a44a32754543a3c0adaae99"

# Eighth correction, declared 2026-10-26: nightshift/cycle.py refuses to
# run a cycle whose brief is already chained, and writes the brief through
# nightshift/brief_guard.py's write_brief(), which re-checks first. Added
# after brief_20260926.txt (entry 276) was overwritten by a second, manual
# same-day cycle. No change to entry_signal(), direction, entry_price,
# ranking, or which configs get stamped -- moves the hash for the same
# no-carve-out reason as the third through sixth corrections. Governed
# the freeze until the ninth correction below. Superseded -- kept.
FROZEN_STRATEGY_VERSION_V8 = "9241cdefe8e464042aeaa800d10d8381250fd82e2ffacd6e4d729ef1e5cd0d5e"

# Ninth correction, declared 2026-10-26: the published brief order and #1
# come from GT-Score (nightshift/meta_model.py rank_by_gt_score), not the
# trained meta-model, which has no demonstrated skill (cv AUC 0.505 and
# 0.552 across its two real fits, R2 about -2.4). The model still ranks
# every night, in shadow: shown in a marked brief section and chained as
# payload ranking.shadow_order. Ranking has never affected which configs
# are stamped or graded. Governed the freeze until the tenth correction
# below. Superseded -- kept, filter and all.
FROZEN_STRATEGY_VERSION_V9 = "ba13e23bb5de8926d8622ba4157be8f138abf0d235f2c8c31fb7034168af3d42"

# Tenth correction, declared 2026-10-26: nightshift/brief_guard.py added
# to nightshift/strategy_version.py's STRATEGY_VERSION_FILES. It is
# imported by cycle.py and can abort run() before any side effect, so it
# decides whether a call is made at all. No code change to any file; the
# hash moves because the hashed set grew. Governed the freeze until the
# eleventh correction below. Superseded -- kept, filter and all.
FROZEN_STRATEGY_VERSION_V10 = "a0faa06f4feae265ca88ee215b8b2327136bbdeed70aeeece68fc2c3485af043"

# Eleventh correction, declared 2026-10-26: nightshift/cycle.py archives
# every asset's closed-bar window in Stage 1, every night, not only the
# assets that go on to stamp a prediction, so full replay no longer
# depends on all three assets happening to stamp. Same window stamp()
# hashes. No change to entry_signal(), direction, entry_price, the search
# space, the gates, or which configs get stamped. The last move made
# before the bar declared alongside it on the chain: from that entry,
# STRATEGY_VERSION_FILES and the files on it change only for a change to
# how a call is made. Governed the freeze until the twelfth correction
# below. Superseded -- kept, filter and all.
FROZEN_STRATEGY_VERSION_V11 = "a51bc7cc18015cf78a6d90bc13818157cd9fe3c2445128c0cf5ceac48aaa2518"

# Twelfth correction, declared 2026-11-27 (chain entry 539, delivering
# entry 478's dated commitment): nightshift/stamp_prediction.py
# entry_signal() gains a breakout branch -- the entry condition of
# breakout_strategy(), read on completed daily bars only -- so the
# breakout family can make a call at all; before this it always returned
# "unknown family breakout". stamp() computes its closed-bar window
# before entry_signal() and passes it in; core/reproduce.py passes its
# archived bars. core/bar_calendar.py now decides which bars that
# direction is computed from, so it joins STRATEGY_VERSION_FILES (ten
# files; versions either side of this boundary do not hash the same
# surface). mean_rev, momentum and relative unchanged. Governed the
# freeze until the thirteenth correction below. Superseded -- kept,
# filter and all.
FROZEN_STRATEGY_VERSION_V12 = "db55146c46be40c039967a7832d18c449311ca83ecf6d643d6a190b8f3402be8"

# Thirteenth correction, declared 2026-12-04 (chain entry 556, under the
# bar as amended in entry 553): the meta-model approval gate.
# nightshift/meta_model.py and nightshift/cycle.py: a retrain writes a
# candidate (chained as MODEL_CANDIDATE) and never replaces the model in
# use; only a candidate approved by hand with nightshift/approve_model.py
# (MODEL_APPROVED) ranks, and only in shadow. approve_model.py joins
# STRATEGY_VERSION_FILES (eleven files; versions either side of this
# boundary do not hash the same surface). No change to how a call is
# made. This is the value that actually governs the freeze from this
# correction forward.
FROZEN_STRATEGY_VERSION = "14e5f338df491cd61f638ba9aed5c0c6fa2966e66122e10c69382699209e0831"

# data key of the METHODOLOGY_CHANGE that disclosed grading-time
# misattribution and introduced stamped_strategy_version. Located by key,
# not by entry index, so the "see entry N" pointer printed beside every
# grading-time slice is read off the chain itself. Keep in sync with
# nightshift/self_audit.py's ATTRIBUTION_MARKER_KEY.
ATTRIBUTION_MARKER_KEY = "stamp_time_attribution"

# Meta-model graduation gate (nightshift/config.py META_MIN_SAMPLES) --
# distinct labeled dates, not distinct calls or rows: same-night calls
# share market data/regime and carry roughly one date's worth of
# independent evidence, not one call's worth each. Kept as a literal
# here for the same zero-repo-imports reason as FROZEN_CODE_VERSION.
LABELED_DATES_TARGET = 30


class ChainBroken(Exception):
    """Raised at the first hash-link failure, carrying the printable
    reason. compute_stats() must never return partial stats for a chain
    that failed verification -- a caller printing return/win-rate numbers
    computed from an edited chain would be worse than printing nothing."""


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _mean_median(values):
    """(mean, median) for a list of floats, or (None, None) if empty --
    None must print as "n/a", never as 0.0, which would misreport an
    absence of data as a zero return."""
    if not values:
        return None, None
    return statistics.mean(values), statistics.median(values)


def _receipt_status(entry_hash: str, ots_dir: Path) -> tuple[str, float | None]:
    """("missing" | "invalid" | "pending" | "confirmed", proof_age_hours)
    for one entry's OpenTimestamps proof. proof_age_hours is None unless
    status is "pending" -- it's the .hash.ots file's own mtime, not the
    chain entry's published_at_utc, because a backfilled proof (stamped
    well after its entry's original night, e.g. by a later backlog
    sweep) is stamped today and cannot possibly be confirmed yet; ageing
    it from the entry's publish date would flag it as stale the instant
    it's written, which says nothing about whether anything is wrong.
    Same convention as nightshift/self_audit.py's pending_past_grace.

    Structural only -- see OTS_MAGIC and the two attestation tags above
    for exactly what "confirmed" does and doesn't prove. Three ways to
    fail, all surfaced as "invalid" rather than raising: the .hash
    sidecar exists but its content doesn't match entry_hash (corrupted
    or mismatched sidecar); the .hash.ots file is too short or doesn't
    start with OTS_MAGIC (truncated, corrupted, or not actually an OTS
    proof); or the file can't be read at all (permissions, race with a
    concurrent write)."""
    ots_file = ots_dir / f"{entry_hash}.hash.ots"
    if not ots_file.exists():
        return "missing", None
    try:
        hash_file = ots_dir / f"{entry_hash}.hash"
        if hash_file.exists() and hash_file.read_text().strip() != entry_hash:
            return "invalid", None
        raw = ots_file.read_bytes()
        if raw[:len(OTS_MAGIC)] != OTS_MAGIC:
            return "invalid", None
        if CONFIRMED_ATTESTATION_TAG in raw:
            return "confirmed", None
        # A well-formed proof always embeds at least a pending calendar
        # commitment (that's what `ots stamp` writes at publish time) --
        # if neither tag is found, something about this file's structure
        # is off in a way OTS_MAGIC alone didn't catch. Honest about that
        # rather than silently calling it "pending".
        if PENDING_ATTESTATION_TAG not in raw:
            return "invalid", None
        age_hours = (time.time() - ots_file.stat().st_mtime) / 3600
        return "pending", age_hours
    except Exception:
        return "invalid", None


def compute_stats(chain_path: Path, ots_dir: Path = OTS_DIR) -> dict:
    """Walk the chain from genesis, verifying every hash link, and return
    every number main() prints. Raises ChainBroken at the first mismatch."""
    prev = GENESIS_HASH
    receipt_counts = {"confirmed": 0, "pending": 0, "missing": 0, "invalid": 0}
    missing_entries = []   # 1-based line numbers, for "visible in the output"
    invalid_entries = []
    stale_pending_entries = []  # 1-based line numbers, pending past PENDING_GRACE_HOURS
    predates_anchoring = 0
    wins = losses = waits = failures = 0
    code_versions = {}  # code_version -> 1-based index of first appearance
    # (asset, direction, cycle_date) -> {"outcome", "return_pct",
    # "code_version", "strategy_version"}. Multiple configs can agree on
    # the same asset/direction/night -- same entry price, same settle price, same
    # graded outcome -- and each still gets its own chained LABELED_OUTCOME
    # entry. Collapsing on this key is what makes the headline numbers
    # (distinct calls made, and return per call) count calls, not configs
    # that agreed. Same key status.py uses, for the same reason.
    distinct_calls = {}
    outcome_conflicts = 0  # same key, different outcome across entries -- should never happen
    # Same key, different stamped_strategy_version across entries -- every
    # config under one key is stamped by the same run, so this should
    # never happen either; counted, not resolved silently.
    stamp_version_conflicts = 0
    attribution_marker_entry = None  # 1-based line of the ATTRIBUTION_MARKER_KEY entry
    # strategy_version -> (1-based entry, published date) of first appearance;
    # the last one seen is the version currently in force on the chain.
    sv_first_seen = {}
    current_sv = None
    briefs_by_sv = {}  # NIGHTLY_BRIEF entries chained under each strategy_version
    # Distinct settle dates carrying >=1 WIN/LOSS -- what META_MIN_SAMPLES
    # actually counts (nightshift/db.py labeled_prediction_date_count), not
    # the number of graded calls. Multiple calls can settle the same day.
    labeled_dates = set()

    i = 0
    with chain_path.open() as f:
        for i, line in enumerate(f, 1):
            entry = json.loads(line)
            if entry["prev_hash"] != prev:
                raise ChainBroken(f"BROKEN at line {i}: prev_hash mismatch")
            expect = hashlib.sha256(
                prev.encode() + canonical(entry["payload"])
            ).hexdigest()
            if entry["entry_hash"] != expect:
                raise ChainBroken(f"BROKEN at line {i}: entry_hash mismatch (edited payload)")
            prev = entry["entry_hash"]

            # Every entry gets checked, not just LABELED_OUTCOME -- anchor_ots.py
            # stamps every chained hash regardless of payload type. published_at_utc
            # (top-level, not payload) is the same field anchor_ots.py's own
            # unanchored_entries() filters on.
            if entry.get("published_at_utc", "")[:10] < ANCHORING_START:
                predates_anchoring += 1
            else:
                status, age_hours = _receipt_status(entry["entry_hash"], ots_dir)
                receipt_counts[status] += 1
                if status == "missing":
                    missing_entries.append(i)
                elif status == "invalid":
                    invalid_entries.append(i)
                elif status == "pending" and age_hours is not None and age_hours > PENDING_GRACE_HOURS:
                    stale_pending_entries.append(i)

            p = entry["payload"]
            if (attribution_marker_entry is None
                    and p.get("type") == "METHODOLOGY_CHANGE"
                    and ATTRIBUTION_MARKER_KEY in (p.get("data") or {})):
                attribution_marker_entry = i
            sv = p.get("strategy_version")
            if sv:
                if sv not in sv_first_seen:
                    sv_first_seen[sv] = (i, entry.get("published_at_utc", "")[:10])
                current_sv = sv
                if p.get("type") == "NIGHTLY_BRIEF":
                    briefs_by_sv[sv] = briefs_by_sv.get(sv, 0) + 1
            cv = p.get("code_version", "(predates code_version)")
            if cv not in code_versions:
                code_versions[cv] = i
            if p.get("type") == "PIPELINE_FAILURE":
                failures += 1
            outcome = str(p.get("outcome", "")).upper()
            if outcome == "WIN":
                wins += 1
            elif outcome == "LOSS":
                losses += 1
            elif p.get("signal") == "WAIT":
                waits += 1
            if outcome in ("WIN", "LOSS"):
                key = (p.get("asset"), p.get("direction"), p.get("cycle_date"))
                prior = distinct_calls.get(key)
                if prior is not None and prior["outcome"] != outcome:
                    outcome_conflicts += 1
                stamped_sv = p.get("stamped_strategy_version")
                if prior is not None and prior["stamped_strategy_version"] != stamped_sv:
                    stamp_version_conflicts += 1
                distinct_calls[key] = {
                    "outcome": outcome,
                    "return_pct": p.get("return_pct"),
                    "code_version": cv,
                    # .get(), not cv-style default: entries chained before
                    # the strategy_version repoint simply lack this key.
                    # None must stay None here -- absent, not inferred as
                    # "(predates strategy_version)" or coerced to a fake
                    # match/non-match sentinel. The filter below already
                    # does the right thing with None (never equals a real
                    # hash), so no special-casing is needed downstream.
                    "strategy_version": p.get("strategy_version"),
                    # The version that MADE the call (stamp time), not the
                    # one in force when it was graded. Same absent-stays-
                    # None rule: None lands in the unattributable bucket.
                    "stamped_strategy_version": stamped_sv,
                    "cycle_date": p.get("cycle_date"),
                }
                settle_date = p.get("settle_date")
                if settle_date:
                    labeled_dates.add(settle_date)

    distinct_wins = sum(1 for c in distinct_calls.values() if c["outcome"] == "WIN")
    distinct_losses = sum(1 for c in distinct_calls.values() if c["outcome"] == "LOSS")

    def returns(outcome, code_version=None, strategy_version=None):
        """return_pct list for distinct calls matching outcome, optionally
        further filtered to an exact code_version and/or strategy_version.
        A call whose stored value is None (field absent -- predates that
        field's introduction) can never match a real filter value, so it's
        excluded rather than counted as a false match -- this is the
        "absent, not zero, not inferred" rule applied to filtering, not
        just to display."""
        return [
            c["return_pct"] for c in distinct_calls.values()
            if c["outcome"] == outcome and c["return_pct"] is not None
            and (code_version is None or c["code_version"] == code_version)
            and (strategy_version is None or c["strategy_version"] == strategy_version)
        ]

    win_returns, loss_returns = returns("WIN"), returns("LOSS")
    frozen_cv_win = returns("WIN", code_version=FROZEN_CODE_VERSION)
    frozen_cv_loss = returns("LOSS", code_version=FROZEN_CODE_VERSION)
    frozen_sv1_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V1)
    frozen_sv1_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V1)
    frozen_sv2_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V2)
    frozen_sv2_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V2)
    frozen_sv3_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V3)
    frozen_sv3_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V3)
    frozen_sv4_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V4)
    frozen_sv4_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V4)
    frozen_sv5_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V5)
    frozen_sv5_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V5)
    frozen_sv6_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V6)
    frozen_sv6_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V6)
    frozen_sv7_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V7)
    frozen_sv7_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V7)
    frozen_sv8_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V8)
    frozen_sv8_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V8)
    frozen_sv9_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V9)
    frozen_sv9_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V9)
    frozen_sv10_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V10)
    frozen_sv10_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V10)
    frozen_sv11_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V11)
    frozen_sv11_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V11)
    frozen_sv12_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION_V12)
    frozen_sv12_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION_V12)
    frozen_sv_win = returns("WIN", strategy_version=FROZEN_STRATEGY_VERSION)
    frozen_sv_loss = returns("LOSS", strategy_version=FROZEN_STRATEGY_VERSION)

    # Stamp-time attribution: keyed on stamped_strategy_version only.
    tracked_versions = [
        FROZEN_STRATEGY_VERSION_V1, FROZEN_STRATEGY_VERSION_V2,
        FROZEN_STRATEGY_VERSION_V3, FROZEN_STRATEGY_VERSION_V4,
        FROZEN_STRATEGY_VERSION_V5, FROZEN_STRATEGY_VERSION_V6,
        FROZEN_STRATEGY_VERSION_V7,
        FROZEN_STRATEGY_VERSION_V8,
        FROZEN_STRATEGY_VERSION_V9,
        FROZEN_STRATEGY_VERSION_V10,
        FROZEN_STRATEGY_VERSION_V11,
        FROZEN_STRATEGY_VERSION_V12,
        FROZEN_STRATEGY_VERSION,
    ]

    def stamped_bucket(match):
        out = {}
        for side, outcome in (("win", "WIN"), ("loss", "LOSS")):
            vals = [c["return_pct"] for c in distinct_calls.values()
                    if c["outcome"] == outcome and c["return_pct"] is not None
                    and match(c["stamped_strategy_version"])]
            out[side] = (*_mean_median(vals), len(vals))
        return out

    carrying = [c["cycle_date"] for c in distinct_calls.values()
                if c["stamped_strategy_version"] is not None and c["cycle_date"]]

    return {
        "entry_count": i,
        "wins": wins, "losses": losses, "waits": waits, "failures": failures,
        "distinct_wins": distinct_wins, "distinct_losses": distinct_losses,
        "outcome_conflicts": outcome_conflicts,
        "code_versions": code_versions,
        "labeled_dates_count": len(labeled_dates),
        "receipt_counts": receipt_counts,
        "missing_receipt_entries": missing_entries,
        "invalid_receipt_entries": invalid_entries,
        "stale_pending_entries": stale_pending_entries,
        "predates_anchoring": predates_anchoring,
        "return_stats": {
            "win": (*_mean_median(win_returns), len(win_returns)),
            "loss": (*_mean_median(loss_returns), len(loss_returns)),
        },
        "frozen_code_version_return_stats": {
            "win": (*_mean_median(frozen_cv_win), len(frozen_cv_win)),
            "loss": (*_mean_median(frozen_cv_loss), len(frozen_cv_loss)),
        },
        "frozen_strategy_version_v1_return_stats": {
            "win": (*_mean_median(frozen_sv1_win), len(frozen_sv1_win)),
            "loss": (*_mean_median(frozen_sv1_loss), len(frozen_sv1_loss)),
        },
        "frozen_strategy_version_v2_return_stats": {
            "win": (*_mean_median(frozen_sv2_win), len(frozen_sv2_win)),
            "loss": (*_mean_median(frozen_sv2_loss), len(frozen_sv2_loss)),
        },
        "frozen_strategy_version_v3_return_stats": {
            "win": (*_mean_median(frozen_sv3_win), len(frozen_sv3_win)),
            "loss": (*_mean_median(frozen_sv3_loss), len(frozen_sv3_loss)),
        },
        "frozen_strategy_version_v4_return_stats": {
            "win": (*_mean_median(frozen_sv4_win), len(frozen_sv4_win)),
            "loss": (*_mean_median(frozen_sv4_loss), len(frozen_sv4_loss)),
        },
        "frozen_strategy_version_v5_return_stats": {
            "win": (*_mean_median(frozen_sv5_win), len(frozen_sv5_win)),
            "loss": (*_mean_median(frozen_sv5_loss), len(frozen_sv5_loss)),
        },
        "frozen_strategy_version_v6_return_stats": {
            "win": (*_mean_median(frozen_sv6_win), len(frozen_sv6_win)),
            "loss": (*_mean_median(frozen_sv6_loss), len(frozen_sv6_loss)),
        },
        "frozen_strategy_version_v7_return_stats": {
            "win": (*_mean_median(frozen_sv7_win), len(frozen_sv7_win)),
            "loss": (*_mean_median(frozen_sv7_loss), len(frozen_sv7_loss)),
        },
        "frozen_strategy_version_v8_return_stats": {
            "win": (*_mean_median(frozen_sv8_win), len(frozen_sv8_win)),
            "loss": (*_mean_median(frozen_sv8_loss), len(frozen_sv8_loss)),
        },
        "frozen_strategy_version_v9_return_stats": {
            "win": (*_mean_median(frozen_sv9_win), len(frozen_sv9_win)),
            "loss": (*_mean_median(frozen_sv9_loss), len(frozen_sv9_loss)),
        },
        "frozen_strategy_version_v10_return_stats": {
            "win": (*_mean_median(frozen_sv10_win), len(frozen_sv10_win)),
            "loss": (*_mean_median(frozen_sv10_loss), len(frozen_sv10_loss)),
        },
        "frozen_strategy_version_v11_return_stats": {
            "win": (*_mean_median(frozen_sv11_win), len(frozen_sv11_win)),
            "loss": (*_mean_median(frozen_sv11_loss), len(frozen_sv11_loss)),
        },
        "frozen_strategy_version_v12_return_stats": {
            "win": (*_mean_median(frozen_sv12_win), len(frozen_sv12_win)),
            "loss": (*_mean_median(frozen_sv12_loss), len(frozen_sv12_loss)),
        },
        "frozen_strategy_version_return_stats": {
            "win": (*_mean_median(frozen_sv_win), len(frozen_sv_win)),
            "loss": (*_mean_median(frozen_sv_loss), len(frozen_sv_loss)),
        },
        "attribution_marker_entry": attribution_marker_entry,
        "distinct_strategy_versions": len(sv_first_seen),
        "current_strategy_version": current_sv,
        "current_strategy_version_since": sv_first_seen.get(current_sv, (None, None))[1],
        "current_strategy_version_first_entry": sv_first_seen.get(current_sv, (None, None))[0],
        "current_strategy_version_nights": briefs_by_sv.get(current_sv, 0),
        "stamp_version_conflicts": stamp_version_conflicts,
        "stamp_time_return_stats": {
            sv: stamped_bucket(lambda s, sv=sv: s == sv) for sv in tracked_versions
        },
        "unattributable_return_stats": stamped_bucket(lambda s: s is None),
        "untracked_stamped_return_stats": stamped_bucket(
            lambda s: s is not None and s not in tracked_versions),
        # Earliest cycle_date of a graded call carrying the field -- the
        # unattributable bucket's label is generated from this, never
        # from a hardcoded date. None until such a call is graded.
        "first_stamped_cycle_date": min(carrying) if carrying else None,
    }


def breakout_testable_nights(archive_dir: Path = ARCHIVE_DIR) -> list:
    """Archived nights on which breakout-family reproducibility can
    actually be tested: at least one live breakout survivor in
    corpus_delta.jsonl for that cycle, AND every asset's OHLCV archived
    for that night (core/reproduce.py cannot replay regime/WFO without
    all of ASSETS). Until such a night exists, breakout reproducibility
    is untested on real data -- see the chain entry correcting entry
    365's finding 3. Missing files count as no nights, not an error."""
    breakout_dates = set()
    cd = archive_dir / "corpus_delta.jsonl"
    if cd.exists():
        for line in cd.open():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r.get("kind") == "candidate" and r.get("strategy_family") == "breakout":
                c = str(r.get("cycle_id", ""))
                if len(c) == 8:
                    breakout_dates.add(f"{c[:4]}-{c[4:6]}-{c[6:]}")
    assets_by_date = {}
    oh = archive_dir / "ohlcv.csv.gz"
    if oh.exists():
        with gzip.open(oh, "rt", newline="") as f:
            for row in csv.reader(f):
                if len(row) >= 2:
                    assets_by_date.setdefault(row[0], set()).add(row[1])
    return sorted(d for d in breakout_dates
                  if set(ASSETS) <= assets_by_date.get(d, set()))


def _fmt_pct(x):
    return f"{x:+.2f}%" if x is not None else "n/a"


def _print_return_stats(stats):
    avg, median, n = stats
    return f"n={n}  avg {_fmt_pct(avg)}  median {_fmt_pct(median)}"


def _expectancy(rs):
    """Mean return per graded call, wins and losses together -- the
    n-weighted mean of the two averages. None when nothing is graded."""
    (wa, _, wn), (la, _, ln) = rs["win"], rs["loss"]
    if not wn + ln:
        return None
    return ((wa or 0.0) * wn + (la or 0.0) * ln) / (wn + ln)


def _has_calls(rs):
    return bool(rs["win"][2] or rs["loss"][2])


# Grading-time slices, oldest first: (kind, frozen value, compute_stats key,
# description). Printed in this order; data, not one hand-written block per
# generation, so a new generation is one row here.
GRADING_SLICES = [
    ("code_version", FROZEN_CODE_VERSION, "frozen_code_version_return_stats",
     "original freeze, superseded twice; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V1, "frozen_strategy_version_v1_return_stats",
     "first repoint (excluded meta_model.py), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V2, "frozen_strategy_version_v2_return_stats",
     "second repoint (meta_model.py added as a conservative buffer), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V3, "frozen_strategy_version_v3_return_stats",
     "third correction (cycle.py brief-display fix, corpus_size() -> "
     "labeled_prediction_date_count()), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V4, "frozen_strategy_version_v4_return_stats",
     "fourth correction (raw-OHLCV archiving added to stamp_prediction.py, "
     "archiving-only, no change to signal logic), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V5, "frozen_strategy_version_v5_return_stats",
     "fifth correction (meta-model graduation gate repointed off the "
     "permanently-zero labeled_date_count()/corpus_size() pair; gating fix, "
     "no change to how a call is made), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V6, "frozen_strategy_version_v6_return_stats",
     "sixth correction (strategy_version recorded on every stamped row; "
     "attribution fix, no change to how a call is made), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V7, "frozen_strategy_version_v7_return_stats",
     "seventh correction (ranking pairing fix: published order is meta-model/GT "
     "rank order, not MC-gate order), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V8, "frozen_strategy_version_v8_return_stats",
     "eighth correction (write-once guard on chained briefs; no change to how "
     "a call is made), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V9, "frozen_strategy_version_v9_return_stats",
     "ninth correction (published order reverted to GT-Score; meta-model ranks "
     "in shadow only), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V10, "frozen_strategy_version_v10_return_stats",
     "tenth correction (nightshift/brief_guard.py added to the frozen surface; "
     "no code change), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V11, "frozen_strategy_version_v11_return_stats",
     "eleventh correction (every asset's OHLCV archived every night; no change "
     "to how a call is made), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION_V12, "frozen_strategy_version_v12_return_stats",
     "twelfth correction (breakout entry signal, closed bars only; "
     "core/bar_calendar.py added to the frozen surface), superseded; kept for history"),
    ("strategy_version", FROZEN_STRATEGY_VERSION, "frozen_strategy_version_return_stats",
     "thirteenth correction (meta-model approval gate; approve_model.py "
     "added to the frozen surface); current frozen strategy version"),
]

# Stamp-time slices: (frozen value, short label). code_version has none --
# stamped_strategy_version postdates it.
STAMP_SLICES = [
    (FROZEN_STRATEGY_VERSION_V1, "first repoint"),
    (FROZEN_STRATEGY_VERSION_V2, "second repoint"),
    (FROZEN_STRATEGY_VERSION_V3, "third correction"),
    (FROZEN_STRATEGY_VERSION_V4, "fourth correction"),
    (FROZEN_STRATEGY_VERSION_V5, "fifth correction"),
    (FROZEN_STRATEGY_VERSION_V6, "sixth correction"),
    (FROZEN_STRATEGY_VERSION_V7, "seventh correction"),
    (FROZEN_STRATEGY_VERSION_V8, "eighth correction"),
    (FROZEN_STRATEGY_VERSION_V9, "ninth correction"),
    (FROZEN_STRATEGY_VERSION_V10, "tenth correction"),
    (FROZEN_STRATEGY_VERSION_V11, "eleventh correction"),
    (FROZEN_STRATEGY_VERSION_V12, "twelfth correction"),
    (FROZEN_STRATEGY_VERSION, "thirteenth correction, current"),
]

FLAGS_HELP = (
    "  --all-slices     every per-version slice as a full wins/losses block, "
    "empty ones included, each with its full label\n"
    "  --code-versions  the full code-version list, with the entry each first appears at\n"
    "  --models         which meta-model ranked in shadow, night by night\n"
    "  --full           all of the above\n"
    "nothing is omitted by default: an empty slice is listed by name with "
    "0 graded calls, and the code-version count is printed")


def _parse_args(argv):
    import argparse
    p = argparse.ArgumentParser(
        prog="verify_chain.py",
        description="Recompute the Night Shift hash chain from genesis and "
                    "summarise what it records. Stdlib only.",
        epilog="The default output shows every number; empty per-version "
               "slices are named on one line rather than printed as blocks.")
    p.add_argument("--all-slices", action="store_true",
                   help="print every per-version slice (grading-time and "
                        "stamp-time) as a full block, empty ones included")
    p.add_argument("--code-versions", action="store_true",
                   help="list every code_version on the chain with the entry "
                        "it first appears at (only the count is printed by default)")
    p.add_argument("--models", action="store_true",
                   help="list, for every NIGHTLY_BRIEF, which meta-model "
                        "ranked in shadow that night")
    p.add_argument("--full", action="store_true",
                   help="same as --all-slices --code-versions --models")
    a = p.parse_args(argv)
    if a.full:
        a.all_slices = a.code_versions = a.models = True
    return a


def model_gate_record(chain_path: Path) -> dict:
    """The meta-model approval gate as the chain records it.

    candidates: MODEL_CANDIDATE entries (publish_chain.py --candidates).
    approvals:  MODEL_APPROVED entries (approve_model.py, by hand only).
    pending:    candidates with no MODEL_APPROVED for their hash.
    orphan_approvals: MODEL_APPROVED naming a hash with no earlier
                MODEL_CANDIDATE -- should never happen; reported, not hidden.
    nights:     per NIGHTLY_BRIEF, which model ranked in shadow:
      - "pre-shadow"   no payload.ranking (before entry 457's split)
      - "unidentified" a shadow ranking ran, but no model hash was chained
                       (every such night is before the approval gate)
      - "none"         no shadow ranking (no trained / no approved model)
      - a 64-hex hash  the approved model, from ranking.model_gate"""
    candidates, approvals, orphans, nights = {}, {}, [], []
    for n, line in enumerate(chain_path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        p = json.loads(line).get("payload", {})
        t = p.get("type")
        d = p.get("data") or {}
        if t == "MODEL_CANDIDATE" and d.get("hash"):
            candidates.setdefault(d["hash"], {"entry": n, **d})
        elif t == "MODEL_APPROVED" and d.get("hash"):
            if d["hash"] not in candidates:
                orphans.append((n, d["hash"]))
            approvals[d["hash"]] = {"entry": n, **d}
        elif t == "NIGHTLY_BRIEF":
            r = p.get("ranking")
            if r is None:
                label = "pre-shadow"
            elif "model_gate" in r:
                label = r["model_gate"].get("approved_model_hash") or "none"
            elif r.get("shadow_order") is None:
                label = "none"
            else:
                label = (r["shadow_order"].get("model") or {}).get("hash") or "unidentified"
            nights.append((n, p.get("brief_file", "?"), label))
    latest = max(approvals.items(), key=lambda kv: kv[1]["entry"])[0] if approvals else None
    return {"candidates": candidates, "approvals": approvals, "latest_approved": latest,
            "pending": [h for h in candidates if h not in approvals],
            "orphan_approvals": orphans, "nights": nights}


def _print_model_gate(g: dict, show_nights: bool) -> None:
    c, a = g["candidates"], g["approvals"]
    print("meta-model approval gate (approval permits the shadow ranking only; "
          "the published order is GT-Score):")
    print(f"  candidates on the chain: {len(c)} ({len(g['pending'])} pending "
          f"approval, {len(a)} approved)")
    for h in g["pending"]:
        d = c[h]
        print(f"  PENDING  {h[:12]} (entry {d['entry']}, n_train={d.get('n_train')}, "
              f"AUC={d.get('cv_auc')}, R²={d.get('cv_r2')})")
    for h, d in sorted(a.items(), key=lambda kv: kv[1]["entry"]):
        latest = " -- most recent approval, the one the pipeline loads" if h == g["latest_approved"] else ""
        print(f"  APPROVED {h[:12]} (entry {d['entry']}){latest}")
    for n, h in g["orphan_approvals"]:
        print(f"  ANOMALY: MODEL_APPROVED at entry {n} names {h[:12]}, which has "
              f"no earlier MODEL_CANDIDATE entry")
    counts = {}
    for _, _, label in g["nights"]:
        key = label if label in ("pre-shadow", "unidentified", "none") else label[:12]
        counts[key] = counts.get(key, 0) + 1
    parts = [f"{counts.pop('unidentified', 0)} unidentified (before the gate; "
             f"no model hash chained)",
             f"{counts.pop('none', 0)} none",
             f"{counts.pop('pre-shadow', 0)} pre-shadow"]
    parts += [f"{v} by {k}" for k, v in sorted(counts.items())]
    print(f"  shadow ranking by night: {', '.join(parts)}")
    if g["nights"]:
        n, brief, label = g["nights"][-1]
        print(f"  latest night: {brief} (entry {n}) -- "
              f"{label if len(label) != 64 else label[:12]}"
              + ("" if show_nights else " (every night with --models)"))
    if show_nights:
        for n, brief, label in g["nights"]:
            print(f"    entry {n:4d}  {brief:22s} "
                  f"{label if len(label) != 64 else label[:12]}")


def _print_block(head, rs, indent="  "):
    print(f"{indent}{head}:")
    print(f"{indent}  wins:   {_print_return_stats(rs['win'])}")
    print(f"{indent}  losses: {_print_return_stats(rs['loss'])}")


def _print_empties(names, indent="  "):
    if names:
        print(f"{indent}0 graded calls ({len(names)}): {', '.join(names)}")


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if not CHAIN_PATH.exists():
        print("no chain file found at", CHAIN_PATH)
        return 1

    try:
        stats = compute_stats(CHAIN_PATH)
    except ChainBroken as exc:
        print(str(exc))
        return 1

    # ── headline: validity, the record, receipts ────────────────────────
    print(f"CHAIN VALID — {stats['entry_count']} entries, unbroken from genesis.")
    rs = stats["return_stats"]
    n_graded = stats["distinct_wins"] + stats["distinct_losses"]
    print(
        f"outcomes on record: {stats['distinct_wins']} wins / {stats['distinct_losses']} losses "
        f"({n_graded} distinct calls) / "
        f"{stats['waits']} waits / {stats['failures']} pipeline failures"
    )
    print(f"  expectancy: {_fmt_pct(_expectancy(rs))} per graded call "
          f"(mean return across wins and losses, all versions)")
    print(f"  wins:   {_print_return_stats(rs['win'])}")
    print(f"  losses: {_print_return_stats(rs['loss'])}")
    print(
        f"  {stats['wins']} win / {stats['losses']} loss chain entries (configs-in-agreement, "
        f"same asset+direction+night counted once above)"
    )
    if stats["outcome_conflicts"]:
        print(
            f"  CONFLICT: {stats['outcome_conflicts']} case(s) where configs agreeing on "
            f"asset+direction+night graded differently -- distinct-call counts "
            f"above are not reliable until this is investigated"
        )

    rc = stats["receipt_counts"]
    structurally_present = rc["confirmed"] + rc["pending"]
    print(
        f"OTS receipts (entries since {ANCHORING_START}): {structurally_present} structurally "
        f"present / {rc['missing']} missing / {rc['invalid']} invalid "
        f"({stats['predates_anchoring']} entries predate anchoring, no receipt expected, "
        f"not backfilled)"
    )
    print(
        f"  of those: {rc['confirmed']} confirmed (Bitcoin-attested) / "
        f"{rc['pending']} pending (calendar-committed only, not yet attested)"
    )
    if stats["stale_pending_entries"]:
        n = len(stats["stale_pending_entries"])
        print(
            f"  STALE: {n} of the {rc['pending']} pending receipt(s) are more than "
            f"{PENDING_GRACE_HOURS}h old and should have confirmed by now -- a real "
            f"anchoring gap, not normal Bitcoin-confirmation lag. If they still can't "
            f"upgrade, that's reported here, not quietly dropped: entry line(s) "
            f"{stats['stale_pending_entries']}"
        )
    if stats["missing_receipt_entries"]:
        print(f"  MISSING: entry line(s) {stats['missing_receipt_entries']}")
    if stats["invalid_receipt_entries"]:
        print(f"  INVALID: entry line(s) {stats['invalid_receipt_entries']}")
    if rc["missing"] or rc["invalid"] or stats["stale_pending_entries"]:
        print(
            "  a receipt gap here is not fatal to the chain -- the hash chain "
            "itself is unaffected -- but it is a real anchoring gap until "
            "nightshift/anchor_ots.py's next sweep clears it"
        )
    print(
        "  structural check only: a well-formed proof file exists and, if "
        "confirmed, embeds a Bitcoin-attestation structure -- its block header "
        "and merkle path are not checked against the real blockchain; run "
        "`ots verify <file>` against a Bitcoin node for that"
    )

    # ── state of the record ─────────────────────────────────────────────
    n_dates = stats["labeled_dates_count"]
    met = ("met" if n_dates >= LABELED_DATES_TARGET else
           f"{LABELED_DATES_TARGET - n_dates} to go")
    print(f"labeled dates: {n_dates} distinct (meta-model graduation threshold "
          f"{LABELED_DATES_TARGET} -- {met})")

    csv_ = stats["current_strategy_version"]
    if csv_:
        n = stats["current_strategy_version_nights"]
        print(f"current strategy_version {csv_[:12]} in force since "
              f"{stats['current_strategy_version_since']} (entry "
              f"{stats['current_strategy_version_first_entry']}; {n} night"
              f"{'' if n == 1 else 's'} chained under it)")
        if csv_ != FROZEN_STRATEGY_VERSION:
            print(f"  NOTE: differs from this verifier's FROZEN_STRATEGY_VERSION "
                  f"{FROZEN_STRATEGY_VERSION[:12]} -- the chain has moved past "
                  f"this checkout, or this checkout past the chain")
    print(f"distinct strategy_versions on the chain: {stats['distinct_strategy_versions']}")

    testable = breakout_testable_nights()
    print(f"breakout reproducibility: {len(testable)} archived night(s) with "
          f"live breakout survivors and all {len(ASSETS)} assets' OHLCV archived"
          + (f" -- {', '.join(testable)}" if testable else
             " -- untested on real data until this is at least 1"))

    _print_model_gate(model_gate_record(CHAIN_PATH), args.models)

    # ── stamp-time attribution (correct) ────────────────────────────────
    print("by STAMP-TIME strategy_version (stamped_strategy_version -- the "
          "version that MADE the call; this is the correct attribution):")
    first = stats["first_stamped_cycle_date"]
    ua = stats["unattributable_return_stats"]
    n_ua = ua["win"][2] + ua["loss"][2]
    if first:
        why = f"stamped before {first}, the first graded cycle carrying stamped_strategy_version"
    else:
        why = ("no graded call on this chain carries stamped_strategy_version "
               "yet -- every graded call so far was stamped before the field existed")
    _print_block(f"UNATTRIBUTABLE -- {n_ua} of {n_graded} graded calls ({why})", ua)
    empties = []
    for sv, label in STAMP_SLICES:
        st = stats["stamp_time_return_stats"][sv]
        if args.all_slices or _has_calls(st):
            _print_block(f"{sv[:12]} ({label})", st)
        else:
            empties.append(sv[:12])
    _print_empties(empties)
    ut = stats["untracked_stamped_return_stats"]
    if _has_calls(ut):
        _print_block("stamped under a strategy_version not tracked as a freeze above", ut)
    if stats["stamp_version_conflicts"]:
        print(f"  CONFLICT: {stats['stamp_version_conflicts']} case(s) where entries "
              f"for the same asset+direction+night carry different "
              f"stamped_strategy_version -- stamp-time slices above are not "
              f"reliable until this is investigated")

    # ── grading-time attribution (known misattributed) ──────────────────
    marker = stats["attribution_marker_entry"]
    see = (f"see entry {marker}" if marker else
           "see the stamp-time attribution METHODOLOGY_CHANGE, not yet on this chain")
    print(f"by GRADING-TIME version (the version in force when the call was "
          f"graded -- known misattributed, {see}; kept so the defect stays visible):")
    empties = []
    for kind, value, key, desc in GRADING_SLICES:
        gs = stats[key]
        if args.all_slices or _has_calls(gs):
            _print_block(f"{kind} {value[:12]} -- {desc}; GRADING-TIME, known misattributed", gs)
        else:
            empties.append(value[:12])
    _print_empties(empties)

    # ── code versions ───────────────────────────────────────────────────
    print(f"code versions on record: {len(stats['code_versions'])}"
          + ("" if args.code_versions else " (list them with --code-versions)"))
    if args.code_versions:
        for cv, idx in sorted(stats["code_versions"].items(), key=lambda kv: kv[1]):
            is_sha = cv not in ("unknown", "(predates code_version)")
            label = cv[:12] if is_sha else cv
            print(f"  {label:23s} first appears at entry {idx}")

    if not (args.all_slices and args.code_versions and args.models):
        print("more detail:")
        print(FLAGS_HELP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
