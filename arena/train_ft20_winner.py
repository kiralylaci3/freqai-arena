#!/usr/bin/env python3
"""
train_ft20_winner.py — Generic purged trainer for whichever active Arena winner
is in active_winner_futures.json (or explicitly specified via CLI flags).
Supports all 12 strategies x 6 AI models x 3 exit modes.
Reads historical 1m/funding data READ-ONLY from ~/freqtrade/arena/futures_top20/data
and syncs any newer closed 1m candles into live_data/ (or uses --no-sync after weekly refresh).
Saves CatBoost models as .cbm and all other models as .joblib atomically, then validates
reload + predict_proba before returning.
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

from catboost import CatBoostClassifier
import joblib
import numpy as np
import pandas as pd

FREQTRADE_DIR = pathlib.Path(os.environ.get("FREQTRADE_DIR", str(pathlib.Path.home() / "freqtrade")))
ARENA_FT20_DIR = FREQTRADE_DIR / "arena" / "futures_top20"
sys.path.insert(0, str(ARENA_FT20_DIR))
import ft20_core as core  # noqa: E402

BASE_DATA_DIR = ARENA_FT20_DIR / "data"
DEFAULT_MODELS_ROOT = FREQTRADE_DIR / "user_data" / "models"
LEGACY_S03_DIR = DEFAULT_MODELS_ROOT / "ft20_s03_catboost"
LIVE_DATA_DIR = LEGACY_S03_DIR / "live_data"
DEFAULT_WINNER_PATH = FREQTRADE_DIR / "arena" / "active_winner_futures.json"


def _fetch_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resample_from_1m(
    ot: np.ndarray, ct: np.ndarray, o: np.ndarray, h: np.ndarray,
    l: np.ndarray, c: np.ndarray, v: np.ndarray, qv: np.ndarray,
    step_min: int,
) -> pd.DataFrame:
    bucket_ms = step_min * 60 * 1000
    buckets = (ot // bucket_ms) * bucket_ms
    df = pd.DataFrame({
        "bucket": buckets,
        "open_time": ot, "close_time": ct,
        "open": o.astype(np.float64), "high": h.astype(np.float64),
        "low": l.astype(np.float64), "close": c.astype(np.float64),
        "volume": v.astype(np.float64), "quote_volume": qv.astype(np.float64),
    })
    agg = df.groupby("bucket", sort=True).agg(
        open_time=("open_time", "first"), close_time=("close_time", "last"),
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"), cnt=("close", "count"),
    )
    return agg[agg["cnt"] == step_min].drop(columns=["cnt"]).reset_index(drop=True)


def sync_live_symbol(sym: str, max_end_ms: int) -> tuple[pathlib.Path, pathlib.Path]:
    """Ensure LIVE_DATA_DIR has base data + any newer 1m klines and funding up to max_end_ms."""
    LIVE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    dst_k = LIVE_DATA_DIR / f"{sym}_1m.npz"
    dst_f = LIVE_DATA_DIR / f"{sym}_funding.npz"

    src_k = dst_k if dst_k.exists() else (BASE_DATA_DIR / f"{sym}_1m.npz")
    src_f = dst_f if dst_f.exists() else (BASE_DATA_DIR / f"{sym}_funding.npz")
    base_k = BASE_DATA_DIR / f"{sym}_1m.npz"
    base_f = BASE_DATA_DIR / f"{sym}_funding.npz"

    # Prefer whichever has newer data between LIVE_DATA_DIR and BASE_DATA_DIR
    k = np.load(src_k)
    if src_k != base_k and base_k.exists():
        bk = np.load(base_k)
        if len(bk["open_time"]) and (not len(k["open_time"]) or int(bk["open_time"][-1]) > int(k["open_time"][-1])):
            k = bk
    f = np.load(src_f)
    if src_f != base_f and base_f.exists():
        bf = np.load(base_f)
        if len(bf["funding_time"]) and (not len(f["funding_time"]) or int(bf["funding_time"][-1]) > int(f["funding_time"][-1])):
            f = bf

    ot = k["open_time"]
    last_ot = int(ot[-1])
    new_rows = []
    cur = last_ot + 60_000
    while cur <= max_end_ms - 60_000:
        qs = urllib.parse.urlencode({
            "symbol": sym, "interval": "1m",
            "startTime": cur, "endTime": max_end_ms, "limit": 1500,
        })
        batch = _fetch_json(f"https://fapi.binance.com/fapi/v1/klines?{qs}")
        if not batch:
            break
        for row in batch:
            row_ct = int(row[6])
            if row_ct <= max_end_ms:
                new_rows.append((
                    int(row[0]), row_ct, float(row[1]), float(row[2]),
                    float(row[3]), float(row[4]), float(row[5]), float(row[7]),
                ))
        nxt = int(batch[-1][0]) + 60_000
        if nxt <= cur or len(batch) < 1500:
            break
        cur = nxt

    if new_rows:
        arr = np.array(new_rows, dtype=np.float64)
        ot_all = np.concatenate([k["open_time"], arr[:, 0].astype(np.int64)])
        ct_all = np.concatenate([k["close_time"], arr[:, 1].astype(np.int64)])
        o_all = np.concatenate([k["open"], arr[:, 2].astype(np.float32)])
        h_all = np.concatenate([k["high"], arr[:, 3].astype(np.float32)])
        l_all = np.concatenate([k["low"], arr[:, 4].astype(np.float32)])
        c_all = np.concatenate([k["close"], arr[:, 5].astype(np.float32)])
        v_all = np.concatenate([k["volume"], arr[:, 6].astype(np.float32)])
        qv_all = np.concatenate([k["quote_volume"], arr[:, 7].astype(np.float32)])
        _, uidx = np.unique(ot_all, return_index=True)
        tmp_k = LIVE_DATA_DIR / f".tmp_{sym}_1m.npz"
        np.savez(
            tmp_k,
            open_time=ot_all[uidx], close_time=ct_all[uidx],
            open=o_all[uidx], high=h_all[uidx], low=l_all[uidx],
            close=c_all[uidx], volume=v_all[uidx], quote_volume=qv_all[uidx],
        )
        os.replace(tmp_k, dst_k)
        out_k = dst_k
    else:
        out_k = base_k if (base_k.exists() and int(np.load(base_k)["open_time"][-1]) >= last_ot) else src_k

    ft = f["funding_time"]
    last_ft = int(ft[-1]) if len(ft) else 0
    f_rows = []
    fcur = last_ft + 1
    while fcur <= max_end_ms:
        qs = urllib.parse.urlencode({
            "symbol": sym, "startTime": fcur, "endTime": max_end_ms, "limit": 1000,
        })
        batch = _fetch_json(f"https://fapi.binance.com/fapi/v1/fundingRate?{qs}")
        if not batch:
            break
        for item in batch:
            t_ms = int(item["fundingTime"])
            if t_ms <= max_end_ms:
                f_rows.append((t_ms, float(item["fundingRate"])))
        nxt = int(batch[-1]["fundingTime"]) + 1
        if nxt <= fcur or len(batch) < 1000:
            break
        fcur = nxt

    if f_rows:
        f_arr = np.array(f_rows, dtype=np.float64)
        ft_all = np.concatenate([f["funding_time"], f_arr[:, 0].astype(np.int64)])
        fr_all = np.concatenate([f["funding_rate"], f_arr[:, 1].astype(np.float64)])
        _, uidx = np.unique(ft_all, return_index=True)
        tmp_f = LIVE_DATA_DIR / f".tmp_{sym}_funding.npz"
        np.savez(tmp_f, funding_time=ft_all[uidx], funding_rate=fr_all[uidx])
        os.replace(tmp_f, dst_f)
        out_f = dst_f
    else:
        out_f = base_f if (base_f.exists() and int(np.load(base_f)["funding_time"][-1]) >= last_ft) else src_f

    return out_k, out_f


def build_features_from_dirs(sym_paths: dict[str, tuple[pathlib.Path, pathlib.Path]]) -> dict[str, pd.DataFrame]:
    btc_k = np.load(sym_paths["BTCUSDC"][0])
    btc1h = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 60,
    )
    btc1h["btc_ret_4h"] = (btc1h["close"] / btc1h["close"].shift(4) - 1.0) * 100.0
    btc1h["btc_ret_24h"] = (btc1h["close"] / btc1h["close"].shift(24) - 1.0) * 100.0
    btc1h["btc_ret_72h"] = (btc1h["close"] / btc1h["close"].shift(72) - 1.0) * 100.0
    btc1h_ref = btc1h[["close_time", "btc_ret_4h", "btc_ret_24h", "btc_ret_72h"]].sort_values("close_time")

    btc4 = resample_from_1m(
        btc_k["open_time"], btc_k["close_time"], btc_k["open"], btc_k["high"],
        btc_k["low"], btc_k["close"], btc_k["volume"], btc_k["quote_volume"], 240,
    )
    b_e20 = core.calc_ema(btc4["close"], 20)
    b_e50 = core.calc_ema(btc4["close"], 50)
    btc4["btc_regime"] = np.where(
        (b_e20 > b_e50) & (btc4["close"] > b_e50), 1,
        np.where((b_e20 < b_e50) & (btc4["close"] < b_e50), -1, 0),
    )
    btc4_ref = btc4[["close_time", "btc_regime"]].sort_values("close_time")

    raw_frames = {}
    cs_list = []
    for sym in core.SYMBOLS:
        k = np.load(sym_paths[sym][0])
        df15 = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 15)
        df15["rsi_15m"] = core.calc_rsi(df15["close"], 14)

        df1h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 60)
        c, h, l, o, v = df1h["close"], df1h["high"], df1h["low"], df1h["open"], df1h["volume"]
        df1h["ema20_1h"] = core.calc_ema(c, 20)
        df1h["ema50_1h"] = core.calc_ema(c, 50)
        df1h["ema_spread_1h"] = (df1h["ema20_1h"] - df1h["ema50_1h"]) / df1h["ema50_1h"] * 100.0
        df1h["px_vs_ema20_1h"] = (c - df1h["ema20_1h"]) / df1h["ema20_1h"] * 100.0
        df1h["ema20_slope_1h"] = (df1h["ema20_1h"] - df1h["ema20_1h"].shift(4)) / df1h["ema20_1h"].shift(4) * 100.0
        df1h["rsi_1h"] = core.calc_rsi(c, 14)
        df1h["rsi_1h_delta"] = df1h["rsi_1h"] - df1h["rsi_1h"].shift(1)
        df1h["atr_1h_pct"] = core.calc_atr_pct(h, l, c, 14)
        atr_abs = (df1h["atr_1h_pct"] / 100.0) * c

        df1h["vol_ratio_1h"] = v / v.rolling(20, min_periods=10).mean().replace(0, np.nan)
        qv24 = df1h["quote_volume"].rolling(24, min_periods=12).sum()
        qv7d = df1h["quote_volume"].rolling(168, min_periods=48).mean() * 24.0
        df1h["vol_surge_24h"] = qv24 / qv7d.replace(0, np.nan)

        df1h["ret_4h"] = (c / c.shift(4) - 1.0) * 100.0
        df1h["ret_24h"] = (c / c.shift(24) - 1.0) * 100.0
        df1h["ret_72h"] = (c / c.shift(72) - 1.0) * 100.0

        rng = (h - l).replace(0, np.nan)
        df1h["lwick"] = (np.minimum(o, c) - l) / rng
        df1h["uwick"] = (h - np.maximum(o, c)) / rng
        df1h["body_pct"] = (c - o) / o.replace(0, np.nan) * 100.0

        df1h["donch_hi20"] = h.shift(1).rolling(20, min_periods=20).max()
        df1h["donch_lo20"] = l.shift(1).rolling(20, min_periods=20).min()

        bb_mid = c.rolling(20, min_periods=20).mean()
        bb_std = c.rolling(20, min_periods=20).std()
        df1h["bb_upper"] = bb_mid + 2.0 * bb_std
        df1h["bb_lower"] = bb_mid - 2.0 * bb_std
        df1h["bb_width_pct"] = ((df1h["bb_upper"] - df1h["bb_lower"]) / bb_mid.replace(0, np.nan)) * 100.0
        df1h["bb_width_q25"] = df1h["bb_width_pct"].shift(1).rolling(100, min_periods=40).quantile(0.25)

        z_mean = c.rolling(48, min_periods=30).mean()
        z_std = c.rolling(48, min_periods=30).std().replace(0, np.nan)
        df1h["zscore_48"] = (c - z_mean) / z_std

        typ = (h + l + c) / 3.0
        vwap_num = (typ * v).rolling(24, min_periods=12).sum()
        vwap_den = v.rolling(24, min_periods=12).sum().replace(0, np.nan)
        df1h["vwap_24h"] = vwap_num / vwap_den
        df1h["vwap_dist_pct"] = (c - df1h["vwap_24h"]) / df1h["vwap_24h"].replace(0, np.nan) * 100.0

        df1h["st_dir"] = core.calc_supertrend_dir(h.values, l.values, c.values, atr_abs.values, 3.0)

        macd_line = core.calc_ema(c, 12) - core.calc_ema(c, 26)
        macd_sig = core.calc_ema(macd_line, 9)
        df1h["macd_hist"] = macd_line - macd_sig
        df1h["macd_hist_norm"] = df1h["macd_hist"] / c.replace(0, np.nan) * 100.0

        df1h["kc_upper"] = df1h["ema20_1h"] + 1.5 * atr_abs
        df1h["kc_lower"] = df1h["ema20_1h"] - 1.5 * atr_abs

        df4h = resample_from_1m(k["open_time"], k["close_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], k["quote_volume"], 240)
        df4h["ema20_4h"] = core.calc_ema(df4h["close"], 20)
        df4h["ema50_4h"] = core.calc_ema(df4h["close"], 50)
        df4h["ema_spread_4h"] = (df4h["ema20_4h"] - df4h["ema50_4h"]) / df4h["ema50_4h"] * 100.0
        df4h["trend_4h"] = np.where(
            (df4h["ema20_4h"] > df4h["ema50_4h"]) & (df4h["close"] > df4h["ema50_4h"]), 1,
            np.where((df4h["ema20_4h"] < df4h["ema50_4h"]) & (df4h["close"] < df4h["ema50_4h"]), -1, 0),
        )
        bb4_m = df4h["close"].rolling(20, min_periods=20).mean()
        bb4_s = df4h["close"].rolling(20, min_periods=20).std()
        df4h["bb4_upper"] = bb4_m + 1.8 * bb4_s
        df4h["bb4_lower"] = bb4_m - 1.8 * bb4_s
        df4h_ref = df4h[["close_time", "ema_spread_4h", "trend_4h", "bb4_upper", "bb4_lower"]].sort_values("close_time")

        m = pd.merge_asof(df1h.sort_values("close_time"), df4h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc1h_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, btc4_ref, on="close_time", direction="backward")
        m = pd.merge_asof(m, df15[["close_time", "rsi_15m"]].sort_values("close_time"), on="close_time", direction="backward")
        m["rs_btc_4h"] = m["ret_4h"] - m["btc_ret_4h"]
        m["rs_btc_24h"] = m["ret_24h"] - m["btc_ret_24h"]
        m["rs_btc_72h"] = m["ret_72h"] - m["btc_ret_72h"]
        raw_frames[sym] = m
        cs_list.append(m[["close_time", "ret_4h", "ret_24h", "ret_72h", "rsi_1h"]].assign(symbol=sym))

    cs_all = pd.concat(cs_list, ignore_index=True)
    for col in ["ret_4h", "ret_24h", "ret_72h", "rsi_1h"]:
        cs_all[f"cs_rank_{col}"] = cs_all.groupby("close_time")[col].rank(pct=True)

    out = {}
    for sym in core.SYMBOLS:
        sub_cs = cs_all[cs_all["symbol"] == sym][
            ["close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
        ]
        m = raw_frames[sym].merge(sub_cs, on="close_time", how="left")
        m["symbol"] = sym
        out[sym] = m.sort_values("close_time").reset_index(drop=True)
    return out


def extract_events_from_paths(
    strategy_id: str,
    sym_frames: dict[str, pd.DataFrame],
    sym_paths: dict[str, tuple[pathlib.Path, pathlib.Path]],
) -> pd.DataFrame:
    parts = []
    for sym in core.SYMBOLS:
        k_path, f_path = sym_paths[sym]
        data_dir = str(k_path.parent) if k_path.parent == f_path.parent else str(BASE_DATA_DIR)
        ev = core.extract_pair_strategy(sym, strategy_id, sym_frames[sym], data_dir)
        parts.append(ev)
    return pd.concat(parts, ignore_index=True).sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)


def save_and_validate_model(clf, model_id: str, out_path: pathlib.Path, X_sample: np.ndarray) -> str:
    """Atomically save model (.cbm for catboost, .joblib otherwise) and verify reload + predict_proba."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f".tmp_{os.getpid()}_{out_path.name}"
    if model_id == "catboost" and out_path.suffix == ".cbm":
        clf.save_model(str(tmp_path))
    else:
        joblib.dump(clf, str(tmp_path), compress=3)
    os.replace(tmp_path, out_path)

    # Validate reload
    if model_id == "catboost" and out_path.suffix == ".cbm":
        reloaded = CatBoostClassifier()
        reloaded.load_model(str(out_path))
    else:
        reloaded = joblib.load(str(out_path))

    p_orig = clf.predict_proba(X_sample)[:, 1]
    p_rel = reloaded.predict_proba(X_sample)[:, 1]
    if p_rel.shape != p_orig.shape or not np.all(np.isfinite(p_rel)):
        raise RuntimeError(f"Reloaded model validation failed: invalid proba shape/values for {model_id}")
    if float(np.max(np.abs(p_orig - p_rel))) > 1e-6:
        raise RuntimeError(f"Reloaded model mismatch for {model_id}: max_diff={np.max(np.abs(p_orig - p_rel))}")
    if float(np.min(p_rel)) < -1e-6 or float(np.max(p_rel)) > 1.0 + 1e-6:
        raise RuntimeError(f"Reloaded model probabilities out of [0,1] for {model_id}")

    return hashlib.sha256(out_path.read_bytes()).hexdigest()[:16]


