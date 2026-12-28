# Arena 4 (GB-108) — Overnight Long-Only Strategy & Long Arena Results

- Generated: `2026-12-28 04:26:08 CET`
- Selection period: `2025-11-02 14:00` .. `2026-09-28 15:00` (330d)
- Check period: `2026-09-28 15:00` .. `2026-12-27 14:00` (last 90d)
- Portfolio: simulated reference portfolio, max 2 open positions, 97% utilization, 1x leverage, 2% UTC daily loss limit.
- Costs: Futures 0.15% RT + exact historical funding; Spot 0.20% RT (0.10%/side), no funding.
- Reliable bar: beats live long in BOTH Arena periods without larger DD, positive in >= 9/16 OOS windows, random-entry p < 0.05, MC 5th percentile > -25%.

## 1. Baselines (Live s03 catboost>=0.60, be_trail, 2% UTC DLL)

| Baseline | Selection Net% (DD%, n) | Check Net% (DD%, n) | 16w Restart% | 16w Cont% | Pos Win | Trades/day |
|---|---:|---:|---:|---:|---:|---:|
| `live_fut_long` | -12.65% (12.7%, 48) | +0.00% (0.0%, 0) | -19.35% | -19.55% | 3/16 | 0.30 |
| `live_fut_full` | -1.67% (18.4%, 319) | +25.56% (8.1%, 70) | +9.25% | +6.13% | 8/16 | 1.10 |
| `live_fut_short` | +9.61% (13.9%, 275) | +25.56% (8.1%, 70) | +31.31% | +32.04% | 9/16 | 0.80 |
| `live_spot_long` | -9.96% (10.0%, 28) | +0.00% (0.0%, 0) | -19.00% | -18.26% | 3/16 | 0.16 |
| `live_comb_long` | -20.22% (20.2%, 73) | +0.00% (0.0%, 0) | -33.43% | -34.22% | 2/16 | 0.38 |

## 2. FUTURES Individual Long-Only Candidates (4231 tested)

- Passed both Arena periods vs live long side: **25**
- Passed full RELIABLE bar: **0**

### Walk-Forward #1 Pick (chosen strictly by Selection period score, zero hindsight)

- **Candidate:** `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|nogate`
- **Selection:** +56.25% (DD 8.7%, n=226, 0.69/day) | **Check (90d):** -6.15% (DD 10.8%, n=32, 0.36/day)
- **Arena Verdict vs Live Long:** `FAIL` (check_net_not_higher (-6.15 <= 0.0))
- **16 OOS Windows:** Restart +59.68%, Cont +59.37%, Pos 11/16, DD 11.2%, 0.62/day
- **Significance vs Random:** p = `0.2498` | **MC:** p5 = `-9.19%`, median = `45.74%`, dd95 = `37.03%`
- **Combined (+ Live s03 Short):** Sel +67.18% (DD 18.0%), Chk +17.36% (DD 17.3%), 16w Restart +107.84%, vs Live Full: `FAIL`
- **RELIABLE:** `NO`

### Top FUTURES Individual Candidates

