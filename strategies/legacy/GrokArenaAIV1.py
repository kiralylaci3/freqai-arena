import json
import pathlib
from datetime import datetime, timezone
from functools import reduce

import numpy as np
import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative, stoploss_from_open

ACTIVE_WINNER_PATH = pathlib.Path.home() / "freqtrade" / "arena" / "active_winner.json"
VALID_EXIT_MODES = ("fixed", "be_trail", "stepped_tp")
DEFAULT_EXIT_MODE = "stepped_tp"  # Validated winner (6/6 fresh 30d/14d/7d windows + 16m #1 best)
MAX_HOLD_SECONDS = 72 * 3600  # 72h Arena horizon


class GrokArenaAIV1(IStrategy):
    """
    Workspace 3 FreqAI Arena Strategy (supports Spot long-only AND 1x Futures Long+Short).
    Reads ~/freqtrade/arena/active_winner.json for active Dual-OOS winner metadata
    and executes the strictly causal Arena dynamic exit engine (default: Mode C 'stepped_tp'):
      - Initial SL = -1.3x entry 1h ATR (clamped [-3.5%, -1.0%]), TP = +2.6x ATR_eff
      - Stage 1 (peak >= +2.0x ATR_eff): SL -> +1.0x ATR_eff, TP -> +4.0x ATR_eff
      - Stage 2 (peak >= +3.5x ATR_eff): SL -> +2.4x ATR_eff, TP -> +6.0x ATR_eff
      - Max hold: 72h
    Note: On Spot (trading_mode='spot'), Freqtrade safely ignores enter_short/exit_short
    and runs strictly long-only; on Futures (trading_mode='futures'), leverage is locked to 1.0x.
    """

    INTERFACE_VERSION = 3
    can_short = False  # Dynamically enabled in __init__ when trading_mode == 'futures'
    timeframe = "1h"
    process_only_new_candles = True
    use_exit_signal = True
    startup_candle_count: int = 60

    # Emergency hard stop floor; custom_stoploss manages dynamic ATR stops on every live loop
    stoploss = -0.045
    use_custom_stoploss = True
    trailing_stop = False

    # Disabled static ROI cap so dynamic stepped_tp targets (+2.6x/+4.0x/+6.0x ATR) run cleanly
    minimal_roi = {"0": 100}

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.can_short = str(config.get('trading_mode', 'spot')).lower() == 'futures'
        self._entry_atr_cache: dict[int, float] = {}

    def leverage(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        """Strictly 1.0x leverage (no leverage) for both longs and shorts."""
        return 1.0

    def _read_active_winner(self) -> dict:
        try:
            if ACTIVE_WINNER_PATH.exists():
                return json.loads(ACTIVE_WINNER_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _active_winner_tag(self, side: str = "long") -> str:
        w = self._read_active_winner()
        suffix = "_short" if side == "short" else ""
        if w:
            sid = w.get("strategy_id", "s10_supertrend_atr")
            mid = w.get("model_id", "freqai")
            return f"arena_{sid}_{mid}{suffix}"[:48]
        return f"arena_v2_bo_retest_atr{suffix}"[:48]

    def _active_exit_mode(self) -> str:
        w = self._read_active_winner()
        mode = str(w.get("exit_mode", DEFAULT_EXIT_MODE))
        return mode if mode in VALID_EXIT_MODES else DEFAULT_EXIT_MODE

    def _get_entry_atr_eff(self, pair: str, trade: Trade) -> tuple[float, float]:
        """
        Returns (sl_pct_frac, atr_eff_frac) strictly causally from the 1h ATR% at trade entry.
        sl_pct is clamped to [0.010, 0.035] (1.0%..3.5%), and atr_eff = sl_pct / 1.3.
        """
        tid = getattr(trade, "id", None)
        if tid is not None and tid in self._entry_atr_cache:
            sl_pct = self._entry_atr_cache[tid]
            return sl_pct, sl_pct / 1.3

        atr_pct = 0.015
        try:
            dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if dataframe is not None and not dataframe.empty and "atr_pct" in dataframe.columns:
                open_dt = trade.open_date_utc
                if open_dt is not None and "date" in dataframe.columns:
                    df_dates = pd.to_datetime(dataframe["date"], utc=True)
                    open_ts = pd.Timestamp(open_dt)
                    if open_ts.tzinfo is None:
                        open_ts = open_ts.tz_localize("UTC")
                    prior = dataframe.loc[df_dates <= open_ts]
                    row = prior.iloc[-1] if not prior.empty else dataframe.iloc[-1]
                else:
                    row = dataframe.iloc[-1]
                val = row.get("atr_pct", np.nan)
                if pd.notna(val) and np.isfinite(val) and float(val) > 0.0005:
                    atr_pct = float(val)
        except Exception:
            pass

        sl_pct = max(0.010, min(0.035, 1.3 * atr_pct))
        if tid is not None:
            self._entry_atr_cache[tid] = sl_pct
        return sl_pct, sl_pct / 1.3

    def _compute_dynamic_levels(
        self, pair: str, trade: Trade, current_rate: float
    ) -> tuple[str, int, float, float, float]:
        """
        Strictly causal calculation of (exit_mode, stage, sl_open_frac, tp_open_frac, curr_gross_frac)
        using only trade.open_rate, live observed peak (max_rate for long, min_rate for short),
        and current_rate (evaluated on every throttle loop).
        """
        exit_mode = self._active_exit_mode()
        sl_pct, atr_eff = self._get_entry_atr_eff(pair, trade)
        open_rate = float(trade.open_rate)
        is_short = bool(getattr(trade, "is_short", False))

        if is_short:
            min_rate = float(trade.min_rate) if getattr(trade, "min_rate", None) else current_rate
            curr_gross = 1.0 - (current_rate / open_rate)
            peak_gross = max(1.0 - (min_rate / open_rate), curr_gross, 0.0)
        else:
            max_rate = float(trade.max_rate) if getattr(trade, "max_rate", None) else current_rate
            curr_gross = (current_rate / open_rate) - 1.0
            peak_gross = max((max_rate / open_rate) - 1.0, curr_gross, 0.0)

        stage = 0
        if exit_mode == "stepped_tp":
            # Mode C: Stepped Dynamic Target Raise
            sl_open = -sl_pct
            tp_open = 2.6 * atr_eff
            if peak_gross >= 2.0 * atr_eff:
                sl_open = max(sl_open, 1.0 * atr_eff)
                tp_open = 4.0 * atr_eff
                stage = 1
            if peak_gross >= 3.5 * atr_eff:
                sl_open = max(sl_open, 2.4 * atr_eff)
                tp_open = 6.0 * atr_eff
                stage = 2
            return exit_mode, stage, sl_open, tp_open, curr_gross

        if exit_mode == "be_trail":
            # Mode B: Breakeven + Trailing (no fixed TP cap)
            sl_open = -sl_pct
            if peak_gross >= 1.5 * atr_eff:
                sl_open = max(sl_open, 0.0025)
                stage = 1
            if peak_gross >= 2.6 * atr_eff:
                sl_open = max(sl_open, 1.8 * atr_eff, peak_gross - 1.2 * atr_eff)
                stage = 2
            return exit_mode, stage, sl_open, 100.0, curr_gross

        # Mode A: Fixed TP/SL
        return "fixed", 0, -sl_pct, 2.6 * atr_eff, curr_gross

    @informative("4h")
    def populate_indicators_4h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema_20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema_50"] = ta.EMA(dataframe, timeperiod=50)
        return dataframe

    def feature_engineering_expand_all(
        self, dataframe: DataFrame, period: int, metadata: dict, **kwargs
    ) -> DataFrame:
        close = dataframe["close"]
        volume = dataframe["volume"]
        ema = ta.EMA(dataframe, timeperiod=period)
        bb = ta.BBANDS(dataframe, timeperiod=period, nbdevup=2.0, nbdevdn=2.0)

        new_cols = {
            "%-rsi-period": ta.RSI(dataframe, timeperiod=period),
            "%-mfi-period": ta.MFI(dataframe, timeperiod=period),
            "%-adx-period": ta.ADX(dataframe, timeperiod=period),
            "%-ema_dist-period": (close - ema) / (close + 1e-9),
            "%-atr_pct-period": ta.ATR(dataframe, timeperiod=period) / (close + 1e-9),
            "%-bb_width-period": (bb["upperband"] - bb["lowerband"]) / (bb["middleband"] + 1e-9),
            "%-bb_pctb-period": (close - bb["lowerband"]) / (
                bb["upperband"] - bb["lowerband"] + 1e-9
            ),
            "%-vol_ratio-period": volume / (volume.rolling(period).mean() + 1e-9),
            "%-roc-period": ta.ROC(dataframe, timeperiod=period),
        }
        return pd.concat([dataframe, DataFrame(new_cols, index=dataframe.index)], axis=1)

    def feature_engineering_expand_basic(
        self, dataframe: DataFrame, metadata: dict, **kwargs
    ) -> DataFrame:
        close = dataframe["close"]
        ema20 = ta.EMA(dataframe, timeperiod=20)
        ema50 = ta.EMA(dataframe, timeperiod=50)
        macd = ta.MACD(dataframe)

        new_cols = {
            "%-pct_change_1": close.pct_change(1),
            "%-pct_change_6": close.pct_change(6),
            "%-pct_change_12": close.pct_change(12),
            "%-pct_change_24": close.pct_change(24),
            "%-ema20_50_dist": (ema20 - ema50) / (close + 1e-9),
            "%-macd_hist_norm": macd["macdhist"] / (close + 1e-9),
            "%-raw_volume": dataframe["volume"],
        }
        return pd.concat([dataframe, DataFrame(new_cols, index=dataframe.index)], axis=1)

    def feature_engineering_standard(
        self, dataframe: DataFrame, metadata: dict, **kwargs
    ) -> DataFrame:
        new_cols = {
            "%-day_of_week": dataframe["date"].dt.dayofweek,
            "%-hour_of_day": dataframe["date"].dt.hour,
        }
        return pd.concat([dataframe, DataFrame(new_cols, index=dataframe.index)], axis=1)

    def set_freqai_targets(self, dataframe: DataFrame, metadata: dict, **kwargs) -> DataFrame:
        lp = int(self.freqai_info["feature_parameters"].get("label_period_candles", 12))
        dataframe["&-target_ret12"] = dataframe["close"].shift(-lp) / dataframe["close"] - 1.0
        return dataframe

    @staticmethod
    def _calc_supertrend_dir(high: np.ndarray, low: np.ndarray, close: np.ndarray, atr_abs: np.ndarray, mult: float = 3.0) -> np.ndarray:
        """Causal SuperTrend direction (+1 bullish, -1 bearish), identical to arena_strategies.py."""
        n = len(close)
        hl2 = 0.5 * (high + low)
        ub = hl2 + mult * np.nan_to_num(atr_abs, nan=0.0)
        lb = hl2 - mult * np.nan_to_num(atr_abs, nan=0.0)
        st_dir = np.ones(n, dtype=np.int8)
        fub = ub.copy()
        flb = lb.copy()
        for i in range(1, n):
            fub[i] = ub[i] if (ub[i] < fub[i - 1] or close[i - 1] > fub[i - 1]) else fub[i - 1]
            flb[i] = lb[i] if (lb[i] > flb[i - 1] or close[i - 1] < flb[i - 1]) else flb[i - 1]
            if st_dir[i - 1] == 1:
                st_dir[i] = -1 if close[i] < flb[i] else 1
            else:
                st_dir[i] = 1 if close[i] > fub[i] else -1
        return st_dir

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        atr_14 = ta.ATR(dataframe, timeperiod=14)
        st_dir = self._calc_supertrend_dir(
            dataframe["high"].to_numpy(dtype=float),
            dataframe["low"].to_numpy(dtype=float),
            dataframe["close"].to_numpy(dtype=float),
            atr_14.to_numpy(dtype=float),
            mult=3.0,
        )
        new_cols = {
            "rsi_14": ta.RSI(dataframe, timeperiod=14),
            "adx_14": ta.ADX(dataframe, timeperiod=14),
            "ema_20": ta.EMA(dataframe, timeperiod=20),
            "ema_50": ta.EMA(dataframe, timeperiod=50),
            "atr_14": atr_14,
            "atr_pct": atr_14 / (dataframe["close"] + 1e-9),
            "vol_sma_20": dataframe["volume"].rolling(20).mean(),
            "roll_high_20": dataframe["high"].shift(1).rolling(20).max(),
            "roll_low_20": dataframe["low"].shift(1).rolling(20).min(),
            "st_dir": st_dir,
        }
        dataframe = pd.concat([dataframe, DataFrame(new_cols, index=dataframe.index)], axis=1)
        dataframe = self.freqai.start(dataframe, metadata, self)
        return dataframe

    def custom_stoploss(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        after_fill: bool,
        **kwargs,
    ) -> float | None:
        _, _, sl_open, _, _ = self._compute_dynamic_levels(pair, trade, current_rate)
        if sl_open >= current_profit:
            return -0.0001
        rel_sl = stoploss_from_open(
            sl_open,
            current_profit,
            is_short=trade.is_short,
            leverage=trade.leverage,
        )
        return rel_sl if rel_sl is not None else -0.0001

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        exit_mode, stage, _, tp_open, curr_gross = self._compute_dynamic_levels(
            pair, trade, current_rate
        )
        if exit_mode in ("stepped_tp", "fixed") and curr_gross >= tp_open:
            return f"arena_{exit_mode}_tp_s{stage}"

        open_dt = trade.open_date_utc
        if open_dt is not None:
            ct = current_time if current_time.tzinfo is not None else current_time.replace(tzinfo=timezone.utc)
            od = open_dt if open_dt.tzinfo is not None else open_dt.replace(tzinfo=timezone.utc)
            if (ct - od).total_seconds() >= MAX_HOLD_SECONDS:
                return "arena_max_hold_72h"
        return None

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        long_tag = self._active_winner_tag("long")
        short_tag = self._active_winner_tag("short")

        # Long entry: causal retest / breakout OR SuperTrend bullish flip, gated by FreqAI ML threshold
        retest_long = (df["close"] >= df["ema_20"] * 0.995) & (df["low"] <= df["ema_20"] * 1.01)
        breakout_long = df["close"] > df["roll_high_20"] * 0.992
        st_flip_long = (df["st_dir"] == 1) & (df["st_dir"].shift(1) == -1)

        long_conds = [
            df["do_predict"] == 1,
            df["&-target_ret12"] > 0.010,
            df["&-target_ret12"] > (df["&-target_ret12_mean"] + 0.70 * df["&-target_ret12_std"]),
            df["close"] > df["ema_50"],
            df["ema_20_4h"] > df["ema_50_4h"],
            (retest_long | breakout_long | st_flip_long),
            df["rsi_14"] > 42,
            df["rsi_14"] < 72,
            df["atr_pct"] < 0.045,
            df["volume"] > (df["vol_sma_20"] * 0.80),
        ]
        df.loc[reduce(lambda x, y: x & y, long_conds), ["enter_long", "enter_tag"]] = (1, long_tag)

        # Short entry: symmetric causal retest / breakdown OR SuperTrend bearish flip, gated by FreqAI ML threshold
        retest_short = (df["close"] <= df["ema_20"] * 1.005) & (df["high"] >= df["ema_20"] * 0.99)
        breakdown_short = df["close"] < df["roll_low_20"] * 1.008
        st_flip_short = (df["st_dir"] == -1) & (df["st_dir"].shift(1) == 1)

        short_conds = [
            df["do_predict"] == 1,
            df["&-target_ret12"] < -0.010,
            df["&-target_ret12"] < (df["&-target_ret12_mean"] - 0.70 * df["&-target_ret12_std"]),
            df["close"] < df["ema_50"],
            df["ema_20_4h"] < df["ema_50_4h"],
            (retest_short | breakdown_short | st_flip_short),
            df["rsi_14"] < 58,
            df["rsi_14"] > 28,
            df["atr_pct"] < 0.045,
            df["volume"] > (df["vol_sma_20"] * 0.80),
        ]
        df.loc[reduce(lambda x, y: x & y, short_conds), ["enter_short", "enter_tag"]] = (1, short_tag)
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        long_exit = [
            df["do_predict"] == 1,
            df["&-target_ret12"] < -0.010,
        ]
        df.loc[reduce(lambda x, y: x & y, long_exit), ["exit_long", "exit_tag"]] = (
            1,
            "arena_freqai_exit",
        )

        short_exit = [
            df["do_predict"] == 1,
            df["&-target_ret12"] > 0.010,
        ]
        df.loc[reduce(lambda x, y: x & y, short_exit), ["exit_short", "exit_tag"]] = (
            1,
            "arena_freqai_exit_short",
        )
        return df
