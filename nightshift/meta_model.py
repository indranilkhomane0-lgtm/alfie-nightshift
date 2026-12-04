import hashlib, json, logging, os, pickle, warnings
from dataclasses import dataclass
from typing import NamedTuple
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
import numpy as np
from sklearn.ensemble import GradientBoostingClassifier, GradientBoostingRegressor
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import Pipeline
from sklearn.model_selection import cross_val_score
from nightshift.config import (META_MIN_SAMPLES, META_SURVIVE_THRESHOLD,
    META_LIVE_WINDOW, META_RETRAIN_EVERY, META_N_ESTIMATORS,
    META_MAX_DEPTH, META_LEARNING_RATE, META_SEED, ROOT)
from nightshift.db import (get_labelled_corpus, corpus_size, regime_corpus_size,
    get_prediction_labeled_corpus, labeled_prediction_date_count)
# labeled_date_count (nightshift/db.py) is deliberately not imported here
# any more -- should_retrain() no longer calls it (see that method's own
# docstring for why), and it is otherwise uncalled anywhere in this
# codebase as of this change. Left defined in db.py, not deleted: it is
# the correct gate for a live-deployment pipeline that doesn't exist yet
# (LiveMonitor.register() is never called), not a mistake to remove.

log = logging.getLogger(__name__)
warnings.filterwarnings("ignore")
# The approval gate (chain entries 552/553 and the generation-14 entry
# that ships this code). A retrain never touches the model in use: it
# writes a CANDIDATE to CANDIDATES_DIR/<hash>/ and publish_chain.py
# --candidates chains it as MODEL_CANDIDATE, status PENDING_APPROVAL.
# Only a candidate that a person approved by hand with
# nightshift/approve_model.py -- an approval file in APPROVALS_DIR AND a
# MODEL_APPROVED entry on the chain, both naming the same hash, with the
# candidate's bytes still hashing to that name -- is ever loaded. With
# none, nothing is loaded: the shadow ranking is off and the published
# order is GT-Score as always (cycle.py _published_and_shadow()).
# Approval permits the shadow ranking only (entry 553).
#
# nightshift/meta_model.pkl, the file every retrain used to overwrite in
# place, is no longer read or written by anything. It stays on disk as
# the artifact entry 552 disclosed by hash.
CANDIDATES_DIR = ROOT / "models" / "candidates"
APPROVALS_DIR = ROOT / "approvals"
CHAIN_PATH = ROOT.parent / "reports" / "chain.jsonl"
CANDIDATE_MODEL_FILE = "model.pkl"
CANDIDATE_MANIFEST_FILE = "manifest.json"
CANDIDATE_META_FILE = "meta.json"
_HEX = set("0123456789abcdef")


def is_model_hash(h) -> bool:
    return isinstance(h, str) and len(h) == 64 and set(h) <= _HEX


def candidate_hash(model_bytes: bytes, manifest_bytes: bytes) -> str:
    """sha256 over the serialized model followed by the training-row
    manifest. The model's byte length is hashed first, as 8 big-endian
    bytes, so no split of one concatenation can collide with another."""
    h = hashlib.sha256()
    h.update(len(model_bytes).to_bytes(8, "big"))
    h.update(model_bytes)
    h.update(manifest_bytes)
    return h.hexdigest()


def _manifest_bytes(rows) -> bytes:
    """rows: [corpus row id, config_id, deployment_date] per training
    row, in the order train() fitted them (order matters to the fit)."""
    return json.dumps({"rows": rows}, sort_keys=True,
                      separators=(",", ":")).encode()


def verify_candidate(h, candidates_dir=None) -> dict | None:
    """The candidate's meta.json if CANDIDATES_DIR/<h>/ exists and its
    model.pkl + manifest.json still hash to h, else None. Never raises."""
    if not is_model_hash(h):
        return None
    d = Path(candidates_dir or CANDIDATES_DIR) / h
    try:
        mb = (d / CANDIDATE_MODEL_FILE).read_bytes()
        nb = (d / CANDIDATE_MANIFEST_FILE).read_bytes()
        meta = json.loads((d / CANDIDATE_META_FILE).read_text())
    except Exception:
        return None
    if candidate_hash(mb, nb) != h or meta.get("hash") != h:
        return None
    return meta


