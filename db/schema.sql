-- FreqAI Arena PostgreSQL schema (DDL only, no data). pg_dump -s --no-owner --no-privileges
--
-- PostgreSQL database dump
--



-- Dumped from database version 18.7 (Ubuntu 18.7-0ubuntu0.26.04.1)
-- Dumped by pg_dump version 18.7 (Ubuntu 18.7-0ubuntu0.26.04.1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: arena_auto_workers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.arena_auto_workers (
    worker_id text NOT NULL,
    hostname text NOT NULL,
    os_family text NOT NULL,
    pid integer NOT NULL,
    status text NOT NULL,
    current_tid text,
    current_job_id text,
    last_seen timestamp with time zone DEFAULT now(),
    jobs_done integer DEFAULT 0 NOT NULL
);


--
-- Name: arena_code_bundles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.arena_code_bundles (
    code_set text NOT NULL,
    code_hash text NOT NULL,
    files_json jsonb NOT NULL,
    manifest_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now()
);


--
-- Name: arena_tournaments; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.arena_tournaments (
    tournament_id text NOT NULL,
    code_set text NOT NULL,
    code_hash text NOT NULL,
    xgb_pin_os text NOT NULL,
    lease_sec integer DEFAULT 60 NOT NULL,
    priority integer DEFAULT 100 NOT NULL,
    created_at timestamp with time zone DEFAULT now(),
    state text DEFAULT 'queued'::text NOT NULL,
    eval_spec_json jsonb,
    result_path text,
    completed_at timestamp with time zone,
    data_hash text,
    expected_extract_jobs integer,
    CONSTRAINT arena_tournaments_xgb_pin_os_check CHECK ((xgb_pin_os = ANY (ARRAY['windows'::text, 'linux'::text])))
);


--
-- Name: ft20_extract_blobs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ft20_extract_blobs (
    tournament_id text NOT NULL,
    strategy_id text NOT NULL,
    symbol text NOT NULL,
    row_count integer NOT NULL,
    result_hash text NOT NULL,
    parquet_bytes bytea NOT NULL
);


--
-- Name: ft20_jobs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ft20_jobs (
    tournament_id text NOT NULL,
    job_id text NOT NULL,
    stage text NOT NULL,
    payload_json text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    worker_id text,
    attempt integer DEFAULT 0 NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    lease_expires_at timestamp with time zone,
    duration_ms integer,
    result_hash text,
    result_json text,
    error_msg text
);


--
-- Name: jobs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.jobs (
    job_id integer NOT NULL,
    tournament_id text NOT NULL,
    strategy_id text NOT NULL,
    model_id text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    priority integer DEFAULT 0 NOT NULL,
    worker_id text,
    claimed_at timestamp with time zone,
    heartbeat_at timestamp with time zone,
    finished_at timestamp with time zone,
    attempts integer DEFAULT 0 NOT NULL,
    error_msg text,
    CONSTRAINT jobs_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'running'::text, 'done'::text, 'failed'::text])))
);


--
-- Name: jobs_job_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.jobs_job_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: jobs_job_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.jobs_job_id_seq OWNED BY public.jobs.job_id;


--
-- Name: models; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.models (
    model_id text NOT NULL,
    name text NOT NULL,
    family text NOT NULL,
    enabled boolean DEFAULT true NOT NULL
);


