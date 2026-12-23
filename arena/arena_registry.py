#!/usr/bin/env python3
"""
arena_registry.py — Register code bundles and tournaments for automatic distributed Arena workers.
Defaults xgb_pin_os='linux' (the always-on server) so no job can ever wait for an offline helper.
"""
import argparse
import hashlib
import json
import os
import pathlib
import psycopg2

ARENA_DIR = pathlib.Path(__file__).resolve().parent

KNOWN_CODE_SETS = {
    "futures_top20": {
        "files": [
            ("ft20_core.py", ARENA_DIR / "futures_top20" / "ft20_core.py"),
        ],
        "manifest": {"runner": "futures_top20", "files": ["ft20_core.py"]},
    },
}


def load_db_env(env_path: str | None = None) -> dict:
    candidates = []
    if env_path:
        candidates.append(pathlib.Path(env_path))
    here = pathlib.Path(__file__).resolve().parent
    candidates.extend([
        here / "arena_db.env",
        here / "futures_top20" / "arena_db.env",
        pathlib.Path.home() / ".config" / "freqai-secrets" / "arena_db.env",
    ])
    for p in candidates:
        if p.exists():
            env = {}
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
            return env
    raise FileNotFoundError("arena_db.env not found")


def connect_db(env: dict, timeout_sec: int = 5):
    hosts = [env.get("ARENA_DB_HOST", "127.0.0.1")]
    fb = env.get("ARENA_DB_HOST_FALLBACK", "")
    if fb and fb not in hosts:
        hosts.append(fb)
    if "127.0.0.1" not in hosts and os.name != "nt":
        hosts.insert(0, "127.0.0.1")
    last_err = None
    for h in hosts:
        try:
            conn = psycopg2.connect(
                host=h,
                port=int(env.get("ARENA_DB_PORT", "5432")),
                dbname=env.get("ARENA_DB_NAME", "freqai_arena"),
                user=env.get("ARENA_DB_USER", ""),
                password=env["ARENA_DB_PASS"],
                connect_timeout=timeout_sec,
            )
            return conn, h
        except Exception as e:
            last_err = e
    raise RuntimeError(f"PostgreSQL unreachable ({type(last_err).__name__})")


def ensure_registry_schema(conn):
    with conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS arena_code_bundles (
                code_set      TEXT NOT NULL,
                code_hash     TEXT NOT NULL,
                files_json    JSONB NOT NULL,
                manifest_json JSONB NOT NULL,
                created_at    TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (code_set, code_hash)
            );
            CREATE TABLE IF NOT EXISTS arena_tournaments (
                tournament_id  TEXT PRIMARY KEY,
                code_set       TEXT NOT NULL,
                code_hash      TEXT NOT NULL,
                xgb_pin_os     TEXT NOT NULL DEFAULT 'linux' CHECK (xgb_pin_os IN ('windows', 'linux')),
                lease_sec      INTEGER NOT NULL DEFAULT 60,
                priority       INTEGER NOT NULL DEFAULT 100,
                state          TEXT NOT NULL DEFAULT 'queued',
                eval_spec_json JSONB,
                result_path    TEXT,
                completed_at   TIMESTAMPTZ,
                created_at     TIMESTAMPTZ DEFAULT NOW(),
                FOREIGN KEY (code_set, code_hash) REFERENCES arena_code_bundles(code_set, code_hash)
            );
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT 'queued';
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS eval_spec_json JSONB;
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS result_path TEXT;
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS data_hash TEXT;
            ALTER TABLE arena_tournaments ADD COLUMN IF NOT EXISTS expected_extract_jobs INTEGER;
            CREATE TABLE IF NOT EXISTS arena_auto_workers (
                worker_id      TEXT PRIMARY KEY,
                hostname       TEXT NOT NULL,
                os_family      TEXT NOT NULL,
                pid            INTEGER NOT NULL,
                status         TEXT NOT NULL,
                current_tid    TEXT,
                current_job_id TEXT,
                last_seen      TIMESTAMPTZ DEFAULT NOW(),
                jobs_done      INTEGER NOT NULL DEFAULT 0
            );
        """)


def canonical_bundle_hash(files_dict: dict[str, str]) -> str:
    payload = json.dumps(files_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_bundle_from_known(code_set: str):
    if code_set not in KNOWN_CODE_SETS:
        raise ValueError(f"Unknown code_set '{code_set}'")
    spec = KNOWN_CODE_SETS[code_set]
    files_dict = {}
    for name, path in spec["files"]:
        if not path.exists():
            raise FileNotFoundError(f"Missing bundle file: {path}")
        files_dict[name] = path.read_text(encoding="utf-8")
    return files_dict, spec["manifest"], canonical_bundle_hash(files_dict)


def build_bundle_from_dir(source_dir: pathlib.Path, file_names: list[str], runner: str = "plugin"):
    files_dict = {}
    for name in file_names:
        p = source_dir / name
        if not p.exists():
            raise FileNotFoundError(f"Missing bundle file: {p}")
        files_dict[name] = p.read_text(encoding="utf-8")
    manifest = {"runner": runner, "files": sorted(files_dict.keys())}
    return files_dict, manifest, canonical_bundle_hash(files_dict)


def register_bundle(conn, code_set: str, files_dict: dict[str, str], manifest: dict) -> str:
    code_hash = canonical_bundle_hash(files_dict)
    with conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO arena_code_bundles (code_set, code_hash, files_json, manifest_json)
            VALUES (%s, %s, %s::jsonb, %s::jsonb)
            ON CONFLICT (code_set, code_hash) DO NOTHING
        """, (code_set, code_hash, json.dumps(files_dict, sort_keys=True), json.dumps(manifest, sort_keys=True)))
    return code_hash


