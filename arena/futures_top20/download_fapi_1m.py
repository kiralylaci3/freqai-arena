#!/usr/bin/env python3
"""
Download, refresh, and verify top-20 Binance USD-M Futures 1m klines + funding rates
from Binance public endpoints (data.binance.vision + fapi.binance.com), and optionally
build features_1h.parquet for Arena training and distributed workers.

Idempotent and resumable:
  - Existing up-to-date symbols are skipped automatically.
  - Existing stale symbols (> --max-age-hours old) are topped up via fapi.binance.com.
  - Missing symbols download monthly/daily archives from data.binance.vision + fapi tail.
  - All writes are atomic (.tmp + os.replace) and recorded with SHA-256 in manifest.json.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import io
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
import zipfile

import numpy as np
import pandas as pd

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
ARENA_DIR = SCRIPT_DIR.parent
for _p in (str(SCRIPT_DIR), str(ARENA_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import ft20_core as _ft20_core
    DEFAULT_SYMBOLS = list(_ft20_core.SYMBOLS)
except Exception:
    DEFAULT_SYMBOLS = [
        "BTCUSDC", "ETHUSDC", "SOLUSDC", "BNBUSDC", "XRPUSDC",
        "ZECUSDC", "DOGEUSDC", "NEARUSDC", "ENAUSDC", "LINKUSDC",
        "UNIUSDC", "SUIUSDC", "1000PEPEUSDC", "AAVEUSDC", "LTCUSDC",
        "BCHUSDC", "WLDUSDC", "ADAUSDC", "AVAXUSDC", "FILUSDC",
    ]

HEADERS = {"User-Agent": "FreqAI-Arena/1.0"}


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_bytes(url: str, retries: int = 4, timeout: int = 45) -> bytes | None:
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))
    return None


def parse_kline_zip(raw: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        name = zf.namelist()[0]
        with zf.open(name) as f:
            first_line = f.readline().decode("utf-8", errors="ignore")
            f.seek(0)
            has_header = not first_line[:1].isdigit()
            df = pd.read_csv(
                f,
                header=0 if has_header else None,
                usecols=[0, 1, 2, 3, 4, 5, 6, 7],
                names=["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume"],
                dtype={
                    "open_time": np.int64,
                    "open": np.float64,
                    "high": np.float64,
                    "low": np.float64,
                    "close": np.float64,
                    "volume": np.float64,
                    "close_time": np.int64,
                    "quote_volume": np.float64,
                },
            )
    return df


def parse_funding_zip(raw: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        name = zf.namelist()[0]
        with zf.open(name) as f:
            df = pd.read_csv(f)
    t_col = "calc_time" if "calc_time" in df.columns else df.columns[0]
    r_col = "last_funding_rate" if "last_funding_rate" in df.columns else df.columns[-1]
    out = pd.DataFrame({
        "funding_time": pd.to_numeric(df[t_col], errors="coerce").astype("Int64"),
        "funding_rate": pd.to_numeric(df[r_col], errors="coerce").astype(np.float64),
    }).dropna()
    out["funding_time"] = out["funding_time"].astype(np.int64)
    return out


def fetch_fapi_klines_tail(sym: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    rows = []
    cur = start_ms
    while cur < end_ms:
        url = (
            f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=1m"
            f"&startTime={cur}&endTime={end_ms - 1}&limit=1500"
        )
        raw = fetch_bytes(url)
        if not raw:
            break
        data = json.loads(raw)
        if not data:
            break
        for k in data:
            rows.append((int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]), int(k[6]), float(k[7])))
        last_ot = int(data[-1][0])
        if last_ot <= cur or len(data) < 1500:
            break
        cur = last_ot + 60_000
    cols = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume"]
    return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)


def fetch_fapi_funding_tail(sym: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    rows = []
    cur = start_ms
    while cur < end_ms:
        url = (
            f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={sym}"
            f"&startTime={cur}&endTime={end_ms}&limit=1000"
        )
        raw = fetch_bytes(url)
        if not raw:
            break
        data = json.loads(raw)
        if not data:
            break
        for item in data:
            rows.append((int(item["fundingTime"]), float(item["fundingRate"])))
        last_t = int(data[-1]["fundingTime"])
        if last_t <= cur or len(data) < 1000:
            break
        cur = last_t + 1
    cols = ["funding_time", "funding_rate"]
    return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)


def _atomic_save_npz(path: pathlib.Path, **arrays) -> None:
    tmp = path.parent / f".tmp_{os.getpid()}_{path.name}"
    with tmp.open("wb") as f:
        np.savez(f, **arrays)
    os.replace(tmp, path)


def _iter_months(start_dt: datetime.datetime, end_dt: datetime.datetime) -> list[str]:
    """Completed calendar months strictly before end_dt's current month."""
    months = []
    y, m = start_dt.year, start_dt.month
    while (y, m) < (end_dt.year, end_dt.month):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def _iter_current_month_days(start_dt: datetime.datetime, end_dt: datetime.datetime) -> list[str]:
    """Completed calendar days in end_dt's month up to yesterday UTC."""
    first_of_month = datetime.datetime(end_dt.year, end_dt.month, 1, tzinfo=datetime.timezone.utc)
    cur = max(start_dt.replace(hour=0, minute=0, second=0, microsecond=0), first_of_month)
    yesterday = end_dt.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(days=1)
    days = []
    while cur <= yesterday:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += datetime.timedelta(days=1)
    return days


