# Arena 4 (GB-108) — Overnight Long-Only Strategy & Separate Long Arena (TEST ONLY)

**STRICTLY TEST ONLY** — does not touch live bots (`freqtrade-arena-live.service`, `freqtrade-arena-live-spot.service`), configs, strategies, DB, `results/active_winner_futures.json`, or the weekly Arena timers.

## Chained Overnight Queue (`run_queue.sh`)
Runs under transient systemd user unit `freqtrade-arena4-overnight.service` (`Nice=15`, `IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`, `CPUQuota=65%`, 4 workers).
Waits for Monday 2026-12-28 03:00 CET `freqtrade-arena-weekly.service` completion (hard fallback: 05:30 CET).

1. **Stage 1 (`stage1_context.py`):** Causal 1h market & coin context/gates (closed-day BTC daily EMA50, BTC 1h ADX14, coin 1h ADX14, RSI-2, 4h+1d HTF trend, ATR contraction, causal funding rate, volume confirmation).
2. **Stage 2 (`stage2_existing12_gated.py`):** Long-only variants of all 12 existing Arena strategies on Futures (39, 0.15% RT + funding) across 10 gates, plus 6 diverse existing strategies on Spot (31, 0.20% RT).
3. **Stage 3 (`stage3_new_long_strats.py`):** 10 low-parameter, fixed-ahead long strategies (`L01..L10`) x 4 conservative 1m exit modes (`be_trail`, `atr_trail`, `fixed_rr` 1:2.5, `time_stop` 24h) + random-entry long pools for all 4 exits on Futures & Spot.
4. **Stage 4 (`stage4_ml_long_models.py`):** Purged walk-forward CatBoost classifier (`0.55–0.70`) and regressor (`0.0–0.50`) on all 10 new strategies + pooled ensemble across all 4 exits.
5. **Stage 5 (`stage5_long_arena.py`):**
   - **Separate Weekly Walk-Forward Long-Only Arena** across Futures (39), Spot (31), and Combined (70 coins, shared max 2) with 4 swap-rule variants: `arena_std` (live two-period no-larger-DD rule), `arena_min_trades` (25/10 trades + 2% margin), `arena_sig` (t >= 1.65 / p < 0.05 on past trades), and `arena_cash_allowed` (goes to CASH if no candidate is profitable in both past sub-periods).
   - **Creative Low-Parameter Long Systems:** Confluence voting ensembles (`>=2` / `>=3` strategies firing within 2h), walk-forward BTC-regime long switcher (Bull-Trend / Bull-Range / Bear->CASH), and BTC-led 4h impulse altcoin RS trigger.
6. **Stage 6 (`evaluate.py`):** Full judging suite writing `RESULTS.md` (with dedicated **Long Arena** section + **Final Single Recommendation**) and `results.json`.

## Morning Check & Logs
- **Outputs:** `~/freqtrade/arena4/RESULTS.md` and `~/freqtrade/arena4/results.json`
- **Log & markers:** `~/freqtrade/arena4/overnight.log`, `~/freqtrade/arena4/DONE` (or `FAILED`)
- **Manual re-evaluation:** `~/freqtrade/.venv/bin/python ~/freqtrade/arena4/evaluate.py`
