BEGIN;
CREATE ROLE alan_observation_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT USAGE ON SCHEMA warehouse TO alan_observation_writer;
GRANT SELECT, UPDATE(enabled) ON warehouse.sources TO alan_observation_writer;
GRANT SELECT, INSERT ON warehouse.sync_runs TO alan_observation_writer;
CREATE TABLE warehouse.observation_batches (
  batch_id uuid PRIMARY KEY REFERENCES warehouse.sync_runs(run_id),
  source_id uuid NOT NULL REFERENCES warehouse.sources(source_id),
  record_type text NOT NULL CHECK (length(record_type) BETWEEN 1 AND 100),
  retrieved_at timestamptz NOT NULL CHECK (isfinite(retrieved_at)),
  coverage_complete boolean NOT NULL,
  record_count integer NOT NULL CHECK (record_count BETWEEN 0 AND 1000),
  envelope jsonb NOT NULL CHECK (jsonb_typeof(envelope)='object' AND octet_length(envelope::text)<=4000000),
  ingested_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT ON warehouse.observation_batches TO alan_observation_writer;
CREATE VIEW warehouse.observations AS
SELECT b.batch_id,b.source_id,b.record_type,b.retrieved_at,b.ingested_at,
       item.ordinality AS record_ordinal,
       item.value->>'source_record_id' AS source_record_id,
       (item.value->>'source_updated_at')::timestamptz AS source_updated_at,
       (item.value->>'source_refreshed_at')::timestamptz AS source_refreshed_at,
       item.value->'payload' AS payload
FROM warehouse.observation_batches b
CROSS JOIN LATERAL jsonb_array_elements(b.envelope->'records') WITH ORDINALITY AS item(value,ordinality);
CREATE FUNCTION warehouse.stage_observations(input jsonb)
RETURNS TABLE(outcome text,record_count integer,error_class text,replayed boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,warehouse AS $$
DECLARE
  source uuid;
  batch uuid;
  kind text;
  retrieved timestamptz;
  complete boolean;
  started timestamptz;
  prior jsonb;
  entry jsonb;
  stamp text;
  count integer;
BEGIN
  IF jsonb_typeof(input) IS DISTINCT FROM 'object' OR octet_length(input::text)>4000000
     OR jsonb_typeof(input->'records') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_observation_batch';
  END IF;
  count:=jsonb_array_length(input->'records');
  source:=(input->>'source_id')::uuid;
  batch:=(input->>'batch_id')::uuid;
  kind:=input->>'record_type';
  stamp:=input->>'retrieved_at';
  IF source IS NULL OR batch IS NULL OR kind IS NULL OR length(kind) NOT BETWEEN 1 AND 100
     OR count>1000 OR stamp IS NULL OR stamp !~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
     OR jsonb_typeof(input->'scope') IS DISTINCT FROM 'object'
     OR jsonb_typeof(input->'complete') IS DISTINCT FROM 'boolean' THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_observation_metadata';
  END IF;
  retrieved:=stamp::timestamptz;
  complete:=(input->>'complete')::boolean;
  IF NOT isfinite(retrieved) THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_retrieval_time';
  END IF;
  PERFORM 1 FROM warehouse.sources s WHERE s.source_id=source AND s.enabled AND s.provider IN ('lunchflow','synthetic') FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION USING ERRCODE='42501',MESSAGE='source_missing_or_paused';
  END IF;
  SELECT b.envelope INTO prior FROM warehouse.observation_batches b WHERE b.batch_id=batch;
  IF FOUND THEN
    IF prior IS DISTINCT FROM input THEN
      RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='observation_replay_changed';
    END IF;
    RETURN QUERY SELECT CASE WHEN complete THEN 'success' ELSE 'incomplete' END,count,
      CASE WHEN complete THEN NULL::text ELSE 'coverage_unknown' END,true;
    RETURN;
  END IF;
  PERFORM 1 FROM warehouse.sync_runs r WHERE r.run_id=batch;
  IF FOUND THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='prior_observation_attempt_exists';
  END IF;
  started:=clock_timestamp();
  BEGIN
    FOR entry IN SELECT jsonb_array_elements(input->'records') LOOP
      IF jsonb_typeof(entry) IS DISTINCT FROM 'object' OR jsonb_typeof(entry->'payload') IS DISTINCT FROM 'object'
         OR (entry->>'source_record_id' IS NOT NULL AND length(entry->>'source_record_id') NOT BETWEEN 1 AND 1000) THEN
        RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_observation_record';
      END IF;
      FOREACH stamp IN ARRAY ARRAY[entry->>'source_updated_at',entry->>'source_refreshed_at'] LOOP
        IF stamp IS NOT NULL AND (stamp !~ '(Z|[+-][0-9]{2}:[0-9]{2})$' OR NOT isfinite(stamp::timestamptz)) THEN
          RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_provider_time';
        END IF;
      END LOOP;
    END LOOP;
    INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,finished_at,outcome,record_count,error_class)
    VALUES(batch,source,started,clock_timestamp(),CASE WHEN complete THEN 'success' ELSE 'incomplete' END,count,
      CASE WHEN complete THEN NULL ELSE 'coverage_unknown' END);
    INSERT INTO warehouse.observation_batches(batch_id,source_id,record_type,retrieved_at,coverage_complete,record_count,envelope)
    VALUES(batch,source,kind,retrieved,complete,count,input);
  EXCEPTION WHEN data_exception OR integrity_constraint_violation THEN
    INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,finished_at,outcome,error_class)
    VALUES(batch,source,started,clock_timestamp(),'failed','invalid_data');
    RETURN QUERY SELECT 'failed'::text,0,'invalid_data'::text,false;
    RETURN;
  END;
  RETURN QUERY SELECT CASE WHEN complete THEN 'success' ELSE 'incomplete' END,count,
    CASE WHEN complete THEN NULL::text ELSE 'coverage_unknown' END,false;
