import json, logging, os, time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
import numpy as np
import pandas as pd
import ccxt

from nightshift.config import (ASSETS, EXCHANGE_ID, OHLCV_DAYS,
    BRIEF_DIR, LOG_DIR, REGIME_NAMES, META_LIVE_WINDOW, OPTUNA_TRIALS)
from nightshift.db import (init_db, log_cycle_start, log_cycle_end,
    log_cycle_error, insert_config_entry, labeled_prediction_date_count)
from nightshift.regime_engine import RegimeEngine, compute_hmm_features
from nightshift.wfo_engine import WFOEngine
from nightshift.mc_gate import run_mc_gates
from nightshift.meta_model import (get_meta_model, rank_by_gt_score,
    list_candidates, chained_model_hashes)
from nightshift.brief_guard import assert_not_chained, write_brief
from nightshift.archive_ohlcv import archive_closed_bars
from core.bar_calendar import is_utc_daily_bar_complete
from nightshift.live_monitor import LiveMonitor
from nightshift.strategies import STRATEGY_REGISTRY
from nightshift.derivatives import get_all_signals_with_status

log = logging.getLogger(__name__)

# No graduation sidecar any more. The one fallback -> trained transition
# happened on 2026-10-19 (entry 432), and since the approval gate a
# retrain writes a candidate (chained as MODEL_CANDIDATE by
# publish_chain.py --candidates), never a live model -- there is no
# "became trained" moment for cycle.py to detect. publish_chain.py
# --graduation stays in run_and_publish.sh and finds no sidecar.

# ── Real Binance OHLCV fetcher ────────────────────────────────────────────────

def load_price_data(asset: str, days: int = OHLCV_DAYS, status: dict = None,
                     allow_synthetic: bool = False) -> pd.DataFrame:
    """Real Binance OHLCV. On failure, aborts the cycle by raising rather
    than substituting fabricated prices -- a missing night is honest, a
    night of invented prices that fed real gating decisions is not. The
    only way to get fake data back is allow_synthetic=True, which nothing
    in the nightly path ever passes; it exists solely for offline testing
    (see run_nightshift.py --allow-synthetic-prices)."""
    try:
        exchange = ccxt.binance({"enableRateLimit": True})
        since    = exchange.milliseconds() - days * 24 * 60 * 60 * 1000
        ohlcv    = exchange.fetch_ohlcv(asset, "1d", since=since, limit=days)
        df       = pd.DataFrame(ohlcv,
                       columns=["timestamp","open","high","low","close","volume"])
        df.index = pd.to_datetime(df["timestamp"], unit="ms")
        df       = df[["open","high","low","close","volume"]].astype(float)
        log.info("Fetched %d bars for %s from Binance", len(df), asset)
        if status is not None: status[asset] = True
        return df
    except Exception as e:
        if status is not None: status[asset] = False
        if allow_synthetic:
            log.warning("Binance fetch failed for %s: %s — using synthetic "
                        "fallback (allow_synthetic=True, offline test mode)",
                        asset, e)
            return _synthetic(asset, days)
        log.error("Binance fetch failed for %s: %s — aborting cycle "
                  "(synthetic fallback disabled)", asset, e)
        raise RuntimeError(f"price fetch failed for {asset}, refusing to "
                            f"proceed on fabricated data: {e}") from e

def _synthetic(asset: str, days: int) -> pd.DataFrame:
    """Offline-testing-only fallback. Never called from the nightly path --
    see load_price_data's allow_synthetic gate."""
    np.random.seed(hash(asset) % 2**31)
    ret   = np.random.normal(0.001, 0.03, days)
    close = 100 * np.cumprod(1 + ret)
    dates = pd.date_range(end=date.today(), periods=days, freq="D")
    return pd.DataFrame({"open":close*0.999,"high":close*1.01,
                         "low":close*0.99,"close":close,
                         "volume":np.abs(np.random.normal(1e8,2e7,days))},index=dates)

def load_derivatives_signals(asset: str) -> dict:
    """Placeholder — wire in Coinalyze/Coinglass API here later."""
    return {"funding_rate":0.01,"oi_trend_7d":0.02,"exchange_flow_7d":-0.01,
            "longshort_ratio":0.52,"btc_dominance_delta":0.0}

# ── Brief formatter ───────────────────────────────────────────────────────────

