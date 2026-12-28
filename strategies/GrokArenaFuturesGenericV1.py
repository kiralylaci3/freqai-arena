"""
GrokArenaFuturesGenericV1.py — Generic Freqtrade USD-M Futures strategy supporting
all 12 Arena strategies x 6 AI models x 3 exit modes (fixed, be_trail, stepped_tp)
driven dynamically by active_winner_futures.json (or config["ft20_winner_path"]).

Key guarantees:
  - Exact indicator, signal, feature, model-probability, and exit parity with ft20_core.py.
  - Hot-reloads active_winner_futures.json and its model file atomically for NEW entries.
  - Per-trade exit isolation: every open trade persists its own exit_mode, sl_pct, tp_pct,
    peak_fav, sl_cur, and tp_cur in trade custom_data (and encodes exit_mode in enter_tag).
    Switching the active winner never force-closes an open position or drops/alters its stop.
  - Backward-compatible with existing s03 trades (defaults to be_trail if legacy tag).
"""
from datetime import datetime, timezone
import json
import logging
import pathlib
import sys
from typing import Any, Optional

from catboost import CatBoostClassifier
import joblib
import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, stoploss_from_open

ARENA_FT20_DIR = str(pathlib.Path.home() / "freqtrade" / "arena" / "futures_top20")
if ARENA_FT20_DIR not in sys.path:
    sys.path.insert(0, ARENA_FT20_DIR)

import ft20_core as ft20

logger = logging.getLogger(__name__)

import split_system_common as _ssc

DEFAULT_WINNER_PATH = _ssc.SHORT_WINNER_PATH
DEFAULT_LEGACY_WINNER_PATH = _ssc.LEGACY_WINNER_PATH
DEFAULT_LEGACY_MODEL_PATH = (
    pathlib.Path.home() / "freqtrade" / "user_data" / "models" / "ft20_s03_catboost" / "catboost_s03_be_trail.cbm"
)

FEATURE_COLS = list(ft20.FEATURE_COLS)
SL_ATR_MULT = ft20.SL_ATR_MULT
TP_ATR_MULT = ft20.TP_ATR_MULT
SL_MIN_PCT = ft20.SL_MIN_PCT
SL_MAX_PCT = ft20.SL_MAX_PCT
MAX_HOLD_SECONDS = 72 * 3600
SIGNAL_COOLDOWN_BARS = 6
DEFAULT_THRESHOLD = 0.60
VALID_EXIT_MODES = ("fixed", "be_trail", "stepped_tp")


def _to_close_time_ms(date_series: pd.Series, step_ms: int) -> np.ndarray:
    """Convert Freqtrade UTC candle open timestamp to exact Binance close_time_ms."""
    ts = pd.to_datetime(date_series, utc=True)
    open_ms = ((ts - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)).to_numpy(dtype=np.int64)
    return open_ms + (step_ms - 1)


