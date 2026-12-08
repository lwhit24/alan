import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import test from 'node:test';
import pg from 'pg';
import type { ProviderUsageEvent } from '../src/ports/provider-usage.ts';
import { createLedger } from '../src/server/ledger.ts';
import { createTaskMonitoring, monitoringRetryAt } from '../src/server/task-monitoring.ts';
import { transaction } from '../src/server/transaction.ts';
import { fakeExecution, fakeWorkspace } from './runtime-fixtures.ts';

test('monitoring source delays accept HTTP dates and seconds while rejecting invalid delays', () => {
  const at = Date.parse('2038-01-01T00:00:00Z');
  assert.equal(monitoringRetryAt('28800', at)?.getTime(), at + 8 * 3_600_000);
  assert.equal(
    monitoringRetryAt('Fri, 01 Jan 2038 08:00:00 GMT', at)?.getTime(),
    at + 8 * 3_600_000,
  );
  for (const value of [null, 'bad', '-1', '99999999999999999999999', '0'])
    assert.equal(monitoringRetryAt(value, at), undefined);
});

test('monitoring authority checks refuse metered helpers before a policy exists and preserve the refusal', async (t) => {
  const pool = new pg.Pool();
  t.after(() => pool.end());
  t.mock.method(pool, 'query', async () =>
    assert.fail('Authority admission must happen before database or provider work.'),
  );
  const ledger = createLedger({ pool, ownerId: 'fixture-owner' });
  let dispatched = 0;
  const api = async () => {
    await ledger.reserve(0.01, { billing: 'api', maximumTokens: 100 });
    dispatched++;
  };
  await assert.rejects(ledger.withSubscriptionOnly(api), /subscription-based Trust model/);
  await assert.rejects(
    ledger.withSubscriptionOnly(async () => {
      await api().catch(() => undefined);
      return { confirm: true };
    }),
    /metered API expenditure is not authorised/,
  );
  assert.equal(dispatched, 0);
  await ledger.withSubscriptionOnly(async () => {
    const settle = await ledger.reserve(null, { billing: 'subscription', maximumTokens: 100 });
    await settle(null, 50);
  });
  await ledger.reserve(0.01, { billing: 'api', maximumTokens: 100 });
});

