"""
GrokArenaSpotGenericV1.py — LIVE Binance Spot LONG-ONLY System (decoupled from Futures SHORT).

Guarantees:
  - Strictly LONG-ONLY (can_short = False; enter_short = 0 always).
  - Hot-reloads ~/freqtrade/arena/active_winner_long.json independently of the SHORT system.
  - Supports both rules-only LONG strategies (default: L05_vcp_breakout + be_trail + coin_htf_up)
    and ML LONG strategies (if a future weekly LONG Arena swaps in an ML model).
  - Enforces the sideways-market block (no new entries when BTC ADX14 < 20 AND coin ADX14 < 25).
  - Uses BTC/USDC (spot) as BTC informative reference (never traded on spot).
  - Shares max 2 open positions, 2% combined UTC daily loss limit, combined stake sizing,
    and automatic USDC Universal Transfer with the Futures bot via live_portfolio_coord.py.
"""
from __future__ import annotations

import json
import logging
import pathlib
import sys
from typing import Any, Optional

import numpy as np
import pandas as pd
from pandas import DataFrame

STRAT_DIR = str(pathlib.Path(__file__).resolve().parent)
if STRAT_DIR not in sys.path:
    sys.path.insert(0, STRAT_DIR)

import split_system_common as _ssc
from GrokArenaFuturesGenericV1 import (
    DEFAULT_THRESHOLD,
    GrokArenaFuturesGenericV1,
    SIGNAL_COOLDOWN_BARS,
    SL_ATR_MULT,
    SL_MAX_PCT,
    SL_MIN_PCT,
    TP_ATR_MULT,
    VALID_EXIT_MODES,
    _to_close_time_ms,
    ft20,
    load_arena_model,
)

logger = logging.getLogger(__name__)


