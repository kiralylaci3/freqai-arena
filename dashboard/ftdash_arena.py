#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from rich import box
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

TZ = ZoneInfo("Europe/Budapest")
CFG_PATH = os.path.expanduser("~/freqtrade/user_data/config_arena_live.json")


def load_api_creds():
    with open(CFG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    api = cfg.get("api_server", {})
    port = api.get("listen_port", 8082)
    user = api.get("username", "freqtrade")
    pw = api.get("password", "")
    return f"http://127.0.0.1:{port}/api/v1", (user, pw)


def api_get(base, auth, endpoint, default=None):
    try:
        r = requests.get(f"{base}/{endpoint}", auth=auth, timeout=2.5)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return default


_CPU_PREV = None


def _cpu_times():
    with open("/proc/stat", "r", encoding="utf-8") as f:
        v = [int(x) for x in f.readline().split()[1:9]]
    return v[3] + v[4], sum(v)


def get_sys_stats():
    cpu_pct = "n/a"
    try:
        global _CPU_PREV
        if _CPU_PREV is None:
            _CPU_PREV = _cpu_times()
            time.sleep(0.5)
        cur = _cpu_times()
        d_idle, d_total = cur[0] - _CPU_PREV[0], cur[1] - _CPU_PREV[1]
        _CPU_PREV = cur
        if d_total > 0:
            cpu_pct = f"{100 * (1 - d_idle / d_total):.0f}%"
    except Exception:
        pass
    ram_str = "n/a"
    try:
        mem = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k.strip()] = int(v.strip().split()[0])
        total_gb = mem["MemTotal"] / (1024 * 1024)
        used_gb = (mem["MemTotal"] - mem["MemAvailable"]) / (1024 * 1024)
        ram_str = f"{100 * used_gb / total_gb:.0f}%"
    except Exception:
        pass
    return cpu_pct, ram_str