END;
$$;
ALTER FUNCTION warehouse.stage_observations(jsonb) OWNER TO alan_observation_writer;
REVOKE ALL ON FUNCTION warehouse.stage_observations(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION warehouse.stage_observations(jsonb) TO alan_ingest;
CREATE VIEW analysis.observation_health WITH (security_barrier=true) AS
SELECT s.source_id,s.provider,s.enabled,r.outcome,r.finished_at AS last_attempt_at,
       ok.finished_at AS last_successful_retrieval_at,
       b.record_type,b.retrieved_at AS last_retrieved_at,b.coverage_complete,b.record_count,
       (SELECT count(*) FROM warehouse.observations o WHERE o.batch_id=b.batch_id AND o.source_refreshed_at IS NULL) AS records_without_source_freshness
FROM warehouse.sources s
LEFT JOIN LATERAL (SELECT x.* FROM warehouse.sync_runs x WHERE x.source_id=s.source_id ORDER BY x.started_at DESC,x.run_id DESC LIMIT 1) r ON true
LEFT JOIN LATERAL (SELECT x.finished_at FROM warehouse.sync_runs x WHERE x.source_id=s.source_id AND x.outcome='success' ORDER BY x.finished_at DESC LIMIT 1) ok ON true
LEFT JOIN LATERAL (SELECT x.* FROM warehouse.observation_batches x WHERE x.source_id=s.source_id ORDER BY x.retrieved_at DESC,x.batch_id DESC LIMIT 1) b ON true;
CREATE VIEW analysis.accounts_current WITH (security_barrier=true) AS
WITH latest AS (
  SELECT DISTINCT ON (source_id) batch_id,source_id FROM warehouse.observation_batches
  WHERE record_type='account' AND coverage_complete ORDER BY source_id,retrieved_at DESC,batch_id DESC
)
SELECT o.source_id,o.source_record_id AS account_id,o.retrieved_at,o.source_updated_at,o.source_refreshed_at,
       left(o.payload->>'name',256) AS account_name,
       left(o.payload->>'institution_name',256) AS institution_name,
       left(o.payload->>'currency',8) AS currency,
       left(o.payload->>'status',32) AS connection_status
FROM latest l JOIN warehouse.observations o ON o.batch_id=l.batch_id;
CREATE OR REPLACE VIEW analysis.ingestion_health WITH (security_barrier=true) AS
SELECT s.source_id,s.provider,s.enabled,r.outcome,r.started_at AS last_attempt_at,
       r.finished_at AS last_attempt_finished_at,r.record_count,r.error_class,
       ok.finished_at AS last_successful_retrieval_at,
       data.oldest_source_refresh_at,data.latest_source_refresh_at,data.records_without_source_freshness
FROM warehouse.sources s
LEFT JOIN LATERAL (SELECT x.* FROM warehouse.sync_runs x WHERE x.source_id=s.source_id ORDER BY x.started_at DESC,x.run_id DESC LIMIT 1) r ON true
LEFT JOIN LATERAL (SELECT x.finished_at FROM warehouse.sync_runs x WHERE x.source_id=s.source_id AND x.outcome='success' ORDER BY x.finished_at DESC LIMIT 1) ok ON true
LEFT JOIN LATERAL (
  SELECT min(source_refreshed_at) AS oldest_source_refresh_at,max(source_refreshed_at) AS latest_source_refresh_at,
         count(*) FILTER (WHERE source_refreshed_at IS NULL) AS records_without_source_freshness
  FROM (
    SELECT source_refreshed_at FROM warehouse.records WHERE source_id=s.source_id
    UNION ALL
    SELECT o.source_refreshed_at FROM warehouse.observations o JOIN (
      SELECT DISTINCT ON (record_type) batch_id FROM warehouse.observation_batches
      WHERE source_id=s.source_id AND coverage_complete ORDER BY record_type,retrieved_at DESC,batch_id DESC
    ) latest ON latest.batch_id=o.batch_id
  ) current_records
) data ON true;
GRANT SELECT ON analysis.observation_health,analysis.accounts_current TO alan_analyst;
COMMIT;