def download_symbol(
    sym: str,
    out_dir: pathlib.Path,
    start_ms: int,
    end_ms: int,
    max_age_hours: float = 24.0,
) -> dict:
    t0 = time.time()
    out_k = out_dir / f"{sym}_1m.npz"
    out_f = out_dir / f"{sym}_funding.npz"

    # Check if existing files are present and fresh enough (or can be topped up)
    if out_k.exists() and out_f.exists():
        try:
            with np.load(out_k) as k, np.load(out_f) as f:
                ot = k["open_time"]
                ft = f["funding_time"]
                if len(ot) > 0 and len(ft) > 0:
                    last_ot = int(ot[-1])
                    first_ot = int(ot[0])
                    age_h = max(0.0, (end_ms - last_ot) / 3_600_000.0)
                    covers_start = first_ot <= (start_ms + 7 * 86_400_000)
                    if age_h <= max_age_hours and covers_start:
                        return {
                            "symbol": sym,
                            "bars_1m": int(len(ot)),
                            "start_utc": datetime.datetime.fromtimestamp(first_ot / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                            "end_utc": datetime.datetime.fromtimestamp(last_ot / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                            "funding_events": int(len(ft)),
                            "kline_sha256": sha256_file(out_k)[:16],
                            "funding_sha256": sha256_file(out_f)[:16],
                            "status": "cached",
                        }
                    if covers_start and age_h <= 24 * 45:
                        # Incremental top-up via fapi tail (fast after backup restore!)
                        k_tail = fetch_fapi_klines_tail(sym, last_ot + 60_000, end_ms)
                        if len(k_tail):
                            df_old = pd.DataFrame({c: k[c] for c in ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume"]})
                            df_k = pd.concat([df_old, k_tail], ignore_index=True)
                            df_k = df_k[df_k["open_time"] < end_ms].drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
                            _atomic_save_npz(
                                out_k,
                                open_time=df_k["open_time"].to_numpy(dtype=np.int64),
                                close_time=df_k["close_time"].to_numpy(dtype=np.int64),
                                open=df_k["open"].to_numpy(dtype=np.float32),
                                high=df_k["high"].to_numpy(dtype=np.float32),
                                low=df_k["low"].to_numpy(dtype=np.float32),
                                close=df_k["close"].to_numpy(dtype=np.float32),
                                volume=df_k["volume"].to_numpy(dtype=np.float32),
                                quote_volume=df_k["quote_volume"].to_numpy(dtype=np.float32),
                            )
                            last_ot = int(df_k["open_time"].iloc[-1])
                            first_ot = int(df_k["open_time"].iloc[0])
                            n_bars = int(len(df_k))
                        else:
                            n_bars = int(len(ot))

                        last_ft = int(ft[-1])
                        f_tail = fetch_fapi_funding_tail(sym, last_ft + 1, end_ms)
                        if len(f_tail):
                            df_fold = pd.DataFrame({"funding_time": f["funding_time"], "funding_rate": f["funding_rate"]})
                            df_f = pd.concat([df_fold, f_tail], ignore_index=True)
                            df_f = df_f[df_f["funding_time"] <= end_ms].drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)
                            _atomic_save_npz(
                                out_f,
                                funding_time=df_f["funding_time"].to_numpy(dtype=np.int64),
                                funding_rate=df_f["funding_rate"].to_numpy(dtype=np.float64),
                            )
                            n_fund = int(len(df_f))
                        else:
                            n_fund = int(len(ft))

                        dt = time.time() - t0
                        print(f"[refresh] {sym:10s} | +{len(k_tail)} 1m bars | total={n_bars} | {dt:.1f}s", flush=True)
                        return {
                            "symbol": sym,
                            "bars_1m": n_bars,
                            "start_utc": datetime.datetime.fromtimestamp(first_ot / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                            "end_utc": datetime.datetime.fromtimestamp(last_ot / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                            "funding_events": n_fund,
                            "kline_sha256": sha256_file(out_k)[:16],
                            "funding_sha256": sha256_file(out_f)[:16],
                            "status": "refreshed",
                            "sec": round(dt, 1),
                        }
        except Exception as e:
            print(f"[warn]    {sym:10s} existing cache unreadable ({e}); re-downloading.", flush=True)

    # Full download: monthly zips + daily zips + fapi tail (or direct fapi for short windows <= 7 days)
    start_dt = datetime.datetime.fromtimestamp(start_ms / 1000.0, tz=datetime.timezone.utc)
    end_dt = datetime.datetime.fromtimestamp(end_ms / 1000.0, tz=datetime.timezone.utc)
    span_days = (end_ms - start_ms) / 86_400_000.0

    k_frames = []
    f_frames = []

    if span_days <= 7.5:
        tail_df = fetch_fapi_klines_tail(sym, start_ms, end_ms)
        if len(tail_df):
            k_frames.append(tail_df)
        f_tail = fetch_fapi_funding_tail(sym, start_ms, end_ms)
        if len(f_tail):
            f_frames.append(f_tail)
    else:
        months = _iter_months(start_dt, end_dt)
        for ym in months:
            url = f"https://data.binance.vision/data/futures/um/monthly/klines/{sym}/1m/{sym}-1m-{ym}.zip"
            raw = fetch_bytes(url)
            if raw is not None:
                k_frames.append(parse_kline_zip(raw))
            url_f = f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip"
            raw_f = fetch_bytes(url_f)
            if raw_f is not None:
                f_frames.append(parse_funding_zip(raw_f))

        days = _iter_current_month_days(start_dt, end_dt)
        for day in days:
            url = f"https://data.binance.vision/data/futures/um/daily/klines/{sym}/1m/{sym}-1m-{day}.zip"
            raw = fetch_bytes(url)
            if raw is not None:
                k_frames.append(parse_kline_zip(raw))

        # Tail from fapi from last fetched bar (or start of current month / last 2 days)
        if k_frames:
            last_zip_ot = max(int(df["open_time"].max()) for df in k_frames if len(df))
            tail_start = max(start_ms, last_zip_ot + 60_000)
        else:
            tail_start = start_ms
        tail_df = fetch_fapi_klines_tail(sym, tail_start, end_ms)
        if len(tail_df):
            k_frames.append(tail_df)

        f_tail_start = max(
            start_ms,
            int(datetime.datetime(end_dt.year, end_dt.month, 1, tzinfo=datetime.timezone.utc).timestamp() * 1000),
        )
        f_tail = fetch_fapi_funding_tail(sym, f_tail_start, end_ms)
        if len(f_tail):
            f_frames.append(f_tail)

    if not k_frames:
        raise RuntimeError(f"No 1m kline data downloaded for {sym}")

    df_k = pd.concat(k_frames, ignore_index=True)
    df_k = df_k[(df_k["open_time"] >= start_ms) & (df_k["open_time"] < end_ms)]
    df_k = df_k.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
    if len(df_k) == 0:
        raise RuntimeError(f"Empty 1m kline dataframe after filtering for {sym}")

    _atomic_save_npz(
        out_k,
        open_time=df_k["open_time"].to_numpy(dtype=np.int64),
        close_time=df_k["close_time"].to_numpy(dtype=np.int64),
        open=df_k["open"].to_numpy(dtype=np.float32),
        high=df_k["high"].to_numpy(dtype=np.float32),
        low=df_k["low"].to_numpy(dtype=np.float32),
        close=df_k["close"].to_numpy(dtype=np.float32),
        volume=df_k["volume"].to_numpy(dtype=np.float32),
        quote_volume=df_k["quote_volume"].to_numpy(dtype=np.float32),
    )

    if f_frames:
        df_f = pd.concat(f_frames, ignore_index=True)
        df_f = df_f[(df_f["funding_time"] >= start_ms) & (df_f["funding_time"] <= end_ms)]
        df_f = df_f.drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)
    else:
        df_f = pd.DataFrame(columns=["funding_time", "funding_rate"])

    _atomic_save_npz(
        out_f,
        funding_time=df_f["funding_time"].to_numpy(dtype=np.int64),
        funding_rate=df_f["funding_rate"].to_numpy(dtype=np.float64),
    )

    dt = time.time() - t0
    info = {
        "symbol": sym,
        "bars_1m": int(len(df_k)),
        "start_utc": datetime.datetime.fromtimestamp(int(df_k["open_time"].iloc[0]) / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "end_utc": datetime.datetime.fromtimestamp(int(df_k["open_time"].iloc[-1]) / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "funding_events": int(len(df_f)),
        "kline_sha256": sha256_file(out_k)[:16],
        "funding_sha256": sha256_file(out_f)[:16],
        "status": "downloaded",
        "sec": round(dt, 1),
    }
    print(f"[dl]      {sym:10s} | 1m={info['bars_1m']:7d} | {info['start_utc']} -> {info['end_utc']} | fund={info['funding_events']:4d} | {dt:.1f}s", flush=True)
    return info


def build_features_parquet(out_dir: pathlib.Path, symbols: list[str]) -> pathlib.Path:
    """Build features_1h.parquet using the exact same feature pipeline as train_ft20_winner.py."""
    import train_ft20_winner as trainer
    sym_paths = {s: (out_dir / f"{s}_1m.npz", out_dir / f"{s}_funding.npz") for s in symbols}
    if set(symbols) == set(DEFAULT_SYMBOLS):
        sym_frames = trainer.build_features_from_dirs(sym_paths)
        feat_all = pd.concat([sym_frames[s] for s in symbols], ignore_index=True)
    else:
        # Subset mode (e.g. smoke tests): build features for available symbols
        import ft20_core as core
        raw_frames = {}
        btc_sym = "BTCUSDC" if "BTCUSDC" in symbols else symbols[0]
        k_btc = np.load(sym_paths[btc_sym][0])
        btc_1h = trainer.resample_from_1m(k_btc, "1h")
        btc_4h = trainer.resample_from_1m(k_btc, "4h")
        btc_ref = pd.DataFrame({
            "close_time": btc_1h["close_time"],
            "btc_ret_4h": btc_1h["close"].pct_change(4) * 100.0,
            "btc_ret_24h": btc_1h["close"].pct_change(24) * 100.0,
            "btc_ema50_dist": (btc_1h["close"] / core.calc_ema(btc_1h["close"], 50) - 1.0) * 100.0,
        })
        btc4_ref = pd.DataFrame({
            "close_time": btc_4h["close_time"],
            "btc_4h_trend": (core.calc_ema(btc_4h["close"], 50) > core.calc_ema(btc_4h["close"], 200)).astype(float),
        })
        parts = []
        for sym in symbols:
            k_arr = np.load(sym_paths[sym][0])
            f_arr = np.load(sym_paths[sym][1])
            d1h = trainer.resample_from_1m(k_arr, "1h")
            d4h = trainer.resample_from_1m(k_arr, "4h")
            d15 = trainer.resample_from_1m(k_arr, "15m")
            c = d1h["close"]
            m = d1h.copy()
            m["ret_1h"] = c.pct_change(1) * 100.0
            m["ret_4h"] = c.pct_change(4) * 100.0
            m["ret_24h"] = c.pct_change(24) * 100.0
            m["ret_72h"] = c.pct_change(72) * 100.0
            m["rsi_1h"] = core.calc_rsi(c, 14)
            m["atr_pct_1h"] = core.calc_atr_pct(d1h["high"], d1h["low"], c, 14)
            m["ema20"] = core.calc_ema(c, 20)
            m["ema50"] = core.calc_ema(c, 50)
            m["ema200"] = core.calc_ema(c, 200)
            m["ema20_dist"] = (c / m["ema20"] - 1.0) * 100.0
            m["ema50_dist"] = (c / m["ema50"] - 1.0) * 100.0
            m["ema200_dist"] = (c / m["ema200"] - 1.0) * 100.0
            m["vol_ratio"] = d1h["volume"] / (d1h["volume"].rolling(20).mean() + 1e-9)
            m = pd.merge_asof(m.sort_values("close_time"), btc_ref.sort_values("close_time"), on="close_time", direction="backward")
            m = pd.merge_asof(m.sort_values("close_time"), btc4_ref.sort_values("close_time"), on="close_time", direction="backward")
            m["symbol"] = sym
            raw_frames[sym] = m
            parts.append(m)
        feat_all = pd.concat(parts, ignore_index=True)

    feat_path = out_dir / "features_1h.parquet"
    tmp_path = out_dir / f".tmp_{os.getpid()}_features_1h.parquet"
    feat_all.to_parquet(tmp_path, index=False)
    os.replace(tmp_path, feat_path)
    print(f"[features] Built {feat_path} ({len(feat_all)} rows, {len(symbols)} symbols)", flush=True)
    return feat_path


def verify_dataset(out_dir: pathlib.Path, symbols: list[str], require_features: bool = False) -> tuple[bool, list[str]]:
    errors = []
    manifest_path = out_dir / "manifest.json"
    manifest_by_sym = {}
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in m.get("symbols", []):
                manifest_by_sym[item["symbol"]] = item
        except Exception as e:
            errors.append(f"manifest.json unreadable: {e}")

    for sym in symbols:
        kp = out_dir / f"{sym}_1m.npz"
        fp = out_dir / f"{sym}_funding.npz"
        if not kp.exists():
            errors.append(f"{sym}: missing {kp.name}")
            continue
        if not fp.exists():
            errors.append(f"{sym}: missing {fp.name}")
            continue
        try:
            with np.load(kp) as k:
                ot = k["open_time"]
                if len(ot) < 100:
                    errors.append(f"{sym}: too few 1m bars ({len(ot)})")
                elif not np.all(np.diff(ot) > 0):
                    errors.append(f"{sym}: non-monotonic open_time")
            if sym in manifest_by_sym and manifest_by_sym[sym].get("kline_sha256"):
                actual = sha256_file(kp)[:16]
                if actual != manifest_by_sym[sym]["kline_sha256"]:
                    errors.append(f"{sym}: kline sha256 mismatch ({actual} != {manifest_by_sym[sym]['kline_sha256']})")
        except Exception as e:
            errors.append(f"{sym}: corrupt npz ({e})")

    if require_features:
        fpq = out_dir / "features_1h.parquet"
        if not fpq.exists():
            errors.append("missing features_1h.parquet")
        else:
            try:
                df = pd.read_parquet(fpq, columns=["symbol", "close_time"])
                present = set(df["symbol"].unique())
                missing = [s for s in symbols if s not in present]
                if missing:
                    errors.append(f"features_1h.parquet missing symbols: {missing}")
            except Exception as e:
                errors.append(f"features_1h.parquet unreadable: {e}")

    return (len(errors) == 0), errors


def main():
    ap = argparse.ArgumentParser(description="Download/refresh top-20 Binance Futures 1m data + funding rates")
    ap.add_argument("--out-dir", type=str, default=str(SCRIPT_DIR / "data"))
    ap.add_argument("--days", type=int, default=450, help="History window in days (default: 450)")
    ap.add_argument("--symbols", type=str, default="", help="Comma-separated symbol subset (default: all 20)")
    ap.add_argument("--max-age-hours", type=float, default=24.0, help="Refresh cache if older than N hours")
    ap.add_argument("--workers", type=int, default=4, help="Parallel download threads")
    ap.add_argument("--build-features", action="store_true", help="Also build features_1h.parquet")
    ap.add_argument("--verify-only", action="store_true", help="Only verify dataset integrity and exit")
    args = ap.parse_args()

    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] if args.symbols else list(DEFAULT_SYMBOLS)

    if args.verify_only:
        ok, errs = verify_dataset(out_dir, symbols, require_features=args.build_features)
        if ok:
            print(f"[OK]   Dataset verified: {len(symbols)} symbols in {out_dir}")
            sys.exit(0)
        for e in errs:
            print(f"[FAIL] {e}")
        sys.exit(1)

    t0 = time.time()
    end_ms = (int(time.time() * 1000) // 3_600_000) * 3_600_000
    start_ms = end_ms - int(args.days) * 86_400_000

    print(
        f"[info] Syncing {len(symbols)} Binance Futures symbols ({args.days}d) -> {out_dir}",
        flush=True,
    )
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [ex.submit(download_symbol, s, out_dir, start_ms, end_ms, args.max_age_hours) for s in symbols]
        for fut in futs:
            results.append(fut.result())

    if args.build_features:
        build_features_parquet(out_dir, symbols)

    meta = {
        "downloaded_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "end_utc": datetime.datetime.fromtimestamp(end_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "days": args.days,
        "symbols": sorted(results, key=lambda x: x["symbol"]),
        "total_sec": round(time.time() - t0, 1),
    }
    manifest_tmp = out_dir / f".tmp_{os.getpid()}_manifest.json"
    manifest_tmp.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    os.replace(manifest_tmp, out_dir / "manifest.json")

    ok, errs = verify_dataset(out_dir, symbols, require_features=args.build_features)
    if not ok:
        for e in errs:
            print(f"[FAIL] {e}", flush=True)
        sys.exit(1)

    print(f"[OK]   Synced & verified {len(results)} symbols in {meta['total_sec']}s", flush=True)


if __name__ == "__main__":
    main()