class GrokArenaSpotGenericV1(GrokArenaFuturesGenericV1):
    can_short = False
    COORD_BOT_ID = "spot"
    BTC_REF_PAIR = "BTC/USDC"

    def __init__(self, config: dict) -> None:
        cfg = dict(config)
        cfg.setdefault("ft20_winner_path", str(_ssc.LONG_WINNER_PATH))
        self._rules_gate: str = "coin_htf_up"
        super().__init__(cfg)
        self._short_only = False

    def _refresh_winner_and_model(self) -> Optional[Any]:
        """Hot-reload LONG winner spec from active_winner_long.json (supports rules_only or ML)."""
        try:
            if self._winner_path.exists():
                wm = self._winner_path.stat().st_mtime
                if wm != self._winner_mtime:
                    w = json.loads(self._winner_path.read_text(encoding="utf-8"))
                    sid = str(w.get("strategy_id", "L05_vcp_breakout"))
                    mid = str(w.get("model_id", "rules_only"))
                    emode = str(w.get("exit_mode", "be_trail"))
                    thr = float(w.get("val_thr", DEFAULT_THRESHOLD))
                    rgate = str(w.get("rules_gate", "coin_htf_up"))
                    if emode not in VALID_EXIT_MODES:
                        raise ValueError(f"Unknown exit_mode: {emode}")
                    if mid != "rules_only" and mid not in ft20.MODEL_NAME:
                        raise ValueError(f"Unknown model_id: {mid}")
                    if sid not in _ssc.LONG_RULE_STRATS and sid not in ft20.STRAT_NAME:
                        raise ValueError(f"Unknown strategy_id: {sid}")
                    self._strategy_id = sid
                    self._model_id = mid
                    self._exit_mode = emode
                    self._threshold = thr
                    self._rules_gate = rgate
                    self._sideways_cfg = dict(w.get("sideways_block") or _ssc.DEFAULT_SIDEWAYS_CFG)
                    mpath_raw = w.get("model_path") or ""
                    self._model_path = pathlib.Path(mpath_raw) if mpath_raw else pathlib.Path("")
                    self._winner_mtime = wm
                    logger.info(
                        "Loaded LONG winner spec %s: strat=%s model=%s exit=%s gate=%s thr=%.2f sideways=%s",
                        self._winner_path, sid, mid, emode, rgate, thr, self._sideways_cfg,
                    )
        except Exception as e:
            logger.error("Failed loading LONG winner spec %s: %s", self._winner_path, e)
            return None

        if self._model_id == "rules_only":
            return "rules_only"

        try:
            if not str(self._model_path) or not self._model_path.exists():
                logger.error("LONG model file missing at %s — entries disabled", self._model_path)
                return None
            mtime = self._model_path.stat().st_mtime
            if self._model is None or mtime != self._model_mtime or self._loaded_model_path != self._model_path:
                clf = load_arena_model(self._model_path, self._model_id)
                self._model = clf
                self._model_mtime = mtime
                self._loaded_model_path = self._model_path
                logger.info("Loaded LONG ML model %s (%s, thr=%.2f)", self._model_path, self._model_id, self._threshold)
            return self._model
        except Exception as e:
            logger.error("Failed loading LONG model %s: %s", self._model_path, e)
            return None

    def informative_pairs(self) -> list[tuple[str, str]]:
        pairs = self._get_whitelist()
        out = []
        for p in pairs:
            out.append((p, "4h"))
            out.append((p, "15m"))
            out.append((p, "1d"))
        if not any(p.startswith("BTC/") for p in pairs):
            out.append((self.BTC_REF_PAIR, "1h"))
            out.append((self.BTC_REF_PAIR, "4h"))
        return out

    def _ensure_cross_sectional_context(self, latest_ct: int) -> None:
        if self._cs_cache_key == latest_ct and self._cs_cache_df is not None:
            return
        if not self.dp:
            return

        wl = self._get_whitelist()
        btc_pair = next((p for p in wl if p.startswith("BTC/")), self.BTC_REF_PAIR)

        btc1h = self.dp.get_pair_dataframe(btc_pair, "1h")
        btc4h = self.dp.get_pair_dataframe(btc_pair, "4h")
        if btc1h is not None and len(btc1h) > 0:
            b1 = btc1h[["date", "high", "low", "close"]].copy()
            b1["close_time"] = _to_close_time_ms(b1["date"], 3_600_000)
            c = b1["close"].astype(np.float64)
            b1["btc_ret_4h"] = (c / c.shift(4) - 1.0) * 100.0
            b1["btc_ret_24h"] = (c / c.shift(24) - 1.0) * 100.0
            b1["btc_ret_72h"] = (c / c.shift(72) - 1.0) * 100.0
            b1["btc_adx14"] = np.nan_to_num(
                _ssc.compute_adx14(b1["high"].to_numpy(dtype=np.float64), b1["low"].to_numpy(dtype=np.float64), c.to_numpy(dtype=np.float64), 14),
                nan=0.0,
            )
            self._btc1h_ref = b1[["close_time", "btc_ret_4h", "btc_ret_24h", "btc_ret_72h", "btc_adx14"]].sort_values("close_time")
        if btc4h is not None and len(btc4h) > 0:
            b4 = btc4h[["date", "close"]].copy()
            b4["close_time"] = _to_close_time_ms(b4["date"], 14_400_000)
            c4 = b4["close"].astype(np.float64)
            be20 = ft20.calc_ema(c4, 20)
            be50 = ft20.calc_ema(c4, 50)
            b4["btc_regime"] = np.where(
                (be20 > be50) & (c4 > be50), 1,
                np.where((be20 < be50) & (c4 < be50), -1, 0),
            )
            self._btc4_ref = b4[["close_time", "btc_regime"]].sort_values("close_time")

        cs_pairs = list(wl)
        if btc_pair not in cs_pairs:
            cs_pairs.append(btc_pair)
        cs_parts = []
        for p in cs_pairs:
            pdf = self.dp.get_pair_dataframe(p, "1h")
            if pdf is None or len(pdf) == 0:
                continue
            ct = _to_close_time_ms(pdf["date"], 3_600_000)
            cp = pdf["close"].astype(np.float64)
            cs_parts.append(pd.DataFrame({
                "pair": p,
                "close_time": ct,
                "ret_4h": (cp / cp.shift(4) - 1.0) * 100.0,
                "ret_24h": (cp / cp.shift(24) - 1.0) * 100.0,
                "ret_72h": (cp / cp.shift(72) - 1.0) * 100.0,
                "rsi_1h": ft20.calc_rsi(cp, 14),
            }))

        if cs_parts:
            cs_all = pd.concat(cs_parts, ignore_index=True)
            for col in ("ret_4h", "ret_24h", "ret_72h", "rsi_1h"):
                cs_all[f"cs_rank_{col}"] = cs_all.groupby("close_time")[col].rank(pct=True)
            self._cs_cache_df = cs_all[
                ["pair", "close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
            ]
            self._cs_cache_key = latest_ct

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        df = super().populate_indicators(dataframe, metadata)
        if len(df) == 0:
            return df
        pair = metadata["pair"]
        df_1d = self.dp.get_pair_dataframe(pair, "1d") if self.dp else None
        df = _ssc.enrich_long_columns(df, df_1d=df_1d)
        df["sideways_ok"] = _ssc.sideways_ok(
            df["btc_adx14"].to_numpy(dtype=np.float64),
            df["coin_adx14"].to_numpy(dtype=np.float64),
            self._sideways_cfg,
        ).astype(np.int8)
        df["long_score"] = _ssc.compute_long_vcp_score(
            df,
            strategy_id=self._strategy_id,
            rules_gate=self._rules_gate,
            sideways_cfg=self._sideways_cfg,
        )
        return df

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        n = len(df)
        df["enter_long"] = 0
        df["enter_short"] = 0
        df["enter_tag"] = ""
        df["ft20_prob"] = np.nan
        if n == 0:
            return df

        clf = self._refresh_winner_and_model()
        if clf is None:
            return df

        sid = self._strategy_id
        mid = self._model_id
        emode = self._exit_mode
        atr_arr = df["atr_1h_pct"].to_numpy(dtype=np.float64)

        # Path 1: Rules-only LONG strategy (default: L05_vcp_breakout + be_trail + coin_htf_up + sideways_ok)
        if mid == "rules_only":
            mask = _ssc.generate_long_rule_mask(
                df,
                strategy_id=sid,
                rules_gate=self._rules_gate,
                sideways_cfg=self._sideways_cfg,
            )
            scores = df["long_score"].to_numpy(dtype=np.float64) if "long_score" in df.columns else np.full(n, 0.75)
            idxs = np.nonzero(mask)[0]
            enter_long = np.zeros(n, dtype=np.int8)
            tags = [""] * n
            prob_col = np.full(n, np.nan, dtype=np.float64)
            last_i = -999
            for i in idxs:
                if i - last_i < SIGNAL_COOLDOWN_BARS:
                    continue
                atr_val = float(atr_arr[i])
                if not np.isfinite(atr_val) or atr_val <= 0.1:
                    continue
                last_i = i
                sc = round(float(scores[i]), 4)
                prob_col[i] = sc
                enter_long[i] = 1
                tags[i] = f"ft20_long|{sid}|rules_only|{emode}|long|p{sc:.3f}"
            df["ft20_prob"] = prob_col
            df["enter_long"] = enter_long
            df["enter_short"] = 0
            df["enter_tag"] = tags
            return df

        # Path 2: ML LONG strategy (if a future weekly LONG Arena swaps in an ML model)
        use_fixed = (sid == "v1_fixed_tp1")
        if sid in _ssc.LONG_RULE_STRATS:
            sig_mask = _ssc.generate_long_rule_mask(df, sid, rules_gate=self._rules_gate, sideways_cfg=self._sideways_cfg)
            idxs = np.nonzero(sig_mask)[0]
        else:
            sig_raw = ft20.generate_signal_dir(df, sid)
            idxs = np.nonzero(sig_raw == 1)[0]
        if len(idxs) == 0:
            return df

        cand_indices: list[int] = []
        feat_rows: list[list[float]] = []
        last_i = -999
        for i in idxs:
            if i - last_i < SIGNAL_COOLDOWN_BARS:
                continue
            atr_val = float(atr_arr[i])
            if not np.isfinite(atr_val) or atr_val <= 0.1:
                continue
            last_i = i
            if use_fixed:
                sl_pct, tp_pct = 1.0, 1.6
            else:
                sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
                tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))
            r = df.iloc[i]
            cand_indices.append(int(i))
            feat_rows.append([
                1.0, atr_val, sl_pct, tp_pct,
                float(r["rsi_1h"]), float(r["rsi_1h_delta"]), float(r["rsi_15m"]),
                float(r["ema_spread_1h"]), float(r["px_vs_ema20_1h"]), float(r["ema20_slope_1h"]),
                float(r["ema_spread_4h"]), float(r["vol_ratio_1h"]), float(r["vol_surge_24h"]),
                float(r["bb_width_pct"]), float(r["zscore_48"]), float(r["vwap_dist_pct"]),
                float(r["macd_hist_norm"]), float(r["lwick"]), float(r["body_pct"]),
                float(r["rs_btc_4h"]), float(r["rs_btc_24h"]), float(r["rs_btc_72h"]),
                float(r["cs_rank_ret_4h"]), float(r["cs_rank_ret_24h"]), float(r["cs_rank_ret_72h"]),
                float(r["cs_rank_rsi_1h"]), float(r["btc_regime"]),
            ])

        if not cand_indices:
            return df

        X = np.asarray(feat_rows, dtype=np.float64)
        X = np.where(np.isfinite(X), X, np.nan)
        probs = clf.predict_proba(X)[:, 1]
        sw_arr = df["sideways_ok"].to_numpy(dtype=np.int8) if "sideways_ok" in df.columns else np.ones(n, dtype=np.int8)

        thr = self._threshold
        enter_long = np.zeros(n, dtype=np.int8)
        tags = [""] * n
        prob_col = np.full(n, np.nan, dtype=np.float64)
        for idx, p_val in zip(cand_indices, probs):
            p_round = round(float(p_val), 5)
            prob_col[idx] = p_round
            if p_round >= thr and int(sw_arr[idx]) == 1:
                enter_long[idx] = 1
                tags[idx] = f"ft20_long|{sid}|{mid}|{emode}|long|p{p_round:.3f}"

        df["ft20_prob"] = prob_col
        df["enter_long"] = enter_long
        df["enter_short"] = 0
        df["enter_tag"] = tags
        return df
