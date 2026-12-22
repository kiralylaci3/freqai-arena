-- PostgreSQL schema for freqai_hub (bot snapshots, experiment runs, model trainings & promotions)
-- Idempotent: safe to run multiple times.

CREATE TABLE IF NOT EXISTS bot_snapshots (
    id serial PRIMARY KEY,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    host_name text NOT NULL,
    strategy_name text NOT NULL,
    mode text NOT NULL,
    total_balance_usdc double precision,
    free_balance_usdc double precision,
    open_trades integer,
    closed_profit_usdc double precision,
    all_profit_usdc double precision,
    winrate_pct double precision
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id serial PRIMARY KEY,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    host_name text NOT NULL,
    strategy_name text NOT NULL,
    strategy_version text DEFAULT 'v1' NOT NULL,
    freqai_model text NOT NULL,
    timeframe text NOT NULL,
    timerange text,
    mode text NOT NULL CHECK (mode IN ('backtest', 'dry_run', 'live')),
    trades_count integer DEFAULT 0 NOT NULL,
    wins integer DEFAULT 0 NOT NULL,
    losses integer DEFAULT 0 NOT NULL,
    winrate_pct double precision,
    profit_usdc double precision,
    profit_pct double precision,
    max_drawdown_pct double precision,
    sharpe double precision,
    params_json jsonb,
    notes text
);

CREATE TABLE IF NOT EXISTS model_promotions (
    id serial PRIMARY KEY,
    created_at timestamp with time zone DEFAULT now(),
    old_model text,
    new_model text,
    old_score double precision,
    new_score double precision,
    winning_run_id integer,
    action text NOT NULL,
    reason text,
    verified_active boolean
);

CREATE TABLE IF NOT EXISTS model_trainings (
    id serial PRIMARY KEY,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    host_name text NOT NULL,
    strategy_name text NOT NULL,
    freqai_model text NOT NULL,
    pair text NOT NULL,
    train_seconds double precision,
    features_count integer,
    samples_count integer,
    metrics_json jsonb
);
