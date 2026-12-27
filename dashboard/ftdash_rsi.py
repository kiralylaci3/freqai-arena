#!/usr/bin/env python3
"""Model score + RSI table of the coins watched by the bot, with confirmed manual entry and manual close."""
from __future__ import annotations

import json
import os
import re
import select
import sys
import termios
import threading
import time
import tty
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import numpy as np
import requests
from rich import box
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from ftdash_arena import TZ, api_get, load_api_creds  # noqa: E402

FREQTRADE_DIR = Path(os.environ.get("FREQTRADE_DIR", str(Path.home() / "freqtrade")))
WINNER = FREQTRADE_DIR / "arena" / "active_winner_futures.json"
BANDS = {"s03_ema_trend_pullback": {1: (45, 65), -1: (35, 55)}}
HOUR = 3_600_000
DRY = "--dry" in sys.argv  # clicks work, but no order is sent
# Practice only: if nothing is open, show one made-up open position so the close button can be tried.
FAKE_OPEN = DRY and os.environ.get("FTDASH_FAKE_OPEN") == "1"
CLOSE_ICON = "■"
BUTTONS = {"START": "[  START  ]", "CLOSE": "[  CLOSE  ]", "CANCEL": "[  CANCEL  ]"}
MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
CONFIRM_TIMEOUT_SEC = 30
DOUBLE_CLICK_GUARD_SEC = 0.7


def num(value, digits):
    return f"{value:.{digits}f}"


def px(value):
    if value is None:
        return "-"
    value = float(value)
    return num(value, 2 if value >= 1000 else 3 if value >= 100 else 4 if value >= 1 else 5 if value >= 0.01 else 7)


def signed(value, digits):
    return ("+" if value >= 0 else "-") + num(abs(value), digits)


def resolve_model_path(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        return FREQTRADE_DIR / path
    if path.exists():
        return path
    text = str(path)
    if "user_data/models/" in text:
        return FREQTRADE_DIR / "user_data" / "models" / text.split("user_data/models/", 1)[1]
    return path


def features(row, direction, sid):
    """Same 27 inputs, same order, as the live strategy / ft20_core.FEATURE_COLS."""
    g = lambda k: float("nan") if row.get(k) is None else float(row[k])
    atr = g("atr_1h_pct")
    sl, tp = (1.0, 1.6) if sid == "v1_fixed_tp1" else (min(max(1.3 * atr, 1.0), 3.5), min(max(2.6 * atr, 2.0), 7.0))
    cs = lambda k: g(k) if direction == 1 else 1.0 - g(k)
    return [
        direction, atr, sl, tp, g("rsi_1h"), g("rsi_1h_delta"), g("rsi_15m"), g("ema_spread_1h"), g("px_vs_ema20_1h"),
        g("ema20_slope_1h"), g("ema_spread_4h"), g("vol_ratio_1h"), g("vol_surge_24h"), g("bb_width_pct"), g("zscore_48"),
        g("vwap_dist_pct"), g("macd_hist_norm"), g("lwick") if direction == 1 else g("uwick"), g("body_pct") * direction,
        g("rs_btc_4h") * direction, g("rs_btc_24h") * direction, g("rs_btc_72h") * direction, cs("cs_rank_ret_4h"),
        cs("cs_rank_ret_24h"), cs("cs_rank_ret_72h"), cs("cs_rank_rsi_1h"), g("btc_regime") * direction,
    ]


def wilder(closes, n=14):
    gain = loss = None
    for a, b in zip(closes, closes[1:]):
        up, dn = max(b - a, 0.0), max(a - b, 0.0)
        gain, loss = (up, dn) if gain is None else (gain + (up - gain) / n, loss + (dn - loss) / n)
    return gain, loss


def rsi_with(state, price, n=14):
    gain, loss, last = state
    gain = gain + (max(price - last, 0.0) - gain) / n
    loss = loss + (max(last - price, 0.0) - loss) / n
    return 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)