def compute_exit_step(
    exit_mode: str,
    gross_pct: float,
    sl_pct: float,
    tp_pct: float,
    peak_fav: float,
    sl_cur: float,
    tp_cur: float,
) -> tuple[bool, Optional[str], float, float, float]:
    """
    Exact conservative stop-first replica of ft20_core.py eval_1m_all_modes for all 3 exit modes:
      - fixed:      SL -sl_pct, TP +tp_pct
      - be_trail:   init -sl_pct; peak >= 1.5*atr_eff -> BE +0.25%;
                    peak >= 2.6*atr_eff -> trail max(1.8*atr_eff, peak - 1.2*atr_eff)
      - stepped_tp: init -sl_pct / +tp_pct;
                    peak >= 2.0*atr_eff -> SL +1.0*atr_eff, TP +4.0*atr_eff;
                    peak >= 3.5*atr_eff -> SL +2.4*atr_eff, TP +6.0*atr_eff
    Returns (should_exit, reason, new_peak_fav, new_sl_cur, new_tp_cur).
    """
    atr_eff = sl_pct / SL_ATR_MULT

    # 1. Conservative stop check FIRST
    if gross_pct <= sl_cur + 1e-9:
        if exit_mode == "be_trail":
            if sl_cur > 0.25 + 1e-9:
                reason = "be_trail_stop"
            elif sl_cur >= 0.25 - 1e-9:
                reason = "be_stop"
            else:
                reason = "init_atr_sl"
        elif exit_mode == "stepped_tp":
            reason = "stepped_sl_lock" if sl_cur > 0.0 else "init_atr_sl"
        else:
            reason = "fixed_sl"
        return True, reason, peak_fav, sl_cur, tp_cur

    # 2. Target check (for modes with a TP cap)
    if exit_mode == "fixed":
        if gross_pct >= tp_cur - 1e-9:
            return True, "fixed_tp", max(peak_fav, gross_pct), sl_cur, tp_cur
        return False, None, max(peak_fav, gross_pct), sl_cur, tp_cur

    if exit_mode == "stepped_tp":
        if gross_pct >= tp_cur - 1e-9:
            return True, "stepped_tp_hit", max(peak_fav, gross_pct), sl_cur, tp_cur
        if gross_pct > peak_fav:
            peak_fav = gross_pct
            if peak_fav >= 2.0 * atr_eff:
                if 1.0 * atr_eff > sl_cur:
                    sl_cur = 1.0 * atr_eff
                if 4.0 * atr_eff > tp_cur:
                    tp_cur = 4.0 * atr_eff
            if peak_fav >= 3.5 * atr_eff:
                if 2.4 * atr_eff > sl_cur:
                    sl_cur = 2.4 * atr_eff
                if 6.0 * atr_eff > tp_cur:
                    tp_cur = 6.0 * atr_eff
        return False, None, peak_fav, sl_cur, tp_cur

    # Default: be_trail
    if gross_pct > peak_fav:
        peak_fav = gross_pct
        be_trig = 1.5 * atr_eff
        tr_trig = 2.6 * atr_eff
        tr_lock = 1.8 * atr_eff
        tr_dist = 1.2 * atr_eff
        if peak_fav >= be_trig and 0.25 > sl_cur:
            sl_cur = 0.25
        if peak_fav >= tr_trig:
            cand = peak_fav - tr_dist
            if tr_lock > cand:
                cand = tr_lock
            if cand > sl_cur:
                sl_cur = cand
    return False, None, peak_fav, sl_cur, tp_cur


def load_arena_model(model_path: pathlib.Path, model_id: str) -> Any:
    """Load either native CatBoost (.cbm) or joblib-serialized sklearn/LGBM/XGB model."""
    if model_path.suffix == ".cbm" or (model_id == "catboost" and model_path.suffix != ".joblib"):
        clf = CatBoostClassifier()
        clf.load_model(str(model_path))
        return clf
    return joblib.load(str(model_path))


def parse_exit_mode_from_tag(enter_tag: Optional[str]) -> Optional[str]:
    if not enter_tag:
        return None
    if "|" in enter_tag:
        parts = enter_tag.split("|")
        if len(parts) >= 4 and parts[0] == "ft20" and parts[3] in VALID_EXIT_MODES:
            return parts[3]
    if enter_tag.startswith("ft20_s03_cb_"):
        return "be_trail"
    return None


def parse_strategy_from_tag(enter_tag: Optional[str]) -> Optional[str]:
    if not enter_tag:
        return None
    if "|" in enter_tag:
        parts = enter_tag.split("|")
        if len(parts) >= 4 and parts[0] == "ft20":
            return parts[1]
    if enter_tag.startswith("ft20_s03_cb_"):
        return "s03_ema_trend_pullback"
    return None


