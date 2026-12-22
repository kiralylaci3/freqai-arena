#!/usr/bin/env python3
"""
7 Model Families (none_rules_only + 6 regularized ML families) with strict chronological
Train(60%)/Val(20%)/OOS-Test(20%) evaluation across BOTH Period 1 and Period 2.
"""
import warnings
import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import ExtraTreesClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.neural_network import MLPClassifier

from arena_strategies import FEATURE_COLS, simulate_portfolio

warnings.filterwarnings("ignore")


def make_model(model_id: str, n_jobs: int = 2):
    if model_id == "none_rules_only":
        return None
    if model_id == "lightgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(
            n_estimators=250,
            learning_rate=0.03,
            num_leaves=15,
            max_depth=4,
            min_child_samples=40,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_alpha=1.0,
            reg_lambda=5.0,
            random_state=42,
            n_jobs=n_jobs,
            verbose=-1,
        )
    if model_id == "xgboost":
        from xgboost import XGBClassifier
        return XGBClassifier(
            n_estimators=250,
            learning_rate=0.03,
            max_depth=4,
            min_child_weight=25,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_alpha=1.0,
            reg_lambda=5.0,
            eval_metric="logloss",
            random_state=42,
            n_jobs=n_jobs,
            verbosity=0,
        )
    if model_id == "catboost":
        from catboost import CatBoostClassifier
        return CatBoostClassifier(
            iterations=300,
            learning_rate=0.03,
            depth=4,
            l2_leaf_reg=8.0,
            random_seed=42,
            thread_count=n_jobs,
            verbose=0,
        )
    if model_id == "extratrees":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("clf", ExtraTreesClassifier(
                n_estimators=250,
                max_depth=7,
                min_samples_leaf=25,
                max_features="sqrt",
                random_state=42,
                n_jobs=n_jobs,
            )),
        ])
    if model_id == "logistic_ridge":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=0.2, max_iter=500, random_state=42)),
        ])
    if model_id == "mlp_nn":
        return Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", MLPClassifier(
                hidden_layer_sizes=(32, 16),
                alpha=0.5,
                max_iter=200,
                early_stopping=True,
                validation_fraction=0.15,
                n_iter_no_change=12,
                random_state=42,
            )),
        ])
    raise ValueError(f"Unknown model_id: {model_id}")


def evaluate_single_period(df: pd.DataFrame, model_id: str, n_jobs: int = 2) -> dict:
    """Chronological 60% Train / 20% Val / 20% untouched OOS Test evaluation."""
    n = len(df)
    if n < 120:
        return {
            "signals": int(n),
            "trades": 0,
            "wr": 0.0,
            "cum_net": 0.0,
            "pf": 0.0,
            "max_dd": 0.0,
            "auc": 0.5,
            "val_threshold": 0.0,
        }

    df = df.sort_values("entry_time_ms").reset_index(drop=True)
    i_tr = int(n * 0.60)
    i_va = int(n * 0.80)

    tr = df.iloc[:i_tr]
    va = df.iloc[i_tr:i_va]
    te = df.iloc[i_va:]

    if model_id == "none_rules_only":
        sim = simulate_portfolio(te)
        return {
            "signals": int(len(te)),
            "trades": sim["trades"],
            "wr": sim["wr"],
            "cum_net": sim["cum_net"],
            "pf": sim["pf"],
            "max_dd": sim["max_dd"],
            "auc": 0.5,
            "val_threshold": 0.0,
        }

    X_tr = tr[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_tr = tr["label"].astype(int).values
    X_va = va[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_va = va["label"].astype(int).values
    X_te = te[FEATURE_COLS].replace([np.inf, -np.inf], np.nan)
    y_te = te["label"].astype(int).values

    if len(np.unique(y_tr)) < 2 or len(np.unique(y_te)) < 2:
        sim = simulate_portfolio(te)
        return {
            "signals": int(len(te)),
            "trades": sim["trades"],
            "wr": sim["wr"],
            "cum_net": sim["cum_net"],
            "pf": sim["pf"],
            "max_dd": sim["max_dd"],
            "auc": 0.5,
            "val_threshold": 0.0,
        }

    clf = make_model(model_id, n_jobs=n_jobs)
    clf.fit(X_tr, y_tr)

    p_va = clf.predict_proba(X_va)[:, 1]
    p_te = clf.predict_proba(X_te)[:, 1]
    auc_te = float(roc_auc_score(y_te, p_te))

    # Select threshold on validation set ONLY (no peeking at test!)
    min_val_trades = max(20, int(len(va) * 0.12))
    best_thr = float(np.quantile(p_va, 0.30))
    best_val_score = -1e9

    for q in np.linspace(0.15, 0.80, 14):
        thr = float(np.quantile(p_va, q))
        sub_va = va[p_va >= thr]
        if len(sub_va) < min_val_trades:
            continue
        s = simulate_portfolio(sub_va)
        if s["trades"] < min_val_trades:
            continue
        val_score = s["pf"] * 10.0 + s["cum_net"] - 0.3 * s["max_dd"]
        if val_score > best_val_score:
            best_val_score = val_score
            best_thr = thr

    sub_te = te[p_te >= best_thr]
    sim_te = simulate_portfolio(sub_te)
    return {
        "signals": int(len(te)),
        "trades": sim_te["trades"],
        "wr": sim_te["wr"],
        "cum_net": sim_te["cum_net"],
        "pf": sim_te["pf"],
        "max_dd": sim_te["max_dd"],
        "auc": round(auc_te, 4),
        "val_threshold": round(best_thr, 4),
    }


def evaluate_dual_period(df_p1: pd.DataFrame, df_p2: pd.DataFrame, model_id: str, n_jobs: int = 2) -> dict:
    r1 = evaluate_single_period(df_p1, model_id, n_jobs=n_jobs)
    r2 = evaluate_single_period(df_p2, model_id, n_jobs=n_jobs)

    passed = bool(
        r1["cum_net"] > 0.0
        and r2["cum_net"] > 0.0
        and r1["pf"] >= 1.05
        and r2["pf"] >= 1.05
        and r1["max_dd"] <= 25.0
        and r2["max_dd"] <= 25.0
        and r1["trades"] >= 30
        and r2["trades"] >= 30
    )

    min_pf = min(r1["pf"], r2["pf"])
    score = float(min_pf * (1.0 + 0.01 * (r1["cum_net"] + r2["cum_net"])) - 0.02 * max(r1["max_dd"], r2["max_dd"]))
    return {
        "p1": r1,
        "p2": r2,
        "val_threshold": round(0.5 * (r1["val_threshold"] + r2["val_threshold"]), 4),
        "passed_dual_oos": passed,
        "score": round(score, 4),
    }