--
-- Name: runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.runs (
    run_id integer NOT NULL,
    job_id integer,
    tournament_id text NOT NULL,
    strategy_id text NOT NULL,
    model_id text NOT NULL,
    worker_id text,
    p1_signals integer,
    p1_trades integer,
    p1_wr double precision,
    p1_cum_net double precision,
    p1_pf double precision,
    p1_max_dd double precision,
    p1_auc double precision,
    p2_signals integer,
    p2_trades integer,
    p2_wr double precision,
    p2_cum_net double precision,
    p2_pf double precision,
    p2_max_dd double precision,
    p2_auc double precision,
    val_threshold double precision,
    passed_dual_oos boolean DEFAULT false NOT NULL,
    score double precision,
    details_json jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: strategies; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.strategies (
    strategy_id text NOT NULL,
    name text NOT NULL,
    family text NOT NULL,
    description text,
    enabled boolean DEFAULT true NOT NULL
);


--
-- Name: leaderboard; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.leaderboard AS
 SELECT r.run_id,
    r.tournament_id,
    r.strategy_id,
    s.name AS strategy_name,
    s.family AS strategy_family,
    r.model_id,
    m.name AS model_name,
    r.worker_id,
    r.p1_trades,
    round((r.p1_wr)::numeric, 2) AS p1_wr,
    round((r.p1_cum_net)::numeric, 2) AS p1_cum_net,
    round((r.p1_pf)::numeric, 3) AS p1_pf,
    round((r.p1_max_dd)::numeric, 2) AS p1_max_dd,
    round((r.p1_auc)::numeric, 4) AS p1_auc,
    r.p2_trades,
    round((r.p2_wr)::numeric, 2) AS p2_wr,
    round((r.p2_cum_net)::numeric, 2) AS p2_cum_net,
    round((r.p2_pf)::numeric, 3) AS p2_pf,
    round((r.p2_max_dd)::numeric, 2) AS p2_max_dd,
    round((r.p2_auc)::numeric, 4) AS p2_auc,
    r.passed_dual_oos,
    round((r.score)::numeric, 4) AS score,
    r.created_at
   FROM ((public.runs r
     JOIN public.strategies s ON ((s.strategy_id = r.strategy_id)))
     JOIN public.models m ON ((m.model_id = r.model_id)))
  ORDER BY r.passed_dual_oos DESC, LEAST(COALESCE(r.p1_pf, (0)::double precision), COALESCE(r.p2_pf, (0)::double precision)) DESC, (COALESCE(r.p1_cum_net, ('-999'::integer)::double precision) + COALESCE(r.p2_cum_net, ('-999'::integer)::double precision)) DESC;


--
-- Name: runs_run_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.runs_run_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: runs_run_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.runs_run_id_seq OWNED BY public.runs.run_id;


--
-- Name: workers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workers (
    worker_id text NOT NULL,
    hostname text NOT NULL,
    os_info text,
    cpu_cores integer,
    status text DEFAULT 'online'::text NOT NULL,
    current_job_id integer,
    last_heartbeat timestamp with time zone DEFAULT now() NOT NULL,
    jobs_completed integer DEFAULT 0 NOT NULL
);


--
-- Name: jobs job_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs ALTER COLUMN job_id SET DEFAULT nextval('public.jobs_job_id_seq'::regclass);


--
-- Name: runs run_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs ALTER COLUMN run_id SET DEFAULT nextval('public.runs_run_id_seq'::regclass);


--
-- Name: arena_auto_workers arena_auto_workers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.arena_auto_workers
    ADD CONSTRAINT arena_auto_workers_pkey PRIMARY KEY (worker_id);


--
-- Name: arena_code_bundles arena_code_bundles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.arena_code_bundles
    ADD CONSTRAINT arena_code_bundles_pkey PRIMARY KEY (code_set, code_hash);


--
-- Name: arena_tournaments arena_tournaments_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.arena_tournaments
    ADD CONSTRAINT arena_tournaments_pkey PRIMARY KEY (tournament_id);


--
-- Name: ft20_extract_blobs ft20_extract_blobs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ft20_extract_blobs
    ADD CONSTRAINT ft20_extract_blobs_pkey PRIMARY KEY (tournament_id, strategy_id, symbol);


--
-- Name: ft20_jobs ft20_jobs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ft20_jobs
    ADD CONSTRAINT ft20_jobs_pkey PRIMARY KEY (tournament_id, job_id);


--
-- Name: jobs jobs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (job_id);


--
-- Name: jobs jobs_tournament_id_strategy_id_model_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_tournament_id_strategy_id_model_id_key UNIQUE (tournament_id, strategy_id, model_id);


--
-- Name: models models_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.models
    ADD CONSTRAINT models_pkey PRIMARY KEY (model_id);


--
-- Name: runs runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (run_id);


--
-- Name: strategies strategies_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.strategies
    ADD CONSTRAINT strategies_pkey PRIMARY KEY (strategy_id);


--
-- Name: workers workers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workers
    ADD CONSTRAINT workers_pkey PRIMARY KEY (worker_id);


--
-- Name: idx_ft20_jobs_claim; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ft20_jobs_claim ON public.ft20_jobs USING btree (tournament_id, stage, status, lease_expires_at);


--
-- Name: idx_jobs_status_prio; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_jobs_status_prio ON public.jobs USING btree (status, priority DESC, job_id);


--
-- Name: arena_tournaments arena_tournaments_code_set_code_hash_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.arena_tournaments
    ADD CONSTRAINT arena_tournaments_code_set_code_hash_fkey FOREIGN KEY (code_set, code_hash) REFERENCES public.arena_code_bundles(code_set, code_hash);


--
-- Name: jobs jobs_model_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_model_id_fkey FOREIGN KEY (model_id) REFERENCES public.models(model_id);


--
-- Name: jobs jobs_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_strategy_id_fkey FOREIGN KEY (strategy_id) REFERENCES public.strategies(strategy_id);


--
-- Name: jobs jobs_worker_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_worker_id_fkey FOREIGN KEY (worker_id) REFERENCES public.workers(worker_id);


--
-- Name: runs runs_job_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.jobs(job_id);


--
-- Name: runs runs_model_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_model_id_fkey FOREIGN KEY (model_id) REFERENCES public.models(model_id);


--
-- Name: runs runs_strategy_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_strategy_id_fkey FOREIGN KEY (strategy_id) REFERENCES public.strategies(strategy_id);


--
-- PostgreSQL database dump complete
--




CREATE TABLE IF NOT EXISTS public.workers (
    worker_id text PRIMARY KEY,
    hostname text NOT NULL,
    os_info text,
    cpu_cores integer,
    status text DEFAULT 'online' NOT NULL,
    current_job_id integer,
    last_heartbeat timestamp with time zone DEFAULT now() NOT NULL,
    jobs_completed integer DEFAULT 0 NOT NULL
);