class GrokArenaFuturesGenericV1(IStrategy):
    INTERFACE_VERSION = 3

    can_short = True
    COORD_BOT_ID = "futures"
    timeframe = "1h"
    startup_candle_count = 350
    process_only_new_candles = True

    use_exit_signal = False
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    stoploss = -0.036
    use_custom_stoploss = True
    trailing_stop = False
    minimal_roi = {"0": 100.0}

    order_types = {
        "entry": "limit",
        "exit": "limit",
        "emergency_exit": "market",
        "force_entry": "market",
        "force_exit": "market",
        "stoploss": "market",
        "stoploss_on_exchange": False,
    }
    order_time_in_force = {
        "entry": "GTC",
        "exit": "GTC",
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._winner_path: pathlib.Path = pathlib.Path(
            config.get("ft20_winner_path", str(DEFAULT_WINNER_PATH))
        )
        self._sideways_cfg: dict = dict(_ssc.DEFAULT_SIDEWAYS_CFG)
        self._short_only: bool = True
        self._winner_mtime: float = -1.0
        self._strategy_id: str = "s03_ema_trend_pullback"
        self._model_id: str = "catboost"
        self._exit_mode: str = "be_trail"
        self._threshold: float = DEFAULT_THRESHOLD
        self._model_path: pathlib.Path = pathlib.Path(
            config.get("ft20_model_path", str(DEFAULT_LEGACY_MODEL_PATH))
        )
        self._model: Any = None
        self._model_mtime: float = -1.0
        self._loaded_model_path: Optional[pathlib.Path] = None

        self._cs_cache_key: Optional[int] = None
        self._cs_cache_df: Optional[pd.DataFrame] = None
        self._btc1h_ref: Optional[pd.DataFrame] = None
        self._btc4_ref: Optional[pd.DataFrame] = None

        self._refresh_winner_and_model()

        # Shared live portfolio coordinator (Futures + Spot): enforces shared max 2 open trades,
        # combined 2% UTC daily loss limit, combined stake sizing, and automatic USDC Universal Transfer.
        # Fail-safe: if coordinator fails to load or errors at entry, NEW entries are blocked.
        self._coord = None
        if not bool(config.get("dry_run", False)):
            try:
                import importlib.util as _ilu
                _spec = _ilu.spec_from_file_location(
                    "live_portfolio_coord",
                    pathlib.Path(__file__).resolve().parent / "live_portfolio_coord.py",
                )
                _cmod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_cmod)
                self._coord = _cmod.LivePortfolioCoordinator(
                    bot_id=str(getattr(self, "COORD_BOT_ID", "futures")),
                    max_total_trades=int(config.get("shared_max_open_trades", 2)),
                    dll_limit=float(config.get("daily_loss_limit", 0.02)),
                    dll_enabled=bool(config.get("daily_loss_limit_enabled", True)),
                    tradable_ratio=float(config.get("tradable_balance_ratio", 0.97)),
                )
                logger.info(
                    "Shared LivePortfolioCoordinator active (bot=%s, max_total=%d, dll=%.2f%%)",
                    self._coord.bot_id, self._coord.max_total_trades, self._coord.dll_limit * 100.0,
                )
            except Exception as e:
                self._coord = None
                logger.error("COORD ERROR: failed to load live_portfolio_coord (entries will be BLOCKED): %s", e, exc_info=True)

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if getattr(self, "_coord", None) is not None:
            self._coord.on_loop(self, current_time)

    def get_entry_signal(self, pair: str, timeframe: str, dataframe: DataFrame):
        signal, enter_tag = super().get_entry_signal(pair, timeframe, dataframe)
        if signal is None:
            return None, None
        if bool(self.config.get("dry_run", False)):
            return signal, enter_tag
        if getattr(self, "_coord", None) is None:
            logger.error("COORD FAIL-SAFE: coordinator not loaded, blocking signal for %s", pair)
            return None, None
        if not self._coord.prepare_entry(self, pair):
            return None, None
        return signal, enter_tag

    def custom_entry_price(
        self,
        pair: str,
        trade: Optional[Trade],
        current_time: datetime,
        proposed_rate: float,
        entry_tag: Optional[str],
        side: str,
        **kwargs,
    ) -> float:
        # Runs for BOTH automatic entries and manual /forceenter BEFORE Freqtrade reads
        # wallets.get_available_stake_amount() in get_valid_enter_price_and_stake().
        if trade is None and not bool(self.config.get("dry_run", False)):
            if getattr(self, "_coord", None) is not None:
                self._coord.ensure_entry_prepared(self, pair, now=current_time, entry_tag=entry_tag)
        return proposed_rate

    def custom_stake_amount(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_stake: float,
        min_stake: Optional[float],
        max_stake: float,
        leverage: float,
        entry_tag: Optional[str],
        side: str,
        **kwargs,
    ) -> float:
        if bool(self.config.get("dry_run", False)):
            return proposed_stake
        if getattr(self, "_coord", None) is None:
            logger.error("COORD FAIL-SAFE: coordinator not loaded, blocking custom_stake_amount for %s", pair)
            return 0.0
        # Ensure capital transfer & checks ran even if custom_entry_price was skipped (e.g. mode=="replace")
        if not self._coord.ensure_entry_prepared(self, pair, now=current_time, entry_tag=entry_tag):
            logger.warning("COORD BLOCK %s %s (tag=%s): entry preparation failed, returning stake 0.0", self._coord.bot_id, pair, entry_tag)
            return 0.0
        target = self._coord.get_reserved_stake(pair, 0.0)
        if target < 10.0:
            logger.warning("COORD BLOCK %s %s (tag=%s): reserved stake %.2f < 10.0, returning 0.0", self._coord.bot_id, pair, entry_tag, target)
            return 0.0
        # Re-read live available stake after any transfer so stale max_stake never caps a freshly funded wallet
        live_avail = max_stake
        if getattr(self, "wallets", None) is not None:
            try:
                live_avail = float(self.wallets.get_available_stake_amount())
            except Exception:
                live_avail = max_stake
        eff_max = max(float(max_stake), live_avail)
        final_stake = float(min(target, eff_max))
        if final_stake < 10.0:
            logger.warning("COORD BLOCK %s %s (tag=%s): final_stake %.2f < 10.0 (target=%.2f avail=%.2f)", self._coord.bot_id, pair, entry_tag, final_stake, target, eff_max)
            return 0.0
        return final_stake

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time: datetime,
        entry_tag: Optional[str],
        side: str,
        **kwargs,
    ) -> bool:
        if bool(self.config.get("dry_run", False)):
            return True
        if getattr(self, "_coord", None) is None:
            logger.error("COORD FAIL-SAFE: coordinator not loaded, blocking confirm_trade_entry for %s", pair)
            return False
        ok = self._coord.confirm_entry(pair, current_time, entry_tag)
        if not ok:
            self._coord.clear_reservation(pair)
            if self._coord.bot_id == "spot":
                self._coord.sweep_idle_spot_to_futures(strategy=self, reason="confirm_blocked")
        return ok

    def order_filled(self, pair: str, trade: Trade, order: Any, current_time: datetime, **kwargs) -> None:
        if getattr(self, "_coord", None) is None:
            return
        self._coord.clear_reservation(pair)
        if self._coord.bot_id == "spot" and getattr(order, "ft_order_side", "") == "sell":
            self._coord.sweep_idle_spot_to_futures(strategy=self, reason="spot_exit")

    def _refresh_winner_and_model(self) -> Optional[Any]:
        """Hot-reload winner spec and model file when either mtime changes."""
        try:
            wpath = self._winner_path if self._winner_path.exists() else DEFAULT_LEGACY_WINNER_PATH
            if wpath.exists():
                wm = wpath.stat().st_mtime
                if wm != self._winner_mtime:
                    w = json.loads(wpath.read_text(encoding="utf-8"))
                    sid = str(w.get("strategy_id", "s03_ema_trend_pullback"))
                    mid = str(w.get("model_id", "catboost"))
                    emode = str(w.get("exit_mode", "be_trail"))
                    thr = float(w.get("val_thr", DEFAULT_THRESHOLD))
                    if sid not in ft20.STRAT_NAME:
                        raise ValueError(f"Unknown strategy_id: {sid}")
                    if mid not in ft20.MODEL_NAME:
                        raise ValueError(f"Unknown model_id: {mid}")
                    if emode not in VALID_EXIT_MODES:
                        raise ValueError(f"Unknown exit_mode: {emode}")
                    mpath_raw = w.get("model_path") or self.config.get("ft20_model_path") or str(DEFAULT_LEGACY_MODEL_PATH)
                    mpath = pathlib.Path(mpath_raw)
                    self._strategy_id = sid
                    self._model_id = mid
                    self._exit_mode = emode
                    self._threshold = thr
                    self._model_path = mpath
                    self._sideways_cfg = dict(w.get("sideways_block") or _ssc.DEFAULT_SIDEWAYS_CFG)
                    self._short_only = str(w.get("side", "short")).lower() == "short"
                    self._winner_mtime = wm
                    logger.info(
                        "Loaded winner spec %s: strat=%s model=%s exit=%s thr=%.2f model_path=%s",
                        self._winner_path, sid, mid, emode, thr, mpath,
                    )
        except Exception as e:
            logger.error("Failed loading winner spec %s: %s", self._winner_path, e)
            return None

        try:
            if not self._model_path.exists():
                logger.error("Model file missing at %s — entries disabled", self._model_path)
                return None
            mtime = self._model_path.stat().st_mtime
            if self._model is None or mtime != self._model_mtime or self._loaded_model_path != self._model_path:
                clf = load_arena_model(self._model_path, self._model_id)
                self._model = clf
                self._model_mtime = mtime
                self._loaded_model_path = self._model_path
                logger.info(
                    "Loaded model %s (%s, mtime=%.0f, thr=%.2f)",
                    self._model_path, self._model_id, mtime, self._threshold,
                )
            return self._model
        except Exception as e:
            logger.error("Failed loading model %s: %s", self._model_path, e)
            return None

    def _get_whitelist(self) -> list[str]:
        if self.dp:
            wl = self.dp.current_whitelist()
            if wl:
                return list(wl)
        return list(self.config.get("exchange", {}).get("pair_whitelist", []))

    def informative_pairs(self) -> list[tuple[str, str]]:
        pairs = self._get_whitelist()
        out = []
        for p in pairs:
            out.append((p, "4h"))
            out.append((p, "15m"))
        if not any(p.startswith("BTC/") for p in pairs):
            out.append(("BTC/USDC:USDC", "1h"))
            out.append(("BTC/USDC:USDC", "4h"))
        return out

    def leverage(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag: Optional[str],
        side: str,
        **kwargs,
    ) -> float:
        return 1.0

    def _ensure_cross_sectional_context(self, latest_ct: int) -> None:
        """Compute BTC references and 20-pair cross-sectional ranks once per closed 1h candle."""
        if self._cs_cache_key == latest_ct and self._cs_cache_df is not None:
            return
        if not self.dp:
            return

        wl = self._get_whitelist()
        btc_pair = next((p for p in wl if p.startswith("BTC/")), "BTC/USDC:USDC")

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
        pair = metadata["pair"]
        df = dataframe.copy()
        if len(df) == 0:
            return df

        df["close_time"] = _to_close_time_ms(df["date"], 3_600_000)
        latest_ct = int(df["close_time"].iloc[-1])
        self._ensure_cross_sectional_context(latest_ct)

        c = df["close"].astype(np.float64)
        h = df["high"].astype(np.float64)
        l = df["low"].astype(np.float64)
        o = df["open"].astype(np.float64)
        v = df["volume"].astype(np.float64)

        df["ema20_1h"] = ft20.calc_ema(c, 20)
        df["ema50_1h"] = ft20.calc_ema(c, 50)
        df["ema_spread_1h"] = (df["ema20_1h"] - df["ema50_1h"]) / df["ema50_1h"] * 100.0
        df["px_vs_ema20_1h"] = (c - df["ema20_1h"]) / df["ema20_1h"] * 100.0
        df["ema20_slope_1h"] = (df["ema20_1h"] - df["ema20_1h"].shift(4)) / df["ema20_1h"].shift(4) * 100.0
        df["rsi_1h"] = ft20.calc_rsi(c, 14)
        df["rsi_1h_delta"] = df["rsi_1h"] - df["rsi_1h"].shift(1)
        df["atr_1h_pct"] = ft20.calc_atr_pct(h, l, c, 14)
        df["coin_adx14"] = np.nan_to_num(_ssc.compute_adx14(h.to_numpy(dtype=np.float64), l.to_numpy(dtype=np.float64), c.to_numpy(dtype=np.float64), 14), nan=0.0)
        atr_abs = (df["atr_1h_pct"] / 100.0) * c

        df["vol_ratio_1h"] = v / v.rolling(20, min_periods=10).mean().replace(0, np.nan)
        if "quote_volume" in df.columns:
            qv = df["quote_volume"].astype(np.float64)
        else:
            qv = ((h + l + c) / 3.0) * v
        qv24 = qv.rolling(24, min_periods=12).sum()
        qv7d = qv.rolling(168, min_periods=48).mean() * 24.0
        df["vol_surge_24h"] = qv24 / qv7d.replace(0, np.nan)

        df["ret_4h"] = (c / c.shift(4) - 1.0) * 100.0
        df["ret_24h"] = (c / c.shift(24) - 1.0) * 100.0
        df["ret_72h"] = (c / c.shift(72) - 1.0) * 100.0

        rng = (h - l).replace(0, np.nan)
        df["lwick"] = (np.minimum(o, c) - l) / rng
        df["uwick"] = (h - np.maximum(o, c)) / rng
        df["body_pct"] = (c - o) / o.replace(0, np.nan) * 100.0

        df["donch_hi20"] = h.shift(1).rolling(20, min_periods=20).max()
        df["donch_lo20"] = l.shift(1).rolling(20, min_periods=20).min()

        bb_mid = c.rolling(20, min_periods=20).mean()
        bb_std = c.rolling(20, min_periods=20).std()
        df["bb_upper"] = bb_mid + 2.0 * bb_std
        df["bb_lower"] = bb_mid - 2.0 * bb_std
        df["bb_width_pct"] = ((df["bb_upper"] - df["bb_lower"]) / bb_mid.replace(0, np.nan)) * 100.0
        df["bb_width_q25"] = df["bb_width_pct"].shift(1).rolling(100, min_periods=40).quantile(0.25)

        z_mean = c.rolling(48, min_periods=30).mean()
        z_std = c.rolling(48, min_periods=30).std().replace(0, np.nan)
        df["zscore_48"] = (c - z_mean) / z_std

        typ = (h + l + c) / 3.0
        vwap_num = (typ * v).rolling(24, min_periods=12).sum()
        vwap_den = v.rolling(24, min_periods=12).sum().replace(0, np.nan)
        df["vwap_24h"] = vwap_num / vwap_den
        df["vwap_dist_pct"] = (c - df["vwap_24h"]) / df["vwap_24h"].replace(0, np.nan) * 100.0

        df["st_dir"] = ft20.calc_supertrend_dir(h.values, l.values, c.values, atr_abs.values, 3.0)

        macd_line = ft20.calc_ema(c, 12) - ft20.calc_ema(c, 26)
        macd_sig = ft20.calc_ema(macd_line, 9)
        df["macd_hist"] = macd_line - macd_sig
        df["macd_hist_norm"] = df["macd_hist"] / c.replace(0, np.nan) * 100.0

        df["kc_upper"] = df["ema20_1h"] + 1.5 * atr_abs
        df["kc_lower"] = df["ema20_1h"] - 1.5 * atr_abs

        # Merge 4h pair informative (strictly causal on close_time)
        df4h = self.dp.get_pair_dataframe(pair, "4h") if self.dp else None
        if df4h is not None and len(df4h) > 0:
            d4 = df4h[["date", "close"]].copy()
            d4["close_time"] = _to_close_time_ms(d4["date"], 14_400_000)
            c4 = d4["close"].astype(np.float64)
            e20_4 = ft20.calc_ema(c4, 20)
            e50_4 = ft20.calc_ema(c4, 50)
            d4["ema_spread_4h"] = (e20_4 - e50_4) / e50_4 * 100.0
            d4["trend_4h"] = np.where(
                (e20_4 > e50_4) & (c4 > e50_4), 1,
                np.where((e20_4 < e50_4) & (c4 < e50_4), -1, 0),
            )
            bb4_m = c4.rolling(20, min_periods=20).mean()
            bb4_s = c4.rolling(20, min_periods=20).std()
            d4["bb4_upper"] = bb4_m + 1.8 * bb4_s
            d4["bb4_lower"] = bb4_m - 1.8 * bb4_s
            df = pd.merge_asof(
                df.sort_values("close_time"),
                d4[["close_time", "ema_spread_4h", "trend_4h", "bb4_upper", "bb4_lower"]].sort_values("close_time"),
                on="close_time",
                direction="backward",
            )
        else:
            df["ema_spread_4h"] = np.nan
            df["trend_4h"] = 0
            df["bb4_upper"] = np.nan
            df["bb4_lower"] = np.nan

        # Merge 15m RSI (strictly causal on close_time)
        df15 = self.dp.get_pair_dataframe(pair, "15m") if self.dp else None
        if df15 is not None and len(df15) > 0:
            d15 = df15[["date", "close"]].copy()
            d15["close_time"] = _to_close_time_ms(d15["date"], 900_000)
            d15["rsi_15m"] = ft20.calc_rsi(d15["close"].astype(np.float64), 14)
            df = pd.merge_asof(
                df,
                d15[["close_time", "rsi_15m"]].sort_values("close_time"),
                on="close_time",
                direction="backward",
            )
        else:
            df["rsi_15m"] = np.nan

        # Merge BTC 1h & 4h references
        if self._btc1h_ref is not None:
            df = pd.merge_asof(df, self._btc1h_ref, on="close_time", direction="backward")
            df["rs_btc_4h"] = df["ret_4h"] - df["btc_ret_4h"]
            df["rs_btc_24h"] = df["ret_24h"] - df["btc_ret_24h"]
            df["rs_btc_72h"] = df["ret_72h"] - df["btc_ret_72h"]
        else:
            df["rs_btc_4h"] = np.nan
            df["rs_btc_24h"] = np.nan
            df["rs_btc_72h"] = np.nan
            df["btc_adx14"] = 0.0

        if self._btc4_ref is not None:
            df = pd.merge_asof(df, self._btc4_ref, on="close_time", direction="backward")
        else:
            df["btc_regime"] = 0

        # Merge cross-sectional ranks
        if self._cs_cache_df is not None:
            sub_cs = self._cs_cache_df[self._cs_cache_df["pair"] == pair][
                ["close_time", "cs_rank_ret_4h", "cs_rank_ret_24h", "cs_rank_ret_72h", "cs_rank_rsi_1h"]
            ]
            df = df.merge(sub_cs, on="close_time", how="left")
        else:
            df["cs_rank_ret_4h"] = np.nan
            df["cs_rank_ret_24h"] = np.nan
            df["cs_rank_ret_72h"] = np.nan
            df["cs_rank_rsi_1h"] = np.nan

        df["sideways_ok"] = _ssc.sideways_ok(
            df["btc_adx14"].to_numpy(dtype=np.float64),
            df["coin_adx14"].to_numpy(dtype=np.float64),
            self._sideways_cfg,
        ).astype(np.int8)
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
        use_fixed = (sid == "v1_fixed_tp1")

        sig = ft20.generate_signal_dir(df, sid)
        if self._short_only:
            # Strictly SHORT-ONLY system: ignore long signals before cooldown & scoring
            sig = np.where(sig == -1, -1, 0)
        idxs = np.nonzero(sig)[0]
        if len(idxs) == 0:
            return df

        atr_arr = df["atr_1h_pct"].to_numpy(dtype=np.float64)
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
            d = int(sig[i])
            r = df.iloc[i]
            cand_indices.append(int(i))
            feat_rows.append([
                float(d),
                atr_val,
                sl_pct,
                tp_pct,
                float(r["rsi_1h"]),
                float(r["rsi_1h_delta"]),
                float(r["rsi_15m"]),
                float(r["ema_spread_1h"]),
                float(r["px_vs_ema20_1h"]),
                float(r["ema20_slope_1h"]),
                float(r["ema_spread_4h"]),
                float(r["vol_ratio_1h"]),
                float(r["vol_surge_24h"]),
                float(r["bb_width_pct"]),
                float(r["zscore_48"]),
                float(r["vwap_dist_pct"]),
                float(r["macd_hist_norm"]),
                float(r["lwick"] if d == 1 else r["uwick"]),
                float(r["body_pct"] * d),
                float(r["rs_btc_4h"] * d),
                float(r["rs_btc_24h"] * d),
                float(r["rs_btc_72h"] * d),
                float(r["cs_rank_ret_4h"] if d == 1 else 1.0 - r["cs_rank_ret_4h"]),
                float(r["cs_rank_ret_24h"] if d == 1 else 1.0 - r["cs_rank_ret_24h"]),
                float(r["cs_rank_ret_72h"] if d == 1 else 1.0 - r["cs_rank_ret_72h"]),
                float(r["cs_rank_rsi_1h"] if d == 1 else 1.0 - r["cs_rank_rsi_1h"]),
                float(r["btc_regime"] * d),
            ])

        if not cand_indices:
            return df

        X = np.asarray(feat_rows, dtype=np.float64)
        X = np.where(np.isfinite(X), X, np.nan)
        probs = clf.predict_proba(X)[:, 1]

        thr = self._threshold
        enter_long = np.zeros(n, dtype=np.int8)
        enter_short = np.zeros(n, dtype=np.int8)
        tags = [""] * n
        prob_col = np.full(n, np.nan, dtype=np.float64)

        sw_arr = df["sideways_ok"].to_numpy(dtype=np.int8) if "sideways_ok" in df.columns else np.ones(n, dtype=np.int8)
        for idx, p_val in zip(cand_indices, probs):
            p_round = round(float(p_val), 5)
            prob_col[idx] = p_round
            if p_round >= thr and int(sw_arr[idx]) == 1:
                d = int(sig[idx])
                dir_lbl = "long" if d == 1 else "short"
                tag = f"ft20_short|{sid}|{mid}|{emode}|{dir_lbl}|p{p_round:.3f}"
                if d == 1 and not self._short_only:
                    enter_long[idx] = 1
                    tags[idx] = tag
                elif d == -1:
                    enter_short[idx] = 1
                    tags[idx] = tag

        df["ft20_prob"] = prob_col
        df["enter_long"] = enter_long
        df["enter_short"] = enter_short
        df["enter_tag"] = tags
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        df["exit_long"] = 0
        df["exit_short"] = 0
        return df

    def _get_or_init_trade_state(self, pair: str, trade: Trade) -> tuple[str, float, float, float, float, float]:
        """
        Load or initialize per-trade (exit_mode, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur)
        persisted in trade custom_data. Once initialized, a winner switch never alters this trade's exit rules.
        """
        emode = trade.get_custom_data("ft20_exit_mode", default=None)
        sl_pct = trade.get_custom_data("ft20_sl_pct", default=None)
        tp_pct = trade.get_custom_data("ft20_tp_pct", default=None)
        peak_fav = trade.get_custom_data("ft20_peak_fav", default=None)
        sl_cur = trade.get_custom_data("ft20_sl_cur", default=None)
        tp_cur = trade.get_custom_data("ft20_tp_cur", default=None)

        # Backward compatibility with legacy GrokArenaFuturesS03V1 trades
        if sl_cur is None:
            legacy_sl_b = trade.get_custom_data("ft20_sl_b", default=None)
            if legacy_sl_b is not None:
                sl_cur = float(legacy_sl_b)
                trade.set_custom_data("ft20_sl_cur", sl_cur)

        if emode is None:
            emode = parse_exit_mode_from_tag(trade.enter_tag) or self._exit_mode
            trade.set_custom_data("ft20_exit_mode", emode)

        if sl_pct is None or tp_pct is None:
            sid_tag = parse_strategy_from_tag(trade.enter_tag) or self._strategy_id
            if sid_tag == "v1_fixed_tp1":
                sl_pct = 1.0
                tp_pct = 1.6
            else:
                atr_val = 1.5
                try:
                    if self.dp:
                        analyzed, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                        if analyzed is not None and len(analyzed) > 0 and "atr_1h_pct" in analyzed.columns:
                            val = float(analyzed["atr_1h_pct"].iloc[-1])
                            if np.isfinite(val) and val > 0.1:
                                atr_val = val
                except Exception as e:
                    logger.warning("Could not read atr_1h_pct for %s: %s", pair, e)
                sl_pct = float(np.clip(SL_ATR_MULT * atr_val, SL_MIN_PCT, SL_MAX_PCT))
                tp_pct = float(np.clip(TP_ATR_MULT * atr_val, 2.0 * SL_MIN_PCT, 2.0 * SL_MAX_PCT))
            peak_fav = float(peak_fav or 0.0)
            sl_cur = float(sl_cur if sl_cur is not None else -sl_pct)
            tp_cur = float(tp_cur if tp_cur is not None else tp_pct)
            trade.set_custom_data("ft20_sl_pct", sl_pct)
            trade.set_custom_data("ft20_tp_pct", tp_pct)
            trade.set_custom_data("ft20_peak_fav", peak_fav)
            trade.set_custom_data("ft20_sl_cur", sl_cur)
            trade.set_custom_data("ft20_tp_cur", tp_cur)

        return (
            str(emode),
            float(sl_pct),
            float(tp_pct),
            float(peak_fav or 0.0),
            float(sl_cur if sl_cur is not None else -float(sl_pct)),
            float(tp_cur if tp_cur is not None else float(tp_pct)),
        )

    @staticmethod
    def _gross_pct(trade: Trade, current_rate: float) -> float:
        entry = float(trade.open_rate)
        if entry <= 0:
            return 0.0
        if trade.is_short:
            return (entry - current_rate) / entry * 100.0
        return (current_rate - entry) / entry * 100.0

    def custom_stoploss(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        after_fill: bool,
        **kwargs,
    ) -> Optional[float]:
        emode, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur = self._get_or_init_trade_state(pair, trade)
        gross_pct = self._gross_pct(trade, current_rate)
        should_exit, reason, new_peak, new_sl, new_tp = compute_exit_step(
            emode, gross_pct, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur
        )
        if new_peak != peak_fav:
            trade.set_custom_data("ft20_peak_fav", new_peak)
        if new_sl != sl_cur:
            trade.set_custom_data("ft20_sl_cur", new_sl)
            sl_cur = new_sl
        if new_tp != tp_cur:
            trade.set_custom_data("ft20_tp_cur", new_tp)

        if should_exit and reason and "tp" not in reason:
            return -0.0001
        return stoploss_from_open(
            sl_cur / 100.0,
            gross_pct / 100.0,
            is_short=trade.is_short,
            leverage=1.0,
        )

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> Optional[str]:
        emode, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur = self._get_or_init_trade_state(pair, trade)
        gross_pct = self._gross_pct(trade, current_rate)
        should_exit, reason, new_peak, new_sl, new_tp = compute_exit_step(
            emode, gross_pct, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur
        )
        if new_peak != peak_fav:
            trade.set_custom_data("ft20_peak_fav", new_peak)
        if new_sl != sl_cur:
            trade.set_custom_data("ft20_sl_cur", new_sl)
        if new_tp != tp_cur:
            trade.set_custom_data("ft20_tp_cur", new_tp)

        if should_exit and reason:
            return reason

        open_utc = trade.open_date_utc
        if open_utc.tzinfo is None:
            open_utc = open_utc.replace(tzinfo=timezone.utc)
        cur_utc = current_time if current_time.tzinfo is not None else current_time.replace(tzinfo=timezone.utc)
        if (cur_utc - open_utc).total_seconds() >= MAX_HOLD_SECONDS:
            return "max_hold_72h"

        return None