| Candidate | Sel Net% (DD%, n) | Chk Net% (DD%, n) | 16w Rest% | PosW | T/day | p-val | MC p5% | Comb+Short 16w% | Arena | Reliable |
|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|nogate` | +56.2% (8.7%, 226) | -6.2% (10.8%, 32) | +59.7% | 11/16 | 0.62 | 0.2498 | -9.19 | +107.8% | FAIL | NO |
| `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|vol_confirm` | +56.2% (8.7%, 226) | -6.2% (10.8%, 32) | +59.7% | 11/16 | 0.62 | 0.2498 | -9.19 | +107.8% | FAIL | NO |
| `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|funding_low` | +55.4% (8.7%, 225) | -6.2% (10.8%, 32) | +58.7% | 11/16 | 0.62 | 0.2687 | -10.29 | +106.7% | FAIL | NO |
| `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|coin_htf_up` | +53.9% (8.9%, 205) | -7.8% (10.3%, 27) | +46.0% | 8/16 | 0.55 | 0.3556 | -13.29 | +87.2% | FAIL | NO |
| `new|L04_bb_squeeze_bo|atr_trail|catboost_reg_0.5|coin_htf_up` | +42.8% (8.4%, 80) | -2.0% (4.9%, 7) | +40.1% | 8/16 | 0.21 | 0.2018 | 12.21 | +84.4% | FAIL | NO |
| `new|L04_bb_squeeze_bo|be_trail|catboost_reg_0.0|btc_dema50_up` | +43.5% (7.7%, 136) | -8.8% (10.0%, 24) | +54.3% | 5/16 | 0.39 | 0.2597 | 10.09 | +95.5% | FAIL | NO |
| `new|L04_bb_squeeze_bo|atr_trail|catboost_reg_0.0|btc_dema50_up` | +48.5% (10.7%, 137) | -6.9% (9.9%, 23) | +44.5% | 6/16 | 0.39 | 0.4256 | -7.53 | +85.1% | FAIL | NO |
| `new|L04_bb_squeeze_bo|be_trail|none_rules_only_None|btc_dema50_up` | +45.7% (8.0%, 214) | -8.5% (12.8%, 36) | +48.6% | 7/16 | 0.62 | 0.1598 | 15.57 | +89.0% | FAIL | NO |
| `new|L04_bb_squeeze_bo|fixed_rr|catboost_reg_0.25|btc_dema50_up` | +39.0% (10.1%, 86) | +2.1% (4.4%, 16) | +41.3% | 5/16 | 0.27 | 0.3337 | -0.34 | +81.6% | PASS | NO |
| `new|L08_funding_squeeze_long|fixed_rr|catboost_0.55|btc_adx25` | +19.6% (7.6%, 31) | +8.3% (11.3%, 26) | +26.5% | 6/16 | 0.17 | 0.008 | 30.57 | +73.9% | PASS | NO |
| `ex12|s08_cs_momentum_leaders|be_trail|catboost_reg_0.2|vol_confirm` | +31.2% (12.5%, 116) | +3.6% (6.9%, 25) | +5.0% | 8/16 | 0.45 | 0.5894 | -29.49 | +41.3% | PASS | NO |
| `ex12|s05_bb_squeeze_breakout|fixed|none_rules_only_None|btc_dema50_up` | +27.8% (12.5%, 214) | +0.5% (6.1%, 34) | +23.4% | 6/16 | 0.63 | 0.4795 | -58.88 | +69.2% | PASS | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.25|vol_confirm` | +21.8% (11.6%, 143) | +2.6% (4.9%, 24) | +15.9% | 9/16 | 0.42 | 0.4755 | -24.35 | +44.2% | PASS | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.25|btc_dema50_up` | +16.2% (11.6%, 87) | +1.9% (4.9%, 20) | +11.3% | 5/16 | 0.28 | 0.5265 | -18.53 | +39.4% | PASS | NO |
| `new|L08_funding_squeeze_long|be_trail|catboost_reg_0.5|btc_adx25` | +14.3% (12.2%, 70) | +5.7% (10.3%, 42) | +27.0% | 7/16 | 0.28 | 0.05 | -18.56 | +68.7% | PASS | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.25|nogate` | +10.3% (11.6%, 147) | +2.6% (4.9%, 24) | +5.0% | 8/16 | 0.43 | 0.5634 | -30.18 | +30.7% | PASS | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.25|coin_htf_up` | +10.3% (11.6%, 147) | +2.6% (4.9%, 24) | +5.0% | 8/16 | 0.43 | 0.5634 | -30.18 | +30.7% | PASS | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.25|funding_low` | +10.3% (11.6%, 147) | +2.6% (4.9%, 24) | +5.0% | 8/16 | 0.43 | 0.5634 | -30.18 | +30.7% | PASS | NO |
| `new|L08_funding_squeeze_long|fixed_rr|catboost_0.6|nogate` | +8.9% (12.1%, 54) | +4.5% (11.4%, 24) | +12.6% | 6/16 | 0.23 | 0.047 | -9.86 | +58.2% | PASS | NO |
| `new|L08_funding_squeeze_long|fixed_rr|catboost_0.6|funding_low` | +8.9% (12.1%, 54) | +4.5% (11.4%, 24) | +12.6% | 6/16 | 0.23 | 0.047 | -9.86 | +58.2% | PASS | NO |