def list_candidates(candidates_dir=None) -> list[dict]:
    """Every VALID candidate's meta.json, oldest first. A directory that
    fails verify_candidate() is left out (and never chained or loaded)."""
    base = Path(candidates_dir or CANDIDATES_DIR)
    if not base.is_dir():
        return []
    out = [m for m in (verify_candidate(p.name, base) for p in base.iterdir()
                       if p.is_dir()) if m]
    out.sort(key=lambda m: (m.get("created_at_utc", ""), m["hash"]))
    return out


def chained_model_hashes(entry_type: str, chain_path=None) -> list[str]:
    """data.hash of every chain entry of entry_type (MODEL_CANDIDATE or
    MODEL_APPROVED), in chain order. Never raises; an unreadable chain
    reads as empty, which for MODEL_APPROVED means fallback."""
    out = []
    try:
        lines = Path(chain_path or CHAIN_PATH).read_text().splitlines()
    except Exception:
        return out
    for line in lines:
        try:
            p = json.loads(line).get("payload", {})
        except Exception:
            continue
        if p.get("type") == entry_type and is_model_hash((p.get("data") or {}).get("hash")):
            out.append(p["data"]["hash"])
    return out


def approval_is_valid(h, approvals_dir=None, candidates_dir=None,
                      approved_on_chain=None) -> bool:
    """All three, or the model is not approved:
      1. APPROVALS_DIR/<h>.approved exists and is JSON naming hash h;
      2. the candidate CANDIDATES_DIR/<h>/ exists and still hashes to h;
      3. a MODEL_APPROVED entry for h is on the chain.
    (approved_on_chain: the chain's MODEL_APPROVED hashes, if the caller
    already read them.)"""
    if not is_model_hash(h):
        return False
    try:
        rec = json.loads((Path(approvals_dir or APPROVALS_DIR) / f"{h}.approved").read_text())
    except Exception:
        return False
    if not isinstance(rec, dict) or rec.get("hash") != h:
        return False
    if verify_candidate(h, candidates_dir) is None:
        return False
    if approved_on_chain is None:
        approved_on_chain = chained_model_hashes("MODEL_APPROVED")
    return h in approved_on_chain


def approved_model_hash(approvals_dir=None, candidates_dir=None, chain_path=None):
    """The hash of the model allowed to rank in shadow, or None.

    It is the most recent MODEL_APPROVED on the chain, and only if its
    approval file and candidate are still valid. If that latest approval
    is broken, the answer is None (fallback), not an older approval: a
    broken approval never silently brings back a different model."""
    approved = chained_model_hashes("MODEL_APPROVED", chain_path)
    if not approved:
        return None
    latest = approved[-1]
    if approval_is_valid(latest, approvals_dir, candidates_dir, approved):
        return latest
    log.warning("latest MODEL_APPROVED %s has no valid approval file or "
                "candidate -- no model loaded, shadow ranking off", latest[:12])
    return None


def _sklearn_version() -> str:
    """Recorded in each candidate's meta.json. The candidate hash covers
    pickled scikit-learn objects, so a different scikit-learn can give a
    different hash for the same training rows (requirements.txt pins it)."""
    import sklearn
    return sklearn.__version__


@dataclass
class FitResult:
    """One fit, held in memory only. Nothing ranks with it: train()
    writes it out as a candidate, and only an approved candidate is ever
    loaded (MetaModel.load())."""
    clf: object; reg: object; n_train: int; cv_clf: float; cv_reg: float
    n_dates: int; manifest_rows: list

    def feature_importances(self):
        imp = self.clf.named_steps["model"].feature_importances_
        return dict(sorted(zip(FEATURE_COLS, imp), key=lambda x: -x[1]))


