#!/usr/bin/env bash
set -euo pipefail

export TZ="Europe/Budapest"
export OMP_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export MKL_NUM_THREADS=1
export PYTHONUNBUFFERED=1

A4="$HOME/freqtrade/arena4"
PY="$HOME/freqtrade/.venv/bin/python"
LOG="$A4/overnight.log"

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] $*" | tee -a "$LOG"
}

cd "$A4"
rm -f "$A4/DONE" "$A4/FAILED"

TARGET_START_EPOCH=$(date -d "2026-12-28 03:00:00" +%s)
FALLBACK_EPOCH=$(date -d "2026-12-28 05:30:00" +%s)

log "=== Arena 4 overnight runner started (PID $$) ==="
log "Waiting for Mon 2026-12-28 03:00 CET weekly Arena run to finish (hard fallback: 05:30 CET)..."

while true; do
  NOW=$(date +%s)
  if [ "$NOW" -lt "$((TARGET_START_EPOCH + 90))" ]; then
    sleep 30
    continue
  fi

  WEEKLY_PROC=$(pgrep -f '[w]eekly_arena_retest.py' || true)
  UNIT_STATE=$(systemctl --user show freqtrade-arena-weekly.service -p ActiveState --value 2>/dev/null || echo "unknown")
  UNIT_START_STR=$(systemctl --user show freqtrade-arena-weekly.service -p ExecMainStartTimestamp --value 2>/dev/null || echo "")

  RAN_TODAY=0
  if [ -n "$UNIT_START_STR" ] && [ "$UNIT_START_STR" != "n/a" ]; then
    START_EP=$(date -d "$UNIT_START_STR" +%s 2>/dev/null || echo "0")
    if [ "$START_EP" -ge "$((TARGET_START_EPOCH - 60))" ]; then
      RAN_TODAY=1
    fi
  fi

  if [ "$RAN_TODAY" -eq 1 ] && [ "$UNIT_STATE" != "active" ] && [ "$UNIT_STATE" != "activating" ] && [ -z "$WEEKLY_PROC" ]; then
    log "Detected weekly Arena completion (state=$UNIT_STATE, started='$UNIT_START_STR'). Starting Arena 4 pipeline!"
    break
  fi

  if [ "$NOW" -ge "$FALLBACK_EPOCH" ] && [ -z "$WEEKLY_PROC" ]; then
    log "Reached 05:30 CET hard fallback (state=$UNIT_STATE, ran_today=$RAN_TODAY, no weekly proc). Starting Arena 4 pipeline!"
    break
  fi

  sleep 30
done

sleep 15

run_stage() {
  local name="$1"
  shift
  log "--- Starting $name ---"
  if nice -n 15 ionice -c 2 -n 7 "$@" >> "$LOG" 2>&1; then
    log "--- Finished $name (OK) ---"
  else
    local rc=$?
    log "!!! FAILED $name (exit=$rc) !!!"
    echo "$name failed with exit $rc at $(date)" > "$A4/FAILED"
    exit $rc
  fi
}

run_stage "Stage 1: Causal Context & Gates" "$PY" "$A4/stage1_context.py"
run_stage "Stage 2: Existing 12 Arena Strategies (Long-Only + Gates)" "$PY" "$A4/stage2_existing12_gated.py"
run_stage "Stage 3: 10 New Long Strategies + 4 Exits + Random Pools" "$PY" "$A4/stage3_new_long_strats.py" --workers 4
run_stage "Stage 4: Walk-Forward CatBoost Long-Only ML Models" "$PY" "$A4/stage4_ml_long_models.py" --workers 4
run_stage "Stage 5: Separate Weekly Long-Only Arena & Creative Long Systems" "$PY" "$A4/stage5_long_arena.py"
run_stage "Stage 6: Full Evaluation, Long Arena Report, Significance & Monte Carlo" "$PY" "$A4/evaluate.py"

echo "Completed at $(date '+%Y-%m-%d %H:%M:%S %Z')" > "$A4/DONE"
log "=== Arena 4 overnight pipeline COMPLETED successfully! Results: $A4/RESULTS.md ==="
