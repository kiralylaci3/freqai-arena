from datetime import datetime
from functools import reduce
from typing import Optional

import numpy as np
import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative, merge_informative_pair, stoploss_from_open
from timing_overlay import apply_exposure_stake, compute_timing_features


def _compute_structural_features(df: DataFrame) -> DataFrame:
    """Compute rolling 42h S/R, bounce, breakout-retest, wick, ATR%, RSI, volume ratio."""
    close = df["close"]
    open_ = df["open"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]

    atr_14 = ta.ATR(df, timeperiod=14)
    atr_pct = atr_14 / (close + 1e-9)
    rsi_14 = ta.RSI(df, timeperiod=14)
    vol_sma_20 = volume.rolling(20, min_periods=5).mean()
    vol_ratio_20 = volume / (vol_sma_20 + 1e-9)

    # Shifted 42h rolling S/R (no lookahead / no self-inclusion)
    sr_low_42h = low.rolling(42, min_periods=20).min().shift(1)
    sr_high_42h = high.rolling(42, min_periods=20).max().shift(1)

    dist_sr_low_42h = (close - sr_low_42h) / (sr_low_42h + 1e-9)
    dist_sr_high_42h = (sr_high_42h - close) / (sr_high_42h + 1e-9)

    # Candle / rejection wick structure
    body = (close - open_).abs()
    candle_range = (high - low).clip(lower=1e-9)
    lower_wick = np.minimum(open_, close) - low
    upper_wick = high - np.maximum(open_, close)
    wick_lower_ratio = lower_wick / candle_range
    wick_upper_ratio = upper_wick / candle_range

    bull_reject = (close > open_) | (lower_wick > body)
    bear_reject = (close < open_) | (upper_wick > body)

    # Family 1: Bounce within 0.8% of 42h S/R + rejection
    is_bounce_long = (
        (low <= sr_low_42h * 1.008)
        & (close >= sr_low_42h * 0.996)
        & (close <= sr_low_42h * 1.012)
        & bull_reject
    ).fillna(False).astype(int)

    is_bounce_short = (
        (high >= sr_high_42h * 0.992)
        & (close <= sr_high_42h * 1.004)
        & (close >= sr_high_42h * 0.988)
        & bear_reject
    ).fillna(False).astype(int)

    # Family 2: Breakout/Breakdown Retest
    bo_long_bar = (close > sr_high_42h) & (vol_ratio_20 >= 1.5)
    broken_high = sr_high_42h.where(bo_long_bar).shift(1).ffill(limit=5)
    had_bo_long = bo_long_bar.shift(1).rolling(6, min_periods=1).max().fillna(0) > 0
    is_retest_long = (
        had_bo_long
        & (low <= broken_high * 1.006)
        & (close >= broken_high * 0.994)
        & (close <= broken_high * 1.012)
        & bull_reject
    ).fillna(False).astype(int)

    bo_short_bar = (close < sr_low_42h) & (vol_ratio_20 >= 1.5)
    broken_low = sr_low_42h.where(bo_short_bar).shift(1).ffill(limit=5)
    had_bo_short = bo_short_bar.shift(1).rolling(6, min_periods=1).max().fillna(0) > 0
    is_retest_short = (
        had_bo_short
        & (high >= broken_low * 0.994)
        & (close <= broken_low * 1.006)
        & (close >= broken_low * 0.988)
        & bear_reject
    ).fillna(False).astype(int)

    return DataFrame(
        {
            "atr_14": atr_14,
            "atr_pct": atr_pct,
            "rsi_14": rsi_14,
            "vol_sma_20": vol_sma_20,
            "vol_ratio_20": vol_ratio_20,
            "sr_low_42h": sr_low_42h,
            "sr_high_42h": sr_high_42h,
            "dist_sr_low_42h": dist_sr_low_42h,
            "dist_sr_high_42h": dist_sr_high_42h,
            "wick_lower_ratio": wick_lower_ratio,
            "wick_upper_ratio": wick_upper_ratio,
            "is_bounce_long": is_bounce_long,
            "is_bounce_short": is_bounce_short,
            "is_retest_long": is_retest_long,
            "is_retest_short": is_retest_short,
        },
        index=df.index,
    )


def _compute_4h_regime(df_1h: DataFrame, df_4h: DataFrame) -> pd.Series:
    """Merge 4h EMA20/EMA50 regime onto 1h dataframe: +1 bull, -1 bear, 0 sideways."""
    if df_4h is None or df_4h.empty or len(df_4h) < 55:
        return pd.Series(0, index=df_1h.index, dtype=int)
    inf = df_4h[["date", "close"]].copy()
    inf["ema20"] = ta.EMA(inf, timeperiod=20)
    inf["ema50"] = ta.EMA(inf, timeperiod=50)
    merged = merge_informative_pair(df_1h[["date"]].copy(), inf, "1h", "4h", ffill=True)
    bull = (merged["ema20_4h"] > merged["ema50_4h"]) & (merged["close_4h"] > merged["ema50_4h"])
    bear = (merged["ema20_4h"] < merged["ema50_4h"]) & (merged["close_4h"] < merged["ema50_4h"])
    regime = np.where(bull, 1, np.where(bear, -1, 0))
    return pd.Series(regime, index=df_1h.index, dtype=int)


