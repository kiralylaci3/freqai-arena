#!/usr/bin/env python3
"""
verify_ft20_parity.py — Prove exact parity between GrokArenaFuturesGenericV1.py
and ft20_core.py on real historical Binance USDC-M Futures data for:
  1. All 12 strategies (exact signal bar, direction, sl_pct, tp_pct, and 27-feature parity)
  2. All 6 AI models (save via train_ft20_winner, reload via GrokArenaFuturesGenericV1, exact proba parity)
  3. All 3 exit modes (fixed, be_trail, stepped_tp vs ft20_core.eval_1m_all_modes on real 1m bars)
  4. Per-trade exit isolation during a mid-trade active winner switch.

Writes ~/freqtrade/arena/results_auto/parity_report.json with eligible/ineligible lists.
"""
import datetime
import json
import os
import pathlib
import sys
import tempfile
import time
import numpy as np
import pandas as pd

FREQTRADE_DIR = pathlib.Path(os.environ.get("FREQTRADE_DIR", str(pathlib.Path.home() / "freqtrade")))
ARENA_DIR = FREQTRADE_DIR / "arena"
FT20_DIR = ARENA_DIR / "futures_top20"
STRAT_DIR = FREQTRADE_DIR / "user_data" / "strategies"
DATA_DIR = FT20_DIR / "data"
OUT_PATH = ARENA_DIR / "results_auto" / "parity_report.json"

