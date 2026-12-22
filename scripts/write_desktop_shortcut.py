#!/usr/bin/env python3
"""Write a Desktop shortcut with a correctly quoted absolute Exec path."""
from __future__ import annotations

import argparse
import os
import stat
import subprocess
from pathlib import Path


def desktop_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", required=True)
    ap.add_argument("--desktop-dir", required=True)
    args = ap.parse_args()
    repo = str(Path(args.repo_dir).resolve())
    start = str(Path(repo) / "start.sh")
    desktop_dir = Path(args.desktop_dir)
    desktop_dir.mkdir(parents=True, exist_ok=True)
    out = desktop_dir / "Start-FreqAI-Arena.desktop"
    exec_line = f'"{desktop_escape(start)}"'
    path_line = repo
    text = "\n".join([
        "[Desktop Entry]",
        "Version=1.0",
        "Type=Application",
        "Name=Start FreqAI Arena",
        "Comment=Start and verify FreqAI Arena",
        f"Exec={exec_line}",
        f"Path={path_line}",
        "Icon=utilities-terminal",
        "Terminal=false",
        "Categories=Utility;",
        "",
    ])
    out.write_text(text, encoding="utf-8")
    # Trust first, then executable bit — required by Ubuntu GNOME Allow Launching.
    try:
        subprocess.run(["gio", "set", str(out), "metadata::trusted", "true"], check=False, timeout=10)
    except Exception:
        pass
    os.chmod(out, os.stat(out).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        subprocess.run(["gio", "set", str(out), "metadata::trusted", "true"], check=False, timeout=10)
    except Exception:
        pass
    print(str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
