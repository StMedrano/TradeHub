-- Run as the maintenance owner of the private TradeHub schema.
CREATE SCHEMA IF NOT EXISTS tradehub;
REVOKE ALL ON SCHEMA tradehub FROM PUBLIC;

-- Preserve existing single-user rows under a reserved, non-sign-in owner.
DO $migration$
DECLARE
    relation text;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'trade_proposals', 'trade_proposal_details', 'audit_events',
        'underlying_pauses', 'simulation_positions', 'market_scan_runs',
        'market_scan_symbols', 'market_opportunity_snapshots'
    ] LOOP
        IF to_regclass(format('tradehub.%I', relation)) IS NOT NULL THEN
            EXECUTE format(
                'ALTER TABLE tradehub.%I ADD COLUMN IF NOT EXISTS owner_id varchar(36) NOT NULL DEFAULT %L',
                relation, '00000000-0000-0000-0000-000000000000'
            );
            EXECUTE format('ALTER TABLE tradehub.%I ALTER COLUMN owner_id DROP DEFAULT', relation);
        END IF;
    END LOOP;
END;
$migration$;

CREATE TABLE IF NOT EXISTS tradehub.trade_proposals (
	id VARCHAR(64) NOT NULL,
	underlying VARCHAR(16) NOT NULL,
	strategy VARCHAR(32) NOT NULL,
	contracts INTEGER NOT NULL,
	known_max_loss FLOAT NOT NULL,
	status VARCHAR(32) NOT NULL,
	approved_by VARCHAR(128),
	approval_note TEXT,
	risk_reasons TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposals_underlying ON tradehub.trade_proposals (underlying);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposals_owner_id ON tradehub.trade_proposals (owner_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposals_status ON tradehub.trade_proposals (status);

CREATE TABLE IF NOT EXISTS tradehub.audit_events (
	id SERIAL NOT NULL,
	event_type VARCHAR(64) NOT NULL,
	severity VARCHAR(16) NOT NULL,
	underlying VARCHAR(16),
	message TEXT NOT NULL,
	payload_json TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_audit_events_created_at ON tradehub.audit_events (created_at);

CREATE INDEX IF NOT EXISTS ix_tradehub_audit_events_event_type ON tradehub.audit_events (event_type);

CREATE INDEX IF NOT EXISTS ix_tradehub_audit_events_owner_id ON tradehub.audit_events (owner_id);

CREATE TABLE IF NOT EXISTS tradehub.underlying_pauses (
	symbol VARCHAR(16) NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	reason TEXT NOT NULL,
	acknowledged BOOLEAN NOT NULL,
	acknowledged_by VARCHAR(128),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (symbol, owner_id)
);

CREATE TABLE IF NOT EXISTS tradehub.trade_proposal_details (
	proposal_id VARCHAR(64) NOT NULL,
	candidate_key VARCHAR(256) NOT NULL,
	option_id VARCHAR(128) NOT NULL,
	candidate_json TEXT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (proposal_id),
	CONSTRAINT uq_owner_candidate UNIQUE (owner_id, candidate_key)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposal_details_option_id ON tradehub.trade_proposal_details (option_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposal_details_candidate_key ON tradehub.trade_proposal_details (candidate_key);

CREATE INDEX IF NOT EXISTS ix_tradehub_trade_proposal_details_owner_id ON tradehub.trade_proposal_details (owner_id);

CREATE TABLE IF NOT EXISTS tradehub.simulation_positions (
	id VARCHAR(64) NOT NULL,
	proposal_id VARCHAR(64) NOT NULL,
	underlying VARCHAR(16) NOT NULL,
	strategy VARCHAR(32) NOT NULL,
	option_id VARCHAR(128) NOT NULL,
	contracts INTEGER NOT NULL,
	strike_price NUMERIC(18, 4) NOT NULL,
	expiration_date VARCHAR(16) NOT NULL,
	entry_credit NUMERIC(18, 4) NOT NULL,
	known_max_loss NUMERIC(18, 4) NOT NULL,
	status VARCHAR(32) NOT NULL,
	exit_debit NUMERIC(18, 4),
	realized_pnl NUMERIC(18, 4),
	opened_at TIMESTAMP WITH TIME ZONE NOT NULL,
	closed_at TIMESTAMP WITH TIME ZONE,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_simulation_positions_underlying ON tradehub.simulation_positions (underlying);

CREATE INDEX IF NOT EXISTS ix_tradehub_simulation_positions_owner_id ON tradehub.simulation_positions (owner_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_simulation_positions_option_id ON tradehub.simulation_positions (option_id);

CREATE UNIQUE INDEX IF NOT EXISTS ix_tradehub_simulation_positions_proposal_id ON tradehub.simulation_positions (proposal_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_simulation_positions_status ON tradehub.simulation_positions (status);

CREATE TABLE IF NOT EXISTS tradehub.market_scan_runs (
	id VARCHAR(64) NOT NULL,
	status VARCHAR(32) NOT NULL,
	risk_capital_mode VARCHAR(32) NOT NULL,
	risk_equity NUMERIC(18, 4) NOT NULL,
	symbols_discovered INTEGER NOT NULL,
	symbols_prefiltered INTEGER NOT NULL,
	symbols_deep_scanned INTEGER NOT NULL,
	contracts_evaluated INTEGER NOT NULL,
	matches_found INTEGER NOT NULL,
	error_count INTEGER NOT NULL,
	config_json TEXT NOT NULL,
	started_at TIMESTAMP WITH TIME ZONE,
	completed_at TIMESTAMP WITH TIME ZONE,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_runs_owner_id ON tradehub.market_scan_runs (owner_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_runs_status ON tradehub.market_scan_runs (status);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_runs_created_at ON tradehub.market_scan_runs (created_at);

CREATE TABLE IF NOT EXISTS tradehub.market_scan_symbols (
	id SERIAL NOT NULL,
	run_id VARCHAR(64) NOT NULL,
	symbol VARCHAR(16) NOT NULL,
	source_slice VARCHAR(128) NOT NULL,
	watchlist_priority BOOLEAN NOT NULL,
	equity_screen_status VARCHAR(32) NOT NULL,
	equity_reasons_json TEXT NOT NULL,
	earnings_status VARCHAR(32) NOT NULL,
	option_scan_status VARCHAR(32) NOT NULL,
	market_filter_passes INTEGER NOT NULL,
	mechanical_match_count INTEGER NOT NULL,
	near_miss_count INTEGER NOT NULL,
	tool_errors_json TEXT NOT NULL,
	consecutive_error_count INTEGER NOT NULL,
	priority_score NUMERIC(18, 4) NOT NULL,
	last_deep_scan_at TIMESTAMP WITH TIME ZONE,
	started_at TIMESTAMP WITH TIME ZONE,
	completed_at TIMESTAMP WITH TIME ZONE,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_market_scan_run_symbol UNIQUE (run_id, symbol)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_symbols_option_scan_status ON tradehub.market_scan_symbols (option_scan_status);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_symbols_run_id ON tradehub.market_scan_symbols (run_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_symbols_equity_screen_status ON tradehub.market_scan_symbols (equity_screen_status);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_symbols_owner_id ON tradehub.market_scan_symbols (owner_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_scan_symbols_symbol ON tradehub.market_scan_symbols (symbol);

CREATE TABLE IF NOT EXISTS tradehub.market_opportunity_snapshots (
	id SERIAL NOT NULL,
	run_id VARCHAR(64) NOT NULL,
	symbol VARCHAR(16) NOT NULL,
	option_id VARCHAR(128) NOT NULL,
	strategy VARCHAR(32) NOT NULL,
	expiration_date VARCHAR(16) NOT NULL,
	strike_price NUMERIC(18, 4) NOT NULL,
	delta NUMERIC(18, 6),
	bid NUMERIC(18, 4),
	ask NUMERIC(18, 4),
	mark NUMERIC(18, 4),
	open_interest INTEGER NOT NULL,
	volume INTEGER NOT NULL,
	spread_pct NUMERIC(18, 6),
	estimated_credit NUMERIC(18, 4) NOT NULL,
	estimated_collateral NUMERIC(18, 4) NOT NULL,
	estimated_max_loss NUMERIC(18, 4) NOT NULL,
	score NUMERIC(8, 2) NOT NULL,
	risk_approved BOOLEAN NOT NULL,
	rejection_stage VARCHAR(64),
	risk_reasons_json TEXT NOT NULL,
	minimum_equity_for_trade_limit NUMERIC(18, 4),
	scanned_at TIMESTAMP WITH TIME ZONE NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	owner_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_market_run_option UNIQUE (run_id, option_id)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_option_id ON tradehub.market_opportunity_snapshots (option_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_run_id ON tradehub.market_opportunity_snapshots (run_id);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_risk_approved ON tradehub.market_opportunity_snapshots (risk_approved);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_scanned_at ON tradehub.market_opportunity_snapshots (scanned_at);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_symbol ON tradehub.market_opportunity_snapshots (symbol);

CREATE INDEX IF NOT EXISTS ix_tradehub_market_opportunity_snapshots_owner_id ON tradehub.market_opportunity_snapshots (owner_id);

CREATE TABLE IF NOT EXISTS tradehub.browser_sessions (
	token_hash VARCHAR(64) NOT NULL,
	user_id VARCHAR(36) NOT NULL,
	email VARCHAR(320) NOT NULL,
	expires_at INTEGER NOT NULL,
	PRIMARY KEY (token_hash)
);

CREATE INDEX IF NOT EXISTS ix_tradehub_browser_sessions_expires_at ON tradehub.browser_sessions (expires_at);

CREATE INDEX IF NOT EXISTS ix_tradehub_browser_sessions_user_id ON tradehub.browser_sessions (user_id);

CREATE TABLE IF NOT EXISTS tradehub.broker_connections (
	owner_id VARCHAR(36) NOT NULL,
	encrypted_credentials TEXT NOT NULL,
	connection_id VARCHAR(36) NOT NULL,
	PRIMARY KEY (owner_id)
);

CREATE TABLE IF NOT EXISTS tradehub.broker_authorizations (
	owner_id VARCHAR(36) NOT NULL,
	session_hash VARCHAR(64) NOT NULL,
	state_hash VARCHAR(64) NOT NULL,
	encrypted_flow TEXT NOT NULL,
	expires_at INTEGER NOT NULL,
	PRIMARY KEY (owner_id)
);

-- Existing single-user installations used a global candidate index and pause key.
DROP INDEX IF EXISTS tradehub.ix_trade_proposal_details_candidate_key;
DROP INDEX IF EXISTS tradehub.ix_tradehub_trade_proposal_details_candidate_key;
CREATE INDEX ix_tradehub_trade_proposal_details_candidate_key
    ON tradehub.trade_proposal_details (candidate_key);
ALTER TABLE tradehub.trade_proposal_details DROP CONSTRAINT IF EXISTS uq_owner_candidate;
ALTER TABLE tradehub.trade_proposal_details ADD CONSTRAINT uq_owner_candidate UNIQUE (owner_id, candidate_key);
ALTER TABLE tradehub.underlying_pauses DROP CONSTRAINT IF EXISTS underlying_pauses_pkey;
ALTER TABLE tradehub.underlying_pauses ADD PRIMARY KEY (symbol, owner_id);

DO $policies$
DECLARE
    relation text;
    api_role text;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON SCHEMA tradehub FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA tradehub FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA tradehub FROM %I', api_role);
        END IF;
    END LOOP;

    FOREACH relation IN ARRAY ARRAY[
        'trade_proposals', 'trade_proposal_details', 'audit_events',
        'underlying_pauses', 'simulation_positions', 'market_scan_runs',
        'market_scan_symbols', 'market_opportunity_snapshots',
        'broker_connections', 'broker_authorizations'
    ] LOOP
        EXECUTE format('ALTER TABLE tradehub.%I ENABLE ROW LEVEL SECURITY', relation);
        EXECUTE format('ALTER TABLE tradehub.%I FORCE ROW LEVEL SECURITY', relation);
        EXECUTE format('DROP POLICY IF EXISTS workspace_owner ON tradehub.%I', relation);
        EXECUTE format(
            'CREATE POLICY workspace_owner ON tradehub.%I
             USING (owner_id = current_setting(''tradehub.owner_id'', true))
             WITH CHECK (owner_id = current_setting(''tradehub.owner_id'', true))', relation
        );
    END LOOP;
END;
$policies$;