test(
  'monitoring authority and renewable leases persist without resetting capacity',
  {
    skip: !process.env.TEST_DATABASE_URL,
  },
  async () => {
    const schema = `test_monitor_${randomUUID().replaceAll('-', '')}`;
    const admin = new pg.Pool({ connectionString: process.env.TEST_DATABASE_URL });
    await admin.query(`CREATE SCHEMA ${schema}`);
    const pool = new pg.Pool({
      connectionString: process.env.TEST_DATABASE_URL,
      options: `-c search_path=${schema}`,
    });
    try {
      await pool.query(`CREATE TABLE messages(id uuid PRIMARY KEY,owner_id text,role text,hidden_at timestamptz,turn_id uuid);
        CREATE TABLE turns(id uuid PRIMARY KEY,owner_id text,status text,withdrawn boolean DEFAULT false,message_id uuid);
      CREATE TABLE preferences(owner_id text PRIMARY KEY,rules text);
      CREATE TABLE tasks(id uuid PRIMARY KEY,owner_id text,state text,revision integer,
        session_id uuid,source_message_id uuid REFERENCES messages(id));`);
      const id = randomUUID();
      const message = randomUUID();
      await pool.query(
        "INSERT INTO messages(id,owner_id,role,hidden_at) VALUES($1,'fixture-owner','user',NULL)",
        [message],
      );
      await pool.query("INSERT INTO tasks VALUES($1,'fixture-owner','open',1,$1,$2)", [
        id,
        message,
      ]);
      let at = new Date('2035-01-01T12:00:00Z');
      const options = { pool, ownerId: 'fixture-owner', now: () => at };
      let monitoring = createTaskMonitoring(options);
      await monitoring.initialize();
      const authority = {
        basis: { kind: 'message' as const, messageId: message, quote: 'Keep monitoring' },
        instructionRevision: {},
      };
      await transaction(
        (client) => monitoring.configure(client, id, { renewal: 'ongoing' }, authority),
        pool,
      );
      await transaction((client) => monitoring.record(client, id, 'source', 'fixture-read'), pool);
      at = new Date('2035-01-10T12:00:00Z');
      monitoring = createTaskMonitoring(options);
      await monitoring.initialize();
      const renewed = await transaction((client) => monitoring.eligible(client, id), pool);
      assert.equal(renewed!.policy.lease_until.toISOString(), '2035-01-17T12:00:00.000Z');
      assert.equal(
        (await pool.query('SELECT count(*)::int AS n FROM task_monitoring_results')).rows[0].n,
        1,
      );
      const other = createTaskMonitoring({ ...options, ownerId: 'another-owner' });
      assert.equal(await other.get(pool, id), undefined);
      const before = (await monitoring.get(pool, id))!.generation;
      await transaction((client) => monitoring.checkpoint(client, id, null), pool);
      assert.equal((await monitoring.get(pool, id))!.generation, before + 1);
      await transaction((client) => monitoring.control(client, id, 'pause', authority), pool);
      await assert.rejects(
        transaction((client) => createTaskMonitoring(options).eligible(client, id), pool),
        /paused/,
      );
      await transaction((client) => monitoring.control(client, id, 'resume', authority), pool);
      await assert.rejects(
        transaction((client) => monitoring.checkpoint(client, id, at.toISOString()), pool),
        /minute ahead/,
      );
      await assert.rejects(
        transaction(
          (client) => other.configure(client, id, { renewal: 'ongoing' }, authority),
          pool,
        ),
        /owner-started/,
      );
      await transaction(
        (client) =>
          monitoring.configure(
            client,
            id,
            {
              renewal: 'finite',
              until: '2035-01-11T12:00:00Z',
              limits: { requestsCycle: 12, cycleMs: 600_000 },
            },
            authority,
          ),
        pool,
      );
      at = new Date('2035-01-12T12:00:00Z');
      await assert.rejects(
        transaction((client) => monitoring.eligible(client, id), pool),
        /expired/,
      );
      at = new Date('2035-01-10T12:00:00Z');
      await pool.query("UPDATE tasks SET state='cancelled'");
      await assert.rejects(
        transaction((client) => monitoring.eligible(client, id), pool),
        /stopped/,
      );
      await pool.query("UPDATE tasks SET state='open'");
      const steps = [
        'confirm event',
        'read timeline',
        'read lineups',
        'read substitutions',
        'read shots',
        'read chances',
        'compare phases',
        'check turning point',
        'cross-check report',
        'assess uncertainty',
        'draft analysis',
        'verify conclusions',
      ];
      const runResearch = async (profile: 'standard' | 'research', cycleMs?: number) => {
        await transaction(
          (client) =>
            monitoring.configure(
              client,
              id,
              { renewal: 'ongoing', profile, ...(cycleMs ? { limits: { cycleMs } } : {}) },
              authority,
            ),
          pool,
        );
        const turnId = randomUUID();
        await pool.query(
          "INSERT INTO turns(id,owner_id,status) VALUES($1,'fixture-owner','running')",
          [turnId],
        );
        let completed = 0;
        let failure: unknown;
        for (const step of steps) {
          try {
            await transaction(
              (client) =>
                monitoring.request(client, id, turnId, null, {
                  billing: 'subscription',
                  maximumTokens: 20_000,
                }),
              pool,
            );
            assert.ok(step);
            completed++;
            at = new Date(at.getTime() + 35_000);
          } catch (error) {
            failure = error;
            break;
          }
        }
        await pool.query("UPDATE turns SET status='completed' WHERE id=$1", [turnId]);
        at = new Date(at.getTime() + 60_000);
        return { completed, failure, turnId };
      };
      const standard = await runResearch('standard');
      assert.ok(standard.completed < steps.length);
      assert.match(String(standard.failure), /model-request limit/);
      const short = await runResearch('research', 300_000);
      assert.ok(short.completed < steps.length);
      assert.match(String(short.failure), /timed out/);
      const research = await runResearch('research');
      assert.equal(research.completed, steps.length);
      assert.equal(research.failure, undefined);
      const fresh = createTaskMonitoring(options);
      const counts = async () =>
        Number(
          (
            await pool.query(
              "SELECT count(*) AS n FROM task_monitoring_results WHERE kind='request'",
            )
          ).rows[0].n,
        );
      const beforePaid = await counts();
      await pool.query("UPDATE turns SET status='running' WHERE id=$1", [research.turnId]);
      await assert.rejects(
        transaction(
          (client) =>
            fresh.request(client, id, research.turnId, 0.01, {
              billing: 'api',
              maximumTokens: 100,
            }),
          pool,
        ),
        /not authorised/,
      );
      assert.equal(await counts(), beforePaid);
      await assert.rejects(
        transaction(
          (client) =>
            fresh.request(client, id, research.turnId, null, {
              billing: 'api',
              maximumTokens: 100,
            }),
          pool,
        ),
        /no known price/,
      );
      await transaction(
        (client) =>
          fresh.request(client, id, research.turnId, null, {
            billing: 'subscription',
            maximumTokens: 100,
          }),
        pool,
      );
      assert.equal(await counts(), beforePaid + 1);
      await transaction(
        (client) =>
          fresh.configure(
            client,
            id,
            { renewal: 'ongoing', sources: ['fixture:events'] },
            authority,
          ),
        pool,
      );
      const identity = { source: 'fixture:events', event: 'fixture-event-1', kind: 'analysis' };
      let writes = 0;
      const publish = (service: typeof monitoring, event = identity.event) =>
        transaction(
          async (client) =>
            service.saveResult(client, id, { ...identity, event }, async () => {
              const messageId = randomUUID();
              await client.query(
                "INSERT INTO messages(id,owner_id,role,hidden_at) VALUES($1,'fixture-owner','assistant',NULL)",
                [messageId],
              );
              writes++;
              return messageId;
            }),
          pool,
        );
      const delivered = await Promise.all([publish(fresh), publish(createTaskMonitoring(options))]);
      assert.equal(writes, 1);
      assert.equal(delivered[0]!.id, delivered[1]!.id);
      assert.deepEqual(delivered.map((row) => row.inserted).sort(), [false, true]);
      const beforeCheckpoint = (await fresh.get(pool, id))!.generation;
      await transaction((client) => fresh.checkpoint(client, id, null), pool);
      assert.ok((await fresh.get(pool, id))!.generation > beforeCheckpoint);
      assert.equal((await publish(createTaskMonitoring(options))).inserted, false);
      assert.equal(writes, 1);
      await assert.rejects(
        transaction(
          (client) =>
            fresh.saveResult(
              client,
              id,
              { ...identity, source: 'another-owner:source' },
              async () => randomUUID(),
            ),
          pool,
        ),
        /outside/,
      );
      await assert.rejects(
        transaction(async (client) => {
          await fresh.saveResult(
            client,
            id,
            { ...identity, event: 'rolled-back-event' },
            async () => {
              const messageId = randomUUID();
              await client.query(
                "INSERT INTO messages(id,owner_id,role,hidden_at) VALUES($1,'fixture-owner','assistant',NULL)",
                [messageId],
              );
              return messageId;
            },
          );
          throw new Error('Synthetic rollback');
        }, pool),
        /Synthetic rollback/,
      );
      assert.equal((await publish(fresh, 'rolled-back-event')).inserted, true);
      for (const revision of ['source-version-1', 'source-version-2']) {
        const save = () =>
          transaction(
            (client) =>
              fresh.saveResult(client, id, { ...identity, revision }, async () => {
                const messageId = randomUUID();
                await client.query(
                  "INSERT INTO messages(id,owner_id,role,hidden_at) VALUES($1,'fixture-owner','assistant',NULL)",
                  [messageId],
                );
                return messageId;
              }),
            pool,
          );
        assert.equal((await save()).inserted, true);
        assert.equal((await save()).inserted, false);
      }
    } finally {
      await pool.end();
      await admin.query(`DROP SCHEMA ${schema} CASCADE`);
      await admin.end();
    }
  },
);

