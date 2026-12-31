BEGIN;
CREATE TABLE warehouse.financial_captures (
  capture_id uuid PRIMARY KEY REFERENCES warehouse.observation_batches(batch_id),
  source_id uuid NOT NULL REFERENCES warehouse.sources(source_id),
  account_id text NOT NULL CHECK (account_id ~ '^[0-9]{1,16}$')
);
GRANT SELECT,INSERT ON warehouse.financial_captures TO alan_observation_writer;
CREATE FUNCTION warehouse.stage_financial_capture(input jsonb)
RETURNS TABLE(outcome text,record_count integer,error_class text,replayed boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,warehouse AS $$
DECLARE
  source uuid;
  account text;
  payload jsonb;
  balance jsonb;
  transactions jsonb;
  row jsonb;
  first_day date;
  last_day date;
  balance_time timestamptz;
  transaction_time timestamptz;
  known_account boolean;
  seen text[]:=ARRAY[]::text[];
  identity text;
  result record;
BEGIN
  IF jsonb_typeof(input) IS DISTINCT FROM 'object' OR input->>'record_type' IS DISTINCT FROM 'financial_capture'
     OR jsonb_typeof(input->'records') IS DISTINCT FROM 'array' OR jsonb_array_length(input->'records')<>1
     OR input->'complete' IS DISTINCT FROM 'true'::jsonb THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_financial_capture';
  END IF;
  source:=(input->>'source_id')::uuid;
  PERFORM 1 FROM warehouse.sources s WHERE s.source_id=source AND s.enabled AND s.provider IN ('lunchflow','synthetic') FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='42501',MESSAGE='source_missing_or_paused'; END IF;
  payload:=input->'records'->0->'payload';
  account:=payload->>'account_id';
  IF jsonb_typeof(payload) IS DISTINCT FROM 'object' OR account IS NULL OR account !~ '^[0-9]{1,16}$'
     OR account::numeric>9007199254740991 OR input->'records'->0->>'source_record_id' IS DISTINCT FROM account
     OR input->'records'->0->'source_updated_at' IS DISTINCT FROM 'null'::jsonb
     OR input->'records'->0->'source_refreshed_at' IS DISTINCT FROM 'null'::jsonb
     OR payload->'include_pending' IS DISTINCT FROM 'true'::jsonb
     OR jsonb_typeof(payload->'balance_json') IS DISTINCT FROM 'string'
     OR jsonb_typeof(payload->'transactions_json') IS DISTINCT FROM 'string'
     OR payload->>'window_from' IS NULL OR payload->>'window_from' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
     OR payload->>'window_to' IS NULL OR payload->>'window_to' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_financial_scope';
  END IF;
  SELECT EXISTS(SELECT 1 FROM (
    SELECT b.envelope FROM warehouse.observation_batches b WHERE b.source_id=source AND b.record_type='account' AND b.coverage_complete
    ORDER BY b.retrieved_at DESC,b.batch_id DESC LIMIT 1
  ) latest CROSS JOIN LATERAL jsonb_array_elements(latest.envelope->'records') r WHERE r->>'source_record_id'=account) INTO known_account;
  IF NOT known_account THEN RAISE EXCEPTION USING ERRCODE='42501',MESSAGE='account_not_in_inventory'; END IF;
  first_day:=(payload->>'window_from')::date;
  last_day:=(payload->>'window_to')::date;
  IF NOT isfinite(first_day) OR NOT isfinite(last_day) OR last_day-first_day NOT BETWEEN 0 AND 6
     OR payload->>'balance_retrieved_at' IS NULL OR payload->>'balance_retrieved_at' !~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
     OR payload->>'transactions_retrieved_at' IS NULL OR payload->>'transactions_retrieved_at' !~ '(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_financial_window';
  END IF;
  balance_time:=(payload->>'balance_retrieved_at')::timestamptz;
  transaction_time:=(payload->>'transactions_retrieved_at')::timestamptz;
  IF NOT isfinite(balance_time) OR NOT isfinite(transaction_time) OR balance_time>transaction_time
     OR transaction_time IS DISTINCT FROM (input->>'retrieved_at')::timestamptz THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_retrieval_time';
  END IF;
  balance:=(payload->>'balance_json')::jsonb;
  transactions:=(payload->>'transactions_json')::jsonb;
  IF jsonb_typeof(balance->'balance') IS DISTINCT FROM 'object'
     OR jsonb_typeof(balance->'balance'->'amount') IS DISTINCT FROM 'number'
     OR jsonb_typeof(balance->'balance'->'currency') IS DISTINCT FROM 'string'
     OR length(balance->'balance'->>'currency') NOT BETWEEN 1 AND 8
     OR jsonb_typeof(transactions->'transactions') IS DISTINCT FROM 'array'
     OR jsonb_array_length(transactions->'transactions')>1000
     OR jsonb_typeof(transactions->'total') IS DISTINCT FROM 'number'
     OR transactions->>'total' !~ '^[0-9]+$'
     OR (transactions->>'total')::numeric<>jsonb_array_length(transactions->'transactions') THEN
    RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='financial_response_contract_changed';
  END IF;
  FOR row IN SELECT jsonb_array_elements(transactions->'transactions') LOOP
    identity:=row->>'id';
    IF jsonb_typeof(row) IS DISTINCT FROM 'object' OR jsonb_typeof(row->'accountId') IS DISTINCT FROM 'number'
       OR (row->>'accountId')::numeric<>account::numeric OR jsonb_typeof(row->'amount') IS DISTINCT FROM 'number'
       OR jsonb_typeof(row->'currency') IS DISTINCT FROM 'string' OR length(row->>'currency') NOT BETWEEN 1 AND 8
       OR jsonb_typeof(row->'isPending') IS DISTINCT FROM 'boolean'
       OR row->>'date' IS NULL OR row->>'date' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR (row->>'date')::date NOT BETWEEN first_day AND last_day
       OR ((jsonb_typeof(row->'id')='string' AND length(identity) BETWEEN 1 AND 1000)
               OR (row->'id'='null'::jsonb AND row->'isPending'='true'::jsonb)) IS NOT TRUE THEN
      RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='invalid_financial_transaction';
    END IF;
    IF identity IS NOT NULL THEN
      IF identity=ANY(seen) THEN RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='duplicate_source_transaction_id'; END IF;
      seen:=array_append(seen,identity);
    END IF;
  END LOOP;
  SELECT * INTO result FROM warehouse.stage_observations(input);
  IF result.outcome='success' THEN
    INSERT INTO warehouse.financial_captures(capture_id,source_id,account_id)
    VALUES((input->>'batch_id')::uuid,source,account) ON CONFLICT(capture_id) DO NOTHING;
    PERFORM 1 FROM warehouse.financial_captures f WHERE f.capture_id=(input->>'batch_id')::uuid AND f.source_id=source AND f.account_id=account;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='22023',MESSAGE='financial_scope_changed'; END IF;
  END IF;
  RETURN QUERY SELECT result.outcome,result.record_count,result.error_class,result.replayed;
END;
$$;
ALTER FUNCTION warehouse.stage_financial_capture(jsonb) OWNER TO alan_observation_writer;
REVOKE ALL ON FUNCTION warehouse.stage_financial_capture(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION warehouse.stage_financial_capture(jsonb) TO alan_ingest;
CREATE VIEW warehouse.financial_latest AS
SELECT DISTINCT ON (b.source_id,r->'payload'->>'account_id')
       b.source_id,b.batch_id AS capture_id,b.retrieved_at,
       r->'payload'->>'account_id' AS account_id,
       (r->'payload'->>'window_from')::date AS window_from,(r->'payload'->>'window_to')::date AS window_to,
       (r->'payload'->>'balance_retrieved_at')::timestamptz AS balance_retrieved_at,
       (r->'payload'->>'transactions_retrieved_at')::timestamptz AS transactions_retrieved_at,
       (r->'payload'->>'balance_json')::jsonb AS balance,
       (r->'payload'->>'transactions_json')::jsonb AS transactions
FROM warehouse.observation_batches b JOIN warehouse.financial_captures verified ON verified.capture_id=b.batch_id AND verified.source_id=b.source_id
CROSS JOIN LATERAL jsonb_array_elements(b.envelope->'records') r
WHERE b.record_type='financial_capture' AND b.coverage_complete
ORDER BY b.source_id,r->'payload'->>'account_id',b.retrieved_at DESC,b.batch_id DESC;
CREATE VIEW analysis.balances_latest WITH (security_barrier=true) AS
SELECT source_id,account_id,capture_id,balance_retrieved_at AS retrieved_at,
       (balance->'balance'->>'amount')::numeric AS source_amount,left(balance->'balance'->>'currency',8) AS currency,
       'unknown'::text AS pending_inclusion,NULL::timestamptz AS source_refreshed_at,
       'provider_units_unverified'::text AS amount_units,'unclassified_provider_amount'::text AS amount_semantics
FROM warehouse.financial_latest;
CREATE VIEW warehouse.financial_transactions_latest AS
SELECT f.source_id,f.account_id,f.capture_id,f.window_from,f.window_to,f.transactions_retrieved_at AS retrieved_at,
       t.ordinality AS observation_ordinal,t.value->>'id' AS source_transaction_id,
       (t.value->>'date')::date AS transaction_date,(t.value->>'amount')::numeric AS source_amount,
       left(t.value->>'currency',8) AS currency,(t.value->>'isPending')::boolean AS is_pending,
       left(t.value->>'merchant',256) AS merchant,left(t.value->>'description',512) AS description
FROM warehouse.financial_latest f CROSS JOIN LATERAL jsonb_array_elements(f.transactions->'transactions') WITH ORDINALITY t(value,ordinality);
CREATE VIEW analysis.settled_transactions_latest_window WITH (security_barrier=true) AS
SELECT *,NULL::timestamptz AS source_refreshed_at,'provider_units_unverified'::text AS amount_units,'unclassified'::text AS spending_classification,
       false AS pending_reconciliation_verified,false AS historical_coverage_verified
FROM warehouse.financial_transactions_latest WHERE NOT is_pending;
CREATE VIEW analysis.pending_transactions_latest_window WITH (security_barrier=true) AS
SELECT *,NULL::timestamptz AS source_refreshed_at,'provider_units_unverified'::text AS amount_units,'unclassified'::text AS spending_classification,
       false AS pending_reconciliation_verified,false AS historical_coverage_verified
FROM warehouse.financial_transactions_latest WHERE is_pending;
CREATE VIEW analysis.financial_coverage WITH (security_barrier=true) AS
SELECT f.source_id,f.account_id,f.capture_id,f.window_from,f.window_to,f.balance_retrieved_at,f.transactions_retrieved_at,
       jsonb_array_length(f.transactions->'transactions') AS transaction_count,
       (SELECT count(*) FROM jsonb_array_elements(f.transactions->'transactions') t WHERE t->'isPending'='false'::jsonb) AS settled_count,
       (SELECT count(*) FROM jsonb_array_elements(f.transactions->'transactions') t WHERE t->'isPending'='true'::jsonb) AS pending_count,
       'provider_reported_window_total'::text AS coverage_basis,'unknown'::text AS source_freshness,
       'unknown'::text AS balance_pending_inclusion,false AS historical_coverage_verified,
       false AS pending_reconciliation_verified,false AS account_pot_relationships_verified,false AS currency_precision_verified,false AS expenditure_model_enabled
FROM warehouse.financial_latest f;
GRANT SELECT ON analysis.balances_latest,analysis.settled_transactions_latest_window,analysis.pending_transactions_latest_window,analysis.financial_coverage TO alan_analyst;
COMMIT;
