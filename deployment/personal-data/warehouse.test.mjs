import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import pg from 'pg';
import { queryWarehouse } from './query.mjs';
import { warehouseWorkflow } from './n8n-workflow.mjs';

const exec = promisify(execFile);
const docker = async (...args) =>
  (await exec('docker', ['--host=unix:///var/run/docker.sock', ...args])).stdout.trim();

test('personal warehouse enforces real database isolation and repeatable ingestion', async (t) => {
  const container = await docker(
    'run',
    '--rm',
    '-d',
    '--pull=never',
    '-e',
    'POSTGRES_HOST_AUTH_METHOD=trust',
    '-e',
    'POSTGRES_DB=personal_test',
    '-p',
    '127.0.0.1::5432',
    'postgres:17-alpine',
  );
  const pools = [];
  try {
    let ready = false;
    for (let attempt = 0; attempt < 60; attempt++) {
      try {
        await docker(
          'exec',
          container,
          'pg_isready',
          '-h',
          '127.0.0.1',
          '-U',
          'postgres',
          '-d',
          'personal_test',
        );
        ready = true;
        break;
      } catch {
        await delay(250);
      }
    }
    assert.equal(ready, true, 'Disposable PostgreSQL did not become ready.');
    const mapping = await docker('port', container, '5432/tcp');
    assert.match(mapping, /^127\.0\.0\.1:\d+$/);
    const port = Number(mapping.split(':')[1]);
    const connect = (user) => {
      const pool = new pg.Pool({
        host: '127.0.0.1',
        port,
        user,
        database: 'personal_test',
        max: 1,
      });
      pools.push(pool);
      return pool;
    };
    const admin = connect('postgres');
    await docker(
      'cp',
      fileURLToPath(new URL('./schema.sql', import.meta.url)),
      `${container}:/schema.sql`,
    );
    await docker(
      'exec',
      container,
      'psql',
      '-U',
      'postgres',
      '-d',
      'personal_test',
      '-v',
      'ON_ERROR_STOP=1',
      '-f',
      '/schema.sql',
    );
    await admin.query(
      'CREATE ROLE analyst_test LOGIN IN ROLE alan_analyst; CREATE ROLE ingest_test LOGIN IN ROLE alan_ingest',
    );
    const reader = connect('analyst_test');
    const writer = connect('ingest_test');
    const source = '00000000-0000-4000-8000-000000000001';
    const workflow = await warehouseWorkflow();
    const upsert = workflow.nodes.find((node) => node.id === 'write').parameters.query;
    const record = (revision, retrieved, payload) =>
      writer.query(upsert, [
        source,
        'synthetic',
        'record-one',
        revision,
        null,
        retrieved,
        JSON.stringify(payload),
      ]);

    await t.test(
      'reader can query curated views but cannot read raw records, write, create or assume ingestion role',
      async () => {
        await writer.query('INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,$2)', [
          source,
          'synthetic',
        ]);
        const result = await queryWarehouse(reader, 'SELECT provider FROM ingestion_health');
        assert.deepEqual(result.rows, [{ provider: 'synthetic' }]);
        for (const sql of [
          'SELECT * FROM warehouse.records',
          "INSERT INTO warehouse.sources(source_id,provider) VALUES (gen_random_uuid(),'forbidden')",
          'CREATE TABLE public.forbidden(id int)',
          'CREATE TEMP TABLE forbidden(id int)',
          'SET ROLE alan_ingest',
          "COPY (SELECT 1) TO PROGRAM 'true'",
        ])
          await assert.rejects(reader.query(sql), (error) => error.code === '42501');
        await assert.rejects(
          writer.query('DELETE FROM warehouse.sources'),
          (error) => error.code === '42501',
        );
      },
    );

    await t.test(
      'upserts are idempotent, accept corrections and reject out of order revisions',
      async () => {
        await record('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', { amount: 10 });
        await record('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', { amount: 10 });
        await record('2026-01-03T00:00:00Z', '2026-01-04T00:00:00Z', { amount: 12 });
        await record('2026-01-01T00:00:00Z', '2026-01-05T00:00:00Z', { amount: 99 });
        assert.deepEqual((await writer.query('SELECT payload FROM warehouse.records')).rows, [
          { payload: { amount: 12 } },
        ]);
        const result = await queryWarehouse(
          reader,
          'SELECT latest_source_refresh_at, records_without_source_freshness, last_successful_retrieval_at FROM ingestion_health',
        );
        assert.equal(result.rows[0].latest_source_refresh_at, null);
        assert.equal(result.rows[0].records_without_source_freshness, '1');
        assert.equal(result.rows[0].last_successful_retrieval_at, null);
      },
    );

    await t.test(
      'dynamic queries cap rows, reject stacked commands, time out and leave the connection reusable',
      async () => {
        const capped = await queryWarehouse(reader, 'SELECT generate_series(1,1000) AS n');
        assert.equal(capped.rows.length, 200);
        assert.equal(capped.truncated, true);
        await assert.rejects(
          queryWarehouse(reader, 'SELECT 1) AS escape; SELECT 2; SELECT (1'),
          (error) => error.code === '42601',
        );
        await assert.rejects(
          queryWarehouse(reader, 'SELECT pg_sleep(5)'),
          (error) => error.code === '57014',
        );
        await assert.rejects(
          queryWarehouse(reader, "SELECT repeat('x',256001)"),
          (error) => error.code === 'result_limit',
        );
        assert.deepEqual((await queryWarehouse(reader, 'SELECT 1 AS n')).rows, [{ n: 1 }]);
      },
    );
    await t.test(
      'failed sync keeps the previous success without inventing source freshness',
      async () => {
        await writer.query(
          `INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,finished_at,outcome,error_class)
        VALUES ('00000000-0000-4000-8000-000000000002',$1,'2026-01-01','2026-01-02','success',NULL),
               ('00000000-0000-4000-8000-000000000003',$1,'2026-01-03','2026-01-04','failed','timeout')`,
          [source],
        );
        const { rows } = await queryWarehouse(
          reader,
          'SELECT outcome,last_successful_retrieval_at,latest_source_refresh_at FROM ingestion_health',
        );
        assert.equal(rows[0].outcome, 'failed');
        assert.equal(
          rows[0].last_successful_retrieval_at.toISOString(),
          '2026-01-02T00:00:00.000Z',
        );
        assert.equal(rows[0].latest_source_refresh_at, null);
      },
    );
    await t.test(
      'bootstrap refuses a populated database without changing existing records',
      async () => {
        await assert.rejects(
          docker(
            'exec',
            container,
            'psql',
            '-U',
            'postgres',
            '-d',
            'personal_test',
            '-v',
            'ON_ERROR_STOP=1',
            '-f',
            '/schema.sql',
          ),
        );
        assert.deepEqual((await writer.query('SELECT payload FROM warehouse.records')).rows, [
          { payload: { amount: 12 } },
        ]);
      },
    );
    await t.test('query adapter refuses privileged pools and clears session locks', async () => {
      await assert.rejects(queryWarehouse(admin, 'SELECT 1'), (error) => error.code === '42501');
      await assert.rejects(queryWarehouse(writer, 'SELECT 1'), (error) => error.code === '42501');
      await queryWarehouse(reader, 'SELECT pg_advisory_lock(42)');
      const result = await admin.query('SELECT pg_try_advisory_lock(42) AS acquired');
      assert.equal(result.rows[0].acquired, true);
      await admin.query('SELECT pg_advisory_unlock(42)');
    });
  } finally {
    await Promise.all(pools.map((pool) => pool.end()));
    await docker('rm', '-f', '-v', container);
  }
});
