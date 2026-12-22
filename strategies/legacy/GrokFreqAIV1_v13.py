from datetime import datetime
from functools import reduce
from typing import Optional

import numpy as np
import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative, stoploss_from_open
from timing_overlay import apply_exposure_stake, compute_timing_features


class GrokFreqAIV1_v13(IStrategy):
    """Spot long-only 1h (+4h trend) FreqAI strategy v1.3 with FinRL-X Timing & Exposure Overlay."""

    INTERFACE_VERSION = 3
    can_short = False
    timeframe = "1h"
    process_only_new_candles = True
    use_exit_signal = True
    startup_candle_count: int = 60

    # Hard outer safety cap; dynamic ATR stop + profit-lock trailing handled in custom_stoploss
    stoploss = -0.04
    use_custom_stoploss = True
    trailing_stop = False

    # Freqtrade minimal_roi keys are in MINUTES (360=6h, 720=12h, 1440=24h)
    minimal_roi = {"0": 0.08, "360": 0.045, "720": 0.025, "1440": 0.012}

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

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        atr_14 = ta.ATR(dataframe, timeperiod=14)
        new_cols = {
            "rsi_14": ta.RSI(dataframe, timeperiod=14),
            "adx_14": ta.ADX(dataframe, timeperiod=14),
            "ema_50": ta.EMA(dataframe, timeperiod=50),
            "atr_14": atr_14,
            "atr_pct": atr_14 / (dataframe["close"] + 1e-9),
            "vol_sma_20": dataframe["volume"].rolling(20).mean(),
        }
        timing = compute_timing_features(dataframe)
        dataframe = pd.concat(
            [dataframe, DataFrame(new_cols, index=dataframe.index), timing], axis=1
        )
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
        # Capital-preservation profit-lock & trailing tiers
        if current_profit >= 0.045:
            return stoploss_from_open(
                current_profit - 0.012,
                current_profit,
                is_short=trade.is_short,
                leverage=trade.leverage,
            )
        if current_profit >= 0.025:
            return stoploss_from_open(
                current_profit - 0.010,
                current_profit,
                is_short=trade.is_short,
                leverage=trade.leverage,
            )
        if current_profit >= 0.015:
            return stoploss_from_open(
                0.002,
                current_profit,
                is_short=trade.is_short,
                leverage=trade.leverage,
            )

        # Volatility-aware initial stop clamped between -3.8% and -2.5%
        atr_pct = 0.015
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is not None and not dataframe.empty:
            val = dataframe.iloc[-1].get("atr_pct", np.nan)
            if pd.notna(val) and np.isfinite(val):
                atr_pct = float(val)

        init_stop = max(-0.038, min(-0.025, -2.2 * atr_pct))
        return stoploss_from_open(
            init_stop,
            current_profit,
            is_short=trade.is_short,
            leverage=trade.leverage,
        )

    def populate_entry_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        conds = [
            df["do_predict"] == 1,
            ~df["vol_spike_block"],
            df["&-target_ret12"] > 0.012,
            df["&-target_ret12"] > (df["&-target_ret12_mean"] + 0.85 * df["&-target_ret12_std"]),
            df["close"] > df["ema_50"],
            df["close_4h"] > df["ema_50_4h"],
            df["adx_14"] > 18,
            df["rsi_14"] > 45,
            df["rsi_14"] < 68,
            df["atr_pct"] < 0.045,
            df["volume"] > (df["vol_sma_20"] * 0.85),
        ]
        df.loc[reduce(lambda x, y: x & y, conds), ["enter_long", "enter_tag"]] = (
            1,
            "freqai_long_v1_3",
        )
        return df

    def populate_exit_trend(self, df: DataFrame, metadata: dict) -> DataFrame:
        conds = [
            df["do_predict"] == 1,
            df["&-target_ret12"] < -0.010,
        ]
        df.loc[reduce(lambda x, y: x & y, conds), ["exit_long", "exit_tag"]] = (
            1,
            "freqai_rev_exit_v1_3",
        )
        return df