## 2. SPOT Individual Long-Only Candidates (1769 tested)

- Passed both Arena periods vs live long side: **19**
- Passed full RELIABLE bar: **0**

### Walk-Forward #1 Pick (chosen strictly by Selection period score, zero hindsight)

- **Candidate:** `new|L06_ema20_strong_pullback|atr_trail|catboost_reg_0.5|vol_confirm`
- **Selection:** +24.07% (DD 5.3%, n=32, 0.10/day) | **Check (90d):** +9.33% (DD 2.0%, n=12, 0.13/day)
- **Arena Verdict vs Live Long:** `FAIL` (check_trades<15 (12))
- **16 OOS Windows:** Restart +34.81%, Cont +34.79%, Pos 8/16, DD 5.3%, 0.10/day
- **Significance vs Random:** p = `0.0529` | **MC:** p5 = `15.59%`, median = `34.88%`, dd95 = `8.77%`
- **Combined (+ Live s03 Short):** Sel +37.88% (DD 11.1%), Chk +37.12% (DD 7.4%), 16w Restart +79.85%, vs Live Full: `PASS`
- **RELIABLE:** `NO`

### Top SPOT Individual Candidates

| Candidate | Sel Net% (DD%, n) | Chk Net% (DD%, n) | 16w Rest% | PosW | T/day | p-val | MC p5% | Comb+Short 16w% | Arena | Reliable |
|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|
| `new|L06_ema20_strong_pullback|atr_trail|catboost_reg_0.5|vol_confirm` | +24.1% (5.3%, 32) | +9.3% (2.0%, 12) | +34.8% | 8/16 | 0.10 | 0.0529 | 15.59 | +79.8% | FAIL | NO |
| `new|L10_rs_breakout_leader|time_stop|catboost_reg_0.25|nogate` | +21.7% (5.3%, 49) | +6.2% (0.0%, 3) | +28.5% | 6/16 | 0.11 | 0.031 | 19.93 | +69.9% | FAIL | NO |
| `new|L10_rs_breakout_leader|time_stop|catboost_reg_0.25|btc_dema50_up` | +21.7% (5.3%, 49) | +6.2% (0.0%, 3) | +28.5% | 6/16 | 0.11 | 0.031 | 19.93 | +69.9% | FAIL | NO |
| `new|L01_donchian_trend|be_trail|catboost_reg_0.0|btc_dema50_up` | +34.3% (11.9%, 101) | -8.9% (9.3%, 16) | +18.1% | 5/16 | 0.29 | 0.3676 | -16.17 | +48.2% | FAIL | NO |
| `new|L06_ema20_strong_pullback|time_stop|catboost_reg_0.0|btc_dema50_up_adx25` | +23.5% (8.2%, 76) | +0.9% (5.9%, 14) | +18.7% | 6/16 | 0.20 | 0.2757 | -5.96 | +55.7% | FAIL | NO |
| `new|L06_ema20_strong_pullback|time_stop|catboost_reg_0.0|vol_confirm` | +20.9% (6.2%, 76) | +1.4% (11.0%, 23) | +19.8% | 8/16 | 0.23 | 0.2068 | -6.87 | +61.9% | FAIL | NO |
| `new|L06_ema20_strong_pullback|time_stop|catboost_reg_0.0|btc_dema50_up` | +25.1% (7.7%, 152) | -1.0% (7.8%, 36) | +13.9% | 7/16 | 0.45 | 0.4436 | -22.77 | +45.4% | FAIL | NO |
| `new|L10_rs_breakout_leader|time_stop|catboost_reg_0.25|vol_confirm` | +16.9% (6.4%, 39) | +6.2% (0.0%, 3) | +24.1% | 6/16 | 0.09 | 0.045 | 14.11 | +57.7% | FAIL | NO |
| `new|L05_vcp_breakout|fixed_rr|none_rules_only_None|coin_htf_up` | +14.8% (8.4%, 72) | +20.3% (2.8%, 23) | +40.5% | 8/16 | 0.21 | 0.1349 | 12.85 | +80.9% | PASS | NO |
| `new|L06_ema20_strong_pullback|time_stop|catboost_reg_0.25|btc_dema50_up` | +12.4% (5.6%, 56) | +10.3% (3.6%, 16) | +18.5% | 4/16 | 0.19 | 0.3257 | -10.21 | +54.2% | PASS | NO |
| `new|L06_ema20_strong_pullback|atr_trail|catboost_reg_0.25|vol_confirm` | +12.4% (8.0%, 62) | +1.8% (7.6%, 23) | +12.9% | 8/16 | 0.18 | 0.3277 | -4.45 | +64.3% | PASS | NO |
| `new|L06_ema20_strong_pullback|time_stop|catboost_reg_0.25|vol_confirm` | +9.6% (6.0%, 36) | +4.2% (6.6%, 16) | +14.4% | 8/16 | 0.12 | 0.1938 | -3.42 | +55.5% | PASS | NO |
| `new|L05_vcp_breakout|fixed_rr|catboost_reg_0.0|nogate` | +10.6% (8.9%, 49) | +3.2% (4.9%, 24) | +8.4% | 7/16 | 0.17 | 0.2947 | -8.63 | +35.4% | PASS | NO |
| `new|L05_vcp_breakout|fixed_rr|catboost_reg_0.0|vol_confirm` | +10.6% (8.9%, 49) | +3.2% (4.9%, 24) | +8.4% | 7/16 | 0.17 | 0.2947 | -8.63 | +35.4% | PASS | NO |
| `new|L05_vcp_breakout|be_trail|none_rules_only_None|coin_htf_up` | +6.2% (5.8%, 74) | +30.9% (1.8%, 22) | +41.9% | 10/16 | 0.21 | 0.0849 | 16.18 | +76.5% | PASS | NO |
| `new|L03_rsi2_uptrend_dip|atr_trail|catboost_reg_0.0|vol_confirm` | +7.5% (9.9%, 111) | +21.1% (3.3%, 20) | +22.5% | 9/16 | 0.31 | 0.3696 | -27.75 | +57.7% | PASS | NO |
| `new|L05_vcp_breakout|time_stop|none_rules_only_None|coin_htf_up` | +3.9% (6.4%, 75) | +14.8% (1.8%, 23) | +20.5% | 9/16 | 0.21 | 0.1538 | 4.35 | +58.3% | PASS | NO |
| `new|L06_ema20_strong_pullback|atr_trail|catboost_reg_0.5|coin_htf_up` | +4.1% (9.7%, 74) | +10.3% (2.7%, 20) | +9.8% | 10/16 | 0.21 | 0.2817 | -4.45 | +48.1% | PASS | NO |
| `new|L06_ema20_strong_pullback|atr_trail|catboost_reg_0.5|nogate` | +3.3% (9.7%, 76) | +10.3% (2.7%, 20) | +8.6% | 10/16 | 0.22 | 0.3267 | -7.76 | +47.4% | PASS | NO |
| `new|L05_vcp_breakout|be_trail|catboost_0.55|nogate` | +1.9% (6.8%, 58) | +4.5% (8.0%, 24) | +9.9% | 9/16 | 0.19 | 0.3157 | -9.82 | +56.0% | PASS | NO |

