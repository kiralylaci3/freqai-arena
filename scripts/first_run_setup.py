#!/usr/bin/env python3
"""
Ask first-run trading-mode questions, validate keys with read-only calls,
and write local secrets/configs. Never prints secrets. Never places orders.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import trading_mode as tm  # noqa: E402
import validate_exchange_keys as vk  # noqa: E402

FREQTRADE_DIR = Path(os.environ.get("FREQTRADE_DIR", str(Path.home() / "freqtrade")))
SECRETS_DIR = Path(os.environ.get("SECRETS_DIR", str(Path.home() / ".config/freqai-secrets")))
STATE_DIR = Path(os.environ.get("STATE_DIR", str(Path.home() / ".local/share/freqai-arena")))


def screen(msg: str) -> None:
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            tty.write(msg + "\n")
            tty.flush()
            return
    except Exception:
        pass
    print(msg, flush=True)


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        with open("/dev/tty", "r+", encoding="utf-8") as tty:
            tty.write(prompt + suffix + ": ")
            tty.flush()
            line = tty.readline()
    except Exception:
        line = input(prompt + suffix + ": ")
    ans = (line or "").strip()
    if not ans and default is not None:
        return default
    return ans


def ask_hidden(prompt: str) -> str:
    import getpass
    try:
        return getpass.getpass(prompt + ": ")
    except Exception:
        return ""


def write_secret(path: Path, key: str, secret: str, live: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    lines = [
        f"FREQTRADE__EXCHANGE__KEY={key}",
        f"FREQTRADE__EXCHANGE__SECRET={secret}",
    ]
    if live:
        lines = [
            f"BINANCE_API_KEY={key}",
            f"BINANCE_API_SECRET={secret}",
            *lines,
        ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def read_secret(path: Path) -> tuple[str, str]:
    if not path.exists():
        return "", ""
    vals = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    return (
        vals.get("FREQTRADE__EXCHANGE__KEY") or vals.get("BINANCE_API_KEY") or "",
        vals.get("FREQTRADE__EXCHANGE__SECRET") or vals.get("BINANCE_API_SECRET") or "",
    )


def prompt_keys(mode: str) -> tuple[str, str]:
    while True:
        label = "Binance demo" if mode == "binance_demo" else "LIVE"
        screen(f"Enter your {label} API key and secret. Input is hidden.")
        key = ask_hidden(f"{label} API Key")
        secret = ask_hidden(f"{label} API Secret")
        result = vk.validate_keys(mode, key, secret)
        if result.get("ok"):
            if mode == "live":
                screen(result.get("account_mode_message") or (
                    "Credits Trading Mode detected." if result.get("credit_mode")
                    else "Single-asset futures account detected. Isolated margin will be used."
                ))
                plan = vk.plan_live_pairs(
                    float(result.get("futures_usdc") or 0.0),
                    "live",
                    credit_mode=bool(result.get("credit_mode")),
                )
                screen(plan["message"])
                if plan.get("excluded"):
                    screen(
                        "Pairs that may not meet the minimum order value at the current slot size "
                        "(they stay on the whitelist; BTC order size is not increased): "
                        + ", ".join(plan["excluded"])
                    )
                if not plan.get("ok"):
                    screen("[FAIL] " + plan["message"])
                    screen("The API key was accepted. Add funds to the Futures wallet, then start again. The key will not be requested again unless validation fails.")
                    raise SystemExit(2)
                result["live_plan"] = plan
            screen("[OK]   " + result["message"])
            prompt_keys.last_result = result  # type: ignore[attr-defined]
            return key, secret
        screen("[FAIL] " + result.get("message", "Key validation failed."))
        if result.get("reason") == "ip_restricted" and result.get("public_ip"):
            screen(f"Public IP to whitelist (shown on screen only): {result['public_ip']}")
        screen("Please re-enter the key and secret.")


def choose_mode_interactive() -> dict:
    while True:
        screen("")
        screen("Trade on a demo account?")
        screen("  1) yes  (default)")
        screen("  2) no   — LIVE trading with real money")
        demo = ask("Enter yes or no", "yes").lower()
        if demo in ("y", "yes", "1", ""):
            screen("Local demo or Binance demo?")
            screen("  1) Local demo  — Freqtrade dry-run, simulated wallet, no API keys (default)")
            screen("  2) Binance demo — Binance demo API keys")
            kind = ask("Enter 1 or 2", "1").lower()
            if kind in ("2", "binance", "binance demo"):
                key, secret = prompt_keys("binance_demo")
                return {"mode": "binance_demo", "key": key, "secret": secret, "dry_run_wallet": 5000.0}
            wallet_s = ask("Simulated balance in USDC", "5000")
            try:
                wallet = float(wallet_s)
            except ValueError:
                wallet = 5000.0
            if wallet <= 0:
                wallet = 5000.0
            return {"mode": "local_demo", "key": "", "secret": "", "dry_run_wallet": wallet}
        if demo in ("n", "no", "2"):
            screen("")
            screen("WARNING: LIVE trading uses real money. Losses can be permanent.")
            screen("There is no real-money track record yet. This is not financial advice.")
            typed = ask("Type LIVE to continue, or anything else to go back")
            if typed != "LIVE":
                screen("LIVE was not typed exactly. Returning to the mode question.")
                continue
            key, secret = prompt_keys("live")
            last = getattr(prompt_keys, "last_result", {}) or {}
            plan = last.get("live_plan") or {}
            return {
                "mode": "live",
                "key": key,
                "secret": secret,
                "dry_run_wallet": 5000.0,
                "live_plan": plan,
                "credit_mode": bool(last.get("credit_mode")),
            }
        screen("Please answer yes or no.")


def confirm_old_server(mode: str, non_interactive: bool, already: bool) -> bool:
    if mode == "local_demo":
        return True
    if already:
        return True
    if non_interactive:
        return False
    screen("SAFETY CHECK: Two live bots must NEVER run on the same exchange account at the same time.")
    ans = ask("Type YES to confirm the old server is turned off (or press Enter to leave the bot stopped)")
    return ans == "YES"


def ask_sound(non_interactive: bool, already: bool | None, flag: bool) -> bool:
    if flag:
        return True
    if already is True:
        return True
    if non_interactive:
        return bool(already)
    screen("Optional: play a short sound at 20% volume when a position opens or closes?")
    ans = ask("Enable open/close sounds? yes or no", "no").lower()
    return ans in ("y", "yes", "1")


def apply_mode(choice: dict) -> None:
    mode = choice["mode"]
    wallet = float(choice.get("dry_run_wallet") or 5000.0)
    pairs = None
    slots = 4
    credit_mode = bool(choice.get("credit_mode")) and mode == "live"
    if mode == "live":
        plan = choice.get("live_plan") or {}
        if plan.get("pairs"):
            pairs = plan["pairs"]
        slots = int(plan.get("max_open_trades") or 4)
        write_secret(SECRETS_DIR / "binance_live.env", choice["key"], choice["secret"], live=True)
    elif mode == "binance_demo":
        write_secret(SECRETS_DIR / "binance_demo.env", choice["key"], choice["secret"], live=False)
    tm.write_mode_config(mode, wallet, pairs or tm.ARENA_PAIRS, slots, credit_mode=credit_mode)
    data = tm.load_mode()
    data.update({
        "mode": mode,
        "dry_run_wallet": wallet,
        "confirm_old_off": bool(choice.get("confirm_old_off")),
        "credit_mode": credit_mode,
        "sound_enabled": bool(choice.get("sound_enabled")),
    })
    if mode == "live" and choice.get("live_plan"):
        data["live_plan"] = {
            "max_open_trades": choice["live_plan"].get("max_open_trades"),
            "pairs": choice["live_plan"].get("pairs"),
        }
    tm.save_mode(data)
    tm.apply_bnfcr_balance_fix(credit_mode)


def refresh_existing_mode(existing: dict) -> None:
    """Upgrade an already chosen mode to the 39-coin whitelist and detected live margin settings."""
    mode = existing.get("mode")
    if mode not in tm.VALID_MODES:
        return
    credit_mode = False
    if mode == "live":
        key, secret = read_secret(SECRETS_DIR / "binance_live.env")
        if key and secret:
            result = vk.validate_keys("live", key, secret)
            if result.get("ok"):
                credit_mode = bool(result.get("credit_mode"))
                screen("[OK]   " + (result.get("account_mode_message") or "Live account mode checked."))
            else:
                credit_mode = bool(existing.get("credit_mode"))
                screen("[WARN] Could not re-check the live account mode; keeping the last detected setting.")
        else:
            credit_mode = bool(existing.get("credit_mode"))
    existing["credit_mode"] = credit_mode
    tm.save_mode(existing)
    path = tm.config_path(mode)
    if path.exists():
        tm.ensure_config_trading_blocks(path, mode, credit_mode=credit_mode)
    else:
        tm.write_mode_config(
            mode,
            float(existing.get("dry_run_wallet") or 5000.0),
            tm.ARENA_PAIRS,
            4,
            credit_mode=credit_mode,
        )
    tm.apply_bnfcr_balance_fix(credit_mode)


def restore_mode_policy(previous: dict) -> dict:
    """Keep restored demo modes; live always needs typed LIVE on a new machine."""
    mode = previous.get("mode")
    if mode in ("local_demo", "binance_demo"):
        return previous
    return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--change-mode", action="store_true")
    ap.add_argument("--local-demo", action="store_true")
    ap.add_argument("--binance-demo", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--demo-key-file")
    ap.add_argument("--live-key-file")
    ap.add_argument("--dry-run-wallet", type=float, default=5000.0)
    ap.add_argument("--confirm-old-server-off", action="store_true")
    ap.add_argument("--enable-sound", action="store_true")
    ap.add_argument("--restore-keep-demo-mode", action="store_true")
    args = ap.parse_args()

    existing = tm.load_mode()
    if args.restore_keep_demo_mode and existing.get("mode") == "live":
        existing = {}
        tm.save_mode({})

    if existing.get("mode") in tm.VALID_MODES and not args.change_mode:
        screen(f"[OK]   Trading mode already set: {tm.LABELS[existing['mode']]}")
        if existing["mode"] != "local_demo" and not existing.get("confirm_old_off"):
            ok = confirm_old_server(existing["mode"], args.non_interactive, args.confirm_old_server_off)
            existing["confirm_old_off"] = ok
            tm.save_mode(existing)
        refresh_existing_mode(existing)
        result = {
            "mode": existing.get("mode"),
            "confirm_old_off": bool(existing.get("confirm_old_off")),
            "credit_mode": bool(tm.load_mode().get("credit_mode")),
            "sound_enabled": bool(tm.load_mode().get("sound_enabled")),
            "reused": True,
        }
        (STATE_DIR / "last_setup.json").write_text(json.dumps(result) + "\n", encoding="utf-8")
        print(json.dumps(result))
        return 0

    if args.change_mode:
        opens = tm.open_trades_for_mode(existing.get("mode")) if existing.get("mode") else 0
        if opens > 0:
            screen(f"[FAIL] Cannot change mode while {opens} position(s) are open in the current mode.")
            return 2

    choice: dict
    if args.non_interactive:
        if args.live:
            if not args.live_key_file:
                screen("[FAIL] Non-interactive live mode requires --live and --live-key-file.")
                return 2
            key, secret = read_secret(Path(args.live_key_file))
            result = vk.validate_keys("live", key, secret)
            if not result.get("ok"):
                screen("[FAIL] " + result.get("message", "Live key validation failed."))
                return 2
            plan = vk.plan_live_pairs(
                float(result.get("futures_usdc") or 0.0),
                "live",
                credit_mode=bool(result.get("credit_mode")),
            )
            if not plan.get("ok"):
                screen("[FAIL] " + plan["message"])
                return 2
            screen(result.get("message", "API key accepted."))
            if result.get("credit_mode"):
                screen("[OK]   Credits Trading Mode: cross margin, BNFCR collateral, USDC markets.")
            else:
                screen("[OK]   Single-asset account: isolated margin.")
            choice = {
                "mode": "live",
                "key": key,
                "secret": secret,
                "dry_run_wallet": args.dry_run_wallet,
                "live_plan": plan,
                "credit_mode": bool(result.get("credit_mode")),
            }
        elif args.binance_demo:
            if not args.demo_key_file:
                screen("[FAIL] Non-interactive Binance demo requires --demo-key-file.")
                return 2
            key, secret = read_secret(Path(args.demo_key_file))
            result = vk.validate_keys("binance_demo", key, secret)
            if not result.get("ok"):
                screen("[FAIL] " + result.get("message", "Demo key validation failed."))
                return 2
            choice = {"mode": "binance_demo", "key": key, "secret": secret, "dry_run_wallet": args.dry_run_wallet}
        else:
            # Never select live without an explicit flag.
            choice = {"mode": "local_demo", "key": "", "secret": "", "dry_run_wallet": args.dry_run_wallet}
    else:
        if args.live or args.binance_demo or args.local_demo:
            screen("[INFO] Interactive setup ignores mode flags and asks the questions below.")
        choice = choose_mode_interactive()

    choice["confirm_old_off"] = confirm_old_server(
        choice["mode"], args.non_interactive, args.confirm_old_server_off or bool(existing.get("confirm_old_off"))
    )
    choice["sound_enabled"] = ask_sound(
        args.non_interactive, existing.get("sound_enabled"), args.enable_sound
    )
    apply_mode(choice)
    result = {
        "mode": choice["mode"],
        "confirm_old_off": bool(choice["confirm_old_off"]),
        "dry_run_wallet": choice.get("dry_run_wallet"),
        "credit_mode": bool(choice.get("credit_mode")),
        "sound_enabled": bool(choice.get("sound_enabled")),
        "reused": False,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "last_setup.json").write_text(json.dumps(result) + "\n", encoding="utf-8")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
