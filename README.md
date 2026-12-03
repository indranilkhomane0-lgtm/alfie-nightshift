# Alfie Night Shift

An autonomous crypto signal pipeline that publishes its own track record —
wins, losses, no-calls, and failed nights — to a tamper-evident hash chain.

**The product is not the signals. The product is the record.**
You do not have to take anything here on faith. You can verify it yourself,
with one command and no dependencies.

## Verify the record yourself

    git clone https://github.com/indranilkhomane0-lgtm/alfie-nightshift
    cd alfie-nightshift
    python3 core/verify_chain.py

(`python3 nightshift/verify_chain.py` still works -- it forwards to the
path above.)

The default output fits one screen. It leads with chain validity, the
win/loss record with its expectancy, and the receipt summary. Per-version
slices with no graded calls are named on one line per section rather
than printed as empty blocks, and the code-version list is printed as a
count. Nothing is omitted, and two flags restore the full detail:

    python3 core/verify_chain.py --all-slices     # every per-version slice as a full block, empty ones included
    python3 core/verify_chain.py --code-versions  # every code_version and the entry it first appears at
    python3 core/verify_chain.py --full           # both

The output lists these flags at its end.

This recomputes every hash from genesis using Python's standard library only.
If any historical entry was edited, deleted, or reordered, it fails at that
exact line and tells you which one.

## How the record works

Each entry is appended to reports/chain.jsonl as:

    entry_hash = sha256(prev_hash + canonical_json(payload))

Genesis is 64 zeros. Because each entry commits to the one before it,
editing any past entry breaks every hash after it. There is no filtering
hook in the publisher — losses are written by the same code path as wins.

Starting at entry 13, every payload also carries the git HEAD commit SHA
and a flag for whether the working tree was dirty when the entry was
written, and both are inside the hashed payload, not bolted on afterward.
That means a change to how the system produces or grades its record shows
up as a specific commit at a specific entry, instead of an unexplained
shift in behavior partway through the file. If git isn't available at run
time, both fields record "unknown" rather than a guess — the record admits
when it can't identify itself, and still gets written either way. The 12
entries before that don't carry either field; verify_chain.py labels them
"(predates code_version)" rather than guessing a version for them.

The chain currently holds four entry types:

- **NIGHTLY_BRIEF** — the brief produced by that night's pipeline run
  (regime, ranked configs, live-health section), referenced by its own
  sha256 rather than embedded in full. The live-health section always
  reads "No strategies currently deployed" — see the disclosure below.
- **LABELED_OUTCOME** — a stamped prediction's graded result once its
  settle date arrives: WIN, LOSS, or NO_CALL
- **PIPELINE_FAILURE** — published when a nightly run doesn't complete, so
  a missed night is a recorded fact instead of a silent gap
- **METHODOLOGY_CHANGE** — a short, deliberately-written description of a
  change to how the system produces or grades its own record, published
  manually via `publish_chain.py --methodology "..."` at the moment the
  change is made

### One brief file was overwritten after it was chained

nightshift/briefs/brief_20260926.txt is not the file that was published.
Chain entry 276's brief_sha256 commits to the original, which a second,
manual same-day cycle overwrote. It is recoverable from git:

    git show 034f235:nightshift/briefs/brief_20260926.txt | shasum -a 256

That prints entry 276's brief_sha256. The file is not restored: the
correction goes forward. It is the only chained brief whose file differs
from its recorded hash. A chained brief can no longer be rewritten
(nightshift/brief_guard.py).

### Which strategy version made a call

core/verify_chain.py prints per-strategy-version results two ways. The
grading-time slices key on the strategy_version on each LABELED_OUTCOME,
which is the version in force when the call was *graded*, a hold period
after it was made. They are known to be misattributed. They are still
printed, labelled as such, so the defect stays visible. The stamp-time
section keys on `stamped_strategy_version`, the version recorded on the
prediction row when it was made, and is the correct attribution. It is
printed first and leads with the unattributable bucket. Calls
stamped before that field existed go to an explicit "unattributable"
bucket. No version is inferred or backfilled for them.

## Bitcoin anchoring