def register_tournament(
    conn,
    tournament_id: str,
    code_set: str,
    code_hash: str,
    xgb_pin_os: str = "linux",
    lease_sec: int = 60,
    priority: int = 100,
    eval_spec: dict | None = None,
):
    if xgb_pin_os != "linux":
        raise ValueError("xgb_pin_os must be 'linux' (the always-on server) so no job waits for an offline helper")
    with conn, conn.cursor() as cur:
        cur.execute("SELECT xgb_pin_os, code_hash FROM arena_tournaments WHERE tournament_id = %s", (tournament_id,))
        existing = cur.fetchone()
        if existing:
            old_pin, old_hash = existing
            if old_pin != xgb_pin_os or old_hash != code_hash:
                cur.execute("SELECT COUNT(*) FROM ft20_jobs WHERE tournament_id=%s AND status IN ('running','done')", (tournament_id,))
                if cur.fetchone()[0] > 0:
                    raise RuntimeError(f"Refusing to mutate pin/code_hash for active tournament {tournament_id}")
        cur.execute("""
            INSERT INTO arena_tournaments (tournament_id, code_set, code_hash, xgb_pin_os, lease_sec, priority, state, eval_spec_json)
            VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s::jsonb)
            ON CONFLICT (tournament_id)
            DO UPDATE SET code_set=EXCLUDED.code_set, code_hash=EXCLUDED.code_hash,
                          xgb_pin_os=EXCLUDED.xgb_pin_os, lease_sec=EXCLUDED.lease_sec,
                          priority=EXCLUDED.priority, eval_spec_json=COALESCE(EXCLUDED.eval_spec_json, arena_tournaments.eval_spec_json)
        """, (tournament_id, code_set, code_hash, xgb_pin_os, lease_sec, priority, json.dumps(eval_spec) if eval_spec else None))


def main():
    ap = argparse.ArgumentParser(description="Register Arena code bundles and tournaments")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-schema")

    p_reg = sub.add_parser("register")
    p_reg.add_argument("--tournament-id", required=True)
    p_reg.add_argument("--code-set", required=True)
    p_reg.add_argument("--xgb-pin-os", choices=["linux"], default="linux")
    p_reg.add_argument("--lease-sec", type=int, default=60)
    p_reg.add_argument("--priority", type=int, default=100)
    p_reg.add_argument("--eval-spec-json", default=None)
    p_reg.add_argument("--source-dir", default=None)
    p_reg.add_argument("--files", default=None)

    sub.add_parser("status")
    args = ap.parse_args()

    conn, _ = connect_db(load_db_env())
    if args.cmd != 'status':
        ensure_registry_schema(conn)

    if args.cmd == "init-schema":
        for cs in KNOWN_CODE_SETS:
            files_dict, manifest, _ = build_bundle_from_known(cs)
            ch = register_bundle(conn, cs, files_dict, manifest)
            print(f"[registry] Registered code_set={cs} hash={ch[:16]}... ({len(files_dict)} files)")
    elif args.cmd == "register":
        if args.source_dir:
            files_dict, manifest, _ = build_bundle_from_dir(
                pathlib.Path(args.source_dir),
                [f.strip() for f in (args.files or "").split(",") if f.strip()],
                runner="plugin",
            )
        else:
            files_dict, manifest, _ = build_bundle_from_known(args.code_set)
        ch = register_bundle(conn, args.code_set, files_dict, manifest)
        es = json.loads(args.eval_spec_json) if args.eval_spec_json else None
        register_tournament(conn, args.tournament_id, args.code_set, ch, args.xgb_pin_os, args.lease_sec, args.priority, es)
        print(f"[registry] Registered tournament={args.tournament_id} code_set={args.code_set} hash={ch[:16]}... xgb_pin_os={args.xgb_pin_os} lease_sec={args.lease_sec}")
    elif args.cmd == "status":
        with conn.cursor() as cur:
            cur.execute("SELECT worker_id, hostname, os_family, pid, status, current_tid, jobs_done, last_seen AT TIME ZONE 'Europe/Budapest' FROM arena_auto_workers ORDER BY worker_id")
            print("=== WORKERS ===")
            for r in cur.fetchall():
                print(" ", r)
            cur.execute("SELECT tournament_id, code_set, LEFT(code_hash, 12), xgb_pin_os, lease_sec, state, result_path FROM arena_tournaments ORDER BY created_at DESC LIMIT 10")
            print("=== TOURNAMENTS ===")
            for r in cur.fetchall():
                print(" ", r)
    conn.close()


if __name__ == "__main__":
    main()