def _apply_ranking(ranked, mc_passed, cfg_dicts):
    """Reorder mc_passed and cfg_dicts into rank() order and return
    them with their scores. Every element comes from the same
    RankedConfig, so a config can never be paired with another config's
    score -- the defect this replaced (re-sorting an already-sorted
    score list by position) made the reorder the identity and attached
    every brief's META lines to the wrong configs."""
    return ([mc_passed[r.index] for r in ranked],
            [cfg_dicts[r.index] for r in ranked],
            [r.score for r in ranked])


def _published_and_shadow(meta, cfg_dicts, regime_state, gt_scores):
    """Published order is GT-Score (rank_by_gt_score). The trained
    meta-model, when there is one, ranks the same configs in shadow:
    recorded in the brief and the chained payload, never used for the
    published order. Returns (published RankedConfigs, shadow records)
    where shadow is a best-first list of (config_id, MetaRankScore), or
    None while the model is untrained."""
    published = rank_by_gt_score(cfg_dicts, gt_scores)
    if not meta._trained:
        return published, None
    shadow = [(cfg_dicts[r.index]["config_id"], r.score)
              for r in meta.rank(cfg_dicts, regime_state, gt_scores)]
    return published, shadow


def _model_info(meta) -> dict | None:
    """The approved model that ranked in shadow tonight, or None. hash
    names it (nightshift/meta_model.py approved_model_hash()): before the
    approval gate no night's model was identified by hash."""
    if not meta._trained:
        return None
    return {"n_train": meta._n_train, "cv_auc": meta._cv_clf, "cv_r2": meta._cv_reg,
            "hash": meta._model_hash}


def _unapproved_candidates() -> list[str]:
    """Hashes of valid candidates with no MODEL_APPROVED on the chain."""
    approved = set(chained_model_hashes("MODEL_APPROVED"))
    return [c["hash"] for c in list_candidates() if c["hash"] not in approved]


def _ranking_record(published_scores, shadow, model_info, unapproved=None) -> dict:
    """Both orderings, in full, for the chained NIGHTLY_BRIEF payload
    (nightshift/publish_chain.py --brief), so they can be compared later
    without re-running anything. model_gate names the model that ranked
    in shadow tonight (approved_model_hash, None = no shadow ranking)
    and the candidates not approved -- what core/verify_chain.py reports
    per night."""
    return {
        "model_gate": {
            "approved_model_hash": (model_info or {}).get("hash"),
            "unapproved_candidates": list(unapproved or []),
            "shadow_requires_approval": True,
        },
        "published_order": {
            "basis": "gt_score",
            "configs": [{"config_id": ms.config_id, "gt_score": ms.rank_score}
                        for ms in published_scores],
        },
        "shadow_order": None if shadow is None else {
            "basis": "meta_model",
            "used_for_published_order": False,
            "model": model_info,
            "configs": [{"config_id": cid, "rank_score": ms.rank_score,
                         "survival_prob": ms.survival_prob,
                         "predicted_decay": ms.predicted_decay,
                         "uncertainty": ms.uncertainty,
                         "model_active": ms.model_active}
                        for cid, ms in shadow],
        },
    }