test(
  'monitoring capacity admission serializes owners, settles known tokens and preserves restrictions',
  { skip: !process.env.TEST_DATABASE_URL },
  async () => {
    const schema = `test_monitor_bounds_${randomUUID().replaceAll('-', '')}`;
    const admin = new pg.Pool({ connectionString: process.env.TEST_DATABASE_URL });
    await admin.query(`CREATE SCHEMA ${schema}`);
    const pool = new pg.Pool({
      connectionString: process.env.TEST_DATABASE_URL,
      options: `-c search_path=${schema}`,
    });
    try {
      await pool.query(`CREATE TABLE messages(id uuid PRIMARY KEY,owner_id text,role text,hidden_at timestamptz,turn_id uuid);
        CREATE TABLE turns(id uuid PRIMARY KEY,owner_id text,status text,withdrawn boolean DEFAULT false,message_id uuid);
        CREATE TABLE preferences(owner_id text PRIMARY KEY,rules text);
        CREATE TABLE tasks(id uuid PRIMARY KEY,owner_id text,state text,revision integer,session_id uuid,source_message_id uuid REFERENCES messages(id));`);
      let at = new Date('2038-01-01T00:00:00Z');
      const ownerId = 'fixture-owner';
      const source = randomUUID();
      await pool.query(
        "INSERT INTO messages(id,owner_id,role,hidden_at) VALUES($1,$2,'user',NULL)",
        [source, ownerId],
      );
      await pool.query("INSERT INTO preferences VALUES($1,'')", [ownerId]);
      const options = { pool, ownerId, now: () => at };
      let service = createTaskMonitoring(options);
      await service.initialize();
      const id = randomUUID();
      const turn = randomUUID();
      const other = randomUUID();
      const otherTurn = randomUUID();
      for (const task of [id, other])
        await pool.query("INSERT INTO tasks VALUES($1,$2,'open',1,$1,$3)", [task, ownerId, source]);
      for (const value of [turn, otherTurn])
        await pool.query("INSERT INTO turns(id,owner_id,status) VALUES($1,$2,'completed')", [
          value,
          ownerId,
        ]);
      const authority = {
        basis: {
          kind: 'message' as const,
          messageId: source,
          quote: 'Monitor the synthetic source until I stop',
        },
        instructionRevision: { rules: '' },
      };
      const config = (task: string, policy: unknown, grant = authority) =>
        transaction((client) => service.configure(client, task, policy, grant), pool);
      await config(id, {
        renewal: 'finite',
        until: '2038-01-06T00:00:00Z',
        profile: 'research',
        sources: ['fixture:source'],
        limits: { tokensCycle: 100, requestsCycle: 4 },
      });
      await config(id, { limits: { requestsWeek: 12 } });
      const preserved = (await service.get(pool, id))!;
      assert.equal(preserved.until_at!.toISOString(), '2038-01-06T00:00:00.000Z');
      assert.equal(preserved.limits.requestsCycle, 4);
      assert.equal(preserved.limits.cycleMs, 600_000);
      assert.deepEqual(preserved.sources, ['fixture:source']);
      await assert.rejects(config(id, { until: null }), /ongoing authority/);
      await assert.rejects(config(id, { limits: { apiUsd: 1 } }), /explicit owner/);
      const request = (task: string, turnId: string, tokens: number) =>
        transaction(
          (client) =>
            service.request(client, task, turnId, null, {
              billing: 'subscription',
              maximumTokens: tokens,
            }),
          pool,
        );
      const reserved = await request(id, turn, 90);
      assert.equal(typeof reserved, 'string');
      await assert.rejects(request(id, turn, 20), /token capacity/);
      await transaction(
        (client) => service.settleRequest(client, id, reserved as string, 10),
        pool,
      );
      await transaction((client) => service.settleRequest(client, id, reserved as string, 1), pool);
      assert.equal(
        (
          await pool.query(
            "SELECT (detail->>'maximumTokens')::int AS n FROM task_monitoring_results WHERE key=$1",
            [reserved],
          )
        ).rows[0].n,
        10,
      );
      await request(id, turn, 90);
      await assert.rejects(request(id, turn, 1), /token capacity/);
      service = createTaskMonitoring(options);
      await service.initialize();
      await assert.rejects(request(id, turn, 1), /token capacity/);
      const foreign = createTaskMonitoring({ ...options, ownerId: 'another-owner' });
      assert.equal(await foreign.get(pool, id), undefined);
      at = new Date('2038-01-09T00:00:00Z');
      await config(id, { renewal: 'ongoing', until: null, limits: { tokensCycle: 1000 } });
      await config(other, { renewal: 'ongoing', sources: ['fixture:other'] });
      service = createTaskMonitoring({ ...options, ownerLimits: { requestsWeek: 1 } });
      const concurrent = await Promise.allSettled([
        request(id, turn, 20),
        request(other, otherTurn, 20),
      ]);
      assert.equal(concurrent.filter((outcome) => outcome.status === 'fulfilled').length, 1);
      assert.equal(concurrent.filter((outcome) => outcome.status === 'rejected').length, 1);
      assert.equal(
        (
          await pool.query(
            "SELECT count(*)::int AS n FROM task_monitoring_results WHERE kind='request' AND created_at>='2038-01-09'",
          )
        ).rows[0].n,
        1,
      );
      at = new Date('2038-01-17T00:00:00Z');
      service = createTaskMonitoring(options);
      await config(id, {
        urgentUntil: '2038-01-17T01:00:00Z',
        limits: { urgentCycles: 2, urgentReadsDay: 2, readsDay: 1 },
      });
      await assert.rejects(
        config(other, { urgentUntil: '2038-01-17T01:00:00Z' }),
        /Another urgent/,
      );
      for (let read = 0; read < 2; read++) {
        const policy = (await service.get(pool, id))!;
        assert.ok(
          await transaction((client) => service.source(client, id, policy.generation), pool),
        );
        await transaction(
          (client) => service.checkpoint(client, id, new Date(at.getTime() + 60_000).toISOString()),
          pool,
        );
        at = new Date(at.getTime() + 60_000);
      }
      await assert.rejects(
        transaction(
          async (client) => service.source(client, id, (await service.get(client, id))!.generation),
          pool,
        ),
        /daily source-read/,
      );
      assert.equal(
        (
          await pool.query(
            "SELECT 1 FROM task_monitoring_results WHERE kind='request' AND created_at>='2038-01-17'",
          )
        ).rowCount,
        0,
      );
      const policy = (await service.get(pool, id))!;
      await assert.rejects(
        transaction((client) => service.checkpoint(client, id, at.toISOString()), pool),
        /minute ahead/,
      );
      assert.equal((await service.get(pool, id))!.generation, policy.generation);
      at = new Date(at.getTime() + 86_400_000);
      const sharedSource = 'https://fixture.example.test/a';
      const before = (await service.get(pool, id))!.generation;
      await transaction((client) => service.source(client, id, before, sharedSource), pool);
      const cooldown = new Date(at.getTime() + 8 * 3_600_000);
      await transaction((client) => service.sourceBackoff(client, id, before, cooldown), pool);
      await assert.rejects(
        transaction(
          async (client) =>
            service.source(
              client,
              other,
              (await service.get(client, other))!.generation,
              'https://fixture.example.test/b',
            ),
          pool,
        ),
        /source requested a delay/,
      );
      await pool.query('UPDATE messages SET hidden_at=now() WHERE id=$1', [source]);
      await assert.rejects(
        transaction((client) => service.eligible(client, id), pool),
        /instruction.*unavailable/,
      );
      await pool.query('UPDATE messages SET hidden_at=NULL WHERE id=$1', [source]);
      await pool.query('UPDATE turns SET withdrawn=true,message_id=$1 WHERE id=$2', [source, turn]);
      await assert.rejects(
        transaction((client) => service.eligible(client, id), pool),
        /instruction.*unavailable/,
      );
      await pool.query('UPDATE turns SET withdrawn=false WHERE id=$1', [turn]);
      await pool.query("UPDATE preferences SET rules='Synthetic rule changed' WHERE owner_id=$1", [
        ownerId,
      ]);
      await assert.rejects(
        transaction((client) => service.eligible(client, id), pool),
        /rules changed/,
      );
      at = new Date('2038-01-18T00:00:00Z');
      const paidAuthority = {
        ...authority,
        instructionRevision: { rules: 'Synthetic rule changed' },
        apiUsd: 1,
        apiRules: 'Synthetic rule changed',
      };
      await config(id, { limits: { apiUsd: 1 } }, paidAuthority);
      const paidTurn = randomUUID();
      await pool.query("INSERT INTO turns(id,owner_id,status) VALUES($1,$2,'completed')", [
        paidTurn,
        ownerId,
      ]);
      assert.equal(
        typeof (await transaction(
          (client) =>
            service.request(client, id, paidTurn, 0.1, { billing: 'api', maximumTokens: 10 }),
          pool,
        )),
        'string',
      );
      await pool.query(
        "UPDATE preferences SET rules='Synthetic later restriction' WHERE owner_id=$1",
        [ownerId],
      );
      const renewedAuthority = {
        ...authority,
        instructionRevision: { rules: 'Synthetic later restriction' },
      };
      await transaction((client) => service.control(client, id, 'pause', renewedAuthority), pool);
      await transaction((client) => service.control(client, id, 'resume', renewedAuthority), pool);
      at = new Date(at.getTime() + 300_000);
      const afterChange = randomUUID();
      await pool.query("INSERT INTO turns(id,owner_id,status) VALUES($1,$2,'completed')", [
        afterChange,
        ownerId,
      ]);
      await assert.rejects(
        transaction(
          (client) =>
            service.request(client, id, afterChange, 0.1, { billing: 'api', maximumTokens: 10 }),
          pool,
        ),
        /rules changed/,
      );
      await config(id, { limits: { apiUsd: 0 } }, renewedAuthority);
      assert.equal(typeof (await request(id, afterChange, 10)), 'string');
      assert.equal((await service.get(pool, id))!.limits.apiUsd, 0);
    } finally {
      await pool.end();
      await admin.query(`DROP SCHEMA ${schema} CASCADE`);
      await admin.end();
    }
  },
);

