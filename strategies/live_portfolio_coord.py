"""
live_portfolio_coord.py - Shared portfolio coordinator for LIVE Futures (:8080) + Spot (:8081).

Enforces across BOTH bots using an exclusive fcntl file lock:
  1. Shared max_total_trades = 2 (counts open trades in both SQLite DBs + short-lived entry reservations).
  2. Shared 2% UTC Daily Loss Limit on combined equity (Futures totalMarginBalance + Spot USDC + open Spot trades).
  3. Combined stake sizing: target_stake = min(combined_equity * 0.97 / 2, total_free_usdc * 0.97).
  4. Automatic Binance Universal Transfer (UMFUTURE_MAIN / MAIN_UMFUTURE) for USDC before entries,
     plus automatic sweep of idle Spot USDC back to Futures after Spot exits or cancelled entries.
  5. Fail-safe on entry checks: any unexpected error blocks new entries rather than opening blindly.
"""
from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import pathlib
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

import ccxt

logger = logging.getLogger(__name__)

USER_DATA_DIR = pathlib.Path.home() / "freqtrade" / "user_data"
FUTURES_DB_PATH = USER_DATA_DIR / "tradesv3.arena_live_futures.sqlite"
SPOT_DB_PATH = USER_DATA_DIR / "tradesv3.arena_live_spot.sqlite"
LOCK_PATH = USER_DATA_DIR / "live_portfolio.lock"
STATE_PATH = USER_DATA_DIR / "live_portfolio_state.json"
DLL_STATE_PATH = USER_DATA_DIR / "daily_loss_limit_state.json"

MAX_TOTAL_OPEN_TRADES = 2
TRADABLE_RATIO = 0.97
DEFAULT_DLL_LIMIT = 0.02
RESERVATION_TTL_SECS = 35.0
LOOP_EQUITY_POLL_SECS = 20.0
SPOT_SWEEP_INTERVAL_SECS = 30.0
MIN_TRADE_STAKE_USDC = 10.0
FAILED_PREPARE_COOLDOWN_SECS = 5.0


def utc_day(t: datetime) -> str:
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d")


@contextmanager
def _portfolio_lock(lock_path: pathlib.Path = LOCK_PATH):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _count_open_trades_db(db_path: pathlib.Path, allow_missing: bool = False) -> int:
    if not db_path.exists():
        if allow_missing:
            return 0
        raise FileNotFoundError(f"Required trade DB missing: {db_path}")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        cur = con.execute("SELECT COUNT(*) FROM trades WHERE is_open = 1")
        row = cur.fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def _get_open_spot_trades_db(db_path: pathlib.Path = SPOT_DB_PATH) -> list[tuple[str, float, float]]:
    if not db_path.exists():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        cur = con.execute("SELECT pair, amount, open_rate FROM trades WHERE is_open = 1")
        return [(str(r[0]), float(r[1] or 0.0), float(r[2] or 0.0)) for r in cur.fetchall()]
    finally:
        con.close()


def _sum_open_stakes_db(db_path: pathlib.Path) -> float:
    if not db_path.exists():
        return 0.0
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        cur = con.execute("SELECT COALESCE(SUM(stake_amount), 0.0) FROM trades WHERE is_open = 1")
        row = cur.fetchone()
        return float(row[0] or 0.0) if row else 0.0
    finally:
        con.close()