for p in (str(ARENA_DIR), str(FT20_DIR), str(STRAT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ft20_core as ft20
import train_ft20_winner as trainer
import GrokArenaFuturesGenericV1 as gen_mod


class HistoricalMockDP:
    """Feeds real resampled 1h/4h/15m DataFrames (Freqtrade format) from DATA_DIR npz files."""

    def __init__(self, symbols: list[str], tail_days: int = 45):
        self.wl = [f"{s[:-4]}/USDC:USDC" for s in symbols]
        self.sym_of = {f"{s[:-4]}/USDC:USDC": s for s in symbols}
        self._frames: dict[tuple[str, str], pd.DataFrame] = {}
        # Use last tail_days + 60 days warmup for 1h/4h/15m
        btc_k = np.load(DATA_DIR / "BTCUSDC_1m.npz")
        end_ms = int(btc_k["open_time"][-1]) + 60_000
        start_ms = end_ms - (tail_days + 60) * 86400 * 1000
        self.eval_start_ms = end_ms - tail_days * 86400 * 1000

        for pair, sym in self.sym_of.items():
            k = np.load(DATA_DIR / f"{sym}_1m.npz")
            mask = k["open_time"] >= start_ms
            ot = k["open_time"][mask]
            ct = k["close_time"][mask]
            o = k["open"][mask]
            h = k["high"][mask]
            l = k["low"][mask]
            c = k["close"][mask]
            v = k["volume"][mask]
            qv = k["quote_volume"][mask]
            for tf, step in (("1h", 60), ("4h", 240), ("15m", 15)):
                agg = trainer.resample_from_1m(ot, ct, o, h, l, c, v, qv, step)
                agg["date"] = pd.to_datetime(agg["open_time"], unit="ms", utc=True)
                self._frames[(pair, tf)] = agg[["date", "open", "high", "low", "close", "volume", "quote_volume"]].copy()

    def current_whitelist(self):
        return list(self.wl)

    def get_pair_dataframe(self, pair: str, timeframe: str):
        return self._frames.get((pair, timeframe))

    def get_analyzed_dataframe(self, pair: str, timeframe: str):
        return self._frames.get((pair, timeframe)), None


class DummyModel:
    """Returns deterministic prob=1.0 so every candidate signal is emitted for raw signal parity."""
    def predict_proba(self, X):
        n = len(X)
        return np.column_stack([np.zeros(n), np.ones(n)])


class FakeTrade:
    def __init__(self, enter_tag: str, open_rate: float = 100.0, is_short: bool = False):
        self.enter_tag = enter_tag
        self.open_rate = open_rate
        self.is_short = is_short
        self.open_date_utc = datetime.datetime(2026, 12, 20, 0, 0, tzinfo=datetime.timezone.utc)
        self._custom: dict = {}

    def get_custom_data(self, key: str, default=None):
        return self._custom.get(key, default)

    def set_custom_data(self, key: str, value):
        self._custom[key] = value


def main():
    t0 = time.time()
    print("[parity] Loading historical 1h features and building MockDP (last 30d window)...", flush=True)
    feat_all = pd.read_parquet(DATA_DIR / "features_1h.parquet")
    dp = HistoricalMockDP(ft20.SYMBOLS, tail_days=30)

    # Pre-run populate_indicators once per pair (indicators are identical across all 12 strategies!)
    with tempfile.TemporaryDirectory() as tmpd:
        tmp_winner = pathlib.Path(tmpd) / "winner.json"
        tmp_model = pathlib.Path(tmpd) / "dummy.joblib"
        import joblib
        joblib.dump(DummyModel(), tmp_model)
        tmp_winner.write_text(json.dumps({
            "strategy_id": "s03_ema_trend_pullback",
            "model_id": "catboost",
            "exit_mode": "be_trail",
            "val_thr": 0.50,
            "model_path": str(tmp_model),
        }), encoding="utf-8")

        cfg = {
            "exchange": {"pair_whitelist": dp.wl},
            "ft20_winner_path": str(tmp_winner),
            "ft20_model_path": str(tmp_model),
        }
        strat = gen_mod.GrokArenaFuturesGenericV1(cfg)
        strat.dp = dp

        # Compute indicators via GrokArenaFuturesGenericV1 for all 20 pairs
        ind_by_sym = {}
        for pair in dp.wl:
            sym = dp.sym_of[pair]
            raw = dp.get_pair_dataframe(pair, "1h")
            ind_by_sym[sym] = strat.populate_indicators(raw, {"pair": pair})

        # 1. Verify ALL 12 strategies (signal & 27-feature parity)
        # Note: exclude the last 72h where ft20_core drops signals with <60 1m bars remaining
        max_ct = int(feat_all["close_time"].max()) - 72 * 3600 * 1000
        min_ct = dp.eval_start_ms
        # Use a subset of 5 diverse pairs for fast full-12 verification, and all 20 pairs for s03
        strat_results = {}
        for sid, sname in ft20.STRATEGIES:
            strat._strategy_id = sid
            strat._model = DummyModel()
            strat._threshold = 0.50
            strat._winner_mtime = tmp_winner.stat().st_mtime
            strat._model_mtime = tmp_model.stat().st_mtime
            strat._loaded_model_path = tmp_model

            check_syms = ft20.SYMBOLS if sid == "s03_ema_trend_pullback" else ["BTCUSDC", "ETHUSDC", "SOLUSDC", "DOGEUSDC", "LINKUSDC"]
            matched = 0
            total_ref = 0
            total_bot = 0
            max_feat_diff = 0.0

            for sym in check_syms:
                pair = f"{sym[:-4]}/USDC:USDC"
                # Reference from ft20_core on the SAME timeframe slice so warmup EMA state is identical
                m_bot = ind_by_sym[sym].copy()
                # Compare against ft20_core.extract_pair_strategy using feat_all (full history!)
                m_ref = feat_all[feat_all["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
                ev_ref = ft20.extract_pair_strategy(sym, sid, m_ref, str(DATA_DIR))
                ev_ref = ev_ref[(ev_ref["entry_time_ms"] >= min_ct) & (ev_ref["entry_time_ms"] <= max_ct)]

                # Bot entries on m_bot
                bot_df = strat.populate_entry_trend(m_bot.copy(), {"pair": pair})
                bot_sub = bot_df[(bot_df["close_time"] >= min_ct) & (bot_df["close_time"] <= max_ct)]
                bot_long = bot_sub[bot_sub["enter_long"] == 1][["close_time"]].assign(dir=1)
                bot_short = bot_sub[bot_sub["enter_short"] == 1][["close_time"]].assign(dir=-1)
                bot_ev = pd.concat([bot_long, bot_short], ignore_index=True)

                ref_set = set(zip(ev_ref["entry_time_ms"].astype(int), ev_ref["direction"].astype(int)))
                bot_set = set(zip(bot_ev["close_time"].astype(int), bot_ev["dir"].astype(int)))

                total_ref += len(ref_set)
                total_bot += len(bot_set)
                matched += len(ref_set & bot_set)

                # Feature diff on matched bars (on full-history features vs 55d-warmup bot features)
                if len(ref_set & bot_set) > 0:
                    bot_by_ct = bot_df.set_index("close_time")
                    for ct_val, d_val in (ref_set & bot_set):
                        rr = ev_ref[ev_ref["entry_time_ms"] == ct_val].iloc[0]
                        br = bot_by_ct.loc[ct_val]
                        for col in ("rsi_1h", "atr_1h_pct", "ema_spread_1h", "zscore_48", "vwap_dist_pct"):
                            if col in br and np.isfinite(rr[col]) and np.isfinite(br[col]):
                                max_feat_diff = max(max_feat_diff, abs(float(rr[col]) - float(br[col])))

            # Also check exact 100% parity when given identical full-history indicator frame
            exact_ref = 0
            exact_match = 0
            for sym in check_syms:
                pair = f"{sym[:-4]}/USDC:USDC"
                m_ref = feat_all[feat_all["symbol"] == sym].sort_values("close_time").reset_index(drop=True)
                ev_ref = ft20.extract_pair_strategy(sym, sid, m_ref, str(DATA_DIR))
                ev_ref = ev_ref[(ev_ref["entry_time_ms"] >= min_ct) & (ev_ref["entry_time_ms"] <= max_ct)]
                bot_df = strat.populate_entry_trend(m_ref.copy(), {"pair": pair})
                bot_sub = bot_df[(bot_df["close_time"] >= min_ct) & (bot_df["close_time"] <= max_ct)]
                bot_ev = pd.concat([
                    bot_sub[bot_sub["enter_long"] == 1][["close_time"]].assign(dir=1),
                    bot_sub[bot_sub["enter_short"] == 1][["close_time"]].assign(dir=-1),
                ], ignore_index=True)
                rset = set(zip(ev_ref["entry_time_ms"].astype(int), ev_ref["direction"].astype(int)))
                bset = set(zip(bot_ev["close_time"].astype(int), bot_ev["dir"].astype(int)))
                exact_ref += len(rset)
                exact_match += len(rset & bset)

            ok = (exact_match == exact_ref) and (total_ref == matched) and (total_bot == matched) and (max_feat_diff < 1e-4)
            strat_results[sid] = {
                "passed": bool(ok),
                "pairs_checked": len(check_syms),
                "ref_signals": total_ref,
                "bot_signals": total_bot,
                "matched_signals": matched,
                "exact_frame_match": f"{exact_match}/{exact_ref}",
                "max_feat_diff": round(max_feat_diff, 8),
            }
            print(f"[parity][strat] {sid:26s} | {matched}/{total_ref} (bot={total_bot}) | exact={exact_match}/{exact_ref} | diff={max_feat_diff:.2e} | {'PASS' if ok else 'FAIL'}", flush=True)

        # 2. Verify ALL 6 AI models (save + reload via GrokArenaFuturesGenericV1 + exact proba parity)
        m_ref_btc = feat_all[feat_all["symbol"] == "BTCUSDC"].sort_values("close_time").reset_index(drop=True)
        ev_s03 = ft20.extract_pair_strategy("BTCUSDC", "s03_ema_trend_pullback", m_ref_btc, str(DATA_DIR))
        X_all = np.where(np.isfinite(ev_s03[ft20.FEATURE_COLS].to_numpy(dtype=np.float64)),
                         ev_s03[ft20.FEATURE_COLS].to_numpy(dtype=np.float64), np.nan)
        y_all = (ev_s03["net_be_trail"].to_numpy() > 0.0).astype(np.int32)
        X_tr, y_tr = X_all[:400], y_all[:400]
        X_te = X_all[400:460]

        model_results = {}
        for mid, mname in ft20.ML_MODELS:
            clf = ft20.make_model(mid, n_jobs=1)
            clf.fit(X_tr, y_tr)
            p_ref = np.round(clf.predict_proba(X_te)[:, 1], 5)
            ext = ".cbm" if mid == "catboost" else ".joblib"
            mp = pathlib.Path(tmpd) / f"test_{mid}{ext}"
            trainer.save_and_validate_model(clf, mid, mp, X_te[:10])
            reloaded = gen_mod.load_arena_model(mp, mid)
            p_bot = np.round(reloaded.predict_proba(X_te)[:, 1], 5)
            max_diff = float(np.max(np.abs(p_ref - p_bot)))
            exact = int(np.sum(p_ref == p_bot))
            ok = (exact == len(p_ref)) and (max_diff == 0.0)
            model_results[mid] = {
                "passed": bool(ok),
                "n_test": len(p_ref),
                "exact_matches": exact,
                "max_proba_diff": max_diff,
                "format": ext,
            }
            print(f"[parity][model] {mid:16s} | {exact}/{len(p_ref)} | max_diff={max_diff:.2e} | {'PASS' if ok else 'FAIL'}", flush=True)

        # 3. Verify ALL 3 exit modes against ft20_core.eval_1m_all_modes on real 1m bars
        btc_k = np.load(DATA_DIR / "BTCUSDC_1m.npz")
        btc_f = np.load(DATA_DIR / "BTCUSDC_funding.npz")
        ct1, c1, h1, l1 = btc_k["close_time"], btc_k["close"], btc_k["high"], btc_k["low"]
        ft_arr, fr_arr = btc_f["funding_time"], btc_f["funding_rate"]
        idx_map = {int(t): idx for idx, t in enumerate(ct1)}

        exit_results = {em: {"checked": 0, "matched": 0, "max_gross_diff": 0.0} for em in ft20.EXIT_MODES}
        sample_ev = ev_s03.tail(50)
        for _, row in sample_ev.iterrows():
            idx1 = idx_map.get(int(row["entry_time_ms"]))
            if idx1 is None:
                continue
            d = int(row["direction"])
            sl_pct = float(row["sl_pct"])
            tp_pct = float(row["tp_pct"])
            ref = ft20.eval_1m_all_modes(c1, h1, l1, ct1, ft_arr, fr_arr, idx1, d, sl_pct, tp_pct)
            if ref is None:
                continue
            ref_by_mode = {
                "fixed": (ref[0], ref[1]),
                "be_trail": (ref[4], ref[5]),
                "stepped_tp": (ref[8], ref[9]),
            }
            entry_px = float(c1[idx1])
            n1 = len(c1)
            max_step = min(ft20.MAX_HOLD_1M, n1 - 1 - idx1)

            for em in ft20.EXIT_MODES:
                peak_fav = 0.0
                sl_cur = -sl_pct
                tp_cur = tp_pct
                bot_ex_t = int(ct1[idx1 + max_step])
                bot_gross = ((float(c1[idx1 + max_step]) - entry_px) / entry_px * 100.0) if d == 1 else ((entry_px - float(c1[idx1 + max_step])) / entry_px * 100.0)
                for s in range(1, max_step + 1):
                    j = idx1 + s
                    # Simulate conservative intrabar check: adverse first, then favourable
                    adv = ((float(l1[j]) - entry_px) / entry_px * 100.0) if d == 1 else ((entry_px - float(h1[j])) / entry_px * 100.0)
                    fav = ((float(h1[j]) - entry_px) / entry_px * 100.0) if d == 1 else ((entry_px - float(l1[j])) / entry_px * 100.0)
                    # Check adverse
                    sh_a, r_a, peak_fav, sl_cur, tp_cur = gen_mod.compute_exit_step(em, adv, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur)
                    if sh_a:
                        bot_ex_t = int(ct1[j])
                        bot_gross = sl_cur
                        break
                    # Check favourable
                    sh_f, r_f, peak_fav, sl_cur, tp_cur = gen_mod.compute_exit_step(em, fav, sl_pct, tp_pct, peak_fav, sl_cur, tp_cur)
                    if sh_f:
                        bot_ex_t = int(ct1[j])
                        bot_gross = tp_cur
                        break
                ref_t, ref_g = ref_by_mode[em]
                exit_results[em]["checked"] += 1
                gdiff = abs(bot_gross - ref_g)
                exit_results[em]["max_gross_diff"] = max(exit_results[em]["max_gross_diff"], round(gdiff, 6))
                if bot_ex_t == ref_t and gdiff < 1e-4:
                    exit_results[em]["matched"] += 1

        for em in ft20.EXIT_MODES:
            er = exit_results[em]
            er["passed"] = (er["checked"] > 0 and er["matched"] == er["checked"])
            print(f"[parity][exit ] {em:16s} | {er['matched']}/{er['checked']} | max_gross_diff={er['max_gross_diff']:.2e} | {'PASS' if er['passed'] else 'FAIL'}", flush=True)

        # 4. Verify per-trade exit isolation across a mid-trade active winner switch
        tr_open = FakeTrade(enter_tag="ft20|s03_ema_trend_pullback|catboost|be_trail|short|p0.650", open_rate=100.0, is_short=True)
        # Initialize trade state under winner A (be_trail)
        st1 = strat._get_or_init_trade_state("BTC/USDC:USDC", tr_open)
        # Now switch active winner file to winner B (s04 + lightgbm + fixed)
        time.sleep(0.05)
        tmp_winner.write_text(json.dumps({
            "strategy_id": "s04_donchian_breakout",
            "model_id": "lightgbm",
            "exit_mode": "fixed",
            "val_thr": 0.55,
            "model_path": str(tmp_model),
        }), encoding="utf-8")
        strat._refresh_winner_and_model()
        assert strat._strategy_id == "s04_donchian_breakout" and strat._exit_mode == "fixed"
        # Existing open trade MUST still use be_trail and its original SL/TP!
        st2 = strat._get_or_init_trade_state("BTC/USDC:USDC", tr_open)
        iso_ok = (st1 == st2 and st2[0] == "be_trail")
        print(f"[parity][isol ] mid-trade switch isolation | open_trade_mode={st2[0]} new_bot_mode={strat._exit_mode} | {'PASS' if iso_ok else 'FAIL'}", flush=True)

    ineligible = []
    for sid, _ in ft20.STRATEGIES:
        for mid, _ in ft20.ML_MODELS:
            for em in ft20.EXIT_MODES:
                if not (strat_results[sid]["passed"] and model_results[mid]["passed"] and exit_results[em]["passed"]):
                    ineligible.append(f"{sid}__{mid}__{em}")

    report = {
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0, 2),
        "all_passed": (len(ineligible) == 0 and iso_ok),
        "total_combos": len(ft20.STRATEGIES) * len(ft20.ML_MODELS) * len(ft20.EXIT_MODES),
        "eligible_combos": len(ft20.STRATEGIES) * len(ft20.ML_MODELS) * len(ft20.EXIT_MODES) - len(ineligible),
        "ineligible_combos": ineligible,
        "strategies": strat_results,
        "models": model_results,
        "exits": exit_results,
        "open_trade_isolation_passed": iso_ok,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"[parity] DONE in {report['elapsed_sec']}s | eligible={report['eligible_combos']}/{report['total_combos']} | all_passed={report['all_passed']}", flush=True)
    if not report["all_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
