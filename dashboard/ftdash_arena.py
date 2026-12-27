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
FREQTRADE_DIR = os.environ.get("FREQTRADE_DIR", os.path.expanduser("~/freqtrade"))
STATE_DIR = os.environ.get("STATE_DIR", os.path.expanduser("~/.local/share/freqai-arena"))
def _active_config_path():
    mode_file = os.path.join(STATE_DIR, "trading_mode.json")
    mapping = {
        "local_demo": os.path.join(FREQTRADE_DIR, "user_data", "config_arena_local_demo.json"),
        "binance_demo": os.path.join(FREQTRADE_DIR, "user_data", "config_arena_futures.json"),
        "live": os.path.join(FREQTRADE_DIR, "user_data", "config_arena_live.json"),
    }
    try:
        import json as _json
        mode = _json.load(open(mode_file, encoding="utf-8")).get("mode")
        if mode in mapping and os.path.exists(mapping[mode]):
            return mapping[mode]
    except Exception:
        pass
    fallback = os.path.join(FREQTRADE_DIR, "user_data", "config_arena_futures.json")
    return next((p for p in (fallback, os.path.join(FREQTRADE_DIR, "user_data", "config_arena.json")) if os.path.exists(p)), fallback)

CFG_PATH = _active_config_path()


def load_api_creds():
    with open(CFG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    api = cfg.get("api_server", {})
    port = api.get("listen_port", 8082)
    user = api.get("username", os.environ.get("FREQUI_USER", ""))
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
            ["journalctl", "--user", "-u", "freqtrade-arena.service", "-n", str(n), "--no-pager", "-o", "short"],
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


def build_dashboard(base, auth):
    now_str = datetime.now(TZ).strftime("%Y.%m.%d %H:%M:%S (magyar ido)")
    show_cfg = api_get(base, auth, "show_config", {}) or {}
    bal = api_get(base, auth, "balance", {}) or {}
    prof = api_get(base, auth, "profit", {}) or {}
    open_trades = api_get(base, auth, "status", []) or []
    closed_resp = api_get(base, auth, "trades?limit=8", {}) or {}
    closed_trades = closed_resp.get("trades", []) if isinstance(closed_resp, dict) else []
    wl = api_get(base, auth, "whitelist", {}) or {}
    pairs = wl.get("whitelist", []) if isinstance(wl, dict) else []
    cpu_str, ram_str = get_sys_stats()

    state = show_cfg.get("state", "OFFLINE").upper()
    dry = show_cfg.get("dry_run", True)
    strat = show_cfg.get("strategy", "FreqaiExampleStrategy")
    mode_name = "Local demo" if dry else "Binance demo"
    try:
        import json as _json
        mode = _json.load(open(os.path.join(STATE_DIR, "trading_mode.json"), encoding="utf-8")).get("mode")
        mode_name = {"local_demo": "Local demo", "binance_demo": "Binance demo", "live": "LIVE"}.get(mode, mode_name)
    except Exception:
        pass
    if mode_name == "LIVE":
        mode_badge = "[bold red]LIVE[/bold red]"
    elif mode_name == "Local demo":
        mode_badge = "[bold yellow]Local demo[/bold yellow]"
    else:
        mode_badge = "[bold cyan]Binance demo[/bold cyan]"
    state_badge = "[bold green]RUNNING[/bold green]" if state == "RUNNING" else f"[bold red]{state}[/bold red]"

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="stats", size=6),
        Layout(name="body", ratio=1),
        Layout(name="logs", size=11),
    )
    layout["body"].split_row(
        Layout(name="open_trades", ratio=1),
        Layout(name="closed_trades", ratio=1),
    )

    # Header
    hdr = Text.from_markup(
        f" [bold cyan]FREQTRADE + FREQAI (ARENA)[/bold cyan]  |  {state_badge}  |  {mode_badge}  |  "
        f"Strategia: [bold]{strat}[/bold]  |  CPU: {cpu_str}  |  RAM: {ram_str}  |  {now_str}"
    )
    layout["header"].update(Panel(hdr, box=box.ROUNDED, style="cyan"))

    # Stats row
    stake = show_cfg.get("stake_currency", "USDC")
    total_bal = bal.get("total", 0.0)
    free_bal = 0.0
    for c in bal.get("currencies", []):
        if c.get("currency") == stake:
            free_bal = c.get("free", 0.0)
            break

    closed_pnl = prof.get("profit_closed_coin", 0.0)
    closed_pct = prof.get("profit_closed_percent", 0.0)
    all_pnl = prof.get("profit_all_coin", 0.0)
    all_pct = prof.get("profit_all_percent", 0.0)
    wins = prof.get("winning_trades", 0)
    losses = prof.get("losing_trades", 0)
    total_tr = wins + losses
    winrate = (wins / total_tr * 100.0) if total_tr > 0 else 0.0

    st = Table.grid(expand=True)
    st.add_column(ratio=1)
    st.add_column(ratio=1)
    st.add_column(ratio=1)
    st.add_column(ratio=1)
    st.add_row(
        Panel(
            f"[bold white]{total_bal:.2f} {stake}[/bold white]\n[dim]Szabad: {free_bal:.2f} {stake}[/dim]",
            title="Egyenleg",
            border_style="blue",
            box=box.ROUNDED,
        ),
        Panel(
            f"{fmt_usdc(all_pnl)} {stake} ({fmt_pct(all_pct)})\n[dim]Zart: {fmt_usdc(closed_pnl)} {stake} ({fmt_pct(closed_pct)})[/dim]",
            title="Osszes / Zart P&L",
            border_style="green" if (all_pnl or 0) >= 0 else "red",
            box=box.ROUNDED,
        ),
        Panel(
            f"[bold]{len(open_trades)}[/bold] nyitott  |  [green]{wins}W[/green] / [red]{losses}L[/red]\n[dim]Nyerési arány: {winrate:.1f}%[/dim]",
            title="Kotesek",
            border_style="magenta",
            box=box.ROUNDED,
        ),
        Panel(
            f"[bold]{len(pairs)} par[/bold] ({', '.join(p.split('/')[0] for p in pairs[:6])})\n[dim]FreqUI: http://<SERVER_IP>:8080[/dim]",
            title="Figyelt piacok (FreqAI)",
            border_style="cyan",
            box=box.ROUNDED,
        ),
    )
    layout["stats"].update(st)

    # Open trades table
    ot = Table(box=box.SIMPLE_HEAVY, expand=True)
    ot.add_column("Par", style="bold cyan")
    ot.add_column("Belepo", justify="right")
    ot.add_column("Most", justify="right")
    ot.add_column("P&L %", justify="right")
    ot.add_column(f"P&L {stake}", justify="right")
    ot.add_column("Menny.", justify="right")
    if open_trades:
        for tr in open_trades[:12]:
            ot.add_row(
                str(tr.get("pair", "")),
                f"{tr.get('open_rate', 0):.4g}",
                f"{tr.get('current_rate', 0):.4g}",
                fmt_pct(tr.get("profit_pct")),
                fmt_usdc(tr.get("profit_abs")),
                f"{tr.get('stake_amount', 0):.1f}",
            )
    else:
        ot.add_row("[dim]Nincs nyitott pozicio[/dim]", "", "", "", "", "")
    layout["open_trades"].update(Panel(ot, title=f"Nyitott poziciok ({len(open_trades)})", border_style="green", box=box.ROUNDED))

    # Closed trades table
    ct = Table(box=box.SIMPLE_HEAVY, expand=True)
    ct.add_column("Par", style="bold")
    ct.add_column("P&L %", justify="right")
    ct.add_column(f"P&L {stake}", justify="right")
    ct.add_column("Zaras oka")
    if closed_trades:
        for tr in reversed(closed_trades[-10:]):
            ct.add_row(
                str(tr.get("pair", "")),
                fmt_pct(tr.get("profit_pct")),
                fmt_usdc(tr.get("profit_abs")),
                str(tr.get("exit_reason", "-"))[:22],
            )
    else:
        ct.add_row("[dim]Meg nincs zart kotes[/dim]", "", "", "")
    layout["closed_trades"].update(Panel(ct, title="Legutobbi zart kotesek", border_style="yellow", box=box.ROUNDED))

    # Logs
    log_text = "\n".join(get_recent_logs(8))
    layout["logs"].update(Panel(log_text, title="Elo Freqtrade + FreqAI log (frissites: 3 mp | kilepes: Ctrl+C)", border_style="white", box=box.ROUNDED))

    return layout


def main():
    console = Console()
    base, auth = load_api_creds()
    if "--once" in sys.argv:
        console.print(build_dashboard(base, auth))
        return
    with Live(build_dashboard(base, auth), console=console, screen=True, refresh_per_second=1) as live:
        while True:
            time.sleep(3)
            live.update(build_dashboard(base, auth))


if __name__ == "__main__":
    main()
