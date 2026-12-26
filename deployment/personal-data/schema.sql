BEGIN;
DO $$
BEGIN
  IF current_database() IN ('postgres','template0','template1','nod') OR EXISTS (
    SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname NOT IN ('pg_catalog','information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND n.nspname NOT LIKE 'pg_temp%'
      AND c.relkind IN ('r','p','v','m','S','f')
  ) THEN
    RAISE EXCEPTION 'Personal warehouse bootstrap requires a new empty dedicated database';
  END IF;
END
$$;
CREATE ROLE alan_ingest NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE alan_analyst NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO alan_ingest, alan_analyst', current_database()) \gexec
CREATE SCHEMA warehouse;
CREATE SCHEMA analysis;
REVOKE ALL ON SCHEMA warehouse, analysis FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA warehouse REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA warehouse REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA analysis REVOKE ALL ON TABLES FROM PUBLIC;
CREATE TABLE warehouse.sources (
  source_id uuid PRIMARY KEY,
  provider text NOT NULL CHECK (provider IN ('lunchflow','oura','withings','owntracks','shortcuts','realtimetrains','darwin','tfl','trading212','scottishwidows','payslip','calendar','email','weather','football','synthetic')),
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE warehouse.sync_runs (
  run_id uuid PRIMARY KEY,
  source_id uuid NOT NULL REFERENCES warehouse.sources,
  started_at timestamptz NOT NULL,
  finished_at timestamptz,
  outcome text NOT NULL CHECK (outcome IN ('running','success','failed','reauthorization_required','incomplete')),
  record_count integer NOT NULL DEFAULT 0 CHECK (record_count >= 0),
  error_class text CHECK (error_class IN ('authorization','permission','rate_limit','timeout','unavailable','invalid_data','coverage_unknown')),
  CHECK ((outcome = 'running') = (finished_at IS NULL)),
  CHECK (finished_at IS NULL OR finished_at >= started_at)
);
CREATE TABLE warehouse.records (
  source_id uuid NOT NULL REFERENCES warehouse.sources,
  record_type text NOT NULL CHECK (length(record_type) BETWEEN 1 AND 100),
  source_record_id text NOT NULL CHECK (length(source_record_id) BETWEEN 1 AND 1000),
  source_updated_at timestamptz NOT NULL,
  source_refreshed_at timestamptz,
  retrieved_at timestamptz NOT NULL,
  ingested_at timestamptz NOT NULL DEFAULT now(),
  payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
  PRIMARY KEY (source_id,record_type,source_record_id)
);
CREATE VIEW analysis.ingestion_health WITH (security_barrier = true) AS
SELECT s.source_id, s.provider, s.enabled, r.outcome,
       r.started_at AS last_attempt_at, r.finished_at AS last_attempt_finished_at,
       r.record_count, r.error_class,
       ok.finished_at AS last_successful_retrieval_at,
       data.oldest_source_refresh_at, data.latest_source_refresh_at,
       data.records_without_source_freshness
FROM warehouse.sources s
LEFT JOIN LATERAL (
  SELECT * FROM warehouse.sync_runs WHERE source_id=s.source_id ORDER BY started_at DESC, run_id DESC LIMIT 1
) r ON true
LEFT JOIN LATERAL (
  SELECT finished_at FROM warehouse.sync_runs WHERE source_id=s.source_id AND outcome='success' ORDER BY finished_at DESC LIMIT 1
) ok ON true
LEFT JOIN LATERAL (
  SELECT min(source_refreshed_at) AS oldest_source_refresh_at,
         max(source_refreshed_at) AS latest_source_refresh_at,
         count(*) FILTER (WHERE source_refreshed_at IS NULL) AS records_without_source_freshness
  FROM warehouse.records WHERE source_id=s.source_id
) data ON true;
GRANT USAGE ON SCHEMA warehouse TO alan_ingest;
GRANT SELECT, INSERT, UPDATE ON warehouse.sources, warehouse.sync_runs, warehouse.records TO alan_ingest;
GRANT USAGE ON SCHEMA analysis TO alan_analyst;
GRANT SELECT ON analysis.ingestion_health TO alan_analyst;
COMMIT;