Since 2026-07-28, each new chain entry's hash is also timestamped to the
Bitcoin blockchain via the free OpenTimestamps calendar servers
(nightshift/anchor_ots.py, no cost, no API keys). The proof lives next to
the chain as `reports/ots/<entry_hash>.hash.ots`. Entries published before
that date have no proof file and are not anchored — only the hash chain
covers them. As of this writing, 2 of the chain's 13 entries have a proof.
The first entry to reach full Bitcoin confirmation anchored to block
**959944**:

    $ ots info reports/ots/4e010bc8...155a8.hash.ots
    File sha256 hash: 5d1c19cd94501fea70a6eca03b73be0b39ea61540b124fab7fb609c87aba5c0c
    ...
    verify BitcoinBlockHeaderAttestation(959944)
    # Bitcoin block merkle root 167a2db6641020a0f82a28ccce2e4970ee40f90bbf6053f809e3b28fc257e4ed

To confirm that proof actually belongs to this record and not some other
file, hash the proof's input yourself and compare:

    $ shasum -a 256 reports/ots/4e010bc8...155a8.hash
    5d1c19cd94501fea70a6eca03b73be0b39ea61540b124fab7fb609c87aba5c0c  ...

which matches "File sha256 hash" above, and the file's own content is the
entry_hash of a specific line in reports/chain.jsonl.

**The honest limit:** this proves the entry existed no later than block
959944 — it does not prove the entry is older than that, and it says
nothing about entries published after it. Anchoring only bounds one side.
Full verification of a proof also isn't the self-contained one-liner that
verify_chain.py is — `ots verify` needs either a local Bitcoin node or a
block explorer it can query, so it depends on infrastructure outside this
repo. It is a stronger claim than the hash chain alone, not a replacement
for it.

**Two entries were anchored late.** The entries published 2026-08-31 and
2026-09-01 were not stamped same-night: a network outage prevented
anchoring, and the failure went unhandled and unnoticed until the backlog
was stamped 2026-09-01 23:30 IST. Their proofs establish that those
entries existed before that later anchor time, not before their original
publication — for those two entries specifically, the hash chain alone is
what backs the original publication date.

## Predictions are stamped before the market moves

nightshift/stamp_prediction.py writes a concrete, gradeable claim to
reports/predictions.jsonl on the night it is made: asset, entry price,
direction, and a settle date 7 days out.

Every config that passes Monte Carlo gating that night gets its own stamped
prediction — across all three assets, not just the single top-ranked
config — with no selection step between what the system evaluates and what
enters the record. An asset with zero configs clearing the gates is
recorded with direction "none" rather than simply omitted, so a quiet night
for an asset is a stated fact, not a gap you have to notice on your own.

Every strategy in this repo is long-only, so the stamper never emits "short".
It emits "long" when the strategy's entry condition is true today, and "none"
when there is no entry signal. A third value, "neutral", also appears in the
record — see reports/predictions.jsonl for 2026-07-24 — and is graded
NO_CALL exactly like "none". Earlier versions of this section said only
"long" and "none" were possible; that was wrong, and the record disagreed
with it. The rule that matters is unchanged: anything other than "long" is
NO_CALL and is excluded from the corpus. The record must not claim a call the
system never made.

## Outcomes are graded by a fixed rule

nightshift/label_outcomes.py runs daily. When a settle date arrives, it
fetches that day's daily close from Binance — the same source as the entry
price — and grades against a rule declared in advance and never changed
retroactively:

    long -> WIN if settle_close > entry_price, else LOSS
    none -> NO_CALL (excluded from the corpus entirely)

The labeled outcome is then chained. NO_CALL exists so the record never
takes credit for a call it did not make.

Two properties of that rule, stated rather than left to be discovered:

**A flat close is a LOSS.** The comparison is strictly greater-than, so
`settle_close == entry_price` grades LOSS, not WIN and not a draw. There is
no draw category. At these price scales exact equality is vanishingly
unlikely, and grading a flat outcome as a loss is the conservative
direction — but it is an asymmetry, it is in the code, and it should not be
something a reader finds by reading `grade()` themselves.

**Grading happens the day after the settle date, not on it.** A daily close
does not exist until its UTC day has ended; Binance returns an in-progress
candle whose "close" is merely the last trade so far. `fetch_settle_close()`
returns None until the settle day's bar is final, and the due-check requires
the settle date to be strictly before today. So a prediction settling on the
3rd is graded on the 4th. An outcome that has not appeared on its settle
date is the rule working, not the labeler failing.