def _brief(cycle_id, regime, top_configs, monitor_statuses, meta_scores,
           corpus_n, duration, shadow=None, model_info=None, unapproved=None):
    now   = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "="*68,
        "  ALFIE — NIGHT SHIFT MORNING BRIEF",
        f"  Cycle #{cycle_id}  ·  {now}  ·  {duration:.0f}s",
        "="*68, "",
        "── REGIME ─────────────────────────────────────────────────────────",
        f"  {regime.state} — {regime.name.upper()}  "
        f"P={regime.probability:.0%}  days_in={regime.days_in_state}  "
        f"trans_p={regime.transition_p:.0%}",
        f"  Size mult: {regime.size_mult:.0%}  Vol target: {regime.vol_target:.0%} ann",
        f"  Eligible: {[k for k,v in regime.eligible_families.items() if v]}",
        "",
    ]
    if model_info:
        lines += [
            "── META-MODEL (SHADOW — NOT USED FOR THE PUBLISHED ORDER) ──────────",
            f"  Shadow only, untrained-quality: n={model_info['n_train']}, "
            f"cross-validated AUC={model_info['cv_auc']:.3f}, R²={model_info['cv_r2']:.3f}.",
            "  No demonstrated skill. Its ranking is recorded below, not used.",
            f"  Approved model: {(model_info.get('hash') or '?')[:12]}",
            f"  Labeled corpus: {corpus_n} distinct dates",
        ]
    else:
        lines += [
            "── META-MODEL ──────────────────────────────────────────────────────",
            "  No approved model: shadow ranking off.",
            f"  Candidates awaiting approval: {len(unapproved or [])}"
            + (f" ({', '.join(h[:12] for h in unapproved)})" if unapproved else ""),
            f"  Labeled corpus: {corpus_n} distinct dates.",
        ]
    lines += [
        "",
        "── TOP CONFIGURATIONS (published order: GT-Score) ──────────────────",
    ]
    if not top_configs:
        lines.append("  No configs passed all gates tonight.")
    for i,(cfg,ms) in enumerate(zip(top_configs,meta_scores),1):
        mc = cfg.mc_results
        # param_stability is the 999.0 sentinel whenever fold_sharpes has
        # under 2 observations (nightshift/wfo_engine.py) -- non-overlapping
        # folds mean most configs recur in only one fold now, so most
        # briefs would otherwise print the literal sentinel as if it were
        # a real number.
        stability_str = (f"{cfg.param_stability:.3f}"
                          if len(cfg.fold_sharpes) >= 2 else "n/a")
        lines += ["",
            f"  [{i}] {cfg.config_id}",
            f"      WFO  Sharpe={cfg.sharpe_oos:.2f}  Sortino={cfg.sortino_oos:.2f}"
            f"  MaxDD={cfg.max_dd_oos:.1%}",
            f"      GT={cfg.gt_score_oos:.3f}  stability_σ={stability_str}",
            f"      MC   G1={mc.get('gate1_p10',0):.2f}"
            f" G2={mc.get('gate2_p10',0):.2f}"
            f" G3={mc.get('gate3_p10',0):.2f}"
            f" G4={mc.get('gate4_p10',0):.2f}"
            f" G5_sens={mc.get('gate5_sensitivity',0):.2f}",
            f"      RANK GT-Score={ms.rank_score:.3f}  (published order)  scored={ms.config_id}",
            f"      Params: {json.dumps(cfg.params)}",
        ]
    if shadow:
        published_pos = {cfg.config_id: i for i, cfg in enumerate(top_configs, 1)}
        lines += ["",
            "── META-MODEL SHADOW RANKING (NOT USED FOR THE PUBLISHED ORDER) ────"]
        for k, (cid, ms) in enumerate(shadow[:3], 1):
            pos = published_pos.get(cid)
            lines.append(f"  shadow #{k}  {cid}  "
                         f"(published {'#' + str(pos) if pos else 'below top 3'})")
            lines.append(f"      {ms.explain()}")
        same = bool(top_configs) and shadow[0][0] == top_configs[0].config_id
        lines.append(f"  Shadow #1 is published #1: {'yes' if same else 'no'}")
    lines += ["",
        "── LIVE HEALTH ─────────────────────────────────────────────────────",
    ]
    if not monitor_statuses:
        lines.append("  No strategies currently deployed.")
    for ms in monitor_statuses:
        if ms:
            lines.append(f"  {ms.emoji} {ms.config_id}: {ms.status.upper()} — {ms.message}")
    lines += ["",
        "── ACTION REQUIRED ─────────────────────────────────────────────────",
        "  Review top config above. Confirm or reject before any live change.",
        "  System is PAPER-ONLY. No positions executed without your approval.",
        "","="*68,
        "  ⚠  NOT FINANCIAL ADVICE. Research and educational use only.",
        "="*68,
    ]
    return "\n".join(lines)

# ── Main cycle ────────────────────────────────────────────────────────────────