test(
  'usage write failures preserve model outcomes and remain strict before new work',
  {
    skip: !process.env.TEST_DATABASE_URL,
    timeout: 30_000,
  },
  async (t) => {
    const schema = `test_ledger_flush_${randomUUID().replaceAll('-', '')}`;
    const admin = new pg.Pool({ connectionString: process.env.TEST_DATABASE_URL });
    await admin.query(`CREATE SCHEMA ${schema}`);
    const pool = new pg.Pool({
      connectionString: process.env.TEST_DATABASE_URL,
      options: `-c search_path=${schema}`,
    });
    let failUsage = false;
    const failedIds = new Set<string>();
    let usageWait: Promise<void> | undefined;
    let usageWaiting = () => {};
    const query = pool.query.bind(pool);
    t.mock.method(pool, 'query', async (sql: string | { text: string }, values?: unknown[]) => {
      if (
        (typeof sql === 'string' ? sql : sql.text).startsWith('INSERT INTO model_usage') &&
        usageWait
      ) {
        usageWaiting();
        await usageWait;
      }
      if (
        (failUsage || failedIds.has(String(values?.[0]))) &&
        (typeof sql === 'string' ? sql : sql.text).startsWith('INSERT INTO model_usage')
      )
        throw new Error('Synthetic usage write timeout.');
      return query(sql, values);
    });
    try {
      await pool.query(
        'CREATE TABLE turns(id uuid PRIMARY KEY,owner_id text NOT NULL); CREATE TABLE preferences(owner_id text PRIMARY KEY,time_zone text,proactive_paused boolean DEFAULT false);',
      );
      await createLedger({ pool, ownerId: 'synthetic-owner' }).initialize();
      await pool.query("INSERT INTO preferences(owner_id) VALUES('synthetic-owner')");
      for (const outcome of ['success', 'failure', 'cancelled'] as const) {
        await t.test(
          `a completed ${outcome} keeps its outcome while usage remains unsaved`,
          async () => {
            const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
            const usageId = randomUUID();
            const expectedError =
              outcome === 'cancelled'
                ? new DOMException('Synthetic owner Stop.', 'AbortError')
                : new Error('Synthetic provider failure.');
            let calls = 0;
            const base = ledger.agent({
              async open(options) {
                return {
                  resumed: false,
                  abort() {},
                  dispose() {},
                  async prompt() {
                    calls++;
                    options.onEvent({
                      type: 'provider_usage',
                      usage: {
                        id: usageId,
                        provider: 'fixture',
                        model: 'synthetic',
                        category: 'agent',
                        operation: 'request',
                        status:
                          outcome === 'success'
                            ? 'succeeded'
                            : outcome === 'failure'
                              ? 'failed'
                              : 'cancelled',
                        durationMs: 1,
                        costUsd: 0.25,
                        pricing: 'sdk_estimate',
                      },
                    });
                    if (outcome !== 'success') throw expectedError;
                  },
                };
              },
              dispose() {},
            });
            const opened = await base.open({
              ...fakeExecution(randomUUID()),
              systemPrompt: 'Synthetic prompt',
              tools: [],
              workspace: fakeWorkspace().open({
                threadId: randomUUID(),
                workspacePath: '/fixture/workspace',
                signal: new AbortController().signal,
              }),
              runTool: (_name, _params, run) => run(),
              shouldStop: () => false,
              onEvent() {},
            });
            try {
              failUsage = true;
              if (outcome === 'success')
                await assert.doesNotReject(opened.prompt('Synthetic work', []));
              else
                await assert.rejects(
                  opened.prompt('Synthetic work', []),
                  (error) => error === expectedError,
                );
              assert.equal(calls, 1);
              assert.equal(
                (
                  await query('SELECT count(*)::int AS count FROM model_usage WHERE id=$1', [
                    usageId,
                  ])
                ).rows[0].count,
                0,
              );
              await assert.rejects(ledger.reachedLimit(), /Synthetic usage write timeout/);
              await assert.rejects(
                opened.prompt('More synthetic work', []),
                /Synthetic usage write timeout/,
              );
              assert.equal(calls, 1);
              failUsage = false;
              await ledger.flush();
              await ledger.flush();
              const rows = (
                await query('SELECT owner_id,cost_usd,details FROM model_usage WHERE id=$1', [
                  usageId,
                ])
              ).rows;
              assert.equal(rows.length, 1);
              assert.equal(rows[0].owner_id, 'synthetic-owner');
              assert.equal(rows[0].cost_usd, 0.25);
              assert.equal(
                rows[0].details.status,
                outcome === 'success'
                  ? 'succeeded'
                  : outcome === 'failure'
                    ? 'failed'
                    : 'cancelled',
              );
            } finally {
              failUsage = false;
              await ledger.flush();
              await opened.dispose();
            }
          },
        );
      }
      for (const action of ['abort', 'dispose'] as const) {
        await t.test(
          `${action} during usage preflight cannot start a new model request`,
          async () => {
            const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
            const id = randomUUID();
            let calls = 0;
            let release = () => {};
            const base = ledger.agent({
              async open(options) {
                return {
                  resumed: false,
                  abort() {},
                  dispose() {},
                  async prompt() {
                    calls++;
                    options.onEvent({
                      type: 'provider_usage',
                      usage: {
                        id,
                        provider: 'fixture',
                        model: 'synthetic',
                        category: 'agent',
                        operation: 'request',
                        status: 'succeeded',
                        durationMs: 1,
                        costUsd: 0.2,
                        pricing: 'sdk_estimate',
                      },
                    });
                  },
                };
              },
              dispose() {},
            });
            const opened = await base.open({
              ...fakeExecution(randomUUID()),
              systemPrompt: 'Synthetic prompt',
              tools: [],
              workspace: fakeWorkspace().open({
                threadId: randomUUID(),
                workspacePath: '/fixture/workspace',
                signal: new AbortController().signal,
              }),
              runTool: (_name, _params, run) => run(),
              shouldStop: () => false,
              onEvent() {},
            });
            try {
              failUsage = true;
              await opened.prompt('First synthetic request', []);
              failUsage = false;
              const entered = new Promise<void>((resolve) => {
                usageWaiting = resolve;
              });
              usageWait = new Promise<void>((resolve) => {
                release = resolve;
              });
              const waiting = opened.prompt('Must not start after Stop', []);
              await entered;
              await opened[action]();
              release();
              await assert.rejects(
                waiting,
                (error) => error instanceof Error && error.name === 'AbortError',
              );
              assert.equal(calls, 1);
              assert.equal(
                (await query('SELECT count(*)::int AS count FROM model_usage WHERE id=$1', [id]))
                  .rows[0].count,
                1,
              );
            } finally {
              release();
              usageWait = undefined;
              usageWaiting = () => {};
              failUsage = false;
              await ledger.flush();
              await opened.dispose();
            }
          },
        );
      }
      for (const kind of ['curator', 'decision', 'speech', 'transcription'] as const) {
        for (const failed of [false, true]) {
          await t.test(
            `${kind} preserves ${failed ? 'its original error' : 'its completed result'} and blocks new charges`,
            async () => {
              const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
              const id = randomUUID();
              const original = new Error('Synthetic original provider error.');
              let calls = 0;
              const complete = (
                report?: (usage: ProviderUsageEvent & { model: string; costUsd: number }) => void,
              ) => {
                calls++;
                report?.({
                  id,
                  provider: 'fixture',
                  model: 'synthetic',
                  category: 'agent',
                  operation: 'request',
                  status: failed ? 'failed' : 'succeeded',
                  durationMs: 1,
                  costUsd: 0.25,
                  pricing: 'sdk_estimate',
                });
                if (failed) throw original;
              };
              const result = { complete: true };
              const audio = {
                bytes: Buffer.from('synthetic'),
                mimeType: 'audio/wav',
                fileName: 'synthetic.wav',
              };
              let run: () => Promise<unknown>;
              let expected: unknown = result;
              if (kind === 'curator') {
                const wrapped = ledger.curator({
                  id: 'fixture',
                  configured: true,
                  async curate(_request, _signal, report) {
                    complete(report);
                    return result;
                  },
                });
                run = () =>
                  wrapped.curate({ task: 'review', instructions: 'Synthetic review', input: {} });
              } else if (kind === 'decision') {
                const wrapped = ledger.decisions({
                  configured: true,
                  async check(_request, _signal, report) {
                    complete(report);
                    return result;
                  },
                });
                run = () =>
                  wrapped.check({
                    instructions: 'Synthetic decision',
                    input: {},
                    question: {
                      name: 'synthetic',
                      choices: [{ value: true, description: 'Synthetic choice' }],
                    },
                  });
              } else {
                const wrapped = ledger.speech({
                  id: 'fixture',
                  configured: true,
                  async synthesize(_text, _signal, report) {
                    complete(report);
                    return audio;
                  },
                  async transcribe(_audio, _signal, report) {
                    complete(report);
                    return 'Synthetic transcript';
                  },
                });
                if (kind === 'speech') {
                  expected = audio;
                  run = () => wrapped.synthesize('Synthetic text');
                } else {
                  expected = 'Synthetic transcript';
                  run = () =>
                    wrapped.transcribe!({
                      bytes: new Uint8Array(),
                      mimeType: 'audio/wav',
                      name: 'synthetic.wav',
                    });
                }
              }
              try {
                failUsage = true;
                if (failed) await assert.rejects(run(), (error) => error === original);
                else assert.equal(await run(), expected);
                await assert.rejects(run(), /Synthetic usage write timeout/);
                await assert.rejects(
                  ledger.withTurn(randomUUID(), run, true, false),
                  /Synthetic usage write timeout/,
                );
                await assert.rejects(ledger.reserve(0.25), /Synthetic usage write timeout/);
                assert.equal(calls, 1);
                failUsage = false;
                await Promise.all([ledger.flush(), ledger.flush()]);
                assert.equal(
                  (await query('SELECT count(*)::int AS count FROM model_usage WHERE id=$1', [id]))
                    .rows[0].count,
                  1,
                );
              } finally {
                failUsage = false;
                await ledger.flush();
              }
            },
          );
        }
      }
      await t.test(
        'closed preparation keeps its reservation until every pending charge is saved',
        async () => {
          const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
          const scope = randomUUID();
          const ids = [randomUUID(), randomUUID()];
          const wrapped = ledger.curator({
            id: 'fixture',
            configured: true,
            async curate(_request, _signal, report) {
              for (const id of ids) report?.({ id, model: 'synthetic', costUsd: 0.2 });
              return 'Synthetic completed preparation';
            },
          });
          try {
            const result = await ledger.withPreparation(scope, async () => {
              const settle = await ledger.reserve(0.4);
              failUsage = true;
              const value = await wrapped.curate({
                task: 'review',
                instructions: 'Synthetic review',
                input: {},
              });
              await settle(0.4);
              return value;
            });
            assert.equal(result, 'Synthetic completed preparation');
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                  [scope],
                )
              ).rows[0].count,
              1,
            );
            failUsage = false;
            failedIds.add(ids[1]);
            await assert.rejects(ledger.flush(), /Synthetic usage write timeout/);
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM model_usage WHERE id=ANY($1::text[])',
                  [ids],
                )
              ).rows[0].count,
              1,
            );
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                  [scope],
                )
              ).rows[0].count,
              1,
            );
            failedIds.clear();
            await Promise.all([ledger.flush(), ledger.flush()]);
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count,sum(cost_usd)::float8 AS cost FROM model_usage WHERE id=ANY($1::text[])',
                  [ids],
                )
              ).rows[0].cost,
              0.4,
            );
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                  [scope],
                )
              ).rows[0].count,
              0,
            );
          } finally {
            failUsage = false;
            failedIds.clear();
            await ledger.flush();
          }
        },
      );
      await t.test(
        'Stop keeps its original error and retains a closed preparation charge',
        async () => {
          const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
          const scope = randomUUID();
          const original = new DOMException('Synthetic owner Stop.', 'AbortError');
          const wrapped = ledger.curator({
            id: 'fixture',
            configured: true,
            async curate(_request, _signal, report) {
              report?.({ id: randomUUID(), model: 'synthetic', costUsd: 0.2 });
              return {};
            },
          });
          try {
            await assert.rejects(
              ledger.withPreparation(scope, async () => {
                const settle = await ledger.reserve(0.2);
                failUsage = true;
                await wrapped.curate({
                  task: 'review',
                  instructions: 'Synthetic review',
                  input: {},
                });
                await settle(0.2);
                throw original;
              }),
              (error) => error === original,
            );
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                  [scope],
                )
              ).rows[0].count,
              1,
            );
            failUsage = false;
            await ledger.flush();
            assert.equal(
              (
                await query(
                  'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                  [scope],
                )
              ).rows[0].count,
              0,
            );
          } finally {
            failUsage = false;
            await ledger.flush();
          }
        },
      );
      await t.test(
        'the monthly amount can be bypassed without bypassing usage persistence',
        async () => {
          const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
          let calls = 0;
          const wrapped = ledger.curator({
            id: 'fixture',
            configured: true,
            async curate(_request, _signal, report) {
              calls++;
              report?.({ id: randomUUID(), model: 'synthetic', costUsd: 0.2 });
              return 'Synthetic owner reply';
            },
          });
          const run = () =>
            wrapped.curate({ task: 'review', instructions: 'Synthetic review', input: {} });
          try {
            await ledger.setLimits({ monthlyUsd: 1 });
            await assert.rejects(run(), /spending limit is reached/);
            assert.equal(calls, 0);
            assert.equal(
              await ledger.withTurn(randomUUID(), run, true, false),
              'Synthetic owner reply',
            );
            assert.equal(calls, 1);
          } finally {
            await ledger.setLimits({ monthlyUsd: null });
          }
        },
      );
      await t.test('flushing usage cannot release an open preparation reservation', async () => {
        const ledger = createLedger({ pool, ownerId: 'synthetic-owner' });
        const scope = randomUUID();
        let ready = () => {};
        let finish = () => {};
        const opened = new Promise<void>((resolve) => {
          ready = resolve;
        });
        const held = new Promise<void>((resolve) => {
          finish = resolve;
        });
        const wrapped = ledger.curator({
          id: 'fixture',
          configured: true,
          async curate(_request, _signal, report) {
            report?.({ id: randomUUID(), model: 'synthetic', costUsd: 0.2 });
            return {};
          },
        });
        const work = ledger.withPreparation(scope, async () => {
          const settle = await ledger.reserve(0.2);
          await wrapped.curate({ task: 'review', instructions: 'Synthetic review', input: {} });
          await settle(0.2);
          ready();
          await held;
        });
        try {
          await opened;
          await ledger.flush();
          assert.equal(
            (
              await query(
                'SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1',
                [scope],
              )
            ).rows[0].count,
            1,
          );
        } finally {
          finish();
          await work;
        }
        assert.equal(
          (
            await query('SELECT count(*)::int AS count FROM preparation_reservations WHERE id=$1', [
              scope,
            ])
          ).rows[0].count,
          0,
        );
      });
    } finally {
      failUsage = false;
      await pool.end();
      await admin.query(`DROP SCHEMA ${schema} CASCADE`);
      await admin.end();
    }
  },
);