class Data:
    def __init__(self):
        self.base, self.auth = load_api_creds()
        self.coins, self.pairs, self.prices, self.open, self.ok = {}, [], {}, set(), False
        self.next_candles, self.mkey, self.model = 0, None, None
        self.sid, self.sname, self.thr = "", "unknown", 0.60
        self.slots, self.stake = (0, 0), 0.0
        self.trades = {}
        self.ask, self.ask_side, self.ask_at, self.busy, self.msg, self.msg_until = None, "", 0.0, False, "", 0.0
        self.ask_kind, self.ask_trade = "open", None
        self.last_forceenter = None
        self.last_forceexit = None

    def say(self, text, sec=20):
        self.msg, self.msg_until = text, time.time() + sec

    def click(self, what):
        """what: a button key, a (start|close, coin) tuple, or None."""
        if self.busy:
            return
        if what in BUTTONS:
            if not self.ask or time.time() - self.ask_at < DOUBLE_CLICK_GUARD_SEC:
                return
            pair, self.ask = self.ask, None
            closing = self.ask_kind == "close"
            if what == "CANCEL":
                self.say("Cancelled. Nothing was closed." if closing else "Cancelled. Nothing was opened.", 6)
            elif closing and what == "CLOSE":
                self.busy = True
                self.say(f"{pair.split('/')[0]} {self.ask_side.upper()} close in progress...", 120)
                threading.Thread(target=self.leave, args=(pair, self.ask_trade, self.ask_side), daemon=True).start()
            elif not closing and what == "START":
                self.busy = True
                self.say(f"{pair.split('/')[0]} {self.ask_side.upper()} start in progress...", 120)
                threading.Thread(target=self.enter, args=(pair, self.ask_side), daemon=True).start()
            return
        if not isinstance(what, tuple):
            return
        kind, what = what
        pair = next((p for p in self.pairs if p.split("/")[0] == what), None)
        if not pair:
            return
        if kind == "close" and pair not in self.open:
            return
        if kind == "close":
            trade = self.trades.get(pair)
            if not self.ok:
                self.say("[bold red]The bot is not reachable, so a position cannot be closed.[/]")
            elif not trade or trade.get("trade_id") is None:
                self.say(f"[bold yellow]{what}: open-position data is not available yet. Try again in a minute.[/]")
            else:
                # Fix the trade and its direction when the question opens.
                self.ask_kind, self.ask_trade = "close", trade["trade_id"]
                self.ask_side = "short" if trade.get("is_short") else "long"
                self.ask, self.ask_at, self.msg = pair, time.time(), ""
            return
        if pair in self.open:
            return
        if not self.ok:
            self.say("[bold red]The bot is not reachable, so a position cannot be opened.[/]")
        elif self.slots[1] and self.slots[0] >= self.slots[1]:
            self.say(f"[bold yellow]No free slot: all {self.slots[1]} positions are open.[/]")
        elif not self.coins.get(pair) or self.coins[pair]["score"] is None:
            self.say(f"[bold yellow]{what}: not enough data yet to choose a direction. Try again in a minute.[/]")
        else:
            # Direction as the bot sees it: the trend, without a trend the side with the better model score.
            self.ask_kind, self.ask_trade = "open", None
            self.ask_side = "long" if self.coins[pair]["look"] == 1 else "short"
            self.ask, self.ask_at, self.msg = pair, time.time(), ""

    def enter(self, pair, side):
        name = pair.split("/")[0]
        payload = {"pair": pair, "side": side, "entry_tag": "force_entry"}
        try:
            if DRY:
                time.sleep(0.2)
                self.last_forceenter = {"dry": True, **payload}
                self.say(f"[bold yellow]PRACTICE: a {name} {side.upper()} order would have been sent.[/]")
                return
            # One attempt only: never repeat an order whose answer was lost.
            response = requests.post(
                f"{self.base}/forceenter",
                auth=self.auth,
                json=payload,
                timeout=60,
            )
            body = response.json()
            self.last_forceenter = {"dry": False, "status": response.status_code, **payload}
            if response.status_code == 200 and body.get("trade_id"):
                self.open = self.open | {pair}
                self.say(
                    f"[bold green]{name} {side.upper()} started: {num(body.get('stake_amount') or 0, 2)} USDC, "
                    f"price {body.get('open_rate')}. The bot manages the stop and the exit.[/]",
                    40,
                )
            else:
                err = str(body.get("error") or body.get("detail") or body.get("status") or response.status_code)
                for src, dst in (
                    ("Maximum number", "no free slot"),
                    ("already open", "this coin is already open"),
                    ("not enabled", "manual entry is disabled"),
                    ("not running", "the bot is not running"),
                    ("Failed to enter", "Binance or the bot rejected the order (for example the stake is too small)"),
                ):
                    err = dst if src in err else err
                self.say(f"[bold red]{name} did not open: {err.replace('[', '(')[:90]}[/]", 40)
        except requests.exceptions.Timeout:
            self.say(
                f"[bold red]{name}: no reply in time. Check Arena to see whether it opened before starting it again.[/]",
                60,
            )
        except Exception as exc:
            self.say(f"[bold red]{name} did not open: {type(exc).__name__}[/]", 40)
        finally:
            self.busy = False

    def leave(self, pair, trade_id, side):
        name = pair.split("/")[0]
        payload = {"tradeid": trade_id, "ordertype": "market"}
        try:
            if DRY:
                time.sleep(0.2)
                self.last_forceexit = {"dry": True, **payload}
                self.say(f"[bold yellow]PRACTICE: a {name} {side.upper()} close would have been sent.[/]")
                return
            trade = self.trades.get(pair)
            if trade_id is None or (trade is not None and trade.get("trade_id") != trade_id):
                self.say(f"[bold yellow]{name}: this position changed or closed in the meantime, so no close was sent.[/]", 30)
                return
            # One attempt only: never repeat an exit whose answer was lost.
            response = requests.post(
                f"{self.base}/forceexit",
                auth=self.auth,
                json=payload,
                timeout=60,
            )
            try:
                body = response.json()
            except ValueError:
                body = {}
            self.last_forceexit = {"dry": False, "status": response.status_code, **payload}
            if response.status_code == 200 and "Created exit order" in str(body.get("result", "")):
                self.say(
                    f"[bold green]{name} {side.upper()} close sent: the bot exits at market and cancels the exchange stop.[/]",
                    40,
                )
            else:
                err = str(body.get("error") or body.get("detail") or body.get("result") or response.status_code)
                for src, dst in (
                    ("invalid argument", "this position is no longer open"),
                    ("not running", "the bot is not running"),
                    ("Failed to exit", "the bot could not close it (for example because of a pending order)"),
                ):
                    err = dst if src in err else err
                self.say(f"[bold red]{name} did not close: {err.replace('[', '(')[:90]}[/]", 40)
        except requests.exceptions.Timeout:
            self.say(
                f"[bold red]{name}: no reply in time. Check Arena to see whether it closed before trying again.[/]",
                60,
            )
        except Exception as exc:
            self.say(f"[bold red]{name} did not close: {type(exc).__name__}[/]", 40)
        finally:
            self.busy = False

    def load_winner(self):
        try:
            winner = json.loads(WINNER.read_text(encoding="utf-8"))
            self.sid = winner["strategy_id"]
            self.sname = winner.get("strategy_name", winner["strategy_id"])
            self.thr = float(winner["val_thr"])
            path = resolve_model_path(str(winner["model_path"]))
            key = (str(path), os.stat(path).st_mtime)
            if key != self.mkey:
                if str(path).endswith(".cbm"):
                    from catboost import CatBoostClassifier
                    model = CatBoostClassifier()
                    model.load_model(str(path))
                else:
                    import joblib
                    model = joblib.load(path)
                self.model, self.mkey, self.next_candles = model, key, 0
        except Exception:
            self.model = self.mkey = None

    def score(self, rows, direction):
        if self.model is None:
            return [None] * len(rows)
        matrix = np.asarray([features(row, direction, self.sid) for row in rows], dtype=float)
        matrix = np.where(np.isfinite(matrix), matrix, np.nan)
        return [float(v) for v in self.model.predict_proba(matrix)[:, 1]]

    def refresh(self):
        self.load_winner()
        whitelist = api_get(self.base, self.auth, "whitelist")
        self.ok = bool(whitelist)
        if whitelist:
            self.pairs = whitelist["whitelist"]
        status = api_get(self.base, self.auth, "status", None)
        if status is not None or not self.ok:
            self.trades = {trade["pair"]: trade for trade in (status or [])}
        self.open = set(self.trades)
        if FAKE_OPEN and self.ok and not self.open and self.pairs:
            pair = self.pairs[0]
            price = self.prices.get(pair.split("/")[0] + "USDC") or 1.0
            self.trades = {pair: {
                "trade_id": -1, "pair": pair, "is_short": False, "open_rate": price * 0.99,
                "stake_amount": self.stake or 80.0, "_fake": True,
            }}
            self.open = {pair}
        count, balance = api_get(self.base, self.auth, "count"), api_get(self.base, self.auth, "balance")
        if count:
            self.slots = int(count["current"]), int(count["max"])
        if balance and self.slots[1] > 0:
            self.stake = balance["total_bot"] / self.slots[1]
        try:
            response = requests.get("https://fapi.binance.com/fapi/v1/ticker/price", timeout=4)
            response.raise_for_status()
            self.prices = {item["symbol"]: float(item["price"]) for item in response.json()}
        except Exception:
            self.prices = {}
        if self.ok and time.time() >= self.next_candles:
            for pair in self.pairs:
                self.load(pair)
            due = (int(time.time() * 1000) // HOUR) * HOUR
            fresh = all(self.coins.get(pair, {}).get("ct", 0) >= due - 1 for pair in self.pairs)
            self.next_candles = time.time() + (120 if fresh else 12)

    def rows(self, pair, n=250):
        data = api_get(self.base, self.auth, f"pair_candles?limit={n}&timeframe=1h&pair={quote(pair, safe='')}")
        return [dict(zip(data["columns"], row)) for row in data["data"]] if data and data.get("data") else []

    def load(self, pair):
        rows = self.rows(pair)
        if len(rows) < 30:
            return
        last = rows[-1]
        closes = [row["close"] for row in rows]
        trend, ema20, ema50 = last["trend_4h"], last["ema20_1h"], last["ema50_1h"]
        side = 1 if trend == 1 and ema20 > ema50 else -1 if trend == -1 and ema20 < ema50 else 0
        scores = {d: self.score(rows[-2:], d) for d in ((side,) if side else (1, -1))}
        best = max(scores, key=lambda d: scores[d][1] or 0)
        self.coins[pair] = {
            "side": side,
            "look": best,
            "prev": scores[best][0],
            "score": scores[best][1],
            "rule": last.get("ft20_prob"),
            "rsi": last["rsi_1h"],
            "atr": last["atr_1h_pct"],
            "ct": int(last["close_time"]),
            "state": (*wilder(closes), closes[-1]),
        }


def row(pair, data: Data):
    name = pair.split("/")[0]
    coin = data.coins.get(pair)
    icon = " " if pair in data.open else "[bold green]▶[/]"
    if not coin:
        return 9, 0, [f"{icon} [bold cyan]{name}[/]", "", "", "", "", "[dim]no data[/]"]
    price = data.prices.get(name + "USDC")
    current = rsi_with(coin["state"], price) if price else coin["rsi"]
    side, score, band = coin["side"], coin["score"], BANDS.get(data.sid, {}).get(coin["side"])
    inband = bool(band and band[0] <= current <= band[1])
    if pair in data.open:
        status = "[bold black on green] OPEN [/]"
    elif coin["rule"] is not None and coin["rule"] >= data.thr:
        status = "[bold green]SIGNAL[/]"
    elif coin["rule"] is not None:
        status = "[yellow]score too low[/]"
    elif data.sid not in BANDS:
        status = "[dim]wait[/]"
    elif not side:
        status = "[dim]no trend[/]"
    elif inband:
        status = "[green]waiting to enter[/]"
    else:
        status = "[red]RSI high[/]" if current > band[1] else "[red]RSI low[/]"
    if score is None:
        score_txt = change_txt = "[dim]-[/]"
    else:
        tone = "bold green" if score >= data.thr else "bold yellow" if score >= data.thr - 0.05 else "white"
        score_txt = f"[{tone}]{num(score, 2)}[/]"
        delta = score - coin["prev"]
        change_txt = "[dim]=[/]" if abs(delta) < 0.005 else f"[{'green' if delta > 0 else 'red'}]{'+' if delta > 0 else '-'}{num(abs(delta), 2)}[/]"
    color = "green" if inband else "red" if band else "white"
    way = "long" if coin["look"] == 1 else "short"
    direction = f"[{'green' if coin['look'] == 1 else 'red'}]{way}[/]" if side else f"[dim]{way}?[/]"
    return (0 if pair in data.open else 1), -(score or 0), [
        f"{icon} [bold cyan]{name}[/]", direction, score_txt, change_txt, f"[{color}]{num(current, 1)}[/]", status
    ]


def build(data: Data):
    rows = sorted((row(pair, data) for pair in data.pairs), key=lambda item: item[:2])
    good = sum(1 for coin in data.coins.values() if (coin["score"] or 0) >= data.thr)
    out = Layout()
    opens = [pair for pair in data.pairs if pair in data.open] + sorted(pair for pair in data.open if pair not in data.pairs)
    if opens:
        # Own section for open positions: the close icon lives here, never on the coin rows.
        out.split_column(
            Layout(name="h", size=3), Layout(name="b", ratio=1), Layout(name="o", size=3),
            Layout(name="f", size=7 if data.ask else 4),
        )
    else:
        out.split_column(Layout(name="h", size=3), Layout(name="b", ratio=1), Layout(name="f", size=8 if data.ask else 5))
    badge = "[bold green]RUNNING[/]" if data.ok else "[bold red]BOT UNREACHABLE[/]"
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    practice = "  |  PRACTICE (--dry)" if DRY else ""
    out["h"].update(Panel(
        f"[bold]Model scores[/]  |  {badge}  |  {len(rows)} coins  |  opens from [bold green]{num(data.thr, 2)}[/]  |  {now}{practice}",
        box=box.ROUNDED, style="cyan",
    ))
    out["b"].split_row(Layout(name="l"), Layout(name="r"))
    half = (len(rows) + 1) // 2
    for key, part, title, border in (
        ("l", rows[:half], f"Highest scores ({good} coins meet the threshold)", "green"),
        ("r", rows[half:], "Lower scores", "yellow"),
    ):
        table = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1, 0, 0))
        table.add_column("  Coin", no_wrap=True)
        table.add_column("Side", no_wrap=True)
        for header in ("Score", "Change", "RSI"):
            table.add_column(header, justify="right", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        for item in part:
            table.add_row(*item[2])
        out[key].update(Panel(table, title=title, border_style=border, box=box.ROUNDED, padding=0))
    if opens:
        out["o"].update(open_panel(data, opens))
    if data.sid in BANDS:
        long_band, short_band = BANDS[data.sid][1], BANDS[data.sid][-1]
        hint = (
            f" besides the score, an entry needs the 4h trend, RSI "
            f"(long {long_band[0]}-{long_band[1]}, short {short_band[0]}-{short_band[1]}) and a pullback to the average."
        )
    else:
        hint = f" besides the score, the strategy entry rule is also required: {data.sname}"
    if data.ask:
        out["f"].update(close_panel(data) if data.ask_kind == "close" else ask_panel(data))
    elif time.time() < data.msg_until:
        out["f"].update(Panel(data.msg, title="Manual entry / close", border_style="yellow", box=box.ROUNDED))
    else:
        fake = "  [bold yellow]PRACTICE: made-up open position.[/]" if FAKE_OPEN and any(t.get("_fake") for t in data.trades.values()) else ""
        out["f"].update(Panel(
            hint + "\n[dim]The score updates hourly, RSI is live (5 s).[/]  [bold green]▶[/] = manual entry,  [bold red]■[/] = manual close of an open position: click it, then confirm."
            + fake,
            border_style="white", box=box.ROUNDED,
        ))
    return out


def ask_panel(data: Data):
    name, coin = data.ask.split("/")[0], data.coins.get(data.ask) or {}
    stop = 1.0 if data.sid == "v1_fixed_tp1" else min(max(1.3 * (coin.get("atr") or 1.5), 1.0), 3.5)
    way = "[bold green]LONG[/]" if data.ask_side == "long" else "[bold red]SHORT[/]"
    why = "based on the 4h trend" if coin.get("side") else "no clear trend, based on the model score"
    score = coin.get("score")
    text = (
        f"[bold]Start [cyan]{name}[/]?[/] {way}[bold][/]   The bot chose the direction ({why}).\n"
        f"Size: about {num(data.stake, 0)} USDC   Stop: -{num(stop, 1)}% "
        f"(about {num(data.stake * (stop + 0.1) / 100, 2)} USDC loss)   "
        f"Score: {'-' if score is None else num(score, 2)} (the bot opens from {num(data.thr, 2)})   "
        f"Free slots: {data.slots[1] - data.slots[0]}\n\n"
    )
    buttons = [
        f"[bold white on {color}]{BUTTONS[key].replace('[', chr(92) + '[')}[/]"
        for key, color in (("START", "dark_green"), ("CANCEL", "grey37"))
    ]
    title = "PRACTICE" if DRY else "[bold]MANUAL ENTRY, REAL MONEY[/]"
    return Panel(text + "        ".join(buttons), title=title, border_style="bold yellow", box=box.DOUBLE)


def profit_of(data: Data, pair: str):
    trade = data.trades.get(pair) or {}
    name = pair.split("/")[0]
    short = bool(trade.get("is_short"))
    current = data.prices.get(name + "USDC") or trade.get("current_rate")
    opened = trade.get("open_rate")
    if opened and current:
        ratio = (float(current) / float(opened) - 1) * (-1 if short else 1)
        return ratio * 100, ratio * float(trade.get("stake_amount") or 0)
    return trade.get("profit_pct"), trade.get("profit_abs")


def close_panel(data: Data):
    name, trade = data.ask.split("/")[0], data.trades.get(data.ask) or {}
    way = "[bold red]SHORT[/]" if data.ask_side == "short" else "[bold green]LONG[/]"
    current = data.prices.get(name + "USDC") or trade.get("current_rate")
    opened = trade.get("open_rate")
    pct = usdc = None
    if opened and current:
        ratio = (float(current) / float(opened) - 1) * (-1 if data.ask_side == "short" else 1)
        pct, usdc = ratio * 100, ratio * float(trade.get("stake_amount") or 0)
    elif trade.get("profit_pct") is not None:
        pct, usdc = trade.get("profit_pct"), trade.get("profit_abs")
    if pct is None:
        result = "-"
    else:
        tone = "green" if pct >= 0 else "red"
        result = f"[{tone}]{signed(pct, 2)}%{'' if usdc is None else ' (' + signed(usdc, 2) + ' USDC)'}[/]"
    gone = "" if data.ask in data.open else "   [bold red]This position closed in the meantime.[/]"
    text = (
        f"[bold]Close [cyan]{name}[/] {way}?[/]{gone}\n"
        f"Entry price: {px(opened)}   Current price: {px(current)}   Current result: {result}   (approx., before fees)\n\n"
    )
    buttons = [
        f"[bold white on {color}]{BUTTONS[key].replace('[', chr(92) + '[')}[/]"
        for key, color in (("CLOSE", "red"), ("CANCEL", "grey37"))
    ]
    title = "PRACTICE" if DRY else "[bold]MANUAL CLOSE, REAL MONEY[/]"
    return Panel(text + "        ".join(buttons), title=title, border_style="bold red", box=box.DOUBLE)


def open_panel(data: Data, opens):
    parts = []
    for pair in opens:
        trade = data.trades.get(pair) or {}
        pct, usdc = profit_of(data, pair)
        result = "" if pct is None else f"  [{'green' if pct >= 0 else 'red'}]{signed(pct, 2)}%{'' if usdc is None else ' (' + signed(usdc, 2) + ' USDC)'}[/]"
        way = "[red]SHORT[/]" if trade.get("is_short") else "[green]LONG[/]"
        parts.append(f"[bold red]{CLOSE_ICON}[/] [bold cyan]{pair.split('/')[0]}[/] {way}{result}")
    maximum = data.slots[1] or 4
    text = f"[bold]Open positions ({len(opens)}/{maximum}):[/]   " + "      ".join(parts) + "      [dim]■ = manual close: click it, then confirm.[/]"
    if FAKE_OPEN and any(trade.get("_fake") for trade in data.trades.values()):
        text += "  [bold yellow]PRACTICE: made-up position.[/]"
    return Panel(text, border_style="green", box=box.ROUNDED)


def hit(console, layout, x, y):
    """Coin name or button key under the 0-based cell, found in the picture that is on the screen."""
    lines = ["".join(getattr(part, "text", str(part)) for part in line) for line in console.render_lines(layout, console.options.update(height=console.height))]
    for yy in (y, y - 1, y + 1):
        if 0 <= yy < len(lines):
            for key, label in BUTTONS.items():
                idx = lines[yy].find(label)
                if idx >= 0 and idx <= x < idx + len(label):
                    return key
    if 0 <= y < len(lines):
        for match in re.finditer(r"▶ (\S+)", lines[y]):
            if match.start() - 1 <= x < match.end():
                return ("start", match.group(1))
        for match in re.finditer(CLOSE_ICON + r" (\S+)", lines[y]):
            if match.start() - 1 <= x < match.end() and match.group(1) != "=":
                return ("close", match.group(1))
    return None


def poll(data: Data):
    while True:
        time.sleep(5)
        try:
            data.refresh()
        except Exception:
            pass


def run(data: Data):
    fd, console = sys.stdin.fileno(), Console()
    old = termios.tcgetattr(fd)
    threading.Thread(target=poll, args=(data,), daemon=True).start()
    try:
        tty.setcbreak(fd)
        shown = build(data)
        with Live(shown, console=console, screen=True, auto_refresh=False) as live:
            live.refresh()
            os.write(1, b"\x1b[?1000h\x1b[?1006h")  # not sys.stdout: Live redirects it
            buf, last = b"", 0.0
            while True:
                if select.select([fd], [], [], 0.25)[0]:
                    chunk = os.read(fd, 1024)
                    if not chunk:
                        return
                    buf = (buf + chunk)[-256:]
                    end = 0
                    for match in MOUSE.finditer(buf):
                        end = match.end()
                        if match[1] == b"0" and match[4] == b"M":
                            data.click(hit(console, shown, int(match[2]) - 1, int(match[3]) - 1))
                            last = 0.0
                    buf = buf[end:]
                if data.ask and time.time() - data.ask_at > CONFIRM_TIMEOUT_SEC:
                    closing = data.ask_kind == "close"
                    data.ask = None
                    data.say("Confirmation timed out. Nothing was closed." if closing else "Confirmation timed out. Nothing was opened.", 6)
                if data.ask and data.ask_kind == "close" and data.ok and data.ask not in data.open:
                    gone, data.ask = data.ask, None
                    data.say(f"[bold yellow]{gone.split('/')[0]}: the position closed in the meantime.[/]", 10)
                if time.time() - last >= 1:
                    try:
                        shown = build(data)
                        live.update(shown, refresh=True)
                    except Exception:
                        pass
                    last = time.time()
    finally:
        os.write(1, b"\x1b[?1006l\x1b[?1000l")
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def main():
    data = Data()
    data.refresh()
    if "--check" in sys.argv:
        checked = max_diff = 0
        for pair in data.pairs:
            rows = [item for item in data.rows(pair, 1000) if item.get("ft20_prob") is not None]
            for side in (1, -1):
                subset = [item for item in rows if (item["ema20_1h"] > item["ema50_1h"]) == (side == 1)]
                if subset:
                    err = np.abs(np.array(data.score(subset, side)) - [item["ft20_prob"] for item in subset])
                    checked, max_diff = checked + len(subset), max(max_diff, float(err.max()))
        print(f"checked {checked} bot scores, max difference {max_diff:.6f}")
        return
    if "--once" in sys.argv:
        console = Console(width=134, height=37, force_terminal=True, record=True, color_system="truecolor")
        console.print(build(data), height=37)
        if len(sys.argv) > 2 and not sys.argv[2].startswith("-"):
            console.save_svg(sys.argv[2], title="Model scores")
        return
    if "--click-test" in sys.argv:
        # Non-interactive confirmation path used by package tests. Never sends an order unless --dry is absent
        # and a real bot is running; tests always pass --dry.
        coin = next((p.split("/")[0] for p in data.pairs if p not in data.open), None)
        if not coin:
            print("no coin available")
            return
        data.click(("start", coin))
        print(json.dumps({"ask": data.ask, "side": data.ask_side, "dry": DRY}))
        data.ask_at = time.time() - 1
        data.click("CANCEL")
        print(json.dumps({"after_cancel": data.ask, "msg": data.msg}))
        data.click(("start", coin))
        data.ask_at = time.time() - 1
        data.click("START")
        deadline = time.time() + 5
        while data.busy and time.time() < deadline:
            time.sleep(0.05)
        print(json.dumps({"after_start": data.last_forceenter, "msg": data.msg, "dry": DRY}))
        return
    run(data)


if __name__ == "__main__":
    main()