class GrokBinanceStrategyAIV1_v11(IStrategy):
    """Futures 1x Long+Short FreqAI v1.1: FinRL-X Timing Overlay + widened -1.5% SL / +2.5% TP + tighter bounce short."""

    INTERFACE_VERSION = 3
    can_short = True
    timeframe = "1h"
    process_only_new_candles = True
    use_exit_signal = True
    startup_candle_count: int = 120

    # Diagnostic v1.1 risk management: +2.5% TP, -1.5% initial stop (outer cap -2.5%), breakeven at +1.0%
    minimal_roi = {"0": 0.025}
    stoploss = -0.025
    use_custom_stoploss = True
    trailing_stop = False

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
        return 1.0

    @informative("4h")
    def populate_indicators_4h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema_20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema_50"] = ta.EMA(dataframe, timeperiod=50)
        return dataframe

    @informative("4h", "BTC/USDC:USDC", fmt="btc_{column}_{timeframe}")
    def populate_indicators_btc_4h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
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
        struct = _compute_structural_features(dataframe)
        btc_4h = self.dp.get_pair_dataframe("BTC/USDC:USDC", "4h") if self.dp else None
        coin_4h = self.dp.get_pair_dataframe(metadata["pair"], "4h") if self.dp else None
        btc_regime = _compute_4h_regime(dataframe, btc_4h)
        coin_regime_4h = _compute_4h_regime(dataframe, coin_4h)

        new_cols = {
            "%-day_of_week": dataframe["date"].dt.dayofweek,
            "%-hour_of_day": dataframe["date"].dt.hour,
            "%-btc_regime": btc_regime,
            "%-coin_regime_4h": coin_regime_4h,
            "%-dist_sr_low_42h": struct["dist_sr_low_42h"],
            "%-dist_sr_high_42h": struct["dist_sr_high_42h"],
            "%-vol_ratio_20": struct["vol_ratio_20"],
            "%-atr_pct": struct["atr_pct"],
            "%-rsi_14": struct["rsi_14"],
            "%-wick_lower_ratio": struct["wick_lower_ratio"],
            "%-wick_upper_ratio": struct["wick_upper_ratio"],
            "%-is_retest_long": struct["is_retest_long"],
            "%-is_retest_short": struct["is_retest_short"],
            "%-is_bounce_long": struct["is_bounce_long"],
            "%-is_bounce_short": struct["is_bounce_short"],
        }
        return pd.concat([dataframe, DataFrame(new_cols, index=dataframe.index)], axis=1)

    def set_freqai_targets(self, dataframe: DataFrame, metadata: dict, **kwargs) -> DataFrame:
        lp = int(self.freqai_info["feature_parameters"].get("label_period_candles", 12))
        dataframe["&-s_close"] = dataframe["close"].shift(-lp) / dataframe["close"] - 1.0
        return dataframe

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        struct = _compute_structural_features(dataframe)

        btc_bull = (dataframe["btc_ema_20_4h"] > dataframe["btc_ema_50_4h"]) & (
            dataframe["btc_close_4h"] > dataframe["btc_ema_50_4h"]
        )
        btc_bear = (dataframe["btc_ema_20_4h"] < dataframe["btc_ema_50_4h"]) & (
            dataframe["btc_close_4h"] < dataframe["btc_ema_50_4h"]
        )
        struct["btc_regime"] = np.where(btc_bull, 1, np.where(btc_bear, -1, 0))

        coin_bull = (dataframe["ema_20_4h"] > dataframe["ema_50_4h"]) & (
            dataframe["close_4h"] > dataframe["ema_50_4h"]
        )
        coin_bear = (dataframe["ema_20_4h"] < dataframe["ema_50_4h"]) & (
            dataframe["close_4h"] < dataframe["ema_50_4h"]
        )
        struct["coin_regime_4h"] = np.where(coin_bull, 1, np.where(coin_bear, -1, 0))

        timing = compute_timing_features(dataframe)
        dataframe = pd.concat([dataframe, struct, timing], axis=1)
        dataframe = self.freqai.start(dataframe, metadata, self)
        return dataframe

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
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        return apply_exposure_stake(
            dataframe, proposed_stake, min_stake, max_stake, current_time=current_time
        )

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
        # Near-TP lock: at +2.0% profit, lock +1.2%
        if current_profit >= 0.020:
            return stoploss_from_open(
                0.012,
                current_profit,
                is_short=trade.is_short,
                leverage=trade.leverage,
            )
        # Breakeven move: at +1.4% profit, lock +0.35% (lets 1h pullbacks breathe)
        if current_profit >= 0.014:
            return stoploss_from_open(
                0.0035,
                current_profit,
                is_short=trade.is_short,
                leverage=trade.leverage,
            )

        # Widened initial stop: -1.5% base (up to -1.8% if ATR% is elevated) to avoid 1h candle chop
        init_stop = -0.015
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is not None and not dataframe.empty:
            val = dataframe.iloc[-1].get("atr_pct", np.nan)
            if pd.notna(val) and np.isfinite(val):
                init_stop = max(-0.018, min(-0.015, -1.5 * float(val)))

        return stoploss_from_open(
            init_stop,
            current_profit,
            is_short=trade.is_short,
            leverage=trade.leverage,
        )

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        vol_ok = (df["volume"] > 0) & (df["atr_pct"] <= 0.025) & (df["vol_ratio_20"] >= 0.85)
        pred_ok = (df["do_predict"] == 1) & (~df["vol_spike_block"])

        # Stronger directional ML confirmation (z-score + absolute return threshold)
        ml_long_strong = (df["&-s_close"] > 0.008) & (
            df["&-s_close"] > (df["&-s_close_mean"] + 0.50 * df["&-s_close_std"])
        )
        ml_short_strong = (df["&-s_close"] < -0.008) & (
            df["&-s_close"] < (df["&-s_close_mean"] - 0.50 * df["&-s_close_std"])
        )

        # Mandatory BTC 4h regime + stronger ML confirmation
        long_regime_ml = (
            ((df["btc_regime"] == 1) & ml_long_strong)
            | ((df["btc_regime"] == 0) & ml_long_strong & (df["&-s_close"] >= 0.010))
        )
        short_regime_ml = (
            ((df["btc_regime"] == -1) & ml_short_strong)
            | ((df["btc_regime"] == 0) & ml_short_strong & (df["&-s_close"] <= -0.010))
            | ((df["btc_regime"] == 1) & (df["coin_regime_4h"] == -1) & ml_short_strong)
        )

        # Bounce Long (requires >= 1.8% clearance to 42h resistance + real lower wick/green close)
        bounce_long_conds = [
            pred_ok,
            vol_ok,
            long_regime_ml,
            df["rsi_14"] >= 30,
            df["rsi_14"] <= 62,
            df["dist_sr_high_42h"] >= 0.018,
            df["close"] > df["open"],
            df["wick_lower_ratio"] >= 0.25,
            df["is_bounce_long"] == 1,
        ]
        df.loc[reduce(lambda x, y: x & y, bounce_long_conds), ["enter_long", "enter_tag"]] = (
            1,
            "binance_bounce_long_v1_1",
        )

        # Breakout Retest Long
        retest_long_conds = [
            pred_ok,
            vol_ok,
            long_regime_ml,
            df["rsi_14"] >= 40,
            df["rsi_14"] <= 68,
            df["is_retest_long"] == 1,
        ]
        df.loc[reduce(lambda x, y: x & y, retest_long_conds), ["enter_long", "enter_tag"]] = (
            1,
            "binance_retest_long_v1_1",
        )

        # Tightened Bounce Short: strong red rejection + upper wick >= 0.30 + RSI 48..72 + >= 2.0% room to support
        bounce_short_conds = [
            pred_ok,
            vol_ok,
            short_regime_ml,
            df["coin_regime_4h"] <= 0,
            df["rsi_14"] >= 48,
            df["rsi_14"] <= 72,
            df["dist_sr_low_42h"] >= 0.020,
            df["close"] < df["open"],
            df["wick_upper_ratio"] >= 0.30,
            df["is_bounce_short"] == 1,
        ]
        df.loc[reduce(lambda x, y: x & y, bounce_short_conds), ["enter_short", "enter_tag"]] = (
            1,
            "binance_bounce_short_v1_1",
        )

        # Breakdown Retest Short
        retest_short_conds = [
            pred_ok,
            vol_ok,
            short_regime_ml,
            df["coin_regime_4h"] <= 0,
            df["rsi_14"] >= 35,
            df["rsi_14"] <= 65,
            df["is_retest_short"] == 1,
        ]
        df.loc[reduce(lambda x, y: x & y, retest_short_conds), ["enter_short", "enter_tag"]] = (
            1,
            "binance_retest_short_v1_1",
        )

        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        exit_long_conds = [
            df["do_predict"] == 1,
            df["&-s_close"] < -0.010,
        ]
        df.loc[reduce(lambda x, y: x & y, exit_long_conds), ["exit_long", "exit_tag"]] = (
            1,
            "binance_ai_flip_exit_long",
        )

        exit_short_conds = [
            df["do_predict"] == 1,
            df["&-s_close"] > 0.010,
        ]
        df.loc[reduce(lambda x, y: x & y, exit_short_conds), ["exit_short", "exit_tag"]] = (
            1,
            "binance_ai_flip_exit_short",
        )
        return df