## 3. Long Arena (Weekly Walk-Forward Competition) & Creative Long Systems

Covers Futures (39), Spot (31), and Combined (70 coins, shared max 2). Weekly Long Arena uses strictly past closed trades (< t) with two-period swap rules.

| System | Univ | Swaps | Sel Net% (DD%, n) | Chk Net% (DD%, n) | 16w Rest% | PosW | T/day | p-val | MC p5% | Comb+Short 16w% | Comb Verdict | Arena | Reliable |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|:---:|
| `long_arena|futures|arena_std` | futures | 8 | -20.9% (21.9%, 90) | +3.6% (1.8%, 5) | -25.9% | 3/16 | 0.36 | 0.8342 | -46.86 | +0.7% | FAIL | FAIL | NO |
| `long_arena|futures|arena_min_trades` | futures | 4 | -19.5% (21.7%, 77) | +3.6% (1.8%, 5) | -20.0% | 2/16 | 0.33 | 0.7712 | -41.27 | +4.2% | FAIL | FAIL | NO |
| `long_arena|futures|arena_sig` | futures | 3 | -23.1% (24.2%, 90) | +3.6% (1.8%, 5) | -27.9% | 2/16 | 0.39 | 0.8242 | -56.52 | -7.4% | FAIL | FAIL | NO |
| `long_arena|futures|arena_cash_allowed` | futures | 10 | +54.1% (24.0%, 213) | -19.0% (19.5%, 31) | +12.1% | 4/16 | 0.60 | 0.5445 | -41.88 | +51.4% | FAIL | FAIL | NO |
| `long_arena|spot|arena_std` | spot | 6 | -36.4% (36.4%, 198) | -7.3% (7.6%, 15) | -38.5% | 3/16 | 0.50 | 0.9331 | -62.03 | -22.4% | FAIL | FAIL | NO |
| `long_arena|spot|arena_min_trades` | spot | 5 | -34.0% (35.0%, 181) | -4.4% (5.6%, 19) | -34.1% | 5/16 | 0.48 | 0.8442 | -53.14 | -17.1% | FAIL | FAIL | NO |
| `long_arena|spot|arena_sig` | spot | 2 | -26.2% (27.1%, 127) | -2.7% (2.9%, 5) | -27.5% | 4/16 | 0.36 | 0.8292 | -48.2 | -10.9% | FAIL | FAIL | NO |
| `long_arena|spot|arena_cash_allowed` | spot | 11 | -3.1% (8.9%, 49) | -5.6% (5.6%, 17) | -4.7% | 6/16 | 0.19 | 0.5734 | -23.03 | +25.6% | FAIL | FAIL | NO |
| `long_arena|combined|arena_std` | combined | 3 | -29.9% (29.9%, 104) | +3.6% (1.8%, 5) | -22.3% | 5/16 | 0.29 | 0.7313 | -34.75 | -4.4% | FAIL | FAIL | NO |
| `long_arena|combined|arena_min_trades` | combined | 6 | -34.5% (34.5%, 120) | +3.6% (1.8%, 5) | -35.4% | 2/16 | 0.43 | 0.8671 | -54.78 | -19.3% | FAIL | FAIL | NO |
| `long_arena|combined|arena_sig` | combined | 3 | -29.9% (29.9%, 104) | +3.6% (1.8%, 5) | -27.6% | 4/16 | 0.38 | 0.7363 | -38.16 | -9.6% | FAIL | FAIL | NO |
| `long_arena|combined|arena_cash_allowed` | combined | 3 | -29.9% (29.9%, 104) | +3.6% (1.8%, 5) | -22.3% | 5/16 | 0.29 | 0.7313 | -34.75 | -4.4% | FAIL | FAIL | NO |
| `creative|futures|ens_vote2_be_trail_nogate` | futures | - | -71.9% (72.7%, 865) | -15.3% (22.9%, 162) | -78.9% | 2/16 | 2.42 | 0.7453 | -97.21 | -65.9% | FAIL | FAIL | NO |
| `creative|futures|ens_vote2_be_trail_btc_dema50_up` | futures | - | -37.8% (39.9%, 375) | -8.3% (12.1%, 70) | -48.5% | 2/16 | 1.08 | 0.7283 | -76.58 | -37.9% | FAIL | FAIL | NO |
| `creative|futures|ens_vote2_atr_trail_btc_dema50_up` | futures | - | +4.2% (36.2%, 329) | -0.2% (11.0%, 59) | -4.0% | 4/16 | 0.95 | 0.7343 | -73.32 | +9.1% | FAIL | FAIL | NO |
| `creative|futures|ens_vote3_be_trail_nogate` | futures | - | -1.2% (31.2%, 398) | -17.0% (17.0%, 61) | -16.1% | 5/16 | 1.05 | 0.4815 | -47.57 | +0.8% | FAIL | FAIL | NO |
| `creative|futures|regime_switch_long` | futures | - | +4.7% (15.2%, 114) | +2.2% (4.1%, 24) | -4.7% | 6/16 | 0.40 | 0.6374 | -51.36 | +21.9% | FAIL | FAIL | NO |
| `creative|futures|btc_led_impulse_be_trail` | futures | - | -17.9% (17.9%, 96) | -15.5% (15.5%, 13) | -32.1% | 2/16 | 0.26 | 0.961 | -66.72 | -10.4% | FAIL | FAIL | NO |
| `creative|futures|btc_led_impulse_atr_trail` | futures | - | +15.0% (14.0%, 102) | -14.6% (14.6%, 11) | -1.5% | 5/16 | 0.27 | 0.8821 | -62.73 | +29.7% | FAIL | FAIL | NO |
| `creative|spot|ens_vote2_be_trail_nogate` | spot | - | -51.9% (53.6%, 956) | +12.7% (20.2%, 185) | -59.0% | 4/16 | 2.60 | 0.9311 | -97.52 | -49.8% | FAIL | FAIL | NO |
| `creative|spot|ens_vote2_be_trail_btc_dema50_up` | spot | - | -2.2% (20.8%, 457) | +19.0% (7.9%, 81) | +3.0% | 5/16 | 1.27 | 0.9491 | -90.02 | +36.4% | FAIL | FAIL | NO |
| `creative|spot|ens_vote2_atr_trail_btc_dema50_up` | spot | - | -19.4% (30.3%, 408) | +5.4% (8.7%, 75) | -24.1% | 4/16 | 1.15 | 0.9311 | -93.47 | -2.2% | FAIL | FAIL | NO |
| `creative|spot|ens_vote3_be_trail_nogate` | spot | - | -44.3% (45.6%, 380) | -6.4% (20.9%, 64) | -59.7% | 4/16 | 1.02 | 0.98 | -80.74 | -47.4% | FAIL | FAIL | NO |
| `creative|spot|regime_switch_long` | spot | - | +2.7% (16.4%, 132) | -0.9% (1.5%, 5) | +5.3% | 5/16 | 0.38 | 0.3626 | -37.69 | +36.3% | FAIL | FAIL | NO |
| `creative|spot|btc_led_impulse_be_trail` | spot | - | -29.6% (29.6%, 92) | -7.3% (9.1%, 22) | -39.6% | 2/16 | 0.27 | 0.985 | -76.39 | -20.4% | FAIL | FAIL | NO |
| `creative|spot|btc_led_impulse_atr_trail` | spot | - | -22.8% (26.5%, 91) | -1.9% (9.2%, 24) | -27.9% | 2/16 | 0.27 | 0.953 | -77.08 | -5.0% | FAIL | FAIL | NO |
| `creative|combined|ens_vote2_be_trail_btc_dema50_up` | combined | - | -24.8% (37.8%, 480) | -3.7% (12.8%, 104) | -45.2% | 1/16 | 1.41 | 0.9111 | -97.0 | -19.8% | FAIL | FAIL | NO |
| `creative|combined|regime_switch_long` | combined | - | +4.1% (10.9%, 55) | +2.2% (4.1%, 24) | +10.0% | 7/16 | 0.26 | 0.1299 | -10.35 | +41.6% | FAIL | PASS | NO |

## 4. Final Single Recommendation

**NO SETUP PASSED ALL CRITERIA.** None of the individual strategies, gated existing strategies, weekly Long Arena variants, or creative long systems simultaneously beat live s03 long in both Arena periods without larger DD, stayed positive in >=9/16 windows, achieved p < 0.05 vs random, and kept MC p5 > -25%. Do NOT deploy a new live long strategy automatically; review the top candidates in Sections 2 and 3 before any live deployment.