class NightShiftCycle:
    def __init__(self, cycle_id=None, live_monitor=None, allow_synthetic_prices=False):
        self.cycle_id   = cycle_id or int(date.today().strftime("%Y%m%d"))
        self.monitor    = live_monitor or LiveMonitor()
        self.regime_eng = RegimeEngine()
        self.meta       = get_meta_model()
        # Offline-testing-only escape hatch -- see load_price_data. The
        # nightly path (run_and_publish.sh -> run_nightshift.py with no
        # flags) never sets this, so a real fetch failure always aborts
        # the cycle instead of running gates on fabricated prices.
        self.allow_synthetic_prices = allow_synthetic_prices

    def run(self):
        t0 = time.time()
        # Before any side effect: a cycle whose brief is already chained
        # must not run at all (nightshift/brief_guard.py).
        assert_not_chained(BRIEF_DIR / f"brief_{self.cycle_id}.txt")
        init_db()
        log_cycle_start(self.cycle_id, str(date.today()))
        log.info("▶ Night shift cycle %d", self.cycle_id)
        try:
            path = self._stages(t0)
        except Exception as e:
            log.exception("Cycle failed: %s", e)
            log_cycle_error(self.cycle_id, str(e))
            raise
        log.info("✓ Cycle %d complete in %.0fs → %s",
                 self.cycle_id, time.time()-t0, path)
        return path

    def _stages(self, t0):
        # Stage 1 — ingest
        log.info("Stage 1/7: Fetching market data from Binance …")
        price_status = {}
        prices  = {a: load_price_data(a, status=price_status,
                                       allow_synthetic=self.allow_synthetic_prices)
                   for a in ASSETS}
        signals, signal_status = {}, {}
        for a in ASSETS:
            signals[a], signal_status[a] = get_all_signals_with_status(a)
        log.info("  %d assets loaded", len(ASSETS))
        # Archive every asset's closed-bar window every night, not only the
        # assets that go on to stamp: full replay (core/reproduce.py) needs
        # all of ASSETS, and tying it to every asset happening to stamp made
        # it a coincidence. Same window and filter stamp_prediction.stamp()
        # hashes (same DataFrame, same is_utc_daily_bar_complete cut, same
        # date), so stamp()'s own archive call is then a per-run no-op.
        # Real fetches only -- never synthetic test-mode prices.
        for a in ASSETS:
            if price_status.get(a):
                df = prices[a]
                archive_closed_bars(a, df[[is_utc_daily_bar_complete(i) for i in df.index]],
                                    EXCHANGE_ID, date.today().isoformat())

        # Stage 2 — collect pending outcomes
        log.info("Stage 2/7: Collecting pending live outcomes …")
        self.meta.collect_pending_outcomes(
            self.monitor.live_performance_snapshot(), {}, {})

        # Stage 3 — regime
        log.info("Stage 3/7: Regime classification …")
        btc  = prices["BTC/USDT"]
        feats= compute_hmm_features(btc)
        self.regime_eng.fit(feats)
        regime = self.regime_eng.classify(feats)
        log.info("  → %d — %s (P=%.2f, days_in=%d)",
                 regime.state, regime.name, regime.probability, regime.days_in_state)

        # Stage 4 — WFO
        log.info("Stage 4/7: Walk-forward optimisation …")
        eligible = [k for k,v in regime.eligible_families.items() if v]
        log.info("  Eligible: %s", eligible)
        all_results = []
        n_each = max(40, OPTUNA_TRIALS // max(len(eligible)*len(ASSETS),1))
        for family in eligible:
            spec = STRATEGY_REGISTRY.get(family)
            if not spec: continue
            for asset in ASSETS:
                eng = WFOEngine(spec["fn"], spec["param_space"], family, n_top=5)
                all_results.extend(eng.optimise(asset, prices[asset], n_each))
        log.info("  %d configs passed min-Sharpe", len(all_results))

        # Stage 5 — MC gating
        log.info("Stage 5/7: Monte Carlo gating …")
        mc_passed = []
        for res in all_results:
            strat_fn = STRATEGY_REGISTRY[res.strategy_family]["fn"]
            mc = run_mc_gates(res, strat_fn, prices[res.asset], n_sims=300)
            if mc.all_pass: mc_passed.append(res)
        log.info("  %d/%d passed all 5 gates", len(mc_passed), len(all_results))

        # Stage 6 — meta-model ranking
        log.info("Stage 6/7: Meta-model ranking …")
        if self.meta.should_retrain(self.cycle_id):
            h = self.meta.train(cycle_id=self.cycle_id)
            if h:
                c = self.meta._last_candidate or {}
                log.info("  Retrained — candidate %s (n=%s AUC=%.3f R²=%.3f), "
                         "PENDING_APPROVAL; model in use unchanged",
                         h[:12], c.get("n_train"), c.get("cv_auc", 0.0),
                         c.get("cv_r2", 0.0))
        unapproved = _unapproved_candidates()
        if self.meta._trained:
            log.info("  Shadow ranking: approved model %s (n=%d)",
                     self.meta._model_hash[:12], self.meta._n_train)
        else:
            log.info("  Shadow ranking: off -- no approved model "
                     "(%d candidate(s) awaiting approval)", len(unapproved))
        cfg_dicts = []
        for res in mc_passed:
            ds  = signals.get(res.asset, {})
            mc  = res.mc_results
            cfg_dicts.append({
                "config_id":res.config_id,"asset":res.asset,
                "strategy_family":res.strategy_family,"params":res.params,
                "deployment_date":str(date.today()),
                "wfo_sharpe":res.sharpe_oos,"wfo_sortino":res.sortino_oos,
                "wfo_calmar":res.calmar_oos,"wfo_max_dd":res.max_dd_oos,
                "wfo_win_rate":res.win_rate_oos,"wfo_gt_score":res.gt_score_oos,
                "wfo_n_trades":res.n_trades,
                "wfo_n_trials":res.n_trials_total,
                "wfo_n_candidates_surviving_min_sharpe":res.n_candidates_surviving_min_sharpe,
                "mc_gate1_p10":mc.get("gate1_p10",0),"mc_gate2_p10":mc.get("gate2_p10",0),
                "mc_gate3_p10":mc.get("gate3_p10",0),"mc_gate4_p10":mc.get("gate4_p10",0),
                "mc_gate5_sensitivity":mc.get("gate5_sensitivity",0),
                "mc_composite":mc.get("composite",0),
                "regime_state":regime.state,"regime_prob":regime.probability,
                "regime_days_in":regime.days_in_state,"regime_transition_p":regime.transition_p,
                "funding_rate":ds.get("funding_rate",0),"oi_trend_7d":ds.get("oi_trend_7d",0),
                "exchange_flow_7d":ds.get("exchange_flow_7d",0),
                "vol_ratio":regime.features_last.get("vol_ratio",1.0),
                "longshort_ratio":ds.get("longshort_ratio",0.5),
                "btc_dominance_delta":ds.get("btc_dominance_delta",0),
            })
        gt_scores   = [r.gt_score_oos for r in mc_passed]
        published, shadow = _published_and_shadow(
            self.meta, cfg_dicts, regime.state, gt_scores)
        mc_passed, cfg_dicts, meta_scores = _apply_ranking(published, mc_passed, cfg_dicts)
        model_info = _model_info(self.meta)
        for cfg in cfg_dicts: insert_config_entry(self.cycle_id, cfg)
        top3  = mc_passed[:3]
        top3m = meta_scores[:3]
        log.info("  Ranked %d. Top: %s",
                 len(mc_passed), mc_passed[0].config_id if mc_passed else "none")

        # Stage 7 — monitor + brief
        log.info("Stage 7/7: Live monitor + brief …")
        monitor_statuses = self.monitor.check_all()
        for ms in monitor_statuses:
            if ms and ms.should_suspend:
                log.warning("AUTO-SUSPEND: %s", ms.config_id)
                self.monitor.deregister(ms.config_id)
        duration   = time.time() - t0
        brief_text = _brief(self.cycle_id, regime, top3, monitor_statuses,
                            top3m, labeled_prediction_date_count(), duration,
                            shadow=shadow, model_info=model_info,
                            unapproved=unapproved)
        brief_path = str(BRIEF_DIR / f"brief_{self.cycle_id}.txt")
        write_brief(brief_path, brief_text)

        # Sidecar for publish_chain.py: which data sources were real tonight
        # vs. fell back to a default, so a degraded night is visible in the
        # chained record instead of looking identical to a clean one.
        completeness_path = Path(brief_path).with_suffix(".completeness.json")
        completeness_path.write_text(json.dumps(
            {"price": price_status, "derivatives": signal_status},
            sort_keys=True, indent=2,
        ), encoding="utf-8")
        # Sidecar for publish_chain.py: published and shadow orderings.
        Path(brief_path).with_suffix(".ranking.json").write_text(json.dumps(
            _ranking_record(meta_scores, shadow, model_info, unapproved),
            sort_keys=True, indent=2,
        ), encoding="utf-8")

        # --- prediction stamp: record a gradeable claim for the labeler ---
        # One prediction per config that passed MC gating (all assets, not just
        # the overall top pick) so the meta-model's ranking can be validated
        # against configs it rated low, not only the ones it rated highest.
        from nightshift.stamp_prediction import stamp as _stamp
        for cfg in cfg_dicts:
            try:
                _p = _stamp(cfg, prices[cfg["asset"]], source=EXCHANGE_ID)
                if _p is None:
                    continue
                log.info("  Prediction stamped: %s %s %s @ %s",
                         _p["asset"], _p["config_id"], _p["direction"], _p["entry_price"])
            except Exception as _e:
                log.warning("prediction stamp failed for %s (non-fatal): %s",
                            cfg.get("config_id"), _e)
        log_cycle_end(self.cycle_id, regime_state=regime.state,
            regime_name=regime.name, n_tested=len(all_results),
            n_passed=len(mc_passed),
            action=f"Top: {top3[0].config_id if top3 else 'none'}",
            brief_path=brief_path, duration=duration)
        return brief_path