def write_candidate(fit: "FitResult", cycle_id=None, candidates_dir=None) -> str:
    """Writes fit to CANDIDATES_DIR/<hash>/ (model.pkl, manifest.json,
    meta.json) and returns the hash. Never writes anywhere else. If a
    valid candidate with that hash already exists (a retrain on the same
    rows producing the same bytes), it is left as it is and its hash
    returned -- same model, same candidate, chained once."""
    model_bytes = pickle.dumps({"clf": fit.clf, "reg": fit.reg,
                                "n_train": fit.n_train,
                                "cv_clf": fit.cv_clf, "cv_reg": fit.cv_reg},
                               protocol=4)
    manifest = _manifest_bytes(fit.manifest_rows)
    h = candidate_hash(model_bytes, manifest)
    base = Path(candidates_dir or CANDIDATES_DIR)
    if verify_candidate(h, base) is not None:
        return h
    from nightshift.publish_chain import _code_version, _strategy_version
    code_version, code_dirty = _code_version()
    meta = {
        "hash": h, "n_train": fit.n_train, "n_labeled_dates": fit.n_dates,
        "cv_auc": fit.cv_clf, "cv_r2": fit.cv_reg,
        "code_version": code_version, "code_dirty": code_dirty,
        "strategy_version": _strategy_version(),
        "cycle_id": cycle_id,
        "sklearn_version": _sklearn_version(),
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / f".tmp-{h}-{os.getpid()}"
    tmp.mkdir()
    (tmp / CANDIDATE_MODEL_FILE).write_bytes(model_bytes)
    (tmp / CANDIDATE_MANIFEST_FILE).write_bytes(manifest)
    (tmp / CANDIDATE_META_FILE).write_text(json.dumps(meta, sort_keys=True, indent=2))
    final = base / h
    if final.exists():  # a broken leftover under this name -- keep it for inspection
        final.rename(base / f".invalid-{h}-{os.getpid()}")
    tmp.rename(final)
    log.info("Candidate written -> %s", final)
    return h

FEATURE_COLS = [
    "wfo_sharpe","wfo_sortino","wfo_calmar","wfo_max_dd","wfo_win_rate","wfo_gt_score",
    "mc_gate1_p10","mc_gate2_p10","mc_gate3_p10","mc_gate4_p10","mc_gate5_sensitivity","mc_composite",
    "regime_state","regime_prob","regime_days_in","regime_transition_p",
    "funding_rate","oi_trend_7d","vol_ratio","longshort_ratio","btc_dominance_delta",
    # exchange_flow_7d intentionally excluded: hardcoded 0.0 in
    # nightshift/derivatives.py:125 (needs Glassnode, never wired) -- a
    # permanently-constant feature that self_audit.py check 5's
    # constant-column branch was flagging on every corpus row. The DB
    # column and the derivatives.py placeholder both stay as-is; re-add
    # here if a real data source is ever wired in.
]

@dataclass
class MetaRankScore:
    config_id: str; rank_score: float; survival_prob: float
    predicted_decay: float; uncertainty: float; regime_n_samples: int
    model_active: bool; fallback_score: float

    def explain(self):
        if not self.model_active:
            return f"[FALLBACK] corpus too small — using GT-Score={self.fallback_score:.3f}"
        return (f"[META] P(survive)={self.survival_prob:.2f}  "
                f"pred_decay={self.predicted_decay:.2f}  "
                f"uncertainty=±{self.uncertainty:.3f}  "
                f"rank={self.rank_score:.4f}  (regime_n={self.regime_n_samples})")


class RankedConfig(NamedTuple):
    """One rank() result: `index` is the position of the scored config
    in the list rank() was given, so a caller reorders its own parallel
    lists by r.index and takes the score from the same r -- order and
    identity travel together. rank() used to return bare scores already
    sorted, and cycle.py re-sorted them by position as if they were
    still in input order; the reorder was the identity and every brief
    paired configs with other configs' scores (disclosed on the chain)."""
    index: int
    score: MetaRankScore


def rank_by_gt_score(configs, gt_scores, regime_n_samples=0) -> list[RankedConfig]:
    """The published ranking: GT-Score, highest first, stable on ties
    (MC-gate order). Deterministic and transparent -- the trained model
    has no demonstrated skill (cv AUC 0.505 and 0.552 across its two real
    fits), so it ranks in shadow only (see MetaModel.rank())."""
    out = [RankedConfig(i, MetaRankScore(
               config_id=cfg.get("config_id", "?"), rank_score=gt,
               survival_prob=0.5, predicted_decay=0.5, uncertainty=1.0,
               regime_n_samples=regime_n_samples, model_active=False,
               fallback_score=gt))
           for i, (cfg, gt) in enumerate(zip(configs, gt_scores))]
    out.sort(key=lambda r: r.score.rank_score, reverse=True)
    return out

class MetaModel:
    def __init__(self):
        self._clf = None; self._reg = None
        self._trained = False; self._n_train = 0
        self._cv_clf = 0.0; self._cv_reg = 0.0
        # Hash of the approved candidate loaded by load(), or None. Set
        # only there: _trained is True only for an approved model.
        self._model_hash = None
        # meta.json of the candidate the last train() wrote, for logging.
        self._last_candidate = None

    def _pipe(self, est):
        return Pipeline([("scaler", StandardScaler()), ("model", est)])

    def _df(self):
        """Training frame from the graded prediction record.

        Targets changed 2026-08-02 (see db.get_prediction_labeled_corpus):
          survived    -> outcome_win        (WIN=1 / LOSS=0, real closes)
          decay_ratio -> outcome_return_pct (realised 7-day return)
        Both come from label_outcomes.py's fixed-in-advance rule and depend
        on no WFO metric. The previous targets both divided by wfo_sharpe,
        which is the disclosed-inflated sharpe_oos.
        """
        import pandas as pd
        rows = get_prediction_labeled_corpus()
        if not rows: return pd.DataFrame()
        df = pd.DataFrame(rows).dropna(
            subset=FEATURE_COLS+["outcome_win","outcome_return_pct"])
        return df

    def fit(self, force=False) -> "FitResult | None":
        """Fits on the graded prediction record and returns the fit, or
        None when a gate refuses. No I/O beyond reading the corpus, and
        no effect on what this MetaModel ranks with."""
        import pandas as pd
        n_dates = labeled_prediction_date_count()
        if n_dates < META_MIN_SAMPLES and not force:
            log.info("Record %d/%d distinct settled dates — meta-model standby",
                      n_dates, META_MIN_SAMPLES)
            return None
        df = self._df()
        if (df.empty or df["outcome_settle_date"].nunique() < META_MIN_SAMPLES) and not force:
            return None
        if df["outcome_win"].nunique() < 2 and not force:
            # Every settled prediction so far went the same way. A
            # classifier cannot learn from a single class, and fitting one
            # anyway would produce a model that "predicts" perfectly and
            # means nothing.
            log.info("All %d labeled rows share one outcome class — standby", len(df))
            return None
        X     = df[FEATURE_COLS].values.astype(float)
        y_clf = df["outcome_win"].values.astype(int)
        y_reg = df["outcome_return_pct"].values.astype(float)
        msl   = max(2, len(df)//50)
        clf = GradientBoostingClassifier(n_estimators=META_N_ESTIMATORS,
            max_depth=META_MAX_DEPTH, learning_rate=META_LEARNING_RATE,
            subsample=0.8, min_samples_leaf=msl, random_state=META_SEED,
            validation_fraction=0.15, n_iter_no_change=20)
        clf = self._pipe(clf); clf.fit(X, y_clf)
        cv = min(5, len(df)//10)
        cv_clf = float(cross_val_score(clf, X, y_clf,
                             cv=cv, scoring="roc_auc", error_score=0.0).mean())
        reg = GradientBoostingRegressor(n_estimators=META_N_ESTIMATORS,
            max_depth=META_MAX_DEPTH, learning_rate=META_LEARNING_RATE,
            subsample=0.8, min_samples_leaf=msl, loss="huber",
            random_state=META_SEED, validation_fraction=0.15, n_iter_no_change=20)
        reg = self._pipe(reg); reg.fit(X, y_reg)
        cv_reg = float(cross_val_score(reg, X, y_reg,
                             cv=cv, scoring="r2", error_score=0.0).mean())
        manifest_rows = [[int(r["id"]) if r.get("id") is not None else None,
                          r.get("config_id"), r.get("deployment_date")]
                         for r in df[[c for c in ("id", "config_id", "deployment_date")
                                      if c in df.columns]].to_dict("records")]
        log.info("Meta-model fitted: n=%d  AUC=%.3f  R²=%.3f",
                 len(df), cv_clf, cv_reg)
        return FitResult(clf=clf, reg=reg, n_train=len(df), cv_clf=cv_clf,
                         cv_reg=cv_reg, n_dates=n_dates, manifest_rows=manifest_rows)

    def train(self, force=False, cycle_id=None):
        """Fits and writes the result as a CANDIDATE. Returns the
        candidate's hash, or False when a gate refuses.

        Never replaces the model this MetaModel ranks with, and never
        writes anything but CANDIDATES_DIR/<hash>/: a candidate ranks
        only after a person approves it (nightshift/approve_model.py) and
        a later load() picks it up."""
        fit = self.fit(force=force)
        if fit is None:
            return False
        h = write_candidate(fit, cycle_id=cycle_id)
        self._last_candidate = verify_candidate(h)
        return h

    def _feat(self, d):
        return np.array([float(d.get(c, 0.0)) for c in FEATURE_COLS]).reshape(1,-1)

    def rank(self, configs, regime_state, gt_scores) -> list[RankedConfig]:
        """Scores every config and returns RankedConfig(index, score)
        sorted best-first (stable: ties keep input order). index points
        into `configs` -- see RankedConfig."""
        rn  = regime_corpus_size(regime_state)
        if not self._trained:
            return rank_by_gt_score(configs, gt_scores, rn)
        out = []
        for i, (cfg, gt) in enumerate(zip(configs, gt_scores)):
            cid = cfg.get("config_id","?")
            X = self._feat(cfg)
            try:
                sp  = float(self._clf.predict_proba(X)[0,1])
                pd_ = float(self._reg.predict(X)[0])
                try:
                    scaler = self._reg.named_steps["scaler"]
                    Xt     = scaler.transform(X)
                    stages = list(self._reg.named_steps["model"].staged_predict(Xt))
                    unc    = float(np.std([float(s[0]) for s in stages[-50:]]))
                except: unc = 0.0
                rs  = pd_ * sp * (1.0 - min(unc, 0.5))
                out.append(RankedConfig(i, MetaRankScore(config_id=cid, rank_score=rs,
                    survival_prob=sp, predicted_decay=pd_, uncertainty=unc,
                    regime_n_samples=rn, model_active=True, fallback_score=gt)))
            except Exception as e:
                log.warning("Meta inference error %s: %s", cid, e)
                out.append(RankedConfig(i, MetaRankScore(config_id=cid, rank_score=gt,
                    survival_prob=0.5, predicted_decay=0.5, uncertainty=1.0,
                    regime_n_samples=rn, model_active=False, fallback_score=gt)))
        out.sort(key=lambda r: r.score.rank_score, reverse=True)
        return out

    def feature_importances(self):
        if not self._trained: return {}
        imp = self._clf.named_steps["model"].feature_importances_
        return dict(sorted(zip(FEATURE_COLS, imp), key=lambda x: -x[1]))

    def top_features(self, n=8):
        return list(self.feature_importances().items())[:n]

    def corpus_health(self):
        import pandas as pd
        df = self._df()
        if df.empty: return {"status":"empty","n_labelled":0,"n_labelled_dates":0}
        n_dates = df["outcome_date"].nunique()
        return {"status":"active" if self._trained else "standby",
                "n_labelled":len(df),
                "n_labelled_dates":n_dates,
                "n_needed":META_MIN_SAMPLES,
                "pct_complete":min(100, n_dates/META_MIN_SAMPLES*100),
                "survive_rate":float(df["survived"].mean()),
                "avg_decay_ratio":float(df["decay_ratio"].mean()),
                "cv_auc":self._cv_clf, "cv_r2":self._cv_reg,
                "model_trained_n":self._n_train}

    def should_retrain(self, cycle_id):
        """Gates on labeled_prediction_date_count()/get_prediction_labeled_corpus()
        -- the same prediction-graded source train() already checks
        internally (see train()'s own n_dates gate) and _df() already
        trains on -- not labeled_date_count()/corpus_size(), which both
        depend on corpus.survived, written only via a call chain ending
        at LiveMonitor.register(). That function has zero callers
        anywhere in this codebase (confirmed by grep; disclosed on the
        chain), so both of those counters are permanently zero against
        the real corpus.db (633 rows, 0 with survived set, verified)
        -- this method's pre-training branch could never return True,
        and the post-training branch's growth trigger could never fire
        either, no matter how large the real, live prediction-graded
        corpus actually grew. Fixing only one of the two branches would
        graduate the model once and then retrain it only on the fixed
        META_RETRAIN_EVERY cadence, never on growth -- both are fixed
        in this same pass.

        labeled_date_count()/corpus_size()/the live-monitor path are
        left in place, not deleted -- they are a gate for a live-
        deployment pipeline that doesn't exist yet (LiveMonitor.register()
        is never called), not a mistake to remove. If that pipeline is
        ever wired up, this is the method that would need revisiting
        again, deliberately, not a case of two counters silently
        drifting back out of sync.

        growth is computed via get_prediction_labeled_corpus() directly
        (the same underlying rows _df() wraps), not via self._df()
        itself -- that would rebuild the full dropna'd DataFrame a
        second time on every retrain-triggering cycle, for a threshold
        check where the un-dropna'd row count is already an adequate
        proxy for "has the corpus grown materially since the last fit."
        """
        # Since the approval gate, the baseline is the newest candidate
        # (or the loaded approved model, if that is larger), not only the
        # model in use: with nothing approved, "not trained" would
        # otherwise retrain every night and pile up candidates.
        cands = list_candidates()
        baseline = max([self._n_train if self._trained else 0]
                       + ([cands[-1].get("n_train", 0)] if cands else []))
        if baseline == 0:
            return labeled_prediction_date_count() >= META_MIN_SAMPLES
        growth = len(get_prediction_labeled_corpus()) - baseline
        return (cycle_id % META_RETRAIN_EVERY == 0) or (growth >= baseline*0.20)

    def collect_pending_outcomes(self, live_performance, live_drawdowns, live_n_trades):
        from nightshift.db import get_pending_outcomes, update_live_outcome
        cutoff  = str(date.today() - timedelta(days=META_LIVE_WINDOW))
        pending = get_pending_outcomes(cutoff)
        updated = 0
        for row in pending:
            cid = row["config_id"]
            if cid not in live_performance: continue
            ls   = live_performance[cid]
            ldd  = live_drawdowns.get(cid, 0.0)
            nt   = live_n_trades.get(cid, 0)
            wsh  = row.get("wfo_sharpe") or 1.0
            dr   = ls / wsh if wsh else 0.0
            surv = dr >= META_SURVIVE_THRESHOLD
            update_live_outcome(cid, row["deployment_date"],
                                ls, ldd, nt, dr, surv, "auto-collected")
            updated += 1
        if updated: log.info("Collected %d outcomes → corpus %d", updated, corpus_size())
        return updated

    def load(self):
        """Loads the approved model (approved_model_hash()), or nothing.
        Returns True only when an approved candidate was loaded; any
        missing or bad approval leaves this MetaModel untrained, which
        means no shadow ranking and GT-Score as always."""
        h = approved_model_hash()
        if h is None:
            n_pending = len([c for c in list_candidates()
                             if c["hash"] not in chained_model_hashes("MODEL_APPROVED")])
            log.info("No approved meta-model -- shadow ranking off "
                     "(%d candidate(s) not approved)", n_pending)
            return False
        try:
            # Read once, check those bytes against h, and unpickle the
            # same bytes -- never a second read of model.pkl after the
            # check (approved_model_hash() verified an earlier read).
            d_dir = CANDIDATES_DIR / h
            mb = (d_dir / CANDIDATE_MODEL_FILE).read_bytes()
            nb = (d_dir / CANDIDATE_MANIFEST_FILE).read_bytes()
            if candidate_hash(mb, nb) != h:
                log.warning("approved meta-model %s changed on disk after it "
                            "was verified -- not loaded, shadow ranking off", h[:12])
                return False
            d = pickle.loads(mb)
            self._clf=d["clf"]; self._reg=d["reg"]
            self._n_train=d.get("n_train",0)
            self._cv_clf=d.get("cv_clf",0.0); self._cv_reg=d.get("cv_reg",0.0)
            self._model_hash = h
            self._trained=True
            log.info("Approved meta-model loaded %s (n=%d)", h[:12], self._n_train)
            return True
        except Exception as e:
            log.warning("Could not load approved meta-model %s: %s", h[:12], e)
            return False

_mm = None
def get_meta_model():
    global _mm
    if _mm is None: _mm = MetaModel(); _mm.load()
    return _mm