def get_recent_logs(n=8):
    try:
        out = subprocess.check_output(
            ["journalctl", "--user", "-u", "freqtrade-arena-live.service", "-n", str(n), "--no-pager", "-o", "short"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        lines = []
        for ln in out.strip().splitlines():
            # Trim host/unit prefix for readability
            parts = ln.split(": ", 1)
            msg = parts[1] if len(parts) > 1 else ln
            if len(msg) > 130:
                msg = msg[:127] + "..."
            lines.append(msg)
        return lines or ["(nincs friss log)"]
    except Exception:
        return ["(log nem elerheto)"]


def fmt_pct(val):
    if val is None:
        return "[dim]-[/dim]"
    color = "green" if val >= 0 else "red"
    sign = "+" if val > 0 else ""
    return f"[{color}]{sign}{val:.2f}%[/{color}]"


def fmt_usdc(val):
    if val is None:
        return "[dim]-[/dim]"
    color = "green" if val >= 0 else "red"
    sign = "+" if val > 0 else ""
    return f"[{color}]{sign}{val:.2f}[/{color}]"


# ---------------------------------------------------------------------------
# Concept C look (GB-95) + manual close on the open-position rows.
# ---------------------------------------------------------------------------
import re
import select
import termios
import threading
import tty

DRY = "--dry" in sys.argv  # clicks work, but no close order is sent
# Practice only: if nothing is open, show one made-up open position so the close button can be tried.
FAKE_OPEN = DRY and os.environ.get("FTDASH_FAKE_OPEN") == "1"

C_PANEL, C_LINE = "#14181d", "#2a3038"
C_TEXT, C_DIM, C_MUTED = "#d6dbe3", "#8b95a1", "#6d7682"
C_GREEN, C_RED, C_AMBER, C_BLUE, C_ORANGE, C_PURPLE = "#21d07a", "#ff4d5e", "#ffb020", "#6cc4ff", "#ff8a00", "#c79bff"
CLOSE_BTN = "■ CLOSE"
BUTTONS = {"ZARAS": "[  CLOSE  ]", "MEGSE": "[  CANCEL  ]"}
MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
BINANCE_PRICES = "https://fapi.binance.com/fapi/v1/ticker/price"
SPOT_BASE = "http://127.0.0.1:8081/api/v1"


def fmt_rate(v):
    """Like the old .4g, but big prices (>= 10000) without the scientific notation that widened the column."""
    v = float(v or 0)
    return f"{v:.0f}" if abs(v) >= 10000 else f"{v:.4g}"


def px(v):
    if v is None:
        return "-"
    v = float(v)
    return (f"{v:.{2 if v >= 1000 else 3 if v >= 100 else 4 if v >= 1 else 5 if v >= 0.01 else 7}f}").replace(".", ",")


class UI:
    def __init__(self, base, auth):
        self.base, self.auth = base, auth
        self.open_trades, self.prices, self.ok = [], {}, False
        self.ask = None          # dict: trade_id, pair, side, trade
        self.ask_at = 0.0
        self.busy = False
        self.msg, self.msg_until = "", 0.0
        self.lock = threading.Lock()

    def say(self, text, sec=20):
        self.msg, self.msg_until = text, time.time() + sec

    def refresh(self):
        st = api_get(self.base, self.auth, "status", None)
        st_spot = api_get(SPOT_BASE, self.auth, "status", None)
        self.spot_ok = st_spot is not None
        if st is not None or st_spot is not None:
            self.ok = st is not None
            trades = []
            for t in (st or []):
                t2 = dict(t)
                t2["_src"] = "FUT"
                t2["_base"] = self.base
                trades.append(t2)
            for t in (st_spot or []):
                t2 = dict(t)
                t2["_src"] = "SPOT"
                t2["_base"] = SPOT_BASE
                trades.append(t2)
        else:
            self.ok = False
            trades = self.open_trades
        if FAKE_OPEN and not trades:
            trades = [{"trade_id": -1, "pair": "BTC/USDC:USDC", "is_short": False, "open_rate": 49810.1 * 0.99,
                       "current_rate": 49810.1, "profit_pct": 0.9, "profit_abs": 0.75, "stake_amount": 83.0, "_fake": True, "_src": "FUT", "_base": self.base}]
        self.open_trades = trades
        try:
            r = requests.get(BINANCE_PRICES, timeout=4)
            r.raise_for_status()
            self.prices = {x["symbol"]: float(x["price"]) for x in r.json()}
        except Exception:
            pass

    def find(self, trade_id):
        return next((t for t in self.open_trades if t.get("trade_id") == trade_id), None)

    def click(self, what):
        if self.busy or what is None:
            return
        if what in BUTTONS:
            if not self.ask or time.time() - self.ask_at < 0.7:
                return
            a, self.ask = self.ask, None
            name = a["pair"].split("/")[0]
            if what == "MEGSE":
                self.say("Cancelled, nothing was closed.", 6)
            elif what == "ZARAS":
                self.busy = True
                self.say(f"Closing {name} {a['side'].upper()}...", 120)
                threading.Thread(target=self.leave, args=(a,), daemon=True).start()
            return
        if isinstance(what, tuple) and what[0] == "close":
            t = self.find(what[1])
            if not t:
                return
            if not self.ok and not t.get("_fake"):
                self.say("[bold red]Bot is unreachable right now, cannot close.[/]")
                return
            # Fix the trade and its direction when the question opens.
            self.ask = {"trade_id": t.get("trade_id"), "pair": t["pair"], "side": "short" if t.get("is_short") else "long", "trade": t}
            self.ask_at, self.msg = time.time(), ""

    def leave(self, a):
        name = a["pair"].split("/")[0]
        trade_id, side = a["trade_id"], a["side"]
        try:
            if DRY:
                time.sleep(1)
                self.say(f"[bold yellow]DRY-RUN: would send {name} {side.upper()} close (POST /forceexit, tradeid={trade_id}, ordertype=market).[/]", 20)
                return
            t = self.find(trade_id) if trade_id is not None else None
            same_pair = next((x for x in self.open_trades if x.get("pair") == a["pair"]), None)
            if trade_id is None or (same_pair is not None and same_pair.get("trade_id") != trade_id) or (t is None and self.ok):
                self.say(f"[bold yellow]{name}: position changed or closed in the meantime, did not send close.[/]", 30)
                return
            # One attempt only: never repeat an exit whose answer was lost.
            target_base = (a.get("trade") or {}).get("_base") or self.base
            r = requests.post(f"{target_base}/forceexit", auth=self.auth, json={"tradeid": trade_id, "ordertype": "market"}, timeout=60)
            try:
                j = r.json()
            except ValueError:
                j = {}
            if r.status_code == 200 and "Created exit order" in str(j.get("result", "")):
                self.say(f"[bold green]{name} {side.upper()} close sent: bot exits at market and cancels the exchange stop.[/]", 40)
            else:
                e = str(j.get("error") or j.get("detail") or j.get("result") or r.status_code)
                for x, y in (("invalid argument", "position is no longer open"), ("not running", "bot is not running"),
                             ("Failed to exit", "bot could not close it (e.g. pending order)")):
                    e = y if x in e else e
                self.say(f"[bold red]{name} did not close: {e.replace('[', '(')[:90]}[/]", 40)
        except requests.exceptions.Timeout:
            self.say(f"[bold red]{name}: timed out waiting for reply. Check if it closed before retrying.[/]", 60)
        except Exception as e:
            self.say(f"[bold red]{name} did not close: {type(e).__name__}[/]", 40)
        finally:
            self.busy = False


def result_of(ui, t, side):
    name = t["pair"].split("/")[0]
    cur = ui.prices.get(name + "USDC") or t.get("current_rate")
    o = t.get("open_rate")
    if o and cur:
        r = (float(cur) / float(o) - 1) * (-1 if side == "short" else 1)
        return cur, r * 100, r * float(t.get("stake_amount") or 0)
    return cur, t.get("profit_pct"), t.get("profit_abs")


def close_panel(ui):
    a = ui.ask
    t = ui.find(a["trade_id"]) or a["trade"]
    name = a["pair"].split("/")[0]
    way = f"[bold {C_RED}]SHORT[/]" if a["side"] == "short" else f"[bold {C_GREEN}]LONG[/]"
    cur, pct, usdc = result_of(ui, t, a["side"])
    if pct is None:
        res = "-"
    else:
        k = C_GREEN if pct >= 0 else C_RED
        sg = lambda v, n: ("+" if v >= 0 else "-") + f"{abs(v):.{n}f}".replace(".", ",")
        res = f"[{k}]{sg(pct, 2)}%{'' if usdc is None else ' (' + sg(usdc, 2) + ' USDC)'}[/]"
    left = max(0, 30 - int(time.time() - ui.ask_at))
    tt = (f"[bold]Confirm manual close: [bold {C_BLUE}]{name}[/][/] {way}[bold]?[/]\n"
          f"Entry: {px(t.get('open_rate'))}   Current: {px(cur)}   Est. P&L: {res}   [{C_DIM}](excl. fees, approx.)[/]\n\n")
    b = [f"[bold white on #d9304f]{BUTTONS['ZARAS'].replace('[', chr(92) + '[')}[/]",
         f"[bold #e6e9ed on #343b45]{BUTTONS['MEGSE'].replace('[', chr(92) + '[')}[/]"]
    tt += "        ".join(b) + f"        [{C_DIM}]Auto-cancel in: [bold {C_AMBER}]{left}s[/][/]"
    title = f"[bold {C_RED}]■ MANUAL CLOSE (REAL FUNDS)[/]" if not DRY else f"[bold {C_RED}]■ DRY-RUN: MANUAL CLOSE[/]"
    return Panel(Text.from_markup(tt), title=title, border_style=C_RED, box=box.SQUARE, style="on #1a1f26", padding=(0, 2))


def build_dashboard(base, auth, ui=None):
    if ui is None:
        ui = UI(base, auth)
        ui.refresh()
    now_str = datetime.now(TZ).strftime("%Y.%m.%d %H:%M:%S (magyar ido)")
    show_cfg = api_get(base, auth, "show_config", {}) or {}
    spot_cfg = api_get(SPOT_BASE, auth, "show_config", {}) or {}
    bal = api_get(base, auth, "balance", {}) or {}
    spot_bal = api_get(SPOT_BASE, auth, "balance", {}) or {}
    prof = api_get(base, auth, "profit", {}) or {}
    open_trades = ui.open_trades
    closed_resp = api_get(base, auth, "trades?limit=500", {}) or {}
    closed_trades = closed_resp.get("trades", []) if isinstance(closed_resp, dict) else []
    spot_closed_resp = api_get(SPOT_BASE, auth, "trades?limit=500", {}) or {}
    spot_closed_raw = spot_closed_resp.get("trades", []) if isinstance(spot_closed_resp, dict) else []
    RESET_AFTER_ID = int(os.environ.get("FTDASH_RESET_AFTER_ID", "0"))
    fut_closed = [dict(t, _src="FUT") for t in closed_trades if not t.get("is_open") and (t.get("trade_id") or 0) > RESET_AFTER_ID]
    spot_closed = [dict(t, _src="SPOT") for t in spot_closed_raw if not t.get("is_open")]
    closed_all = sorted(fut_closed + spot_closed, key=lambda t: t.get("close_timestamp") or 0)
    closed_trades = closed_all[-8:]
    wl = api_get(base, auth, "whitelist", {}) or {}
    pairs = wl.get("whitelist", []) if isinstance(wl, dict) else []
    spot_wl = api_get(SPOT_BASE, auth, "whitelist", {}) or {}
    spot_pairs = spot_wl.get("whitelist", []) if isinstance(spot_wl, dict) else []
    cpu_str, ram_str = get_sys_stats()

    state = show_cfg.get("state", "OFFLINE").upper()
    dry = show_cfg.get("dry_run", True)
    strat = show_cfg.get("strategy", "FreqaiExampleStrategy")
    mode_badge = f"[bold {C_AMBER}]DRY-RUN (PAPER)[/]" if dry else f"[bold white on #d9304f]LIVE[/]"
    state_badge = f"[bold {C_GREEN}]● RUNNING[/]" if state == "RUNNING" else f"[bold {C_RED}]● {state}[/]"
    offline = "" if show_cfg else f"  |  [bold {C_RED}]BOT UNREACHABLE[/]"

    layout = Layout()
    foot = 7 if ui.ask else 3 if time.time() < ui.msg_until else 0
    parts = [Layout(name="header", size=3), Layout(name="stats", size=6), Layout(name="body", ratio=1), Layout(name="logs", size=6 if ui.ask else 11)]
    if foot:
        parts.append(Layout(name="foot", size=foot))
    layout.split_column(*parts)
    layout["body"].split_row(Layout(name="open_trades", ratio=6), Layout(name="closed_trades", ratio=5))

    hdr = Text.from_markup(
        f"[bold white]FREQTRADE + FREQAI (ARENA)[/]|{state_badge}|" + (f"[bold {C_GREEN}]SPOT ●[/]|" if spot_cfg.get("state", "").upper() == "RUNNING" else f"[{C_DIM}]SPOT ○[/]|") + f"{mode_badge}|"
        f"[{C_DIM}]Strat:[/][bold]{strat}[/bold]|[{C_DIM}]CPU:[/]{cpu_str}|[{C_DIM}]RAM:[/]{ram_str}"
        + (f"|[bold {C_AMBER}]DRY-RUN[/]" if DRY else "") + offline + f"|[{C_DIM}]{now_str}[/]"
    )
    layout["header"].update(Panel(hdr, box=box.SQUARE, border_style=C_LINE, style=f"on {C_PANEL}", padding=(0, 0)))

    stake = show_cfg.get("stake_currency", "USDC")
    # Prefer the coordinator live Binance snapshot (Futures margin + Spot USDC + open Spot trade mark-to-market,
    # ignoring tiny Spot dust and never double-counting across cross-wallet transfers).
    coord_snap = None
    try:
        _csp = Path.home() / "freqtrade/user_data/live_portfolio_state.json"
        if _csp.exists():
            _cst = json.loads(_csp.read_text(encoding="utf-8"))
            if (time.time() - float(_cst.get("last_equity_ts") or 0.0)) < 180.0 and isinstance(_cst.get("last_snapshot"), dict):
                coord_snap = _cst["last_snapshot"]
    except Exception:
        coord_snap = None

    if coord_snap is not None:
        total_bal = float(coord_snap.get("combined_equity") or 0.0)
        free_bal = float(coord_snap.get("fut_avail") or 0.0) + float(coord_snap.get("spot_free_usdc") or 0.0)
    else:
        total_bal = bal.get("total", 0.0)
        free_bal = 0.0
        for c in bal.get("currencies", []):
            if c.get("currency") == stake:
                free_bal = c.get("free", 0.0)
                break
        # GB-85: Binance Credits Trading Mode - collateral is reported under BNFCR
        for c in bal.get("currencies", []):
            if c.get("currency") == "BNFCR":
                free_bal = c.get("free", 0.0)
                break
        # Only include bot-managed Spot balances (USDC + open spot positions), ignoring BTC/ETH dust
        spot_total = sum(float(c.get("est_stake") or 0.0) for c in spot_bal.get("currencies", []) if c.get("is_bot_managed"))
        spot_free = 0.0
        for c in spot_bal.get("currencies", []):
            if c.get("currency") == stake:
                spot_free = float(c.get("free", 0.0) or 0.0)
                break
        total_bal = float(total_bal or 0.0) + spot_total
        free_bal = float(free_bal or 0.0) + spot_free

    closed_pnl = sum((t.get("profit_abs") or t.get("close_profit_abs") or 0.0) for t in closed_all)
    open_pnl = sum((t.get("profit_abs") or 0.0) for t in open_trades if t.get("_src") == "SPOT" or (t.get("trade_id") or 0) > RESET_AFTER_ID)
    all_pnl = closed_pnl + open_pnl
    _base = (total_bal - all_pnl) if total_bal else 0.0
    closed_pct = (closed_pnl / _base * 100.0) if _base else 0.0
    all_pct = (all_pnl / _base * 100.0) if _base else 0.0
    wins = sum(1 for t in closed_all if (t.get("profit_abs") or t.get("close_profit_abs") or 0.0) > 0)
    losses = sum(1 for t in closed_all if (t.get("profit_abs") or t.get("close_profit_abs") or 0.0) <= 0)
    total_tr = wins + losses
    winrate = (wins / total_tr * 100.0) if total_tr > 0 else 0.0

    def card(body, title, colour):
        return Panel(Text.from_markup(body), title=f"[bold {colour}]{title.upper()}[/]", title_align="left",
                     border_style=C_LINE, box=box.SQUARE, style=f"on {C_PANEL}", padding=(0, 1))

    st = Table.grid(expand=True, padding=(0, 0))
    for _ in range(4):
        st.add_column(ratio=1)
    st.add_row(
        card(f"[bold white]{total_bal:.2f} {stake}[/bold white]\n[{C_DIM}]Free: {free_bal:.2f} {stake}[/]", "Balance", C_BLUE),
        card(f"{fmt_pct_c(all_pnl, usdc=True)} {stake} ({fmt_pct_c(all_pct)})\n[{C_DIM}]Closed: [/]{fmt_pct_c(closed_pnl, usdc=True)} {stake} ({fmt_pct_c(closed_pct)})",
             "Total / Closed P&L", C_GREEN if (all_pnl or 0) >= 0 else C_RED),
        card(f"[bold]{len(open_trades)}[/bold] open  |  [{C_GREEN}]{wins}W[/] / [{C_RED}]{losses}L[/]\n[{C_DIM}]Win rate: {winrate:.1f}%[/]", "Trades", C_PURPLE),
        card(f"[bold]{len(pairs) + len(spot_pairs)} pairs[/bold] [{C_DIM}]({len(pairs)}F + {len(spot_pairs)}S)[/]\n[{C_DIM}]Fut: :8080 | Spot: :8081[/]", "Watched Markets (Top 70)", C_ORANGE),
    )
    layout["stats"].update(st)

    def table(cols):
        t = Table(box=box.SIMPLE_HEAD, expand=True, border_style="#2a3038", header_style=f"bold {C_DIM}", style=f"{C_TEXT} on {C_PANEL}", padding=(0, 1, 0, 0), pad_edge=False)
        for h, j in cols:
            t.add_column(h, justify=j, no_wrap=True)
        return t

    ot = table([("Pair", "left"), ("Entry", "right"), ("Now", "right"), ("P&L %", "right"),
                (f"P&L {stake}", "right"), ("Stake", "right"), ("Manual close", "center")])
    if open_trades:
        for tr in open_trades[:12]:
            ot.add_row(
                Text(("[S] " if tr.get("_src") == "SPOT" else "") + str(tr.get("pair", "")), style=(f"bold {C_GREEN}" if tr.get("_src") == "SPOT" else f"bold {C_BLUE}")),
                fmt_rate(tr.get("open_rate", 0)),
                fmt_rate(tr.get("current_rate", 0)),
                fmt_pct_c(tr.get("profit_pct"), markup=False),
                fmt_pct_c(tr.get("profit_abs"), markup=False, usdc=True),
                f"{tr.get('stake_amount', 0):.1f}",
                Text(f" {CLOSE_BTN} ", style="bold white on #d9304f"),
            )
    # (empty state is written under the table so the column headers keep their full width)
    hint = Text.from_markup(f"[{C_DIM}][{C_RED}]■[/] CLOSE = manual close: click to prompt confirmation (CLOSE / CANCEL).[/]"
                            + (f"  [bold {C_AMBER}]DRY-RUN: simulated open position.[/]" if FAKE_OPEN and any(t.get("_fake") for t in open_trades) else ""))
    from rich.console import Group
    empty = [Text("No open positions", style=C_DIM), Text("")] if not open_trades else []
    layout["open_trades"].update(Panel(Group(ot, Text(""), *empty, hint), title=f"[bold {C_GREEN}]OPEN POSITIONS ({len(open_trades)})[/]",
                                       title_align="left", border_style=C_LINE, box=box.SQUARE, style=f"on {C_PANEL}"))

    ct = table([("Pair", "left"), ("P&L %", "right"), (f"P&L {stake}", "right"), ("Exit reason", "left")])
    if closed_trades:
        for tr in reversed(closed_trades[-10:]):
            ct.add_row(
                Text(("[S] " if tr.get("_src") == "SPOT" else "") + str(tr.get("pair", "")), style=(f"bold {C_GREEN}" if tr.get("_src") == "SPOT" else f"bold {C_BLUE}")),
                fmt_pct_c(tr.get("profit_pct"), markup=False),
                fmt_pct_c(tr.get("profit_abs"), markup=False, usdc=True),
                Text(str(tr.get("exit_reason", "-"))[:22], style=C_DIM),
            )
    else:
        ct.add_row(Text("No closed trades yet", style=C_DIM), "", "", "")
    layout["closed_trades"].update(Panel(ct, title=f"[bold {C_ORANGE}]RECENT CLOSED TRADES[/]", title_align="left",
                                         border_style=C_LINE, box=box.SQUARE, style=f"on {C_PANEL}"))

    logs = Text()
    for ln in get_recent_logs(8):
        logs.append(ln + "\n", style=C_DIM)
    layout["logs"].update(Panel(logs, title=f"[{C_DIM}]LIVE FREQTRADE + FREQAI LOG (REFRESH: 3s | EXIT: CTRL+C)[/]", title_align="left",
                                border_style=C_LINE, box=box.SQUARE, style=f"on {C_PANEL}"))

    if ui.ask:
        layout["foot"].update(close_panel(ui))
    elif foot:
        layout["foot"].update(Panel(Text.from_markup(ui.msg), title=f"[{C_AMBER}]Manual close[/]", border_style=C_AMBER, box=box.SQUARE, style=f"on {C_PANEL}"))
    return layout


def fmt_pct_c(val, markup=True, usdc=False):
    if val is None:
        return Text("-", style=C_DIM) if not markup else f"[{C_DIM}]-[/]"
    color = C_GREEN if val >= 0 else C_RED
    sign = "+" if val > 0 else ""
    s = f"{sign}{val:.2f}" + ("" if usdc else "%")
    return f"[{color}]{s}[/{color}]" if markup else Text(s, style=color)


def hit(con, layout, x, y):
    """Button key or ("close", trade_id) under the 0-based cell, found in the picture on the screen."""
    lines = ["".join(g.text for g in ln) for ln in con.render_lines(layout, con.options.update(height=con.height))]
    for yy in (y, y - 1, y + 1):
        if 0 <= yy < len(lines):
            for k, b in BUTTONS.items():
                i = lines[yy].find(b)
                if i >= 0 and i <= x < i + len(b):
                    return k
    return ("row", y) if 0 <= y < len(lines) and CLOSE_BTN in lines[y] and lines[y].find(CLOSE_BTN) - 2 <= x < lines[y].find(CLOSE_BTN) + len(CLOSE_BTN) + 2 else None


def row_trade(con, layout, ui, y):
    """Which open trade is on screen line y: match the pair text on that line."""
    lines = ["".join(g.text for g in ln) for ln in con.render_lines(layout, con.options.update(height=con.height))]
    if 0 <= y < len(lines):
        for t in ui.open_trades[:12]:
            if str(t.get("pair", "")) in lines[y]:
                return t
    return None


def poll(ui):
    while True:
        time.sleep(3)
        try:
            ui.refresh()
        except Exception:
            pass


def run(base, auth):
    ui = UI(base, auth)
    ui.refresh()
    fd, con = sys.stdin.fileno(), Console()
    old = termios.tcgetattr(fd)
    threading.Thread(target=poll, args=(ui,), daemon=True).start()
    try:
        tty.setcbreak(fd)
        shown = build_dashboard(base, auth, ui)
        with Live(shown, console=con, screen=True, auto_refresh=False) as live:
            live.refresh()
            os.write(1, b"\x1b[?1000h\x1b[?1006h")
            buf, last = b"", 0.0
            while True:
                if select.select([fd], [], [], 0.25)[0]:
                    data = os.read(fd, 1024)
                    if not data:
                        return
                    buf = (buf + data)[-256:]
                    end = 0
                    for m in MOUSE.finditer(buf):
                        end = m.end()
                        if m[1] == b"0" and m[4] == b"M":
                            x, y = int(m[2]) - 1, int(m[3]) - 1
                            what = hit(con, shown, x, y)
                            if isinstance(what, tuple):
                                t = row_trade(con, shown, ui, what[1])
                                what = ("close", t.get("trade_id")) if t else None
                            ui.click(what)
                            last = 0.0
                    buf = buf[end:]
                if ui.ask and time.time() - ui.ask_at > 30:
                    ui.ask = None
                if ui.ask and ui.ok and ui.find(ui.ask["trade_id"]) is None:
                    gone, ui.ask = ui.ask, None
                    ui.say(f"[bold yellow]{gone['pair'].split('/')[0]}: position closed in the meantime.[/]", 10)
                if time.time() - last >= 1:
                    try:
                        shown = build_dashboard(base, auth, ui)
                        live.update(shown, refresh=True)
                    except Exception:
                        pass
                    last = time.time()
    finally:
        os.write(1, b"\x1b[?1006l\x1b[?1000l")
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def main():
    console = Console()
    base, auth = load_api_creds()
    if "--once" in sys.argv:
        console.print(build_dashboard(base, auth))
        return
    run(base, auth)


if __name__ == "__main__":
    main()
