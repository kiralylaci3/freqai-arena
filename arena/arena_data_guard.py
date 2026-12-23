#!/usr/bin/env python3
"""Shared market-data hash and coordinator-only extract guards."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def is_coordinator_worker() -> bool:
    return os.environ.get("FREQAI_COORDINATOR_WORKER", "").strip().lower() in {"1", "true", "yes"}


def compute_market_data_hash(data_dir: str | Path) -> str:
    root = Path(data_dir)
    digest = hashlib.sha256()
    feat = root / "features_1h.parquet"
    digest.update(b"features_1h.parquet\0")
    digest.update(feat.read_bytes() if feat.is_file() else b"missing-features")
    for pattern in ("*_1m.npz", "*_funding.npz"):
        for path in sorted(root.glob(pattern)):
            digest.update(path.name.encode("utf-8") + b"\0")
            digest.update(path.read_bytes())
    return digest.hexdigest()


def expected_extract_count(eval_spec: dict | None, fallback_symbols: int = 20) -> int:
    if not eval_spec:
        return 0
    strategies = eval_spec.get("strategies") or []
    symbols = eval_spec.get("symbols") or []
    n_sym = len(symbols) if symbols else fallback_symbols
    return len(strategies) * n_sym


def reject_stale_extracts(conn, tournament_id: str, expected_hash: str) -> int:
    """Reset extract jobs whose stored data hash is missing or does not match the tournament."""
    reset = 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT job_id, payload_json, result_json, status
            FROM ft20_jobs
            WHERE tournament_id=%s AND stage='extract'
            """,
            (tournament_id,),
        )
        rows = cur.fetchall()
        for job_id, payload_json, result_json, status in rows:
            got = extract_result_data_hash(result_json)
            if status == "done" and expected_hash and got != expected_hash:
                payload = json.loads(payload_json) if payload_json else {}
                cur.execute(
                    """
                    UPDATE ft20_jobs
                    SET status='pending', worker_id=NULL, lease_expires_at=NULL,
                        error_msg=LEFT(COALESCE(error_msg,'') || ' [stale_or_missing_data_hash]', 1000)
                    WHERE tournament_id=%s AND job_id=%s
                    """,
                    (tournament_id, job_id),
                )
                if payload.get("strategy_id") and payload.get("symbol"):
                    cur.execute(
                        """
                        DELETE FROM ft20_extract_blobs
                        WHERE tournament_id=%s AND strategy_id=%s AND symbol=%s
                        """,
                        (tournament_id, payload["strategy_id"], payload["symbol"]),
                    )
                reset += 1
    return reset


def extract_stage_ready(conn, tournament_id: str, eval_spec: dict | None, expected_hash: str | None) -> tuple[bool, str]:
    expected = expected_extract_count(eval_spec)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE status='done') FROM ft20_jobs WHERE tournament_id=%s AND stage='extract'",
            (tournament_id,),
        )
        total, done = cur.fetchone()
        cur.execute("SELECT COUNT(*) FROM ft20_extract_blobs WHERE tournament_id=%s", (tournament_id,))
        blobs = cur.fetchone()[0]
        cur.execute(
            "SELECT result_json FROM ft20_jobs WHERE tournament_id=%s AND stage='extract' AND status='done'",
            (tournament_id,),
        )
        hashes = [extract_result_data_hash(r[0]) for r in cur.fetchall()]
    if expected and int(total) < expected:
        return False, f"extract jobs registered {total}/{expected}"
    if int(total) == 0 or int(done) != int(total):
        return False, f"extract jobs done {done}/{total}"
    if int(blobs) < int(total):
        return False, f"extract blobs {blobs}/{total}"
    if expected_hash and any(h != expected_hash for h in hashes):
        return False, "extract data hash mismatch"
    return True, "ready"


def extract_result_data_hash(result_json: str | None) -> str:
    if not result_json:
        return ""
    try:
        payload = json.loads(result_json)
    except Exception:
        return ""
    if isinstance(payload, dict):
        return str(payload.get("data_hash") or "")
    return ""
