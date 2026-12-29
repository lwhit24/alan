import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { chmod, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import pg from 'pg';
import { queryWarehouse } from './query.mjs';
import { warehouseWorkflow } from './n8n-workflow.mjs';

const exec = promisify(execFile);
const docker = async (...args) => {
  try {
    return (await exec('docker', ['--host=unix:///var/run/docker.sock', ...args])).stdout.trim();
  } catch (error) {
    error.stdout = String(error.stdout ?? '').slice(-6000);
    throw error;
  }
};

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
    const connect = (user, database = 'personal_test') => {
      const pool = new pg.Pool({
        host: '127.0.0.1',
        port,
        user,
        database,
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
    await t.test(
      'n8n imports and executes the actual staging subworkflow',
      { skip: !process.env.ALAN_TEST_N8N_IMAGE },
      async () => {
        const image = process.env.ALAN_TEST_N8N_IMAGE;
        const suffix = randomUUID();
        const network = `alan-n8n-test-${suffix}`;
        const volume = `alan-n8n-test-${suffix}`;
        const fixtures = await mkdtemp(join(dirname(process.cwd()), '.alan-n8n-fixture-'));
        await chmod(fixtures, 0o755);
        let connected = false;
        let createdNetwork = false;
        let createdVolume = false;
        let main;
        try {
          await docker('network', 'create', '--internal', network);
          createdNetwork = true;
          await docker('network', 'connect', '--alias', 'warehouse', network, container);
          connected = true;
          await docker('volume', 'create', volume);
          createdVolume = true;
          await admin.query("CREATE ROLE n8n_test LOGIN PASSWORD 'synthetic-fixture-only'");
          await admin.query('CREATE DATABASE n8n_test OWNER n8n_test');
          await admin.query('REVOKE ALL ON DATABASE n8n_test FROM PUBLIC');
          await assert.rejects(
            connect('analyst_test', 'n8n_test').query('SELECT 1'),
            (error) => error.code === '42501',
          );
          await assert.rejects(
            connect('n8n_test').query('SELECT 1'),
            (error) => error.code === '42501',
          );
          const child = { ...(await warehouseWorkflow()), id: 'AlanStagingTest01' };
          child.nodes.find((node) => node.id === 'write').credentials = {
            postgres: { id: 'AlanIngestTest001', name: 'Synthetic ingestion only' },
          };
          const record = {
            source_id: source,
            record_type: 'synthetic',
            source_record_id: 'n8n-record',
            source_updated_at: '2026-01-01T00:00:00Z',
            source_refreshed_at: null,
            retrieved_at: '2026-01-02T00:00:00Z',
            payload: { amount: '12.34', text: "Synthetic, apostrophe ' and $1" },
          };
          const parent = {
            id: 'AlanParentTest001',
            name: 'Synthetic staging acceptance',
            active: false,
            nodes: [
              {
                id: 'start',
                name: 'Start',
                type: 'n8n-nodes-base.manualTrigger',
                typeVersion: 1,
                position: [0, 0],
                parameters: {},
              },
              {
                id: 'data',
                name: 'Synthetic record',
                type: 'n8n-nodes-base.set',
                typeVersion: 3.4,
                position: [240, 0],
                parameters: { mode: 'raw', jsonOutput: JSON.stringify(record), options: {} },
              },
              {
                id: 'call',
                name: 'Stage',
                type: 'n8n-nodes-base.executeWorkflow',
                typeVersion: 1.2,
                position: [480, 0],
                parameters: {
                  source: 'database',
                  workflowId: { __rl: true, value: child.id, mode: 'id' },
                  mode: 'once',
                  options: { waitForSubWorkflow: true },
                },
              },
            ],
            connections: {
              Start: { main: [[{ node: 'Synthetic record', type: 'main', index: 0 }]] },
              'Synthetic record': { main: [[{ node: 'Stage', type: 'main', index: 0 }]] },
            },
            settings: child.settings,
          };
          const credential = [
            {
              id: 'AlanIngestTest001',
              name: 'Synthetic ingestion only',
              type: 'postgres',
              data: {
                host: 'warehouse',
                port: 5432,
                database: 'personal_test',
                user: 'ingest_test',
                password: 'synthetic-fixture-only',
                ssl: 'disable',
                maxConnections: 2,
              },
            },
          ];
          await writeFile(join(fixtures, 'credentials.json'), JSON.stringify(credential));
          await writeFile(join(fixtures, 'workflows.json'), JSON.stringify([child, parent]));
          const runtime = [
            '--pull=never',
            '--network',
            network,
            '--memory=1536m',
            '--cpus=1',
            '-v',
            `${volume}:/home/node/.n8n`,
            '-v',
            `${fixtures}:/fixtures:ro`,
            '-e',
            'DB_TYPE=postgresdb',
            '-e',
            'DB_POSTGRESDB_HOST=warehouse',
            '-e',
            'DB_POSTGRESDB_DATABASE=n8n_test',
            '-e',
            'DB_POSTGRESDB_USER=n8n_test',
            '-e',
            'DB_POSTGRESDB_PASSWORD=synthetic-fixture-only',
            '-e',
            'N8N_ENCRYPTION_KEY=synthetic-n8n-fixture-only',
            '-e',
            'N8N_DIAGNOSTICS_ENABLED=false',
            '-e',
            'N8N_LOG_LEVEL=warn',
            '-e',
            'N8N_VERSION_NOTIFICATIONS_ENABLED=false',
            '-e',
            'N8N_TEMPLATES_ENABLED=false',
            '-e',
            'N8N_LICENSE_AUTO_RENEW_ENABLED=false',
            image,
          ];
          const n8n = (...args) => docker('run', '--rm', ...runtime, ...args);
          main = await docker('run', '-d', ...runtime, 'start');
          let started = false;
          for (let attempt = 0; attempt < 90; attempt++) {
            try {
              await docker(
                'exec',
                main,
                'node',
                '-e',
                'fetch("http://127.0.0.1:5678/healthz/readiness",{signal:AbortSignal.timeout(1000)}).then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))',
              );
              started = true;
              break;
            } catch {
              await delay(500);
            }
          }
          if (!started)
            assert.fail(
              'Disposable n8n startup failed:\n' + (await docker('logs', '--tail', '50', main)),
            );
          await n8n('import:credentials', '--input=/fixtures/credentials.json');
          await n8n('import:workflow', '--input=/fixtures/workflows.json');
          const publication = await n8n('publish:workflow', `--id=${child.id}`);
          const n8nDatabase = connect('postgres', 'n8n_test');
          let published = false;
          for (let attempt = 0; attempt < 90; attempt++) {
            const result = await n8nDatabase.query(
              'SELECT 1 FROM workflow_published_version WHERE "workflowId"=$1',
              [child.id],
            );
            if (result.rowCount === 1) {
              published = true;
              break;
            }
            await delay(500);
          }
          if (!published)
            assert.fail(
              'Disposable n8n publication failed:\n' +
                publication +
                '\n' +
                (await docker('logs', '--tail', '50', main)),
            );
          await docker('stop', '--timeout=10', main);
          await docker('rm', '-v', main);
          main = undefined;
          await n8n('execute', `--id=${parent.id}`, '--rawOutput');
          await n8n('execute', `--id=${parent.id}`, '--rawOutput');
          const rows = (
            await writer.query(
              "SELECT payload,source_refreshed_at FROM warehouse.records WHERE source_record_id='n8n-record'",
            )
          ).rows;
          assert.deepEqual(rows, [{ payload: record.payload, source_refreshed_at: null }]);
        } finally {
          if (main) await docker('rm', '-f', '-v', main);
          if (createdVolume) await docker('volume', 'rm', volume);
          if (connected) await docker('network', 'disconnect', network, container);
          if (createdNetwork) await docker('network', 'rm', network);
          await rm(fixtures, { recursive: true, force: true });
        }
      },
    );
  } finally {
    await Promise.all(pools.map((pool) => pool.end()));
    await docker('rm', '-f', '-v', container);
  }
});