test(
  'hot message, turn, event, integration queue and history search queries use index scans',
  { skip: !process.env.TEST_DATABASE_URL, timeout: 45_000 },
  async (t) => {
    const suffix = randomUUID().replaceAll('-', '').slice(0, 16);
    const schema = `test_wave4_perf_${suffix}`;
    const admin = new pg.Pool({ connectionString: process.env.TEST_DATABASE_URL });
    await admin.query(`CREATE SCHEMA ${schema}`);
    const url = new URL(process.env.TEST_DATABASE_URL!);
    url.searchParams.set('options', `-c search_path=${schema}`);
    const prevDbUrl = process.env.DATABASE_URL;
    process.env.DATABASE_URL = url.href;
    const db = await import('../src/server/db.ts');
    const { createHistorySearch } = await import('../src/server/history.ts');
    const { createIntegrations } = await import('../src/server/integrations.ts');
    const pool = db.createPool({ connectionString: url.href, max: 4 });
    const owner = 'local-development';
    const threadId = randomUUID();

    function collectNodes(plan: Record<string, unknown>, out: Array<Record<string, unknown>> = []) {
      out.push(plan);
      const plans = plan.Plans as Array<Record<string, unknown>> | undefined;
      if (Array.isArray(plans)) for (const child of plans) collectNodes(child, out);
      return out;
    }

    try {
      await db.initializeDatabase();
      await createIntegrations(pool, {
        ownerId: owner,
        baseUrl: 'http://localhost:4310',
        provider: {
          id: 'composio',
          configured: true,
          listConnections: async () => [],
          initiateConnection: async () => ({
            redirectUrl: 'https://example.com',
            connectionId: 'c1',
          }),
          deleteConnection: async () => {},
          searchTools: async () => ({ tools: {} }),
          executeAction: async () => ({}),
        } as unknown as Parameters<typeof createIntegrations>[1]['provider'],
        wake: async () => false,
        refresh() {},
      });

      const archivedThreadId = randomUUID();
      await pool.query(
        'INSERT INTO threads(id,owner_id,archived_at) VALUES($1,$2,NULL),($3,$2,now())',
        [threadId, owner, archivedThreadId],
      );
      await pool.query(
        `INSERT INTO messages(id,owner_id,thread_id,role,text,created_at)
         SELECT gen_random_uuid(),$1,$2,'user','Archived chat line ' || g,now() - (g || ' seconds')::interval
         FROM generate_series(1,12000) g`,
        [owner, archivedThreadId],
      );
      await pool.query(
        `INSERT INTO turns(id,owner_id,thread_id,session_id,source,prompt,status,created_at,started_at)
         SELECT gen_random_uuid(),$1,$2,$2,'user','Synthetic turn ' || g,'succeeded',
           now() - (g || ' seconds')::interval, now() - (g || ' seconds')::interval
         FROM generate_series(1,12000) g`,
        [owner, threadId],
      );
      await pool.query(
        `INSERT INTO messages(id,owner_id,thread_id,role,text,created_at)
         SELECT gen_random_uuid(),$1,$2,'user',
           CASE WHEN g IN (5,500,5000) THEN 'Contains needlequartztoken marker ' || g ELSE 'Ordinary synthetic chat line ' || g END,
           now() - (g || ' milliseconds')::interval
         FROM generate_series(1,12000) g`,
        [owner, threadId],
      );
      await pool.query(
        `INSERT INTO turn_events(id,turn_id,type,summary,created_at)
         SELECT gen_random_uuid(),u.id,'tool_complete','bash',
           CASE WHEN row_number() OVER () <= 5 THEN now() - interval '1 hour' ELSE now() - interval '30 days' END
         FROM (SELECT id FROM turns LIMIT 12000) u`,
      );
      await pool.query(
        `INSERT INTO integration_events(id,owner_id,provider_id,summary,state,created_at)
         SELECT 'ev-old-' || g,$1,'composio','Old delivered event','delivered',now() - interval '10 days'
         FROM generate_series(1,12000) g`,
        [owner],
      );
      await pool.query(
        `INSERT INTO integration_events(id,owner_id,provider_id,summary,state,created_at)
         VALUES ('ev-new-1',$1,'composio','Fresh queued event','queued',now())`,
        [owner],
      );
      await pool.query('ANALYZE threads, turns, messages, turn_events, integration_events');

      await t.test(
        'millisecond-ordered visible messages query uses index scan without sorting all thread messages',
        async () => {
          const cursor = new Date().toISOString();
          const cursorId = 'ffffffff-ffff-ffff-ffff-ffffffffffff';
          const { rows } = await pool.query<{
            'QUERY PLAN': Array<{ Plan: Record<string, unknown> }>;
          }>(
            `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
           SELECT m.id FROM messages m
           WHERE m.owner_id=$1 AND m.thread_id=$4 AND m.hidden_at IS NULL
             AND m.created_at>=COALESCE((SELECT chat_cleared_at FROM threads WHERE id=$4 AND owner_id=$1),'-infinity')
             AND ($2::timestamptz IS NULL OR (date_trunc('milliseconds',m.created_at AT TIME ZONE 'UTC'),m.id) < (date_trunc('milliseconds',$2::timestamptz AT TIME ZONE 'UTC'),COALESCE($3::uuid,'ffffffff-ffff-ffff-ffff-ffffffffffff'::uuid)))
           ORDER BY date_trunc('milliseconds',m.created_at AT TIME ZONE 'UTC') DESC,m.id DESC LIMIT 61`,
            [owner, cursor, cursorId, threadId],
          );
          const nodes = collectNodes(rows[0]!['QUERY PLAN'][0]!.Plan);
          assert.equal(
            nodes.some((n) => n['Node Type'] === 'Sort'),
            false,
          );
          assert.equal(
            nodes.some((n) => n['Node Type'] === 'Seq Scan' && n['Relation Name'] === 'messages'),
            false,
          );
        },
      );

      await t.test(
        'session turn lookup and 7-day turn_events count avoid full table scans and sorts',
        async () => {
          const turnPlan = await pool.query<{
            'QUERY PLAN': Array<{ Plan: Record<string, unknown> }>;
          }>(
            `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
           SELECT id FROM turns WHERE owner_id=$1 AND session_id=$2 ORDER BY created_at DESC,id DESC LIMIT 1`,
            [owner, threadId],
          );
          const turnNodes = collectNodes(turnPlan.rows[0]!['QUERY PLAN'][0]!.Plan);
          assert.equal(
            turnNodes.some((n) => n['Node Type'] === 'Sort'),
            false,
          );
          assert.equal(
            turnNodes.some((n) => n['Node Type'] === 'Seq Scan' && n['Relation Name'] === 'turns'),
            false,
          );

          const eventPlan = await pool.query<{
            'QUERY PLAN': Array<{ Plan: Record<string, unknown> }>;
          }>(
            `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
           SELECT count(*) FROM turn_events e JOIN turns u ON u.id=e.turn_id
           WHERE u.owner_id=$1 AND e.type='tool_complete' AND e.created_at>now()-interval '7 days'`,
            [owner],
          );
          const eventNodes = collectNodes(eventPlan.rows[0]!['QUERY PLAN'][0]!.Plan);
          assert.equal(
            eventNodes.some(
              (n) => n['Node Type'] === 'Seq Scan' && n['Relation Name'] === 'turn_events',
            ),
            false,
          );
        },
      );

      await t.test('integration_events 5s queue poll uses partial queue index', async () => {
        const pollPlan = await pool.query<{
          'QUERY PLAN': Array<{ Plan: Record<string, unknown> }>;
        }>(
          `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
           SELECT e.id FROM integration_events e
           WHERE e.provider_id=$1 AND e.owner_id=$2
             AND (e.state='queued' OR (e.state='processing' AND e.claimed_at < now() - interval '5 minutes'))
           ORDER BY e.created_at LIMIT 1`,
          ['composio', owner],
        );
        const pollNodes = collectNodes(pollPlan.rows[0]!['QUERY PLAN'][0]!.Plan);
        assert.equal(
          pollNodes.some(
            (n) => n['Node Type'] === 'Seq Scan' && n['Relation Name'] === 'integration_events',
          ),
          false,
        );
      });

      await t.test(
        'history search pushes full-text query into GIN index without sequential scanning messages',
        async () => {
          const executedPlans: Array<Array<Record<string, unknown>>> = [];
          const trackedPool = {
            query: (async (sql: unknown, values?: unknown[]) => {
              if (typeof sql === 'string' && sql.includes('FROM messages')) {
                const explained = await pool.query<{
                  'QUERY PLAN': Array<{ Plan: Record<string, unknown> }>;
                }>(`EXPLAIN (ANALYZE, FORMAT JSON) ${sql}`, values);
                executedPlans.push(collectNodes(explained.rows[0]!['QUERY PLAN'][0]!.Plan));
              }
              return pool.query(sql as string, values);
            }) as typeof pool.query,
          };
          await pool.query('VACUUM ANALYZE threads, messages, turns');
          const search = createHistorySearch({ pool: trackedPool, ownerId: owner });
          const result = await search({ query: 'needlequartztoken' });
          assert.equal(result.totalMatches, 3);
          const multiResult = await search({ query: 'needlequartztoken marker' });
          assert.equal(multiResult.totalMatches, 3);
          for (const nodes of executedPlans) {
            assert.equal(
              nodes.some(
                (n) =>
                  n['Node Type'] === 'Seq Scan' &&
                  n['Relation Name'] === 'messages' &&
                  Number(n['Actual Loops'] ?? 1) > 0,
              ),
              false,
            );
          }
          assert.ok(
            executedPlans.some((nodes) =>
              nodes.some((n) => n['Index Name'] === 'messages_text_search'),
            ),
            'history search should read messages through the messages_text_search GIN index',
          );
        },
      );
    } finally {
      await pool.end().catch(() => {});
      await db.pool.end().catch(() => {});
      if (prevDbUrl === undefined) delete process.env.DATABASE_URL;
      else process.env.DATABASE_URL = prevDbUrl;
      await admin.query(`DROP SCHEMA IF EXISTS ${schema} CASCADE`).catch(() => {});
      await admin.end();
    }
  },
);