## The nightly pipeline

Seven stages, run against BTC/USDT, ETH/USDT, and SOL/USDT on Binance:

1. Ingest — 500 days of OHLCV plus derivatives signals
2. Collect pending outcomes — intended to pull results from
   live-monitored configs. In the current code this is a no-op every
   night: see "Known defect — live monitoring never runs" below.
3. Regime classification — 4-state HMM (low-vol bull, high-vol bull,
   choppy/ranging, crisis/bear); each regime gates which strategy families
   are eligible to run at all
4. Walk-forward optimisation — intended to be an out-of-sample parameter
   search per family per asset, with a minimum OOS Sharpe floor. The
   parameter-selection step is not actually held out from the data it's
   later scored against: see "Known defect — WFO metrics are not
   genuinely out-of-sample" below.
5. Monte Carlo gating — 5 gates covering noise, slippage, parameter
   perturbation, and block resampling; a config must pass all five
6. Ranking — the published order is GT-Score, highest first. The
   trained meta-model ranks the same configs every night in shadow only.
   Its ordering is shown in a marked shadow section of the brief and
   chained as structured data, and it is never used for the published
   order. It first trained on real data on 2026-10-19 (chain entry 432),
   and across its two real fits it scored a cross-validated AUC of 0.505
   and 0.552 (R² about −2.4): no demonstrated skill. Until 2026-10-26
   ranking didn't order anything at all: see "Fixed defect — ranking
   never ordered the brief" below.
   Approval gate (chain entries 552 and 553): a retrain never replaces
   the model in use. It writes a candidate, chained as MODEL_CANDIDATE
   with status PENDING_APPROVAL, and the watchdog pings once. Only a
   candidate approved by hand ranks, and only in shadow: run
   `./venv/bin/python nightshift/approve_model.py <hash>` at a terminal,
   retype the hash, and it chains MODEL_APPROVED. With no approved
   model there is no shadow ranking. The published order is GT-Score
   either way. `core/verify_chain.py --models` lists which model ranked
   in shadow each night.
7. Live monitor + brief — intended to run decay checks and auto-suspend
   before the brief is written and chained. Neither has ever executed;
   the brief is still written and chained every night regardless.

### Known defect — live monitoring never runs

`LiveMonitor.register()` (nightshift/live_monitor.py) is the method that
adds a deployed config to the monitor's tracking dict. It has never been
called from anywhere in the pipeline, in any commit since the system's
first commit, 607da1f ("Add Alfie Night Shift — 7-stage autonomous
overnight cycle", 2026-06-18). The monitor's internal dict is therefore
always empty, which means:

- Stage 2 (`collect_pending_outcomes`) never has any live performance to
  read, so it never writes a `survived` or `decay_ratio` label onto a
  corpus row. As of this writing, zero of the real rows in `corpus.db`
  have ever received either label.
- Stage 7's decay checks and drawdown-based early-stop
  (`LiveMonitor.check()`) have never run on a real config, no row has
  ever been written to the `live_monitor` table, and the auto-suspend
  branch in `cycle.py` has never fired.
- The meta-model's real-data training path requires 30 distinct labeled
  settle dates, which requires the labels above. It has therefore never
  trained on real data and cannot graduate out of fallback mode until
  this is fixed — not merely because the corpus is still small, but
  because nothing on the real path currently produces the label at all.
  (Training has occurred exactly once, on 60 fully synthetic `DEMO_*`
  rows seeded by `run_nightshift.py --demo`, which write the labels
  directly and bypass `LiveMonitor` entirely; that run is not part of
  the real corpus.)

This is disclosed on the chain as a METHODOLOGY_CHANGE entry published
2026-08-01. It is a disclosure, not yet a fix — `register()` is still
unwired as of this commit.

### Known open issue — `run_nightshift.py --demo` pollutes the real corpus and model

`cmd_demo()` (run_nightshift.py) seeds 60 fully synthetic `DEMO_*` rows
directly into the real `corpus.db` (via `insert_config_entry()` and
`update_live_outcome()`, bypassing `LiveMonitor` entirely) and then
calls `MetaModel.train(force=True)`, which saves straight to the real
`MODEL_PATH` (`nightshift/meta_model.pkl`). This is a documented,
intentional manual-testing tool, not a bug in itself — but it is the
same defect *class* disclosed on the chain as the fourth instance of
"a check or signal silently reporting the wrong thing because
something else wrote into it" (`tests/test_meta_model.py` writing to
the same pickle without patching `MODEL_PATH`), through a door
`tests/run_isolated.py`'s test-suite lockdown doesn't cover at all —
and it's worse here, because it injects fabricated rows into the
corpus the model actually trains on, not just the model artifact
itself. Running `--demo` again after a clean graduation would
reintroduce exactly the same kind of pollution this file's "Known
open issue" neighbor above already cost the project eight days of an
undetected real training event for.

