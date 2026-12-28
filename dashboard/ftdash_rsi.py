#!/usr/bin/env python3
"""Model score + RSI table of the coins watched by the live bot, with a confirmed manual entry per coin.

Look: concept C, compact pro layout with heat-map scores (GB-95). Manual close is not here; it is in the Arena window."""
import json, os, re, select, sys, termios, threading, time, tty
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
from rich.text import Text
from rich.style import Style
from ftdash_arena import TZ, api_get, load_api_creds

WINNER = Path.home() / "freqtrade/arena/active_winner_short.json"
WINNER_FALLBACK = Path.home() / "freqtrade/arena/active_winner_futures.json"
WINNER_LONG = Path.home() / "freqtrade/arena/active_winner_long.json"
SPOT_CFG = Path.home() / "freqtrade/user_data/config_arena_live_spot.json"  # live spot long-only bot, API :8081


def load_spot_creds():
    try:
        api = json.loads(SPOT_CFG.read_text()).get("api_server", {})
        return f"http://127.0.0.1:{api.get('listen_port', 8081)}/api/v1", (api.get("username", ""), api.get("password", ""))
    except Exception:
        return "http://127.0.0.1:8081/api/v1", ("", "")
BANDS = {"s03_ema_trend_pullback": {1: (45, 65), -1: (35, 55)}}
HOUR = 3_600_000
DRY = "--dry" in sys.argv  # clicks work, but no order is sent
BUTTONS = {"START": "[  OPEN  ]", "MEGSE": "[  CANCEL  ]"}
MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
num = lambda v, n: f"{v:.{n}f}".replace(".", ",")

# Concept C colours
C_BG, C_PANEL, C_LINE, C_HEAD = "#0f1216", "#14181d", "#2a3038", "#1a1f26"
C_TEXT, C_DIM, C_MUTED = "#d6dbe3", "#8b95a1", "#6d7682"
C_GREEN, C_RED, C_AMBER, C_BLUE, C_ORANGE = "#21d07a", "#ff4d5e", "#ffb020", "#6cc4ff", "#ff8a00"
C_GRID = box.SQUARE


def _rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _mix(fg, bg, a):
    return "#" + "".join(f"{round(b + (f - b) * a):02x}" for f, b in zip(_rgb(fg), _rgb(bg)))


def _hsl(h, s, l):
    import colorsys
    r, g, b = colorsys.hls_to_rgb(h / 360, l, s)
    return "#" + "".join(f"{round(v * 255):02x}" for v in (r, g, b))


def heat_bg(score):
    """Heat-map background of a score cell: red (low) to green (high), as in mockup C."""
    t = max(0.0, min(1.0, (score - 0.36) / (0.62 - 0.36)))
    return _mix(_hsl(t * 125, 0.90, 0.46), C_PANEL, 0.22 + 0.6 * t)


def T(markup):
    return Text.from_markup(markup)


def features(r, d, sid):
    """Same 27 inputs, same order, as the live strategy / ft20_core.FEATURE_COLS."""
    g = lambda k: float("nan") if r.get(k) is None else float(r[k])
    atr = g("atr_1h_pct")
    sl, tp = (1.0, 1.6) if sid == "v1_fixed_tp1" else (min(max(1.3 * atr, 1.0), 3.5), min(max(2.6 * atr, 2.0), 7.0))
    cs = lambda k: g(k) if d == 1 else 1.0 - g(k)
    return [d, atr, sl, tp, g("rsi_1h"), g("rsi_1h_delta"), g("rsi_15m"), g("ema_spread_1h"), g("px_vs_ema20_1h"),
            g("ema20_slope_1h"), g("ema_spread_4h"), g("vol_ratio_1h"), g("vol_surge_24h"), g("bb_width_pct"), g("zscore_48"),
            g("vwap_dist_pct"), g("macd_hist_norm"), g("lwick") if d == 1 else g("uwick"), g("body_pct") * d,
            g("rs_btc_4h") * d, g("rs_btc_24h") * d, g("rs_btc_72h") * d, cs("cs_rank_ret_4h"), cs("cs_rank_ret_24h"),
            cs("cs_rank_ret_72h"), cs("cs_rank_rsi_1h"), g("btc_regime") * d]


