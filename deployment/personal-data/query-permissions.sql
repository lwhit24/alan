BEGIN;
DO $$
DECLARE login text;
BEGIN
  FOR login IN SELECT rolname FROM pg_roles WHERE rolname IN ('personal_ingest','personal_analyst') LOOP
    EXECUTE format('ALTER ROLE %I SET log_min_messages=panic',login);
    EXECUTE format('ALTER ROLE %I SET log_min_error_statement=panic',login);
    EXECUTE format('ALTER ROLE %I SET log_statement=none',login);
    EXECUTE format('ALTER ROLE %I SET log_min_duration_statement=-1',login);
    EXECUTE format('ALTER ROLE %I SET log_parameter_max_length_on_error=0',login);
  END LOOP;
END;
$$;
DO $$
DECLARE item record;
BEGIN
  FOR item IN SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname IN ('pg_catalog','information_schema') AND EXISTS (
      SELECT 1 FROM aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a WHERE a.grantee=0 AND a.privilege_type='SELECT'
    ) LOOP
    EXECUTE format('GRANT SELECT ON %I.%I TO alan_ingest,alan_observation_writer',item.nspname,item.relname);
  END LOOP;
  FOR item IN SELECT p.oid::regprocedure AS routine FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='pg_catalog' AND EXISTS (
      SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
    ) LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO alan_ingest,alan_observation_writer',item.routine);
  END LOOP;
END;
$$;
REVOKE CONNECT,TEMPORARY ON DATABASE postgres,template1 FROM PUBLIC;
REVOKE SELECT ON ALL TABLES IN SCHEMA pg_catalog,information_schema FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA pg_catalog FROM PUBLIC;
GRANT SELECT ON pg_catalog.pg_roles TO alan_analyst;
DO $$
DECLARE routine regprocedure;
BEGIN
  FOR routine IN SELECT DISTINCT o.oprcode::regprocedure FROM pg_operator o
    JOIN pg_namespace n ON n.oid=o.oprnamespace
    LEFT JOIN pg_type l ON l.oid=o.oprleft LEFT JOIN pg_type r ON r.oid=o.oprright
    WHERE n.nspname='pg_catalog'
      AND (o.oprleft=0 OR l.typname=ANY(ARRAY['bool','int2','int4','int8','float4','float8','numeric','text','varchar','bpchar','name','uuid','date','time','timestamp','timestamptz','interval','jsonb']))
      AND (o.oprright=0 OR r.typname=ANY(ARRAY['bool','int2','int4','int8','float4','float8','numeric','text','varchar','bpchar','name','uuid','date','time','timestamp','timestamptz','interval','jsonb']))
  LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO alan_analyst,alan_ingest,alan_observation_writer',routine);
  END LOOP;
  FOR routine IN SELECT DISTINCT c.castfunc::regprocedure FROM pg_cast c
    JOIN pg_type a ON a.oid=c.castsource JOIN pg_type b ON b.oid=c.casttarget
    JOIN pg_proc p ON p.oid=c.castfunc JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE c.castfunc<>0 AND n.nspname='pg_catalog'
      AND a.typname=ANY(ARRAY['bool','int2','int4','int8','float4','float8','numeric','text','varchar','bpchar','name','uuid','date','time','timestamp','timestamptz','interval','jsonb'])
      AND b.typname=ANY(ARRAY['bool','int2','int4','int8','float4','float8','numeric','text','varchar','bpchar','name','uuid','date','time','timestamp','timestamptz','interval','jsonb'])
  LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO alan_analyst,alan_ingest,alan_observation_writer',routine);
  END LOOP;
  FOR routine IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='pg_catalog' AND p.proname=ANY(ARRAY[
      'pg_has_role','current_database','now','clock_timestamp','isfinite','count','sum','avg','min','max',
      'bool_and','bool_or','every','date_trunc','date_part','extract','age','make_date','to_char',
      'lower','upper','length','char_length','substring','strpos','btrim','ltrim','rtrim','left','right',
      'round','abs','ceil','ceiling','floor','mod','sqrt','generate_series','jsonb_array_elements',
      'jsonb_array_length','jsonb_typeof','jsonb_build_object','jsonb_agg','json_agg'
    ]) LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO alan_analyst',routine);
  END LOOP;
  FOR routine IN SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='pg_catalog' AND p.proname=ANY(ARRAY[
      'now','clock_timestamp','isfinite','length','octet_length','jsonb_typeof','jsonb_array_length',
      'jsonb_array_elements','gen_random_uuid'
    ]) LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO alan_ingest,alan_observation_writer',routine);
  END LOOP;
END;
$$;
COMMIT;
