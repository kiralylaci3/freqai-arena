"""
daily_loss_limit.py - 2% daily loss limit for the live Arena futures bot (2% UTC daily loss brake).

Semantics copied from the backtest (~/freqtrade/arena3/a3lib.py Sim.run, dll=2.0, tz_off=0):
  - Day = UTC day.
  - Day reference = equity (realized wallet + unrealized PnL of open trades) at the FIRST check of the UTC day.
    Live: first bot loop after 00:00 UTC (bot_loop_start runs every few seconds), persisted to a JSON file so a
    restart during the day keeps the same reference.
  - At every entry attempt: if the day is already blocked -> block. Otherwise, if current equity
    <= day_reference * (1 - limit) -> block this entry and all further NEW entries for the rest of the UTC day.
    Once blocked, the day stays blocked even if equity recovers.
  - Only NEW entries are blocked (bot signals and /forceenter alike). Open positions keep their normal exits.
  - Fail-open: any error -> entry allowed, error logged loudly.
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 0.02  # fraction of the day's starting equity
DEFAULT_STATE_PATH = pathlib.Path.home() / "freqtrade" / "user_data" / "daily_loss_limit_state.json"


def utc_day(t: datetime) -> str:
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d")


class DailyLossLimit:
    def __init__(self, limit: float = DEFAULT_LIMIT, state_path: pathlib.Path | str = DEFAULT_STATE_PATH,
                 enabled: bool = True) -> None:
        self.limit = float(limit)
        self.state_path = pathlib.Path(state_path)
        self.enabled = bool(enabled)
        self.state: dict[str, Any] = self._load()

    # ---------- persistence ----------
    def _load(self) -> dict[str, Any]:
        try:
            if self.state_path.exists():
                return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error("DAILY LOSS LIMIT: cannot read state %s: %s (starting fresh)", self.state_path, e)
        return {}

    def _save(self) -> None:
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception as e:
            logger.error("DAILY LOSS LIMIT: cannot write state %s: %s", self.state_path, e)

    # ---------- core rule (pure) ----------
    def update(self, now: datetime, equity: float) -> bool:
        """Update day state with current equity. Returns True if new entries are blocked now."""
        day = utc_day(now)
        if self.state.get("day") != day:
            self.state = {"day": day, "day_ref": float(equity), "blocked": False,
                          "ref_time_utc": now.astimezone(timezone.utc).isoformat() if now.tzinfo else now.isoformat(),
                          "limit": self.limit}
            logger.info("DAILY LOSS LIMIT: new UTC day %s, day start equity %.4f, limit %.2f%%",
                        day, equity, self.limit * 100)
            self._save()
        ref = float(self.state.get("day_ref") or 0.0)
        self.state["last_equity"] = float(equity)
        if not self.state.get("blocked") and ref > 0 and equity <= ref * (1.0 - self.limit):
            self.state["blocked"] = True
            self.state["blocked_at_utc"] = datetime.now(timezone.utc).isoformat()
            self.state["blocked_equity"] = float(equity)
            logger.warning("DAILY LOSS LIMIT HIT: equity %.4f <= %.4f (day start %.4f - %.2f%%). "
                           "No NEW entries for the rest of UTC day %s.",
                           equity, ref * (1.0 - self.limit), ref, self.limit * 100, day)
            self._save()
        return bool(self.state.get("blocked"))

    # ---------- equity from the live bot ----------
    @staticmethod
    def current_equity(strategy: Any) -> float:
        from freqtrade.persistence import Trade
        w = strategy.wallets
        base = float(w.get_collateral())  # cross futures: free + position collateral = wallet balance
        if not base or base <= 0:
            base = float(w.get_total(strategy.config.get("stake_currency", "USDC")))
        upnl = 0.0
        for t in Trade.get_trades_proxy(is_open=True):
            try:
                rate = None
                if strategy.dp:
                    try:
                        rate = strategy.dp.ticker(t.pair).get("last")
                    except Exception:
                        rate = None
                if not rate:
                    df, _ = strategy.dp.get_analyzed_dataframe(t.pair, strategy.timeframe)
                    rate = float(df["close"].iloc[-1])
                upnl += float(t.calc_profit(float(rate)))
            except Exception as e:
                logger.error("DAILY LOSS LIMIT: cannot value open trade %s: %s (counted as 0)", t.pair, e)
        return base + upnl

    # ---------- hooks ----------
    def on_loop(self, strategy: Any, now: datetime) -> None:
        if not self.enabled:
            return
        try:
            self.update(now, self.current_equity(strategy))
        except Exception as e:
            logger.error("DAILY LOSS LIMIT ERROR in loop (ignored, fail-open): %s", e, exc_info=True)

    def allow_entry(self, strategy: Any, pair: str, now: datetime, entry_tag: Optional[str]) -> bool:
        if not self.enabled:
            return True
        try:
            eq = self.current_equity(strategy)
            blocked = self.update(now, eq)
            if blocked:
                ref = float(self.state.get("day_ref") or 0.0)
                kind = "FORCE/MANUAL entry" if (entry_tag or "") == "force_entry" else "bot entry"
                logger.warning("DAILY LOSS LIMIT: BLOCKED %s %s (tag=%s). equity %.4f, day start %.4f, UTC day %s.",
                               kind, pair, entry_tag, eq, ref, self.state.get("day"))
                return False
            return True
        except Exception as e:
            logger.error("DAILY LOSS LIMIT ERROR at entry check for %s (fail-open, entry allowed): %s",
                         pair, e, exc_info=True)
            return True