def wilder(closes, n=14):
    g = l = None
    for a, b in zip(closes, closes[1:]):
        up, dn = max(b - a, 0.0), max(a - b, 0.0)
        g, l = (up, dn) if g is None else (g + (up - g) / n, l + (dn - l) / n)
    return g, l


def rsi_with(state, price, n=14):
    g, l, last = state
    g, l = g + (max(price - last, 0.0) - g) / n, l + (max(last - price, 0.0) - l) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


class Data:
    def __init__(self):
        self.base, self.auth = load_api_creds()
        self.coins, self.pairs, self.prices, self.open, self.ok = {}, [], {}, set(), False
        self.next_candles, self.mkey, self.model = 0, None, None
        self.sid, self.sname, self.thr = "", "ismeretlen", 0.60
        self.slots, self.stake = (0, 0), 0.0
        self.ask, self.ask_side, self.ask_at, self.busy, self.msg, self.msg_until = None, "", 0.0, False, "", 0.0
        self.sbase, self.sauth = load_spot_creds()
        self.spot_pairs, self.spot_open, self.spot_prices, self.spot_ok = [], set(), {}, False
        self.spot_slots, self.spot_stake = (0, 0), 0.0
        self.lsid, self.lsname, self.lthr, self.lmid = "L05_vcp_breakout", "VCP Breakout (Long)", 0.60, "rules_only"
        self.btc_adx = None

    def say(self, text, sec=20):
        self.msg, self.msg_until = text, time.time() + sec

    def click(self, what):
        """what: a coin name, a button key or None."""
        if self.busy:
            return
        if what in BUTTONS:
            if not self.ask or time.time() - self.ask_at < 0.7:
                return
            p, self.ask = self.ask, None
            if what == "MEGSE":
                self.say("Cancelled, nothing was opened.", 6)
            else:
                self.busy = True
                self.say(f"{p.split('/')[0]} {self.ask_side.upper()} opening...", 120)
                threading.Thread(target=self.enter, args=(p, self.ask_side), daemon=True).start()
            return
        p = next((p for p in self.pairs if p.split("/")[0] == what), None)
        spot = False
        if not p:
            p = next((p for p in self.spot_pairs if p.split("/")[0] == what), None)
            spot = bool(p)
        if not p or p in (self.spot_open if spot else self.open):
            return
        ok = self.spot_ok if spot else self.ok
        slots = self.spot_slots if spot else self.slots
        if not ok:
            self.say(f"[bold red]A {'spot ' if spot else ''}bot is unreachable, cannot open.[/]")
        elif slots[1] and slots[0] >= slots[1]:
            self.say(f"[bold yellow]No free slot: all {slots[1]} positions are open.[/]")
        elif not self.coins.get(p) or self.coins[p]["score"] is None:
            self.say(f"[bold yellow]{what}: not enough data for direction yet, retry in a minute.[/]")
        else:
            # Direction as the bot sees it: the trend, without a trend the side with the better model score. Spot: always long.
            self.ask_side = "long" if spot or self.coins[p]["look"] == 1 else "short"
            self.ask, self.ask_at, self.msg = p, time.time(), ""

    def enter(self, p, side):
        name = p.split("/")[0]
        spot = p in self.spot_pairs
        if spot:
            side = "long"  # spot is long-only
        base, auth = (self.sbase, self.sauth) if spot else (self.base, self.auth)
        try:
            if DRY:
                time.sleep(1)
                self.say(f"[bold yellow]DRY-RUN: {name} {side.upper()} {'spot ' if spot else ''}order would have been sent.[/]")
                return
            # One attempt only: never repeat an order whose answer was lost.
            body = {"pair": p, "entry_tag": "force_entry"} if spot else {"pair": p, "side": side, "entry_tag": "force_entry"}
            r = requests.post(f"{base}/forceenter", auth=auth, json=body, timeout=60)
            j = r.json()
            if r.status_code == 200 and j.get("trade_id"):
                if spot:
                    self.spot_open = self.spot_open | {p}
                else:
                    self.open = self.open | {p}
                self.say(f"[bold green]{name} {side.upper()} opened: {num(j.get('stake_amount') or 0, 2)} USDC @ {j.get('open_rate')}. Stop and exit managed by bot.[/]", 40)
            else:
                e = str(j.get("error") or j.get("detail") or j.get("status") or r.status_code)
                for a, b in (("Maximum number", "no free slot"), ("already open", "coin already open"), ("not enabled", "manual entry is disabled"),
                             ("not running", "bot is not running"), ("Failed to enter", "rejected by Binance or bot (e.g. stake too small)")):
                    e = b if a in e else e
                self.say(f"[bold red]{name} failed to open: {e.replace('[', '(')[:90]}[/]", 40)
        except requests.exceptions.Timeout:
            self.say(f"[bold red]{name}: timed out waiting for reply. Check the Arena dashboard before retrying.[/]", 60)
        except Exception as e:
            self.say(f"[bold red]{name} failed to open: {type(e).__name__}[/]", 40)
        finally:
            self.busy = False

    def load_winner(self):
        try:
            wp = WINNER if WINNER.exists() else WINNER_FALLBACK
            w = json.loads(wp.read_text())
            self.sid, self.sname, self.thr = w["strategy_id"], w.get("strategy_name", w["strategy_id"]), float(w["val_thr"])
            path = w["model_path"]
            key = (path, os.stat(path).st_mtime)
            if key != self.mkey:
                if path.endswith(".cbm"):
                    from catboost import CatBoostClassifier
                    m = CatBoostClassifier()
                    m.load_model(path)
                else:
                    import joblib
                    m = joblib.load(path)
                self.model, self.mkey, self.next_candles = m, key, 0
        except Exception:
            self.model = self.mkey = None
        try:
            if WINNER_LONG.exists():
                wl = json.loads(WINNER_LONG.read_text())
                self.lsid = wl.get("strategy_id", "L05_vcp_breakout")
                self.lsname = wl.get("strategy_name", self.lsid)
                self.lthr = float(wl.get("val_thr", 0.60))
                self.lmid = wl.get("model_id", "rules_only")
        except Exception:
            pass

    def score(self, rows, d):
        if self.model is None:
            return [None] * len(rows)
        x = np.asarray([features(r, d, self.sid) for r in rows], dtype=float)
        x = np.where(np.isfinite(x), x, np.nan)
        return [float(v) for v in self.model.predict_proba(x)[:, 1]]

    def refresh(self):
        self.load_winner()
        wl = api_get(self.base, self.auth, "whitelist")
        self.ok = bool(wl)
        if wl:
            self.pairs = wl["whitelist"]
        self.open = {t["pair"] for t in (api_get(self.base, self.auth, "status", []) or [])}
        c, b = api_get(self.base, self.auth, "count"), api_get(self.base, self.auth, "balance")
        if c:
            self.slots = int(c["current"]), int(c["max"])
        if b and self.slots[1] > 0:
            self.stake = b["total_bot"] / self.slots[1]
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/ticker/price", timeout=4)
            r.raise_for_status()
            self.prices = {x["symbol"]: float(x["price"]) for x in r.json()}
        except Exception:
            self.prices = {}
        self.refresh_spot()
        if (self.ok or self.spot_ok) and time.time() >= self.next_candles:
            for p in self.pairs:
                self.load(p)
            for p in self.spot_pairs:
                self.load(p, spot=True)
            due = (int(time.time() * 1000) // HOUR) * HOUR
            fresh = all(self.coins.get(p, {}).get("ct", 0) >= due - 1 for p in self.pairs + self.spot_pairs)
            self.next_candles = time.time() + (120 if fresh else 12)

    def refresh_spot(self):
        wl = api_get(self.sbase, self.sauth, "whitelist")
        self.spot_ok = bool(wl)
        if wl:
            fut = {p.split("/")[0] for p in self.pairs}
            self.spot_pairs = [p for p in wl["whitelist"] if p.split("/")[0] not in fut]
        self.spot_open = {t["pair"] for t in (api_get(self.sbase, self.sauth, "status", []) or [])}
        c, b = api_get(self.sbase, self.sauth, "count"), api_get(self.sbase, self.sauth, "balance")
        if c:
            self.spot_slots = int(c["current"]), int(c["max"])
        # Shared max-2 slots across Futures + Spot
        shared_max = max(self.slots[1], self.spot_slots[1], 2)
        shared_open = len(self.open) + len(self.spot_open)
        self.slots = (shared_open, shared_max)
        self.spot_slots = (shared_open, shared_max)
        # Authoritative stake size from coordinator combined snapshot: min(combined_eq * 0.97 / 2, total_free * 0.97)
        coord_stake = None
        try:
            _csp = Path.home() / "freqtrade/user_data/live_portfolio_state.json"
            if _csp.exists():
                _cst = json.loads(_csp.read_text(encoding="utf-8"))
                if (time.time() - float(_cst.get("last_equity_ts") or 0.0)) < 180.0 and isinstance(_cst.get("last_snapshot"), dict):
                    _sn = _cst["last_snapshot"]
                    _eq = float(_sn.get("combined_equity") or 0.0)
                    _fr = float(_sn.get("fut_avail") or 0.0) + float(_sn.get("spot_free_usdc") or 0.0)
                    if _eq > 0 and shared_max > 0:
                        coord_stake = min((_eq * 0.97) / float(shared_max), _fr * 0.97)
        except Exception:
            coord_stake = None
        if coord_stake is not None and coord_stake > 0:
            self.stake = coord_stake
            self.spot_stake = coord_stake
        elif b and self.spot_slots[1] > 0:
            cap = float(b.get("total_bot") or 0)
            if cap < 1:
                cap = float(b.get("total") or 0)
            self.spot_stake = cap / self.spot_slots[1]
        try:
            r = requests.get("https://api.binance.com/api/v3/ticker/price", timeout=4)
            r.raise_for_status()
            self.spot_prices = {x["symbol"]: float(x["price"]) for x in r.json()}
        except Exception:
            self.spot_prices = {}

    def rows(self, p, n=250, spot=False):
        base, auth = (self.sbase, self.sauth) if spot else (self.base, self.auth)
        d = api_get(base, auth, f"pair_candles?limit={n}&timeframe=1h&pair={quote(p, safe='')}")
        return [dict(zip(d["columns"], r)) for r in d["data"]] if d and d.get("data") else []

    def load(self, p, spot=False):
        rows = self.rows(p, spot=spot)
        if len(rows) < 30:
            return
        last = rows[-1]
        prev_r = rows[-2]
        closes = [r["close"] for r in rows]
        tr, e20, e50 = last["trend_4h"], last["ema20_1h"], last["ema50_1h"]
        sw_ok = bool(last.get("sideways_ok", 1))
        badx = last.get("btc_adx14")
        if badx is not None and badx == badx:
            self.btc_adx = float(badx)
        if spot:  # Independent LONG system (L05 VCP + HTF + sideways)
            htf = bool(last.get("coin_htf_up", False))
            side = 1 if htf else 0
            best = 1
            ls_cur = last.get("long_score")
            ls_prev = prev_r.get("long_score")
            if ls_cur is None or ls_cur != ls_cur:
                sc_pair = self.score(rows[-2:], 1)
                ls_prev, ls_cur = sc_pair[0], sc_pair[1]
            prev_sc, cur_sc = (float(ls_prev) if ls_prev is not None and ls_prev == ls_prev else None), (float(ls_cur) if ls_cur is not None and ls_cur == ls_cur else None)
        else:  # Independent SHORT system (futures short-only + sideways)
            side = -1 if (tr == -1 and e20 < e50) else 0
            best = -1
            sc_pair = self.score(rows[-2:], -1)
            prev_sc, cur_sc = sc_pair[0], sc_pair[1]
        self.coins[p] = {"side": side, "look": best, "spot": spot, "prev": prev_sc, "score": cur_sc,
                         "rule": last.get("ft20_prob"), "sw_ok": sw_ok, "cadx": last.get("coin_adx14"),
                         "rsi": last["rsi_1h"], "atr": last["atr_1h_pct"], "ct": int(last["close_time"]),
                         "state": (*wilder(closes), closes[-1]),
                         "pxpct": ((closes[-1] / closes[-2] - 1) * 100) if len(closes) >= 2 and closes[-2] else None}


def row(p, d):
    name = p.split("/")[0]
    c = d.coins.get(p)
    spot = p in d.spot_pairs
    opened_ = p in (d.spot_open if spot else d.open)
    # Spot rows: [S] prefix, no manual-entry icon (manual entry from here goes to the futures bot only).
    # Fixed-width prefix slot: "[S] " for spot, four spaces for futures, so all names line up.
    label = (f"[{C_ORANGE}]\\[S][/] " if spot else "    ") + f"[bold {C_BLUE}]{name}[/]"
    if not c:
        return 9, 0, [T(label), "", "", "", "", T(f"[{C_DIM}]nincs adat[/]")]
    px = (d.spot_prices if spot else d.prices).get(name + "USDC")
    cur = rsi_with(c["state"], px) if px else c["rsi"]
    side, s = c["side"], c["score"]
    band = BANDS.get(d.sid, {}).get(1 if spot else side)
    inband = bool(band and band[0] <= cur <= band[1])
    thr_use = d.lthr if spot else d.thr
    sw_ok = c.get("sw_ok", True)
    if opened_:
        st = f"[bold #04140b on {C_GREEN}] NYITVA [/]"
    elif not sw_ok:
        st = f"[{C_AMBER}]sideways[/]"
    elif c["rule"] is not None and c["rule"] >= thr_use:
        st = f"[bold {C_GREEN}]SIGNAL[/]"
    elif spot:
        st = f"[{C_GREEN}]VCP wait[/]" if side == 1 else f"[{C_MUTED}]no HTF[/]"
    elif c["rule"] is not None:
        st = f"[{C_AMBER}]low sc.[/]"
    elif d.sid not in BANDS:
        st = f"[{C_MUTED}]wait[/]"
    elif side != -1:
        st = f"[{C_MUTED}]nincs tr.[/]"
    elif inband:
        st = f"[{C_GREEN}]entry wait[/]"
    else:
        st = f"[{C_RED}]RSI magas[/]" if cur > band[1] else f"[{C_RED}]RSI lent[/]"
    if s is None:
        ch = f"[{C_DIM}]-[/] "
        sc = T(f"[{C_DIM}]-[/]")
    else:
        sc = Text(num(s, 2) + " ", style=Style(color="#ffffff", bold=True, bgcolor=heat_bg(s)))
        pc = c.get("pxpct")
        if pc is None:
            ch = f"[{C_DIM}]-[/] "
        elif abs(pc) < .005:
            ch = f"[{C_MUTED}]0,00%[/] "
        else:
            ch = f"[{C_GREEN if pc > 0 else C_RED}]{'+' if pc > 0 else '-'}{num(abs(pc), 2)}%[/] "
    col = C_GREEN if inband else C_RED if band else C_TEXT
    if spot:
        way = f" [{C_GREEN}]L[/]" if side == 1 else f" [{C_MUTED}]L?[/]"
    else:
        w = "L" if c["look"] == 1 else "S"
        way = f" [{C_GREEN if c['look'] == 1 else C_RED}]{w}[/]" if side else f" [{C_MUTED}]{w}?[/]"
    return (0 if opened_ else 1), -(s or 0), [T(label), T(way), sc, T(ch), T(f"[{col}]{num(cur, 1)}[/]"), T(st)]


def build(d):
    allp = d.pairs + [p for p in d.spot_pairs if p not in d.pairs]
    rows = sorted((row(p, d) for p in allp), key=lambda r: r[:2])
    good = sum(1 for p in allp if (d.coins.get(p, {}).get("score") or 0) >= d.thr)
    out = Layout()
    out.split_column(Layout(name="h", size=3), Layout(name="b", ratio=1), Layout(name="f", size=8 if d.ask else 5))
    badge = f"[bold {C_GREEN}]● RUNNING[/]" if d.ok else f"[bold {C_RED}]● BOT UNREACHABLE[/]"
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    slots = f"  |  Slots: [bold]{d.slots[0]} / {d.slots[1]}[/]" if d.slots[1] else ""
    dry = f"  |  [bold {C_AMBER}]DRY-RUN[/]" if DRY else ""
    adx_txt = ""
    if d.btc_adx is not None:
        adx_col = C_GREEN if d.btc_adx >= 20.0 else C_AMBER
        adx_lbl = f"BTC ADX {num(d.btc_adx, 1)}" + ("" if d.btc_adx >= 20.0 else " SIDEWAYS")
        adx_txt = f"  |  [{adx_col}]{adx_lbl}[/]"
    out["h"].update(Panel(T(f"[bold {C_ORANGE}]◆[/] [bold white]Scores (SHORT / \\[S] LONG)[/]  |  {badge}  |  {len(rows)} coin ({len(d.pairs)}S + {len(rows) - len(d.pairs)}L)  |  ≥[bold {C_GREEN}]{num(d.thr, 2)}[/]{adx_txt}{slots}{dry}  |  [{C_DIM}]{now}[/]"),
                          box=box.SQUARE, border_style=C_LINE, style=f"on {C_PANEL}"))
    # Three columns so that all 70 coins fit on the screen at once.
    out["b"].split_row(Layout(name="l"), Layout(name="m"), Layout(name="r"))
    per = (len(rows) + 2) // 3
    for key, part, title, bs in (("l", rows[:per], f"Top scores ({good} coins >= thr)", C_GREEN),
                                 ("m", rows[per:2 * per], "Middle scores", C_BLUE),
                                 ("r", rows[2 * per:], "Lower scores", C_ORANGE)):
        # Fixed-width text lines: the Rich table squeezed columns at this width.
        lines = [T(f"[bold {C_DIM}]    Coin    D  Score 1h%    RSI Status[/]")]
        for r in part:
            opened = "NYITVA" in getattr(r[2][5], "plain", "")
            ln = Text()
            for cell, w, right in zip(r[2], (12, 3, 6, 7, 5, 9), (False, False, True, True, False, False)):
                c = cell.copy() if isinstance(cell, Text) else Text(str(cell))
                c.truncate(w, overflow="crop")
                pad = w - c.cell_len
                if right:
                    ln.append(" " * pad)
                    ln.append_text(c)
                else:
                    ln.append_text(c)
                    ln.append(" " * pad)
            if opened:
                ln.stylize(Style(bgcolor=_mix(C_GREEN, C_PANEL, 0.12)))
            lines.append(ln)
        t = Text("\n").join(lines)
        out[key].update(Panel(t, title=f"[bold {bs}]{title.upper()}[/]", border_style=C_LINE, box=box.HORIZONTALS, padding=0, style=f"on {C_PANEL}"))
    txt = f"SHORT (futures): {d.sname} (≥{num(d.thr, 2)})  |  LONG (\\[S] spot): {d.lsname} (VCP+HTF)  |  Sideways block: BTC ADX<20 and coin ADX<25."
    if d.ask:
        out["f"].update(ask_panel(d))
    elif time.time() < d.msg_until:
        out["f"].update(Panel(T(d.msg), title=f"[{C_AMBER}]Manual entry[/]", border_style=C_AMBER, box=box.SQUARE, style=f"on {C_PANEL}"))
    else:
        out["f"].update(Panel(T(f"[{C_TEXT}]{txt}[/]\n[{C_DIM}]D = direction: [green]L[/] long, [red]S[/] short, ? unclear trend.  \\[S] = spot coin (long only).  Scores refresh hourly, RSI live (5s).[/]  [{C_DIM}]Manual entry: click a coin name to confirm. Spot \\[S] coins are long only.[/]"),
                              border_style=C_LINE, box=box.SQUARE, style=f"on {C_PANEL}"))
    return out


def ask_panel(d):
    name, c = d.ask.split("/")[0], d.coins.get(d.ask) or {}
    spot = d.ask in d.spot_pairs
    stake = max(d.spot_stake, d.stake) if spot else d.stake
    slots = d.spot_slots if spot else d.slots
    sl = 1.0 if d.sid == "v1_fixed_tp1" else min(max(1.3 * (c.get("atr") or 1.5), 1.0), 3.5)
    way = f"[bold {C_GREEN}]LONG[/]" if d.ask_side == "long" else f"[bold {C_RED}]SHORT[/]"
    why = "spot, long only" if spot else ("based on 4h trend" if c.get("side") else "unclear trend, model score")
    s = c.get("score")
    tag = f"[{C_ORANGE}]\\[S][/] " if spot else ""
    t = (f"[bold]Confirm manual entry: {tag}[cyan]{name}[/][/] {way}[bold]?[/]   Direction chosen by bot ({why}).\n"
         f"Size: ~ {num(stake, 0)} USDC   Stop: -{num(sl, 1)}% (kb. {num(stake * (sl + .1) / 100, 2)} USDC risk)   Score: {'-' if s is None else num(s, 2)} (bot opens >= {num(d.thr, 2)})   Free slots: {slots[1] - slots[0]}\n\n")
    left = max(0, 30 - int(time.time() - d.ask_at))
    b = [f"[bold #04140b on {C_GREEN}]{BUTTONS['START'].replace('[', chr(92) + '[')}[/]",
         f"[bold #e6e9ed on #343b45]{BUTTONS['MEGSE'].replace('[', chr(92) + '[')}[/]"]
    t += "        ".join(b) + f"        [{C_DIM}]Auto-cancel in: [bold {C_AMBER}]{left}s[/][/]"
    return Panel(T(t), title=f"[bold {C_AMBER}]MANUAL ENTRY (REAL FUNDS)[/]" if not DRY else f"[bold {C_AMBER}]DRY-RUN[/]",
                 border_style=C_AMBER, box=box.SQUARE, style=f"on #1a1f26", padding=(0, 2))


def hit(con, layout, x, y, d):
    """Coin name or button key under the 0-based cell, found in the picture that is on the screen."""
    lines = ["".join(g.text for g in ln) for ln in con.render_lines(layout, con.options.update(height=con.height))]
    for yy in (y, y - 1, y + 1):
        if 0 <= yy < len(lines):
            for k, b in BUTTONS.items():
                i = lines[yy].find(b)
                if i >= 0 and i <= x < i + len(b):
                    return k
    if 0 <= y < len(lines):
        # A click on a coin name (or its [S] prefix slot) starts the manual open.
        names = {q.split("/")[0] for q in d.pairs + d.spot_pairs}
        for m in re.finditer(r"(\[S\] )?([A-Z0-9]+)", lines[y]):
            if m.group(2) in names and m.start() - 1 <= x < m.end() + 1:
                return m.group(2)
    return None


def poll(d):
    while True:
        time.sleep(5)
        try:
            d.refresh()
        except Exception:
            pass


def run(d):
    fd, con = sys.stdin.fileno(), Console()
    old = termios.tcgetattr(fd)
    threading.Thread(target=poll, args=(d,), daemon=True).start()
    try:
        tty.setcbreak(fd)
        shown = build(d)
        with Live(shown, console=con, screen=True, auto_refresh=False) as live:
            live.refresh()
            os.write(1, b"\x1b[?1000h\x1b[?1006h")  # not sys.stdout: Live redirects it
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
                            d.click(hit(con, shown, int(m[2]) - 1, int(m[3]) - 1, d))
                            last = 0.0
                    buf = buf[end:]
                if d.ask and time.time() - d.ask_at > 30:
                    d.ask = None
                if time.time() - last >= 1:
                    try:
                        shown = build(d)
                        live.update(shown, refresh=True)
                    except Exception:
                        pass
                    last = time.time()
    finally:
        os.write(1, b"\x1b[?1006l\x1b[?1000l")
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def main():
    d = Data()
    d.refresh()
    if "--check" in sys.argv:
        n = m = 0
        for p in d.pairs:
            rs = [r for r in d.rows(p, 1000) if r.get("ft20_prob") is not None]
            for sd in (1, -1):
                q = [r for r in rs if (r["ema20_1h"] > r["ema50_1h"]) == (sd == 1)]
                if q:
                    e = np.abs(np.array(d.score(q, sd)) - [r["ft20_prob"] for r in q])
                    n, m = n + len(q), max(m, float(e.max()))
        print(f"checked {n} bot scores, max difference {m:.6f}")
        return
    if "--once" in sys.argv:
        con = Console(width=134, height=37, force_terminal=True, record=True, color_system="truecolor")
        con.print(build(d), height=37)
        if len(sys.argv) > 2:
            con.save_svg(sys.argv[2], title="Scores")
        return
    run(d)


if __name__ == "__main__":
    main()
