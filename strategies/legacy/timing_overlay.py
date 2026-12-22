"""Shared FinRL-X inspired Timing & Volatility Exposure Overlay for FreqAI strategies.

Provides:
- compute_timing_features(dataframe): realized volatility, 240-bar 90th-percentile threshold,
  extreme volatility spike block, and inverse-volatility exposure scaling (0.50x..1.00x).
- apply_exposure_stake(dataframe, proposed_stake, min_stake, max_stake, current_time=None):
  zero-lookahead stake scaling using the latest available candle <= current_time.
"""

from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd
import talib.abstract as ta
from pandas import DataFrame


def compute_timing_features(
    dataframe: DataFrame,
    vol_window: int = 24,
    p90_window: int = 240,
    spike_mult: float = 1.15,
    target_vol: float = 0.015,
    min_scale: float = 0.50,
    max_scale: float = 1.00,
) -> DataFrame:
    """Compute realized volatility, spike block, and inverse-volatility exposure scale."""
    close = dataframe["close"]
    atr_vol = ta.ATR(dataframe, timeperiod=vol_window)
    realized_vol_pct = (atr_vol / (close + 1e-9)).replace([np.inf, -np.inf], np.nan)

    vol_p90 = realized_vol_pct.rolling(p90_window, min_periods=48).quantile(0.90)
    vol_spike_block = (realized_vol_pct > (vol_p90 * spike_mult)).fillna(False)

    safe_vol = realized_vol_pct.clip(lower=1e-6)
    raw_scale = target_vol / safe_vol
    exposure_scale = raw_scale.clip(lower=min_scale, upper=max_scale).fillna(max_scale)

    return DataFrame(
        {
            "realized_vol_pct": realized_vol_pct,
            "vol_p90": vol_p90,
            "vol_spike_block": vol_spike_block,
            "exposure_scale": exposure_scale,
        },
        index=dataframe.index,
    )


def apply_exposure_stake(
    dataframe: Optional[DataFrame],
    proposed_stake: float,
    min_stake: Optional[float],
    max_stake: Optional[float],
    current_time: Optional[datetime] = None,
    min_scale: float = 0.50,
    max_scale: float = 1.00,
    default_scale: float = 1.00,
) -> float:
    """Scale proposed_stake by the latest available exposure_scale (0.50x..1.00x, no lookahead)."""
    scale = float(default_scale)

    if dataframe is not None and not dataframe.empty and "exposure_scale" in dataframe.columns:
        row_idx = -1
        if current_time is not None and "date" in dataframe.columns:
            dates = dataframe["date"]
            ts = pd.Timestamp(current_time)
            if dates.dt.tz is not None and ts.tzinfo is None:
                ts = ts.tz_localize(dates.dt.tz)
            elif dates.dt.tz is None and ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            elif dates.dt.tz is not None and ts.tzinfo is not None:
                ts = ts.tz_convert(dates.dt.tz)
            pos = int(dates.searchsorted(ts, side="right")) - 1
            if pos >= 0:
                row_idx = pos
            else:
                row_idx = 0

        val = dataframe["exposure_scale"].iloc[row_idx]
        if pd.notna(val) and np.isfinite(val):
            scale = float(np.clip(float(val), min_scale, max_scale))

    stake = float(proposed_stake) * scale
    if max_stake is not None:
        stake = min(float(max_stake), stake)
    if min_stake is not None:
        stake = max(float(min_stake), stake)
        if max_stake is not None and stake > float(max_stake):
            stake = float(max_stake)
    return stake