Not fixed in this pass, deliberately queued rather than built: the
likely right fix is a separate corpus/model path for `--demo` (so it
never touches the real `corpus.db` or the real `MODEL_PATH` at all),
not making the in-place write "safer" — the same lesson the test-suite
fix already drew (patch the path, don't harden the write).

### Known open issue — `run_nightshift.py` writes a real log file at import time

Module-level `logging.basicConfig(...)` (near the top of
run_nightshift.py) opens a real `logging.FileHandler` against
`nightshift/logs/cycle_<today>.log` the instant the module is
imported — not when a cycle actually runs. Found when
`tests/test_run_nightshift.py` became the first test to import
`run_nightshift.py` directly: `tests/run_isolated.py`'s lockdown
caught the write immediately (`PermissionError`), since import-time is
not something a per-test `mock.patch` can intercept before the fact.
Worked around on the test side only (`logging.FileHandler` redirected
for the duration of that one import) — `run_nightshift.py` itself is
unchanged. Noted here, not fixed, alongside the two other known
issues on this list: the broken `venv/bin/pip` shebang
(`tests/run_isolated.py`'s docstring) and `--demo`'s corpus/model
pollution above.

### Fixed defect — ranking never ordered the brief (2026-06-18 to 2026-10-26)

From the initial commit, 607da1f (2026-06-18), `MetaModel.rank()`
(nightshift/meta_model.py) returned its scores already sorted.
nightshift/cycle.py then reordered the configs by position in that list,
as if it were still in input order. The reorder was therefore always the
identity. The published #1 was simply the first config out of the Monte
Carlo gate, and each config's META line showed the score of a different
config. Neither the GT-Score fallback nor the trained model ever ordered
a brief. `rank()` now returns `(index, score)` pairs, the configs are
reordered from those pairs, and every META line names the config it
scored (`scored=<config_id>`). nightshift/self_audit.py checks every
brief published after the fix. Which configs get stamped was never
affected: every config that passes Monte Carlo gating and has a live
entry signal is stamped, whatever its rank. Briefs from before the fix
are not edited.

### Fixed defect — WFO metrics were not genuinely out-of-sample (2026-06-18 to 2026-08-04)

From the system's initial commit, 607da1f (2026-06-18), through
2026-08-04, `WFOEngine.optimise()` (nightshift/wfo_engine.py) set
`train_all = prices` — the full ~500-day price series for the asset, not
a slice held out from any fold. The Optuna objective scored every
candidate parameter set by running it against that full series in one
global study, and the winning parameters were selected purely by that
full-history score. Only afterward were the already-chosen parameter sets
re-evaluated on windowed fold slices drawn from the same series, and
those returns were the ones labeled OOS and used for `sharpe_oos`,
`gt_score_oos`, `max_dd_oos`, `sortino_oos`, `calmar_oos`, and
`win_rate_oos`.

Because parameter selection already used performance on the very days
later scored as "out-of-sample," those days were never actually held
out, and `MIN_OOS_SHARPE` filtered on an inflated metric rather than a
genuine holdout Sharpe. Every `sharpe_oos`, `gt_score_oos`, and
`max_dd_oos` figure printed in a brief or written to a corpus row, for
every night this system ran between 2026-06-18 and 2026-08-04, should be
read as in-sample-influenced, not as a true holdout result.

This did **not** affect the integrity of the record itself. Predictions
were still stamped before settlement with a fixed entry price and settle
date (nightshift/stamp_prediction.py), and graded afterward against real
Binance closes by a rule fixed in advance and never changed retroactively
(nightshift/label_outcomes.py). The WIN/LOSS/NO_CALL grading on the chain
never depended on `wfo_engine.py` and was unaffected. This was a defect
in how candidate configs were scored and selected, not a tampering or
grading-integrity issue. It was disclosed on the chain as a
METHODOLOGY_CHANGE entry published 2026-08-01, before the fix existed.

**As of 2026-08-04, `WFOEngine.optimise()` is walk-forward for real.**
Each fold now runs its own Optuna study, scored only on `prices` strictly
before that fold's own test window (`train_end = ts - WFO_EMBARGO_DAYS`),
with a 7-day embargo (`WFO_EMBARGO_DAYS`, matching the prediction hold
period, `stamp_prediction.HOLD_DAYS`) so the training tail is never
immediately adjacent to a window a live system would still consider
unsettled. Folds no longer overlap (`WFO_STEP_DAYS` == `WFO_TEST_DAYS` ==
28, down from a 14-day step) so a given calendar day belongs to exactly
one fold's test window — the earlier, overlapping design covered the same
unique OOS days but could pool a day shared by two adjacent folds into a
parameter set's sample twice, inflating `sharpe_oos` and `n_trades`
sample size without adding independent evidence. Verified empirically at
the time of the fix, against the shipped `WFO_STEP_DAYS=28`: at
`OHLCV_DAYS=500` this generates 11 folds, 10 of them usable after the
embargo drops the first; poisoning a single fold's own held-out window
never changed that fold's own selected parameters, checked across all 10.

**What this fix does not yet address.** `OPTUNA_TRIALS` trials are split
across folds and only the best candidate surviving `MIN_OOS_SHARPE` per
run reaches the top-N list — so even a genuinely out-of-sample
`sharpe_oos` is still a maximum over many tried configurations, which
runs optimistic relative to a single blind trial. As of this fix, every
`WFOResult` — and every corpus row and stamped prediction derived from
one — now records `wfo_n_trials` and
`wfo_n_candidates_surviving_min_sharpe` alongside the metrics themselves,
so that multiplicity is visible in the record instead of hidden behind a
single number. No deflated-Sharpe correction is applied yet; this is
disclosure of the remaining bias, not a fix for it.

A METHODOLOGY_CHANGE chain entry documenting this fix and its date is
published separately.

## What replay actually covers

core/reproduce.py re-runs a past night from archived inputs and compares
its calls with what was stamped. It covers less than that sounds like:

- **Without flags, it only replays nights since the current
  strategy_version.** It refuses any night recorded under a different
  strategy_version. `--allow-strategy-mismatch` overrides this, and the
  tool itself says such a run is not a verification.
- **Each generation move resets that window to zero.** Any change to a
  file in nightshift/strategy_version.py's STRATEGY_VERSION_FILES moves
  strategy_version. From then on, every earlier night needs the override.
- **A full replay also needs every asset's OHLCV archived for that
  night.** From 2026-10-27, every asset's bars are archived every night
  the fetch succeeds. Before that, only assets that stamped a prediction
  were archived, so most earlier nights can't be fully replayed. The
  archive holds three nights from that period, and only 2026-10-07 has
  all three assets.
- **`--splice-live-candle` has never run end-to-end on real data.** It
  needs night N+1's archive to supply night N's live candle. No archived
  night N has an archived night N+1, so it is covered by the fixtures in
  tests/test_reproduce.py only.
- **The comparison matches predictions by config_id**, per asset. It
  needs the same set of configs on both sides, with every compared field
  equal. Until 2026-10-26 it compared only the first prediction stamped
  per asset, so it depended on stamp order and could compare two
  different configs.

## When a night runs, and the window it reads

The cycle names its night from the machine's local date (cycle_id,
cycle_date, the archive key). It cuts closed bars by the UTC date, and a
daily bar closes at 00:00 UTC. The two agree only if the run starts after
the UTC close and the local date has already rolled over to the UTC date.

- **Schedule.** launchd fires at 05:35, 05:50, 06:10, 07:00 and 08:00 IST.
  The first slot was 05:30 until 2026-10-28, and 05:30 IST is 00:00:00 UTC
  exactly. All margin past the close came from startup time, which got as
  low as 6 seconds.
- **Preflight.** run_nightshift.py refuses to build a cycle unless it is
  at least 30 seconds past 00:00 UTC and the local date equals the UTC
  date. It exits with code 3 before any side effect. run_and_publish.sh
  then sends an ntfy alert and publishes no PIPELINE_FAILURE, because that
  entry would be keyed to a UTC date that has already settled. The next
  fire retries.
- **On the record.** Each NIGHTLY_BRIEF carries two fields:
  - `payload.run` records the start instant, seconds past the UTC close,
    the UTC and local dates, the local timezone, and cycle_id.
  - `payload.input_window` records each asset's last closed bar and bar
    count, read from the OHLCV archive (`ohlcv.csv.gz` in reports/archive/)
    rather than from the cycle.

  A stale archive therefore shows up as a mismatch. Self-audit check 13
  re-checks every brief from the introducing METHODOLOGY_CHANGE on: the
  margin was met, the UTC date at start is the brief's date, and every
  asset's last closed bar is the night before.
- **Installing the schedule.** The plists in launchd/ in this repo are
  the source of truth. macOS loads ~/Library/LaunchAgents/ at login, so
  they are installed there as copies and loaded from there. After
  editing either, install and reload both:

      cp -p launchd/*.plist ~/Library/LaunchAgents/
      for job in com.alfie.nightshift com.alfie.nightshift.watchdog; do
        launchctl bootout gui/$(id -u)/$job
        launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$job.plist
      done

  Self-audit check 14 fails if any of
  these disagree: the repo plists, the installed copies, and the
  calendar intervals of the loaded jobs. It also fails if any other
  com.alfie.* file sits in LaunchAgents.

## Honest limitations

- Paper only. No live capital has ever been deployed. Nothing here is a
  claim about realised returns.
- The record is weeks old, not years. Any track record this short is
  statistically weak. That is the point of publishing it from day one
  rather than after it looks good.
- The meta-model is in fallback mode. It requires 30 distinct settle dates
  with a labeled outcome before it trains on real data, not 30 labeled
  rows — several configs stamped the same night are correlated (same
  market data, same regime) and carry roughly one night's worth of
  independent evidence between them, not one row's worth each. As of
  2026-08-02 it has zero, and ranking is a heuristic (GT-Score), not a
  learned model.

  **Graduating it would change very little, and this repo previously
  implied otherwise.** Since multi-config stamping began on 2026-07-30,
  *every* config that clears Monte Carlo gating is stamped and graded —
  not just the top-ranked one. The meta-model's ranking therefore decides
  which three configs are displayed in the nightly brief, and nothing
  else. It does not decide what is stamped, what is graded, what is
  chained, or what is published. Earlier versions of this file described
  meta-model graduation as the system's main blocker; that was true when
  one config per night was stamped and ranking selected it, and it stopped
  being true when multi-config stamping landed. The roadmap was not
  updated at the time. It is now.

  How long graduation would take, measured rather than estimated: over
  2026-07-24 to 2026-08-02, 55 configs cleared all five MC gates and 12
  had a live entry signal (21.8%). Three of eight nights produced at least
  one gradeable (`long`) prediction. Since graduation counts distinct
  settle dates, stamping more configs per night cannot accelerate it —
  only the share of *nights* with at least one firing signal matters. At
  the observed rate that is roughly 79 productive nights, about three
  months, and two of those three gradeable nights were later voided.

- The previous entry in this list claimed the meta-model "cannot leave
  fallback as the code currently stands," because `LiveMonitor.register()`
  was never called. That specific blocker no longer applies: as of
  2026-08-02 the meta-model trains on WIN/LOSS outcomes from
  `reports/predictions.jsonl` rather than on a decay ratio derived from
  live monitoring, so `LiveMonitor` is not on the path at all. See the
  2026-08-02 METHODOLOGY_CHANGE chain entry. `LiveMonitor` remains
  unwired and is now vestigial rather than blocking.
- The WFO "out-of-sample" Sharpe/GT-Score/max-drawdown figures were not
  genuine holdout results from 2026-06-18 through 2026-08-04 — parameter
  selection used the same data later scored as OOS. As of 2026-08-04,
  `WFOEngine.optimise()` selects parameters per fold using only data
  strictly before that fold's own test window, so this specific defect is
  fixed; every WFO metric published before that date should still be read
  as in-sample-influenced. A separate, smaller bias remains and is not
  yet corrected for: the best of many trials is still an optimistic
  estimate relative to one blind trial. `wfo_n_trials` and
  `wfo_n_candidates_surviving_min_sharpe` are now recorded on each config
  so that multiplicity is visible rather than hidden. See "Fixed defect —
  WFO metrics were not genuinely out-of-sample" above; the fix is
  disclosed there and will be chained as a METHODOLOGY_CHANGE entry
  separately.
- Roughly half of all asset-nights produce no config that clears Monte
  Carlo gating. That is the gating doing its job, not a malfunction — but
  it's also why the record accumulates slowly.
- Separately, and more limiting: of the configs that *do* clear gating,
  only 21.8% had a live entry signal on the night they were stamped (12 of
  55, 2026-07-24 to 2026-08-02). A config can pass every gate and still
  emit `none` because its entry condition — an RSI band, a z-score
  threshold — simply is not true that day. That is correct behaviour, not
  a defect, but it means the gates are not what limits how fast the record
  accumulates gradeable outcomes. Loosening them would add configs that
  mostly still would not fire.
- Long-only. No shorting, in any market condition.
- One laptop, one person. No redundancy. Missed nights have happened and are
  published as PIPELINE_FAILURE entries.
- `meta_model.feature_importances()` zips `FEATURE_COLS` against a loaded model's `feature_importances_` with no feature-schema stored in the pickle, so editing `FEATURE_COLS` after a model has trained would silently misalign importance labels against values rather than raising — no model exists on disk today, so this is a documented future hazard, not a current defect.

## Current state

The chain holds NIGHTLY_BRIEF, LABELED_OUTCOME, PIPELINE_FAILURE,
METHODOLOGY_CHANGE, and VOID_DECISION entries. Multi-config stamping —
every MC-passed config, not just the top pick — begins with the
2026-07-30 cycle; the change itself is documented in a METHODOLOGY_CHANGE
chain entry. The meta-model needs 30 distinct settle dates with a labeled
outcome before it trains on real data and has none yet — and, per the
2026-08-01 METHODOLOGY_CHANGE entry, cannot acquire any under the current
code, since the live-monitoring step that would label them is never
invoked (see "Known defect — live monitoring never runs" above).

Entry counts, open predictions, and labeled outcomes change every night —
run `python3 core/verify_chain.py` for the live numbers rather than
trusting a count written here.

## Layout

    nightshift/cycle.py             the 7-stage nightly pipeline
    nightshift/stamp_prediction.py  writes the gradeable claim
    nightshift/label_outcomes.py    grades it 7 days later
    nightshift/publish_chain.py     appends to the hash chain
    core/verify_chain.py            recomputes it from genesis (nightshift/verify_chain.py is a compat shim that forwards here)
    nightshift/anchor_ots.py        timestamps entry hashes to Bitcoin
    reports/chain.jsonl             the record
    reports/predictions.jsonl       open and settled predictions
    reports/ots/                    OpenTimestamps proofs, one per anchored entry (since 2026-07-28)

## Run it

    python3 run_nightshift.py             # full cycle, live Binance data
    python3 nightshift/label_outcomes.py  # grade anything that has settled
    python3 core/verify_chain.py          # check the chain (--full for every slice and code version)
    python3 tests/run_isolated.py         # run the test suite (see below)

### Running the test suite

Always `python3 tests/run_isolated.py`, never `python3 -m unittest discover`
directly. Four separate times, a test wrote to a real production path
instead of its own tmpdir (`nightshift/meta_model.pkl` and
`nightshift/logs/watchdog.log`, both gitignored, so `git status` never
showed it) because a `mock.patch` was missing. `run_isolated.py` chmod's
`nightshift/`, `reports/`, and `core/` read-only for the run -- any write
by any mechanism (`pathlib`, `open()`, `sqlite3.connect()`, `gzip.open()`)
fails loudly inside the offending test instead of silently succeeding --
and diffs a file-hash manifest before/after as a backstop. `self_audit.py`
checks that this file still exists and that this README still points at
it, not at raw `unittest discover`.