class LivePortfolioCoordinator:
    def __init__(
        self,
        bot_id: str,
        max_total_trades: int = MAX_TOTAL_OPEN_TRADES,
        dll_limit: float = DEFAULT_DLL_LIMIT,
        dll_enabled: bool = True,
        tradable_ratio: float = TRADABLE_RATIO,
        lock_path: pathlib.Path = LOCK_PATH,
        state_path: pathlib.Path = STATE_PATH,
        dll_state_path: pathlib.Path = DLL_STATE_PATH,
        futures_db_path: pathlib.Path = FUTURES_DB_PATH,
        spot_db_path: pathlib.Path = SPOT_DB_PATH,
    ) -> None:
        self.bot_id = bot_id  # "futures" or "spot"
        self.max_total_trades = int(max_total_trades)
        self.dll_limit = float(dll_limit)
        self.dll_enabled = bool(dll_enabled)
        self.tradable_ratio = float(tradable_ratio)
        self.lock_path = pathlib.Path(lock_path)
        self.state_path = pathlib.Path(state_path)
        self.dll_state_path = pathlib.Path(dll_state_path)
        self.futures_db_path = pathlib.Path(futures_db_path)
        self.spot_db_path = pathlib.Path(spot_db_path)
        self._ex_spot: Optional[ccxt.binance] = None
        self._ex_fut: Optional[ccxt.binance] = None
        self._last_loop_check: float = 0.0
        self._last_sweep_check: float = 0.0
        self._last_wallet_sync_ts: float = 0.0
        self._last_failed_prepare: dict[str, float] = {}

    def _ensure_clients(self) -> tuple[ccxt.binance, ccxt.binance]:
        if self._ex_spot is None or self._ex_fut is None:
            key = os.environ.get("FREQTRADE__EXCHANGE__KEY") or os.environ.get("BINANCE_API_KEY") or ""
            secret = os.environ.get("FREQTRADE__EXCHANGE__SECRET") or os.environ.get("BINANCE_API_SECRET") or ""
            if not key or not secret:
                raise RuntimeError("Missing Binance API credentials in environment")
            self._ex_spot = ccxt.binance({
                "apiKey": key,
                "secret": secret,
                "enableRateLimit": True,
                "timeout": 15000,
            })
            self._ex_fut = ccxt.binance({
                "apiKey": key,
                "secret": secret,
                "enableRateLimit": True,
                "timeout": 15000,
                "options": {"defaultType": "future"},
            })
        return self._ex_spot, self._ex_fut

    def _prune_reservations(self, state: dict[str, Any], now_ts: float) -> list[dict[str, Any]]:
        res = state.get("reservations") or []
        kept = [r for r in res if isinstance(r, dict) and (now_ts - float(r.get("ts", 0))) < RESERVATION_TTL_SECS]
        state["reservations"] = kept
        return kept

    def _fetch_account_snapshot(self) -> dict[str, float]:
        ex_spot, ex_fut = self._ensure_clients()
        fut_acc = ex_fut.fapiPrivateV2GetAccount()
        fut_margin = float(fut_acc.get("totalMarginBalance") or 0.0)
        fut_wallet = float(fut_acc.get("totalWalletBalance") or 0.0)
        fut_avail = float(fut_acc.get("availableBalance") or 0.0)
        fut_max_wd = float(fut_acc.get("maxWithdrawAmount") or fut_avail)

        spot_bal = ex_spot.fetch_balance()
        spot_free_usdc = float((spot_bal.get("free") or {}).get("USDC") or 0.0)
        spot_used_usdc = float((spot_bal.get("used") or {}).get("USDC") or 0.0)

        spot_open_val = 0.0
        open_spot = _get_open_spot_trades_db(self.spot_db_path)
        for pair, amt, open_rate in open_spot:
            if amt <= 0:
                continue
            px = open_rate
            try:
                tk = ex_spot.fetch_ticker(pair)
                last = float(tk.get("last") or 0.0)
                if last > 0:
                    px = last
            except Exception as exc:
                logger.warning("COORD: ticker fetch failed for open spot %s, using open_rate: %s", pair, exc)
            spot_open_val += amt * px

        combined_equity = fut_margin + spot_free_usdc + spot_used_usdc + spot_open_val
        return {
            "fut_margin": fut_margin,
            "fut_wallet": fut_wallet,
            "fut_avail": fut_avail,
            "fut_max_wd": fut_max_wd,
            "spot_free_usdc": spot_free_usdc,
            "spot_used_usdc": spot_used_usdc,
            "spot_open_val": spot_open_val,
            "combined_equity": combined_equity,
        }

    def _update_dll_locked(self, now: datetime, combined_equity: float) -> tuple[bool, dict[str, Any]]:
        dll = _read_json(self.dll_state_path)
        day = utc_day(now)
        changed = False
        if dll.get("day") != day:
            dll = {
                "day": day,
                "day_ref": float(combined_equity),
                "blocked": False,
                "ref_time_utc": now.astimezone(timezone.utc).isoformat() if now.tzinfo else now.isoformat(),
                "limit": self.dll_limit,
                "last_equity": float(combined_equity),
            }
            logger.info(
                "SHARED DLL: new UTC day %s, combined day_ref=%.4f USDC, limit=%.2f%%",
                day, combined_equity, self.dll_limit * 100.0,
            )
            changed = True
        else:
            prev_eq = float(dll.get("last_equity") or 0.0)
            dll["last_equity"] = float(combined_equity)
            if abs(prev_eq - float(combined_equity)) >= 0.01:
                changed = True

        ref = float(dll.get("day_ref") or 0.0)
        if self.dll_enabled and not dll.get("blocked") and ref > 0 and combined_equity <= ref * (1.0 - self.dll_limit):
            dll["blocked"] = True
            dll["blocked_at_utc"] = datetime.now(timezone.utc).isoformat()
            dll["blocked_equity"] = float(combined_equity)
            logger.warning(
                "SHARED DLL HIT: combined_equity=%.4f <= %.4f (day_ref=%.4f - %.2f%%). "
                "Blocking ALL new Futures+Spot entries for UTC day %s.",
                combined_equity, ref * (1.0 - self.dll_limit), ref, self.dll_limit * 100.0, day,
            )
            changed = True

        if changed:
            _write_json_atomic(self.dll_state_path, dll)
        return bool(dll.get("blocked")), dll

    def _open_counts_locked(self, state: dict[str, Any], now_ts: float, exclude_pair: Optional[str] = None) -> tuple[int, int, int]:
        fut_open = _count_open_trades_db(self.futures_db_path, allow_missing=False)
        spot_open = _count_open_trades_db(self.spot_db_path, allow_missing=True)
        reservations = self._prune_reservations(state, now_ts)
        extra_res = 0
        for r in reservations:
            if exclude_pair and r.get("bot") == self.bot_id and r.get("pair") == exclude_pair:
                continue
            extra_res += 1
        return fut_open, spot_open, extra_res

    def _transfer_usdc_locked(self, direction: str, amount: float, reason: str = "") -> dict[str, Any]:
        """direction: 'UMFUTURE_MAIN' (futures->spot) or 'MAIN_UMFUTURE' (spot->futures)."""
        amt = math.floor(float(amount) * 100.0) / 100.0
        if amt < 0.01:
            raise ValueError(f"Transfer amount too small: {amount}")
        ex_spot, _ = self._ensure_clients()
        tag = f" ({reason})" if reason else ""
        logger.info("COORD TRANSFER: %s %.2f USDC%s", direction, amt, tag)
        resp = ex_spot.sapiPostAssetTransfer({
            "type": direction,
            "asset": "USDC",
            "amount": f"{amt:.2f}",
        })
        logger.info("COORD TRANSFER OK: %s %.2f USDC%s -> %s", direction, amt, tag, resp)
        try:
            st = _read_json(self.state_path)
            st["last_transfer_ts"] = time.time()
            st["last_transfer_dir"] = direction
            st["last_transfer_amt"] = amt
            _write_json_atomic(self.state_path, st)
        except Exception:
            pass
        return resp

    def on_loop(self, strategy: Any, now: datetime) -> None:
        """Periodic DLL refresh + cross-bot wallet sync after transfers + (on spot) idle USDC sweep."""
        now_ts = time.time()
        # If the OTHER bot transferred USDC between Futures and Spot, sync this bot wallet immediately
        if strategy is not None and getattr(strategy, "wallets", None) is not None:
            try:
                st_quick = _read_json(self.state_path)
                xfer_ts = float(st_quick.get("last_transfer_ts") or 0.0)
                if xfer_ts > self._last_wallet_sync_ts:
                    strategy.wallets.update()
                    self._last_wallet_sync_ts = xfer_ts
                    logger.info("COORD: synced %s wallet after cross-account transfer (ts=%.1f)", self.bot_id, xfer_ts)
            except Exception as exc:
                logger.warning("COORD: cross-bot wallet sync warning (%s): %s", self.bot_id, exc)
        if (now_ts - self._last_loop_check) >= LOOP_EQUITY_POLL_SECS:
            self._last_loop_check = now_ts
            try:
                with _portfolio_lock(self.lock_path):
                    state = _read_json(self.state_path)
                    last_eq_ts = float(state.get("last_equity_ts") or 0.0)
                    if (now_ts - last_eq_ts) >= (LOOP_EQUITY_POLL_SECS - 2.0):
                        snap = self._fetch_account_snapshot()
                        self._update_dll_locked(now, snap["combined_equity"])
                        state["last_equity_ts"] = now_ts
                        state["last_snapshot"] = snap
                        self._prune_reservations(state, now_ts)
                        _write_json_atomic(self.state_path, state)
            except Exception as exc:
                logger.error("COORD on_loop equity/DLL error (bot=%s): %s", self.bot_id, exc)

        if self.bot_id == "spot" and (now_ts - self._last_sweep_check) >= SPOT_SWEEP_INTERVAL_SECS:
            self._last_sweep_check = now_ts
            self.sweep_idle_spot_to_futures(strategy=strategy, reason="periodic_safety_sweep")

    def sweep_idle_spot_to_futures(self, strategy: Any = None, reason: str = "sweep") -> float:
        """Move idle Spot USDC back to Futures whenever Spot has no active entry reservation or open buy order."""
        try:
            with _portfolio_lock(self.lock_path):
                now_ts = time.time()
                state = _read_json(self.state_path)
                reservations = self._prune_reservations(state, now_ts)
                if any(r.get("bot") == "spot" for r in reservations):
                    return 0.0
                ex_spot, _ = self._ensure_clients()
                spot_bal = ex_spot.fetch_balance()
                spot_free = float((spot_bal.get("free") or {}).get("USDC") or 0.0)
                spot_used = float((spot_bal.get("used") or {}).get("USDC") or 0.0)
                if spot_used > 0.5:
                    # Do not sweep while a Spot limit buy order holds USDC
                    return 0.0
                min_sweep = 2.0
                if spot_free < min_sweep:
                    return 0.0
                amt = math.floor(spot_free * 100.0) / 100.0
                if amt < 1.0:
                    return 0.0
                self._transfer_usdc_locked("MAIN_UMFUTURE", amt, reason=reason)
                state["last_sweep_ts"] = now_ts
                state["last_sweep_amt"] = amt
                state["last_sweep_reason"] = reason
                _write_json_atomic(self.state_path, state)
                if strategy is not None and getattr(strategy, "wallets", None) is not None:
                    try:
                        strategy.wallets.update()
                    except Exception:
                        pass
                return amt
        except Exception as exc:
            logger.error("COORD sweep_idle_spot_to_futures error (%s): %s", reason, exc)
            return 0.0

    def ensure_entry_prepared(
        self,
        strategy: Any,
        pair: str,
        now: Optional[datetime] = None,
        entry_tag: Optional[str] = None,
    ) -> bool:
        """
        Idempotent entry preparation for BOTH automatic signals (already prepared in get_entry_signal)
        and manual /forceenter (which bypasses get_entry_signal and enters via custom_entry_price / custom_stake_amount).
        """
        now_ts = time.time()
        last_fail = self._last_failed_prepare.get(pair, 0.0)
        if (now_ts - last_fail) < FAILED_PREPARE_COOLDOWN_SECS:
            return False
        try:
            with _portfolio_lock(self.lock_path):
                state = _read_json(self.state_path)
                for r in self._prune_reservations(state, now_ts):
                    if r.get("bot") == self.bot_id and r.get("pair") == pair:
                        if float(r.get("target_stake") or 0.0) >= MIN_TRADE_STAKE_USDC:
                            return True
        except Exception as exc:
            logger.error("COORD FAIL-SAFE BLOCK %s %s in ensure_entry_prepared: %s", self.bot_id, pair, exc)
            self._last_failed_prepare[pair] = now_ts
            return False
        return self.prepare_entry(strategy, pair, now=now, entry_tag=entry_tag)

    def prepare_entry(
        self,
        strategy: Any,
        pair: str,
        now: Optional[datetime] = None,
        entry_tag: Optional[str] = None,
    ) -> bool:
        """
        Called BEFORE Freqtrade checks wallets.get_available_stake_amount() / validate_stake_amount().
        Handles both automatic entries (via get_entry_signal) and manual /forceenter (via custom_entry_price / custom_stake_amount).
        Fail-safe: returns False (blocks entry) on any error, slot limit, DLL hit, or transfer failure.
        """
        now_dt = now or datetime.now(timezone.utc)
        tag_str = entry_tag or "auto"
        try:
            with _portfolio_lock(self.lock_path):
                now_ts = time.time()
                state = _read_json(self.state_path)
                fut_open, spot_open, extra_res = self._open_counts_locked(state, now_ts, exclude_pair=pair)
                total_used = fut_open + spot_open + extra_res
                if total_used >= self.max_total_trades:
                    logger.info(
                        "COORD BLOCK %s %s (tag=%s): shared max trades reached (fut=%d spot=%d res=%d max=%d)",
                        self.bot_id, pair, tag_str, fut_open, spot_open, extra_res, self.max_total_trades,
                    )
                    self._last_failed_prepare[pair] = now_ts
                    return False

                snap = self._fetch_account_snapshot()
                blocked, dll = self._update_dll_locked(now_dt, snap["combined_equity"])
                if blocked:
                    logger.warning(
                        "COORD BLOCK %s %s (tag=%s): SHARED DLL active (eq=%.2f day_ref=%.2f)",
                        self.bot_id, pair, tag_str, snap["combined_equity"], float(dll.get("day_ref") or 0.0),
                    )
                    self._last_failed_prepare[pair] = now_ts
                    return False

                combined_eq = snap["combined_equity"]
                total_free = snap["fut_avail"] + snap["spot_free_usdc"]
                target_stake = min(
                    (combined_eq * self.tradable_ratio) / float(self.max_total_trades),
                    total_free * self.tradable_ratio,
                )
                target_stake = math.floor(target_stake * 100.0) / 100.0
                if target_stake < MIN_TRADE_STAKE_USDC:
                    logger.warning(
                        "COORD BLOCK %s %s (tag=%s): target_stake %.2f < min %.2f (eq=%.2f free=%.2f)",
                        self.bot_id, pair, tag_str, target_stake, MIN_TRADE_STAKE_USDC, combined_eq, total_free,
                    )
                    self._last_failed_prepare[pair] = now_ts
                    return False

                ex_spot, ex_fut = self._ensure_clients()
                transferred = False

                if self.bot_id == "spot":
                    spot_free = snap["spot_free_usdc"]
                    spot_tied = _sum_open_stakes_db(self.spot_db_path)
                    # Account for Freqtrade wallets.get_available_stake_amount():
                    # available = min((spot_tied + spot_free) * tradable_ratio - spot_tied, spot_free)
                    req_spot_free = max(
                        target_stake + 0.50,
                        ((target_stake + spot_tied) / self.tradable_ratio) - spot_tied + 0.50,
                    )
                    if spot_free < req_spot_free:
                        needed = math.ceil((req_spot_free + 0.50 - spot_free) * 100.0) / 100.0
                        margin_buf = 2.00 if fut_open > 0 else 0.0
                        max_pull = math.floor(max(0.0, snap["fut_max_wd"] - margin_buf) * 100.0) / 100.0
                        if needed > max_pull:
                            needed = max_pull
                            new_spot_free = spot_free + needed
                            max_ft_avail = min(
                                (spot_tied + new_spot_free) * self.tradable_ratio - spot_tied,
                                new_spot_free,
                            )
                            target_stake = math.floor(max(0.0, min(target_stake, max_ft_avail - 0.25)) * 100.0) / 100.0
                        if target_stake < MIN_TRADE_STAKE_USDC or needed < 1.00:
                            logger.warning(
                                "COORD BLOCK spot %s (tag=%s): insufficient futures withdrawable %.2f for target %.2f",
                                pair, tag_str, snap["fut_max_wd"], target_stake,
                            )
                            self._last_failed_prepare[pair] = now_ts
                            return False
                        self._transfer_usdc_locked("UMFUTURE_MAIN", needed, reason=f"spot_entry:{pair}:{tag_str}")
                        transferred = True
                        expected_free = spot_free + needed - 0.50
                        for _ in range(12):
                            time.sleep(0.4)
                            sb = ex_spot.fetch_balance()
                            cur_free = float((sb.get("free") or {}).get("USDC") or 0.0)
                            if cur_free >= expected_free:
                                break
                        else:
                            logger.error(
                                "COORD BLOCK spot %s (tag=%s): transferred %.2f USDC but spot balance did not settle in time",
                                pair, tag_str, needed,
                            )
                            self._last_failed_prepare[pair] = now_ts
                            return False
                else:
                    # Futures entry: pull idle Spot USDC if Futures does not have enough free margin
                    fut_avail = snap["fut_avail"]
                    spot_free = snap["spot_free_usdc"]
                    fut_tied = _sum_open_stakes_db(self.futures_db_path)
                    req_fut_avail = max(
                        target_stake + 1.00,
                        ((target_stake + fut_tied) / self.tradable_ratio) - fut_tied + 1.00,
                    )
                    if fut_avail < req_fut_avail and spot_free >= 2.0:
                        move = min(spot_free, math.ceil((req_fut_avail + 0.50 - fut_avail) * 100.0) / 100.0)
                        move = math.floor(move * 100.0) / 100.0
                        if move >= 1.0:
                            self._transfer_usdc_locked("MAIN_UMFUTURE", move, reason=f"futures_entry:{pair}:{tag_str}")
                            transferred = True
                            expected_avail = fut_avail + move - 0.50
                            for _ in range(12):
                                time.sleep(0.4)
                                acc = ex_fut.fapiPrivateV2GetAccount()
                                new_avail = float(acc.get("availableBalance") or 0.0)
                                if new_avail >= expected_avail:
                                    fut_avail = new_avail
                                    break
                    max_fut_ft = min((fut_tied + fut_avail) * self.tradable_ratio - fut_tied, fut_avail)
                    if max_fut_ft < MIN_TRADE_STAKE_USDC:
                        logger.warning("COORD BLOCK futures %s (tag=%s): fut_avail %.2f too low", pair, tag_str, fut_avail)
                        self._last_failed_prepare[pair] = now_ts
                        return False
                    target_stake = min(target_stake, math.floor(max_fut_ft * 100.0) / 100.0)

                if transferred and strategy is not None and getattr(strategy, "wallets", None) is not None:
                    strategy.wallets.update()

                # Record/refresh reservation
                self._last_failed_prepare.pop(pair, None)
                reservations = [
                    r for r in self._prune_reservations(state, now_ts)
                    if not (r.get("bot") == self.bot_id and r.get("pair") == pair)
                ]
                reservations.append({
                    "bot": self.bot_id,
                    "pair": pair,
                    "target_stake": target_stake,
                    "ts": now_ts,
                })
                state["reservations"] = reservations
                state["last_equity_ts"] = now_ts
                state["last_snapshot"] = snap
                _write_json_atomic(self.state_path, state)
                logger.info(
                    "COORD ALLOW %s %s (tag=%s): target_stake=%.2f USDC (fut=%d spot=%d eq=%.2f transferred=%s)",
                    self.bot_id, pair, tag_str, target_stake, fut_open, spot_open, combined_eq, transferred,
                )
                return True
        except Exception as exc:
            logger.error("COORD FAIL-SAFE BLOCK %s %s (tag=%s) in prepare_entry: %s", self.bot_id, pair, tag_str, exc, exc_info=True)
            self._last_failed_prepare[pair] = time.time()
            return False

    def get_reserved_stake(self, pair: str, fallback: float) -> float:
        try:
            with _portfolio_lock(self.lock_path):
                now_ts = time.time()
                state = _read_json(self.state_path)
                for r in self._prune_reservations(state, now_ts):
                    if r.get("bot") == self.bot_id and r.get("pair") == pair:
                        val = float(r.get("target_stake") or 0.0)
                        if val >= MIN_TRADE_STAKE_USDC:
                            return val
                snap = state.get("last_snapshot") or {}
                eq = float(snap.get("combined_equity") or 0.0)
                if eq > 0:
                    return math.floor(((eq * self.tradable_ratio) / float(self.max_total_trades)) * 100.0) / 100.0
        except Exception as exc:
            logger.error("COORD get_reserved_stake error (%s %s): %s", self.bot_id, pair, exc)
        return fallback

    def confirm_entry(self, pair: str, now: Optional[datetime] = None, entry_tag: Optional[str] = None) -> bool:
        """
        Final fail-safe gate in confirm_trade_entry() (covers both bot signals and /forceenter).
        """
        now_dt = now or datetime.now(timezone.utc)
        try:
            with _portfolio_lock(self.lock_path):
                now_ts = time.time()
                state = _read_json(self.state_path)
                fut_open, spot_open, extra_res = self._open_counts_locked(state, now_ts, exclude_pair=pair)
                if (fut_open + spot_open + extra_res) >= self.max_total_trades:
                    logger.warning(
                        "COORD CONFIRM BLOCK %s %s (tag=%s): max trades reached (fut=%d spot=%d res=%d)",
                        self.bot_id, pair, entry_tag, fut_open, spot_open, extra_res,
                    )
                    return False

                snap = self._fetch_account_snapshot()
                blocked, dll = self._update_dll_locked(now_dt, snap["combined_equity"])
                if blocked:
                    logger.warning(
                        "COORD CONFIRM BLOCK %s %s (tag=%s): SHARED DLL active (eq=%.2f ref=%.2f)",
                        self.bot_id, pair, entry_tag, snap["combined_equity"], float(dll.get("day_ref") or 0.0),
                    )
                    return False
                return True
        except Exception as exc:
            logger.error("COORD FAIL-SAFE BLOCK %s %s in confirm_entry: %s", self.bot_id, pair, exc, exc_info=True)
            return False

    def clear_reservation(self, pair: str) -> None:
        try:
            with _portfolio_lock(self.lock_path):
                state = _read_json(self.state_path)
                res = state.get("reservations") or []
                state["reservations"] = [
                    r for r in res
                    if not (r.get("bot") == self.bot_id and r.get("pair") == pair)
                ]
                _write_json_atomic(self.state_path, state)
        except Exception as exc:
            logger.error("COORD clear_reservation error (%s %s): %s", self.bot_id, pair, exc)
