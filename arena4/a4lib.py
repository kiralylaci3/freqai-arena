#!/usr/bin/env python3
"""Arena 4 (GB-108): Overnight Long-Only Strategy Research & Evaluation Library.
TEST ONLY — read-only with respect to live bots, configs, DB, and weekly Arena timers.
Portfolio: $350 start, max 2 open positions, 97% utilization (48.5%/slot), 1x leverage,
2% UTC daily loss limit (DLL), Binance exchange lot filters.
Costs: Futures 0.15% round-trip + exact historical funding; Spot 0.20% round-trip (0.10%/side), no funding.
"""
import json
import math
import pathlib
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HOME = pathlib.Path.home()
FT_ROOT = HOME / "freqtrade"
A4 = FT_ROOT / "arena4"
A3 = FT_ROOT / "arena3"
A2 = FT_ROOT / "arena2"
ARENA = FT_ROOT / "arena"
FT20_DIR = ARENA / "futures_top20"
GB97_DIR = ARENA / "gb97_350"
SP_DIR = A3 / "spot"

for p in (str(A4), str(A3), str(A2), str(GB97_DIR), str(FT20_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ft20_core as ft20
import gb97_lev as G

BUD_TZ = ZoneInfo("Europe/Budapest")
START = 350.0
MAX_OPEN = 2
UTIL = 0.97
DLL_PCT = 2.0
DAY = 86_400_000
HOUR = 3_600_000
MIN = 60_000
FUT_COST_RT = float(ft20.BASE_COST_RT_PCT)  # 0.15%
SPOT_COST_RT = 0.20                         # 0.10% per side

BL_DATA = json.loads((A3 / "blocks.json").read_text())
BLOCKS = BL_DATA["blocks"]
TEST_WINDOWS = BLOCKS[-16:]
P_START = int(TEST_WINDOWS[0][0])
P_END = int(TEST_WINDOWS[-1][1])
CHK_START = P_END - 90 * DAY
SEL_START = CHK_START - 330 * DAY
PERIODS = {
    "selection": (SEL_START, CHK_START),
    "check": (CHK_START, P_END),
}

EXITS_4 = ["be_trail", "atr_trail", "fixed_rr", "time_stop"]
STRATS_12 = [s for s, _ in ft20.STRATEGIES]
BASE_FEATURE_COLS = list(ft20.FEATURE_COLS)
EXTRA_LONG_FEATURES = [
    "btc_dema50_dist",
    "btc_adx14",
    "coin_adx14",
    "coin_1d_ema20_dist",
    "fund_last_bps",
]
ALL_LONG_FEATURES = BASE_FEATURE_COLS + EXTRA_LONG_FEATURES

_FILTERS_CACHE = None
_SPOT_1M_LOADED = False
_SPOT_SYMS = None


def now_bud() -> str:
    return datetime.now(BUD_TZ).strftime("%Y-%m-%d %H:%M:%S CET")


def bud(ms: int) -> str:
    return str(pd.to_datetime(int(ms), unit="ms", utc=True).tz_convert("Europe/Budapest"))[:16]


def log(*args, logfile=None):
    msg = f"[{now_bud()}] " + " ".join(str(a) for a in args)
    print(msg, flush=True)
    if logfile is not None:
        with open(logfile, "a") as f:
            f.write(msg + "\n")


def get_all_filters():
    """Load both Futures (39) and Spot (31) exchange lot filters without network dependency if offline."""
    global _FILTERS_CACHE
    if _FILTERS_CACHE is not None:
        return _FILTERS_CACHE
    flt = {k: dict(v) for k, v in ft20.DEFAULT_CRITICAL_EXCHANGE_FILTERS.items()}
    ex_fut = FT20_DIR / "data" / "exchange_filters.json"
    if ex_fut.exists():
        for k, v in json.loads(ex_fut.read_text()).items():
            flt.setdefault(k, v)
    ex_sp = SP_DIR / "exchangeInfo_spot.json"
    sp_pairs_p = SP_DIR / "spot_pairs_31.json"
    if ex_sp.exists() and sp_pairs_p.exists():
        sp_meta = json.loads(sp_pairs_p.read_text())
        if isinstance(sp_meta, dict) and "pairs" in sp_meta:
            sp_set = {p["symbol"] if isinstance(p, dict) else p for p in sp_meta["pairs"]}
        elif isinstance(sp_meta, list):
            sp_set = {p["symbol"] if isinstance(p, dict) else p for p in sp_meta}
        else:
            sp_set = set()
        info = json.loads(ex_sp.read_text())
        for s in info.get("symbols", []):
            sym = s.get("symbol")
            if not sp_set or sym in sp_set:
                fl = {f["filterType"]: f for f in s.get("filters", [])}
                mn = fl.get("NOTIONAL", {}).get("minNotional", fl.get("MIN_NOTIONAL", {}).get("minNotional", 5.0))
                lot = fl.get("LOT_SIZE", {})
                flt.setdefault(sym, {
                    "stepSize": float(lot.get("stepSize", 0.0)),
                    "minQty": float(lot.get("minQty", 0.0)),
                    "minNotional": float(mn),
                })
    _FILTERS_CACHE = flt
    return flt


def load_spot_1m_into_G():
    """Register spot 1m arrays into gb97_lev.K1M for mark-to-market DLL calculation."""
    global _SPOT_1M_LOADED, _SPOT_SYMS
    if _SPOT_1M_LOADED:
        return _SPOT_SYMS
    z = np.load(SP_DIR / "spot_1m_arrays.npz")
    syms = sorted({k.split("|")[0] for k in z.files})
    for s in syms:
        G.K1M[s] = (
            z[f"{s}|ct"].astype(np.int64),
            z[f"{s}|h"].astype(float),
            z[f"{s}|l"].astype(float),
            z[f"{s}|c"].astype(float),
        )
        G.FUND[s] = (np.zeros(0, dtype=np.int64), np.zeros(0))
        G.BRACKETS[s] = dict(brackets=[[0, 1e12, 0.0, 0, 1]], notional_cap_3x=1e12, maxlev=1)
    _SPOT_SYMS = set(syms)
    _SPOT_1M_LOADED = True
    return _SPOT_SYMS


def eval_1m_long_4modes(c1, h1, l1, ct1, ft, fr, idx1: int, sl_pct: float, cost_rt_pct: float):
    """Conservative 1m bar-by-bar simulation for LONG (direction=+1) across 4 exit modes:
      1. be_trail : Live Mode B (-1.3x ATR init; +1.5x -> BE +0.25%; +2.6x -> trail max(+1.8x, peak - 1.2x); 72h max)
      2. atr_trail: Chandelier ATR trail (-1.5x ATR init; once peak >= 1.0x ATR, trail peak - 1.8x ATR; 96h max)
      3. fixed_rr : Fixed 1:2.5 R:R (-sl_pct SL, +2.5*sl_pct TP; 72h max)
      4. time_stop: Tight 24h time stop (-sl_pct init; +1.2x -> BE +0.20%; +2.6x TP; 24h max)
    Always checks SL before TP/trail on every 1m bar (conservative). Includes exact funding if ft/fr non-empty.
    """
    n1 = len(c1)
    max_96 = min(96 * 60, n1 - 1 - idx1)
    if max_96 < 60:
        return None
    max_72 = min(72 * 60, max_96)
    max_24 = min(24 * 60, max_96)

    entry_px = float(c1[idx1])
    entry_ct = int(ct1[idx1])
    atr_eff = sl_pct / ft20.SL_ATR_MULT

    sl_h = h1[idx1 + 1 : idx1 + max_96 + 1]
    sl_l = l1[idx1 + 1 : idx1 + max_96 + 1]
    fav_arr = (sl_h / entry_px - 1.0) * 100.0
    adv_arr = (sl_l / entry_px - 1.0) * 100.0
    fav_list = fav_arr.tolist()
    adv_list = adv_arr.tolist()

    end_72 = (float(c1[idx1 + max_72]) / entry_px - 1.0) * 100.0
    end_96 = (float(c1[idx1 + max_96]) / entry_px - 1.0) * 100.0
    end_24 = (float(c1[idx1 + max_24]) / entry_px - 1.0) * 100.0

    # 1. be_trail (72h)
    sl_b = -sl_pct
    peak_b = 0.0
    be_trig, tr_trig, tr_lock, tr_dist = 1.5 * atr_eff, 2.6 * atr_eff, 1.8 * atr_eff, 1.2 * atr_eff
    ex_b, gr_b = max_72, end_72
    for step in range(max_72):
        if adv_list[step] <= sl_b:
            ex_b, gr_b = step + 1, sl_b
            break
        fh = fav_list[step]
        if fh > peak_b:
            peak_b = fh
            if peak_b >= be_trig and 0.25 > sl_b:
                sl_b = 0.25
            if peak_b >= tr_trig:
                cand = peak_b - tr_dist
                if tr_lock > cand:
                    cand = tr_lock
                if cand > sl_b:
                    sl_b = cand

    # 2. atr_trail (96h)
    sl_at = -min(max(1.5 * atr_eff, 1.0), 4.0)
    peak_at = 0.0
    at_trig = 1.0 * atr_eff
    at_dist = 1.8 * atr_eff
    ex_at, gr_at = max_96, end_96
    for step in range(max_96):
        if adv_list[step] <= sl_at:
            ex_at, gr_at = step + 1, sl_at
            break
        fh = fav_list[step]
        if fh > peak_at:
            peak_at = fh
            if peak_at >= at_trig:
                cand = peak_at - at_dist
                if cand > sl_at:
                    sl_at = cand

    # 3. fixed_rr (1:2.5 R:R, 72h)
    neg_sl = -sl_pct
    tp_rr = 2.5 * sl_pct
    adv72 = adv_arr[:max_72]
    fav72 = fav_arr[:max_72]
    sl_hits = np.flatnonzero(adv72 <= neg_sl)
    tp_hits = np.flatnonzero(fav72 >= tp_rr)
    f_sl = int(sl_hits[0]) if len(sl_hits) else max_72
    f_tp = int(tp_hits[0]) if len(tp_hits) else max_72
    if f_sl <= f_tp and f_sl < max_72:
        ex_rr, gr_rr = f_sl + 1, neg_sl
    elif f_tp < f_sl and f_tp < max_72:
        ex_rr, gr_rr = f_tp + 1, tp_rr
    else:
        ex_rr, gr_rr = max_72, end_72

    # 4. time_stop (24h hard cap, BE at +1.2x ATR, TP at +2.6x ATR)
    sl_ts = -sl_pct
    tp_ts = 2.6 * atr_eff
    ts_be = 1.2 * atr_eff
    ex_ts, gr_ts = max_24, end_24
    for step in range(max_24):
        if adv_list[step] <= sl_ts:
            ex_ts, gr_ts = step + 1, sl_ts
            break
        fh = fav_list[step]
        if fh >= tp_ts:
            ex_ts, gr_ts = step + 1, tp_ts
            break
        if fh >= ts_be and 0.20 > sl_ts:
            sl_ts = 0.20

    has_fund = len(ft) > 0

    def fund_pnl(exit_ms: int) -> float:
        if not has_fund:
            return 0.0
        i0 = int(np.searchsorted(ft, entry_ct, side="right"))
        i1 = int(np.searchsorted(ft, exit_ms, side="right"))
        if i1 <= i0:
            return 0.0
        return float(-1.0 * fr[i0:i1].sum() * 100.0)

    out = {}
    for name, ex_step, gr in (
        ("be_trail", ex_b, gr_b),
        ("atr_trail", ex_at, gr_at),
        ("fixed_rr", ex_rr, gr_rr),
        ("time_stop", ex_ts, gr_ts),
    ):
        ex_ms = int(ct1[idx1 + ex_step])
        fu = fund_pnl(ex_ms)
        out[name] = (ex_ms, float(gr), fu, float(gr - cost_rt_pct + fu))
    return out


class PortfolioSim:
    """Portfolio simulator: $350, max 2, 97% util (48.5%/slot), 1x, optional 2% UTC DLL.
    Supports futures + spot mixed portfolios (respecting priority if 'prio' column exists).
    """
    def __init__(self, df: pd.DataFrame, filters=None, spot_syms=None):
        if filters is None:
            filters = get_all_filters()
        sort_cols = ["entry_time_ms", "prio", "symbol"] if "prio" in df.columns else ["entry_time_ms", "symbol"]
        sdf = df.sort_values(sort_cols).reset_index(drop=True)
        self.df = sdf
        self.n = len(sdf)
        self.sym = sdf["symbol"].astype(str).values
        self.tin = sdf["entry_time_ms"].values.astype(np.int64)
        self.tex = sdf["exit_time_ms"].values.astype(np.int64)
        self.ret = sdf["net"].values.astype(float)
        self.px = sdf["entry_px"].values.astype(float)
        self.dir = sdf["direction"].values.astype(int)
        self.spot_syms = spot_syms or set()
        fl = [G.sym_filters(filters, s) for s in self.sym]
        self.step = np.array([f[0] for f in fl], dtype=float)
        self.minq = np.array([f[1] for f in fl], dtype=float)
        self.minn = np.array([f[2] for f in fl], dtype=float)

    def _upnl(self, pos, t: int) -> float:
        u = 0.0
        for (x, s, pnl, d, q, px0, N) in pos:
            ct, hi, lo, cl = G.k1m(s)
            j = int(np.searchsorted(ct, t, side="right")) - 1
            j = max(j, 0)
            cside = 0.0010 if s in self.spot_syms else G.COST_SIDE
            u += d * (cl[j] - px0) * q - N * cside
        return u

    def run(self, start: float = START, dll: float | None = DLL_PCT, tz_off: int = 0):
        eq = float(start)
        peak = eq
        dd = 0.0
        active = []
        taken = []
        skipped = 0
        consec = {}
        cd = {}
        blocked_days = set()
        cur_day = None
        day_ref = None
        n_blocked = 0
        for i in range(self.n):
            t = int(self.tin[i])
            if active:
                closing = sorted([a for a in active if a[0] <= t])
                if closing:
                    active = [a for a in active if a[0] > t]
                    for a in closing:
                        eq += a[2]
                        if eq > peak:
                            peak = eq
                        d_cur = (peak - eq) / peak * 100.0
                        if d_cur > dd:
                            dd = d_cur
            if dll is not None:
                day = (t + tz_off) // DAY
                if day != cur_day:
                    cur_day = day
                    day_ref = eq + self._upnl(active, t)
                if day in blocked_days:
                    n_blocked += 1
                    continue
                mtm = eq + self._upnl(active, t)
                if mtm <= day_ref * (1.0 - dll / 100.0):
                    blocked_days.add(day)
                    n_blocked += 1
                    continue
            s = self.sym[i]
            if len(active) >= MAX_OPEN or any(a[1] == s for a in active):
                continue
            target = eq * (UTIL / MAX_OPEN)
            p = self.px[i]
            step = self.step[i]
            mq = self.minq[i]
            mn = self.minn[i]
            if t < cd.get(s, 0):
                q = math.floor(target / p / step + 1e-12) * step if (step > 0 and p > 0) else (target / p if p > 0 else 0.0)
                if q < mq or q * p < mn:
                    continue
            rej = False
            if target < mn or p <= 0:
                rej = True
            else:
                raw = target / p
                q = math.floor(raw / step + 1e-12) * step if step > 0 else raw
                if q < mq or q * p < mn:
                    rej = True
            if rej:
                skipped += 1
                consec[s] = consec.get(s, 0) + 1
                if consec[s] >= 2:
                    cd[s] = t + DAY
                continue
            consec[s] = 0
            cd.pop(s, None)
            notional = q * p
            pnl = notional * self.ret[i] / 100.0
            active.append((int(self.tex[i]), s, pnl, int(self.dir[i]), q, p, notional))
            taken.append((i, pnl, notional, q))
        for a in sorted(active):
            eq += a[2]
            if eq > peak:
                peak = eq
            d_cur = (peak - eq) / peak * 100.0
            if d_cur > dd:
                dd = d_cur
        return dict(end=eq, dd=dd, taken=taken, skipped=skipped, blocked_days=len(blocked_days), blocked_signals=n_blocked)


def sim_metrics(df: pd.DataFrame, dll=DLL_PCT, spot_syms=None):
    if df is None or len(df) == 0:
        return dict(trades=0, net_pct=0.0, end=START, dd=0.0, pf=0.0, win_rate=0.0,
                    avg_net=0.0, long=0, short=0, blocked_days=0, taken=[])
    sm = PortfolioSim(df, spot_syms=spot_syms)
    r = sm.run(start=START, dll=dll, tz_off=0)
    if not r["taken"]:
        return dict(trades=0, net_pct=0.0, end=START, dd=0.0, pf=0.0, win_rate=0.0,
                    avg_net=0.0, long=0, short=0, blocked_days=r["blocked_days"], taken=[])
    idxs = [t[0] for t in r["taken"]]
    pn = np.array([t[1] for t in r["taken"]], dtype=float)
    rets = sm.ret[idxs]
    dirs = sm.dir[idxs]
    gw = float(pn[pn > 0].sum())
    gl = float(-pn[pn < 0].sum())
    pf = gw / gl if gl > 1e-12 else (10.0 if gw > 0 else 0.0)
    return dict(
        trades=len(pn),
        net_pct=round((r["end"] / START - 1.0) * 100.0, 2),
        end=round(r["end"], 2),
        dd=round(r["dd"], 2),
        pf=round(pf, 3),
        win_rate=round(float((pn > 0).mean() * 100.0), 1),
        avg_net=round(float(rets.mean()), 4),
        long=int((dirs == 1).sum()),
        short=int((dirs == -1).sum()),
        blocked_days=int(r["blocked_days"]),
        taken=r["taken"],
        sim=sm,
    )


def period_eval(df: pd.DataFrame, a: int, b: int, dll=DLL_PCT, spot_syms=None):
    days = max((b - a) / DAY, 1.0)
    if df is None or len(df) == 0:
        sub = df
    else:
        sub = df[(df.entry_time_ms >= a) & (df.entry_time_ms < b)]
    m = sim_metrics(sub, dll=dll, spot_syms=spot_syms)
    return dict(
        net_pct=m["net_pct"],
        end=m["end"],
        dd=m["dd"],
        pf=m["pf"],
        win_rate=m["win_rate"],
        avg_net=m["avg_net"],
        trades=m["trades"],
        trades_per_day=round(m["trades"] / days, 3),
        long=m["long"],
        short=m["short"],
        blocked_days=m["blocked_days"],
    )


def evaluate_16w(df: pd.DataFrame, dll=DLL_PCT, spot_syms=None):
    """Evaluate across all 16 OOS 30d windows (both restart-chained and continuous)."""
    per = []
    chain = START
    pos_w = 0
    total_trades = 0
    worst_dd = 0.0
    for wi, (ws, we) in enumerate(TEST_WINDOWS):
        sub = df[(df.entry_time_ms >= ws) & (df.entry_time_ms < we)] if (df is not None and len(df)) else df
        m = sim_metrics(sub, dll=dll, spot_syms=spot_syms)
        per.append(dict(w=wi, net_pct=m["net_pct"], dd=m["dd"], trades=m["trades"], pf=m["pf"]))
        chain *= (1.0 + m["net_pct"] / 100.0)
        if m["net_pct"] > 0:
            pos_w += 1
        total_trades += m["trades"]
        worst_dd = max(worst_dd, m["dd"])
    in16 = df[(df.entry_time_ms >= P_START) & (df.entry_time_ms < P_END)] if (df is not None and len(df)) else df
    mc = sim_metrics(in16, dll=dll, spot_syms=spot_syms)
    days16 = (P_END - P_START) / DAY
    return dict(
        restart_net_pct=round((chain / START - 1.0) * 100.0, 2),
        continuous_net_pct=mc["net_pct"],
        worst_w_dd=round(worst_dd, 2),
        overall_dd=mc["dd"],
        pos_windows=pos_w,
        total_windows=len(TEST_WINDOWS),
        trades_16w=mc["trades"],
        trades_per_day=round(mc["trades"] / days16, 3),
        pf=mc["pf"],
        win_rate=mc["win_rate"],
        avg_net=mc["avg_net"],
        per_window=per,
    )


def arena_verdict(ch_sel: dict, ch_chk: dict, base_sel: dict, base_chk: dict, min_sel=30, min_chk=15):
    reasons = []
    if ch_sel["trades"] < min_sel:
        reasons.append(f"selection_trades<{min_sel} ({ch_sel['trades']})")
    if ch_chk["trades"] < min_chk:
        reasons.append(f"check_trades<{min_chk} ({ch_chk['trades']})")
    if ch_sel["net_pct"] <= base_sel["net_pct"]:
        reasons.append(f"selection_net_not_higher ({ch_sel['net_pct']} <= {base_sel['net_pct']})")
    if ch_chk["net_pct"] <= base_chk["net_pct"]:
        reasons.append(f"check_net_not_higher ({ch_chk['net_pct']} <= {base_chk['net_pct']})")
    if ch_sel["dd"] > base_sel["dd"]:
        reasons.append(f"selection_dd_worse ({ch_sel['dd']} > {base_sel['dd']})")
    chk_dd_cap = base_chk["dd"] if base_chk["trades"] > 0 else max(base_sel["dd"], 8.0)
    if ch_chk["dd"] > chk_dd_cap:
        reasons.append(f"check_dd_worse ({ch_chk['dd']} > {chk_dd_cap})")
    return dict(passes=len(reasons) == 0, reasons=reasons or ["passes_both_periods_no_larger_dd"])


def val_score(m: dict) -> float:
    if m["trades"] < 15:
        return -999.0
    dd = max(m["dd"], 8.0)
    if m["net_pct"] > 0:
        return float(m["net_pct"] * min(m["pf"], 3.0) / dd)
    return float(m["net_pct"] / dd)


def sig_vs_random(sub: pd.DataFrame, rand_by_sym: dict, nboot: int = 1000, seed: int = 42):
    """Weekly block-bootstrap significance test vs random long entries matched by (symbol, 30d window)."""
    n = len(sub)
    if n < 5:
        return dict(n=n, obs=None, null_mean=None, p=1.0)
    rng = np.random.default_rng(seed)
    draws = np.empty((nboot, n), dtype=float)
    syms = sub["symbol"].astype(str).values
    tin = sub["entry_time_ms"].values.astype(np.int64)
    obs_net = sub["net"].values.astype(float)

    def win_bounds(t):
        for s, e in BLOCKS:
            if s <= t < e:
                return (s, e)
        return (BLOCKS[0][0], BLOCKS[-1][1])

    groups = {}
    for i in range(n):
        groups.setdefault((syms[i], win_bounds(tin[i])), []).append(i)
    for (sym, (ws, we)), idxs in groups.items():
        pair = rand_by_sym.get(sym)
        if pair is None:
            draws[:, idxs] = 0.0
            continue
        pt, pn = pair
        a = int(np.searchsorted(pt, ws, side="left"))
        b = int(np.searchsorted(pt, we, side="left"))
        if b <= a:
            draws[:, idxs] = 0.0
            continue
        rr = rng.integers(a, b, size=(nboot, len(idxs)))
        draws[:, idxs] = pn[rr]

    wk = (tin // (7 * DAY)).astype(np.int64)
    uw = np.unique(wk)
    wk_idx = {w: np.flatnonzero(wk == w) for w in uw}
    so = np.empty(nboot, dtype=float)
    sn = np.empty(nboot, dtype=float)
    for b_ in range(nboot):
        pick = rng.choice(uw, size=len(uw), replace=True)
        ii = np.concatenate([wk_idx[w] for w in pick])
        so[b_] = obs_net[ii].mean()
        sn[b_] = draws[b_, ii].mean()
    p = float((1 + np.sum(sn >= so)) / (nboot + 1))
    return dict(n=int(n), obs=round(float(obs_net.mean()), 4), null_mean=round(float(draws.mean()), 4), p=round(p, 4))


def mc_eval_fast(df: pd.DataFrame, nmc: int = 400, seed: int = 7):
    """Trade-order shuffle + weekly block bootstrap Monte Carlo (portfolio 350/max2/97%/1x)."""
    if df is None or len(df) < 10:
        return dict(p5=None, dd95=None, median=None, prob_loss=None)
    sdf = df.sort_values(["entry_time_ms", "symbol"]).reset_index(drop=True)
    ret = sdf["net"].values.astype(float)
    tin = sdf["entry_time_ms"].values.astype(np.int64)
    n = len(ret)
    wk = (tin // (7 * DAY)).astype(np.int64)
    uw = np.unique(wk)
    wk_idx = {w: np.flatnonzero(wk == w) for w in uw}
    rng = np.random.default_rng(seed)

    def sim_returns(r_seq):
        eq = START
        peak = START
        dd = 0.0
        for r in r_seq:
            eq += eq * 0.485 * (r / 100.0)
            if eq > peak:
                peak = eq
            d = (peak - eq) / peak * 100.0
            if d > dd:
                dd = d
        return (eq / START - 1.0) * 100.0, dd

    rets = np.empty(nmc, dtype=float)
    dds = np.empty(nmc, dtype=float)
    half = nmc // 2
    for b in range(half):
        pick = rng.choice(uw, size=len(uw), replace=True)
        ii = np.concatenate([wk_idx[w] for w in pick])
        rets[b], dds[b] = sim_returns(ret[ii])
    for b in range(half, nmc):
        perm = rng.permutation(n)
        rets[b], dds[b] = sim_returns(ret[perm])
    return dict(
        p5=round(float(np.percentile(rets, 5)), 2),
        dd95=round(float(np.percentile(dds, 95)), 2),
        median=round(float(np.median(rets)), 2),
        prob_loss=round(float((rets < 0).mean() * 100.0), 1),
    )
