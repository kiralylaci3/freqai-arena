#!/usr/bin/env python3
"""Play a sound when the active bot opens or closes a position. Read-only watcher."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

FREQTRADE_DIR = Path(os.environ.get("FREQTRADE_DIR", str(Path.home() / "freqtrade")))
STATE_DIR = Path(os.environ.get("STATE_DIR", str(Path.home() / ".local/share/freqai-arena")))
WORK_DIR = Path(os.environ.get("TRADE_SOUND_DIR", str(FREQTRADE_DIR / "trade_sound")))
VOLUME = os.environ.get("TRADE_SOUND_VOLUME", "20%")
NOTES = {"open": [(660, 0.16), (880, 0.16), (1175, 0.34)], "close": [(1047, 0.2), (784, 0.2), (523, 0.42)]}
DB_NAMES = {
    "local_demo": "tradesv3.arena_local_demo.sqlite",
    "binance_demo": "tradesv3.arena_binance_demo.sqlite",
    "live": "tradesv3.arena_live.sqlite",
}

os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


def log(*args) -> None:
    print(*args, flush=True)


def active_db() -> Path:
    mode = "local_demo"
    mode_file = STATE_DIR / "trading_mode.json"
    try:
        mode = json.loads(mode_file.read_text(encoding="utf-8")).get("mode") or mode
    except Exception:
        pass
    name = DB_NAMES.get(mode, DB_NAMES["local_demo"])
    return FREQTRADE_DIR / "user_data" / name


def make() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    for name, seq in NOTES.items():
        samples = []
        for freq, dur in seq * 2:
            n = int(44100 * dur)
            samples += [
                0.8 * min(1, i / 300, (n - i) / 2500)
                * (math.sin(2 * math.pi * freq * i / 44100) + 0.25 * math.sin(4 * math.pi * freq * i / 44100))
                / 1.25
                for i in range(n)
            ]
        with wave.open(str(WORK_DIR / f"{name}.wav"), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(44100)
            wav.writeframes(b"".join(struct.pack("<h", int(x * 32000)) for x in samples))


def play(name: str) -> bool:
    try:
        commands = [
            ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"],
            ["pactl", "set-sink-volume", "@DEFAULT_SINK@", VOLUME],
            ["paplay", str(WORK_DIR / f"{name}.wav")],
        ]
        for cmd in commands:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if result.returncode:
                log("sound error", cmd[0], result.stderr.strip())
                return False
        return True
    except Exception as exc:
        log("sound error", exc)
        return False


def read() -> dict[str, tuple[str, str]]:
    db = active_db()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        rows = con.execute(
            "select id,is_open,pair from trades t where exists("
            "select 1 from orders o where o.ft_trade_id=t.id and o.ft_order_side="
            "case when t.is_short then 'sell' else 'buy' end and o.filled>0)"
        )
        return {str(i): ("open" if opened else "closed", pair) for i, opened, pair in rows}
    finally:
        con.close()


def events(old: dict, new: dict) -> list[tuple[str, str]]:
    out = []
    for trade_id, (status, pair) in new.items():
        was = old.get(trade_id)
        if was is None:
            out.append(("open", pair))
        if status == "closed" and was != "closed":
            out.append(("close", pair))
    return out


def main() -> int:
    make()
    state_path = WORK_DIR / "state.json"
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        for name in ("open", "close"):
            log(name, play(name))
            time.sleep(1.2)
        return 0
    try:
        current = read()
    except Exception:
        current = {}
    stored = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
        trade_id: status for trade_id, (status, _) in current.items()
    }
    log("watching", len(stored), "known trades, volume", VOLUME)
    while True:
        try:
            new = read()
            ev = events(stored, new)
            cur = {trade_id: status for trade_id, (status, _) in new.items()}
            if cur != stored or not state_path.exists():
                tmp = state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(cur), encoding="utf-8")
                os.replace(tmp, state_path)
                stored = cur
            for kind, pair in ev:
                log(kind, pair, "played" if play(kind) else "FAILED")
        except Exception as exc:
            log("read error", exc)
        time.sleep(2)


if __name__ == "__main__":
    raise SystemExit(main())