def main():
    ap = argparse.ArgumentParser(description="Train purged Arena winner model (any 12x6x3 combo)")
    ap.add_argument("--winner-file", type=str, default=str(DEFAULT_WINNER_PATH))
    ap.add_argument("--strategy-id", type=str, default=None)
    ap.add_argument("--model-id", type=str, default=None)
    ap.add_argument("--exit-mode", type=str, default=None)
    ap.add_argument("--threshold", type=float, default=None)
    ap.add_argument("--tournament-id", type=str, default=None)
    ap.add_argument("--no-sync", action="store_true", help="Use existing BASE_DATA_DIR/features_1h.parquet without fetching newer klines")
    ap.add_argument("--cutoff-ms", type=int, default=0, help="Explicit purge cutoff ms")
    ap.add_argument("--out-dir", type=str, default=None)
    ap.add_argument("--out-model-path", type=str, default=None)
    args = ap.parse_args()

    t0 = time.time()
    winner_spec = {}
    wp = pathlib.Path(args.winner_file)
    if wp.exists():
        winner_spec = json.loads(wp.read_text(encoding="utf-8"))

    strategy_id = args.strategy_id or winner_spec.get("strategy_id", "s03_ema_trend_pullback")
    model_id = args.model_id or winner_spec.get("model_id", "catboost")
    exit_mode = args.exit_mode or winner_spec.get("exit_mode", "be_trail")
    threshold = float(args.threshold if args.threshold is not None else winner_spec.get("val_thr", 0.60))
    tournament_id = args.tournament_id or winner_spec.get("tournament_id", "futures_top20_v1")

    if strategy_id not in core.STRAT_NAME:
        raise ValueError(f"Unknown strategy_id: {strategy_id}")
    if model_id not in dict(core.ML_MODELS):
        raise ValueError(f"Unknown ML model_id: {model_id}")
    if exit_mode not in core.EXIT_MODES:
        raise ValueError(f"Unknown exit_mode: {exit_mode}")

    # Determine output model path
    if args.out_model_path:
        model_path = pathlib.Path(args.out_model_path)
        out_dir = model_path.parent
    elif args.out_dir:
        out_dir = pathlib.Path(args.out_dir)
        ext = ".cbm" if model_id == "catboost" else ".joblib"
        model_path = out_dir / f"model_{strategy_id}_{model_id}_{exit_mode}{ext}"
    elif winner_spec.get("model_path") and not any([args.strategy_id, args.model_id, args.exit_mode]):
        # Monthly retrain of the currently active winner: update its exact model_path in place atomically!
        _raw_mp = pathlib.Path(winner_spec["model_path"])
        model_path = _raw_mp if _raw_mp.is_absolute() else (FREQTRADE_DIR / _raw_mp)
        out_dir = model_path.parent
    elif strategy_id == "s03_ema_trend_pullback" and model_id == "catboost" and exit_mode == "be_trail":
        out_dir = LEGACY_S03_DIR
        model_path = out_dir / "catboost_s03_be_trail.cbm"
    else:
        out_dir = DEFAULT_MODELS_ROOT / f"ft20_{strategy_id}_{model_id}_{exit_mode}"
        ext = ".cbm" if model_id == "catboost" else ".joblib"
        model_path = out_dir / f"model_{strategy_id}_{model_id}_{exit_mode}{ext}"

    out_dir.mkdir(parents=True, exist_ok=True)

    if args.no_sync:
        feat_all = pd.read_parquet(BASE_DATA_DIR / "features_1h.parquet")
        sym_frames = {
            sym: feat_all[feat_all["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
            for sym in core.SYMBOLS
        }
        sym_paths = {sym: (BASE_DATA_DIR / f"{sym}_1m.npz", BASE_DATA_DIR / f"{sym}_funding.npz") for sym in core.SYMBOLS}
        max_ct = int(feat_all["close_time"].max())
    else:
        now_hour_ms = (int(time.time() * 1000) // 3_600_000) * 3_600_000 - 1
        sym_paths = {}
        for sym in core.SYMBOLS:
            sym_paths[sym] = sync_live_symbol(sym, now_hour_ms)
        sym_frames = build_features_from_dirs(sym_paths)
        max_ct = min(int(df["close_time"].max()) for df in sym_frames.values())

    cutoff_ms = args.cutoff_ms if args.cutoff_ms > 0 else max_ct
    df = extract_events_from_paths(strategy_id, sym_frames, sym_paths)

    tr_mask = df[f"exit_time_{exit_mode}"].values < cutoff_ms
    n_tr = int(tr_mask.sum())
    if n_tr < 50:
        raise RuntimeError(f"Too few purged training samples: {n_tr}")

    y_tr = (df.loc[tr_mask, f"net_{exit_mode}"].values > 0.0).astype(np.int32)
    X_tr = df.loc[tr_mask, core.FEATURE_COLS].to_numpy(dtype=np.float64)
    X_tr = np.where(np.isfinite(X_tr), X_tr, np.nan)

    clf = core.make_model(model_id, n_jobs=1)
    clf.fit(X_tr, y_tr)

    sample_n = min(64, len(X_tr))
    model_sha = save_and_validate_model(clf, model_id, model_path, X_tr[-sample_n:])

    meta = {
        "trained_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tournament_id": tournament_id,
        "strategy_id": strategy_id,
        "model_id": model_id,
        "exit_mode": exit_mode,
        "threshold": threshold,
        "model_path": str(model_path),
        "cutoff_ms": int(cutoff_ms),
        "cutoff_utc": datetime.datetime.fromtimestamp(cutoff_ms / 1000.0, tz=datetime.timezone.utc).isoformat(),
        "n_total_events": int(len(df)),
        "n_train_purged": n_tr,
        "pos_rate": round(float(y_tr.mean()), 5),
        "feature_cols": list(core.FEATURE_COLS),
        "model_sha256": model_sha,
        "elapsed_sec": round(time.time() - t0, 2),
    }
    meta_path = out_dir / "model_meta.json"
    tmp_meta = out_dir / f".tmp_{os.getpid()}_model_meta.json"
    tmp_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_meta, meta_path)

    print(json.dumps(meta, indent=2))


if __name__ == "__main__":
    main()
