import type { z } from 'zod';
import { createHash, randomUUID } from 'node:crypto';
import type { Pool, PoolClient } from 'pg';
import { withdrawnSql } from './turn-chain.ts';
import type { TrustBasis } from './trust-basis.ts';
import type { ModelAccess } from '../ports/models.ts';
import { monitoringResultInput, type MonitoringResult } from '../shared/task-monitoring.ts';
import { validateInstructionRevision, type InstructionRevision } from './owner-instructions.ts';

export { monitoringLimits, monitoringInput } from '../shared/task-monitoring.ts';
import {
  monitoringLimits,
  monitoringInput,
  monitoringPatchInput,
} from '../shared/task-monitoring.ts';
type Limits = z.infer<typeof monitoringLimits>;
type RequestBound = Parameters<NonNullable<ModelAccess['reserve']>>[1];
type Capacity = {
  task_id: string;
  kind: string;
  turn_id: string | null;
  created_at: Date;
  detail: {
    maximumTokens?: number;
    maximumUsd?: number;
    revision?: number;
    deadline?: number;
    generation?: number;
    started?: boolean;
  };
};
export class MonitoringLimitError extends Error {
  constructor(
    message: string,
    readonly retryAt?: Date,
  ) {
    super(message);
  }
}
export function monitoringRetryAt(value: string | null, now = Date.now()) {
  if (!value) return undefined;
  const trimmed = value.trim();
  const timestamp = /^\d+$/.test(trimmed) ? now + Number(trimmed) * 1000 : Date.parse(trimmed);
  return Number.isFinite(timestamp) && timestamp > now && timestamp <= 8_640_000_000_000_000
    ? new Date(timestamp)
    : undefined;
}
export type MonitoringAuthority = {
  basis: TrustBasis;
  instructionRevision: InstructionRevision;
  apiUsd?: number;
  apiRules?: string;
  bindings?: Record<string, string>;
};
type Policy = {
  task_id: string;
  state: 'active' | 'paused' | 'stopped' | 'expired';
  renewal: 'finite' | 'ongoing';
  until_at: Date | null;
  lease_until: Date;
  urgent_until: Date | null;
  limits: Limits;
  sources: string[];
  revision: number;
  generation: number;
  task_revision: number;
  authority: MonitoringAuthority;
  task_state: string;
  current_revision: number;
  session_id: string;
  source_active: boolean;
  checkpoint_cleared: boolean;
};

export function createTaskMonitoring(options: {
  pool: Pool;
  ownerId: string;
  now?: () => Date;
  defaults?: Partial<Limits>;
  ownerLimits?: Partial<Limits>;
  bindings?: (sources: string[], client: PoolClient) => Promise<Record<string, string>>;
}) {
  const { pool, ownerId } = options;
  const defaults = monitoringLimits.parse(options.defaults ?? {});
  const ownerLimits = monitoringLimits.parse({
    cyclesWeek: 128,
    cyclesDay: 32,
    cyclesHour: 8,
    requestsWeek: 512,
    requestsCycle: 64,
    cycleMs: 1_800_000,
    tokensCycle: 4_000_000,
    tokensWeek: 4_000_000,
    readsDay: 384,
    readsWeek: 2688,
    apiUsd: 5,
    urgentReadsDay: 480,
    ...options.ownerLimits,
  });
  async function clock(client: Pick<PoolClient, 'query'>) {
    return (
      await client.query<{ at: Date }>('SELECT COALESCE($1::timestamptz,now()) AS at', [
        options.now?.() ?? null,
      ])
    ).rows[0]!.at;
  }
  async function lockOwner(client: PoolClient) {
    await client.query('SELECT pg_advisory_xact_lock(hashtextextended($1,0))', [
      `monitoring:${ownerId}`,
    ]);
  }
  async function initialize() {
    await pool.query(`
      CREATE UNIQUE INDEX IF NOT EXISTS tasks_owner_identity ON tasks(owner_id,id);
      CREATE TABLE IF NOT EXISTS task_monitoring (
        owner_id text NOT NULL,task_id uuid NOT NULL,
        state text NOT NULL CHECK(state IN ('active','paused','stopped','expired')),
        renewal text NOT NULL CHECK(renewal IN ('finite','ongoing')),
        until_at timestamptz,lease_until timestamptz NOT NULL,urgent_until timestamptz,
        limits jsonb NOT NULL,sources jsonb NOT NULL,authority jsonb NOT NULL,
        revision integer NOT NULL DEFAULT 1,generation bigint NOT NULL DEFAULT 1,
        task_revision integer NOT NULL,held_reason text,
        checkpoint_cleared boolean NOT NULL DEFAULT false,
        PRIMARY KEY(owner_id,task_id),
        FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
      );
      ALTER TABLE task_monitoring ADD COLUMN IF NOT EXISTS checkpoint_cleared boolean NOT NULL DEFAULT false;
      CREATE TABLE IF NOT EXISTS task_monitoring_results (
        owner_id text NOT NULL,task_id uuid NOT NULL,kind text NOT NULL
          CHECK(kind IN ('cycle','request','source','result','notice')),
        key text NOT NULL,turn_id uuid REFERENCES turns(id) ON DELETE SET NULL,
        message_id uuid REFERENCES messages(id) ON DELETE SET NULL,
        detail jsonb NOT NULL DEFAULT '{}',created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(owner_id,task_id,kind,key),
        FOREIGN KEY(owner_id,task_id) REFERENCES task_monitoring(owner_id,task_id) ON DELETE CASCADE
      );
      CREATE INDEX IF NOT EXISTS monitoring_capacity ON task_monitoring_results(owner_id,created_at)
        WHERE kind IN ('cycle','request','source');
      CREATE UNIQUE INDEX IF NOT EXISTS monitoring_cycle_turn ON task_monitoring_results(owner_id,turn_id)
        WHERE kind='cycle' AND turn_id IS NOT NULL;
    `);
  }
  async function get(client: Pick<PoolClient, 'query'>, id: string, lock = false) {
    const row = (
      await client.query<Policy>(
        `SELECT m.*,m.generation::integer,t.state AS task_state,t.revision AS current_revision,t.session_id,
       EXISTS(SELECT 1 FROM messages s WHERE s.id=t.source_message_id AND s.owner_id=t.owner_id
         AND s.role='user' AND s.hidden_at IS NULL AND NOT ${withdrawnSql('s')}) AS source_active
       FROM task_monitoring m JOIN tasks t ON t.owner_id=m.owner_id AND t.id=m.task_id
       WHERE m.owner_id=$1 AND m.task_id=$2 ${lock ? 'FOR UPDATE OF m' : ''}`,
        [ownerId, id],
      )
    ).rows[0];
    if (row) row.limits = monitoringLimits.parse(row.limits);
    return row;
  }
  async function configure(
    client: PoolClient,
    id: string,
    raw: unknown,
    authority: MonitoringAuthority,
  ) {
    await lockOwner(client);
    const previous = await get(client, id, true);
    const patch = monitoringPatchInput.parse(raw);
    const input = monitoringInput.parse({
      ...(previous
        ? {
            renewal: previous.renewal,
            until: previous.until_at?.toISOString() ?? null,
            sources: previous.sources,
            urgentUntil: previous.urgent_until?.toISOString() ?? null,
          }
        : {}),
      ...(raw as object),
    });
    if (authority.basis.kind === 'read') throw new Error('Monitoring needs owner authority.');
    await validateInstructionRevision(client, ownerId, authority.instructionRevision);
    const task = (
      await client.query<{ revision: number }>(
        `SELECT t.revision FROM tasks t JOIN messages m ON m.id=t.source_message_id AND m.owner_id=t.owner_id
       WHERE t.id=$1 AND t.owner_id=$2 AND t.state='open' AND m.role='user' AND m.hidden_at IS NULL AND NOT ${withdrawnSql('m')}`,
        [id, ownerId],
      )
    ).rows[0];
    if (!task) throw new Error('An open owner-started task is required for monitoring.');
    const bindings = await options.bindings?.(input.sources, client);
    authority = { ...authority, ...(bindings ? { bindings } : {}) };
    const at = await clock(client);
    if (previous?.until_at && patch.until === null && input.renewal === 'finite')
      throw new Error('Clearing the monitoring end requires explicit ongoing authority.');
    const until = input.until
      ? new Date(input.until)
      : input.renewal === 'finite'
        ? new Date(at.getTime() + 7 * 86400_000)
        : null;
    if (until && until <= at) throw new Error('Monitoring must end in the future.');
    const urgent =
      input.urgentUntil &&
      (Object.hasOwn(raw as object, 'urgentUntil') || Date.parse(input.urgentUntil) > at.getTime())
        ? new Date(input.urgentUntil)
        : null;
    if (
      urgent &&
      (urgent <= at ||
        urgent.getTime() > at.getTime() + ownerLimits.urgentWindowMs ||
        (until && urgent > until))
    )
      throw new Error('An urgent window must end within the configured window and objective.');
    if (
      urgent &&
      (
        await client.query(
          `SELECT 1 FROM task_monitoring m JOIN tasks t ON t.id=m.task_id AND t.owner_id=m.owner_id
      WHERE m.owner_id=$1 AND m.task_id<>$2 AND m.state='active' AND t.state='open' AND m.urgent_until>$3 LIMIT 1`,
          [ownerId, id, at],
        )
      ).rowCount
    )
      throw new Error('Another urgent monitoring window is active.');
    const limits = monitoringLimits.parse({
      ...defaults,
      ...previous?.limits,
      ...(!previous || Object.hasOwn(raw as object, 'profile')
        ? input.profile === 'research'
          ? { requestsCycle: 16, cycleMs: 600_000, tokensCycle: 500_000 }
          : {
              requestsCycle: defaults.requestsCycle,
              cycleMs: defaults.cycleMs,
              tokensCycle: defaults.tokensCycle,
            }
        : {}),
      ...patch.limits,
    });
    const authorisedApi = authority.apiUsd ?? previous?.authority.apiUsd ?? 0;
    if (limits.apiUsd > authorisedApi)
      throw new Error('Paid API expenditure needs explicit owner authorisation.');
    authority = {
      ...authority,
      apiUsd: authorisedApi,
      apiRules: authority.apiRules ?? previous?.authority.apiRules,
    };
    await client.query(
      `INSERT INTO task_monitoring(owner_id,task_id,state,renewal,until_at,lease_until,urgent_until,limits,sources,authority,task_revision)
       VALUES($1,$2,'active',$3,$4,$5,$6,$7,$8,$9,$10)
       ON CONFLICT(owner_id,task_id) DO UPDATE SET state='active',renewal=$3,until_at=$4,lease_until=$5,
         urgent_until=$6,limits=$7,sources=$8,authority=$9,task_revision=$10,
         revision=task_monitoring.revision+1,generation=task_monitoring.generation+1,held_reason=NULL`,
      [
        ownerId,
        id,
        input.renewal,
        until,
        new Date(Math.min(at.getTime() + 7 * 86400_000, until?.getTime() ?? Infinity)),
        urgent,
        JSON.stringify(limits),
        JSON.stringify([...new Set(input.sources)]),
        JSON.stringify(authority),
        task.revision,
      ],
    );
    return get(client, id);
  }
  async function eligible(client: PoolClient, id: string) {
    await lockOwner(client);
    const policy = await get(client, id, true);
    if (!policy) return undefined;
    const at = await clock(client);
    if (policy.task_state !== 'open' || policy.state !== 'active')
      throw new Error('This monitoring objective is stopped or paused.');
    if (!policy.source_active)
      throw new Error('The owner instruction for this monitoring objective is unavailable.');
    if (options.bindings && policy.authority.bindings) {
      const bindings = await options.bindings(policy.sources, client);
      if (policy.sources.some((source) => bindings[source] !== policy.authority.bindings?.[source]))
        throw new Error('A monitored source or account binding changed. Recheck owner authority.');
    }
    if (policy.current_revision !== policy.task_revision)
      throw new Error('The owner changed this objective. Recheck its monitoring authority.');
    await validateInstructionRevision(client, ownerId, {
      rules: policy.authority.instructionRevision.rules,
    });
    if (policy.until_at && policy.until_at <= at)
      throw new Error('This monitoring objective has expired.');
    if (policy.lease_until <= at) {
      if (policy.renewal !== 'ongoing' && !policy.until_at)
        throw new Error('This monitoring lease has expired.');
      policy.lease_until = new Date(
        Math.min(at.getTime() + 7 * 86400_000, policy.until_at?.getTime() ?? Infinity),
      );
      await client.query(
        'UPDATE task_monitoring SET lease_until=$3 WHERE owner_id=$1 AND task_id=$2',
        [ownerId, id, policy.lease_until],
      );
    }
    return { policy, at };
  }
  async function record(
    client: PoolClient,
    id: string,
    kind: 'cycle' | 'request' | 'source',
    key: string,
    turnId?: string,
    detail: Record<string, unknown> = {},
  ) {
    return (
      (
        await client.query(
          `INSERT INTO task_monitoring_results(owner_id,task_id,kind,key,turn_id,detail,created_at)
       VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING RETURNING key`,
          [ownerId, id, kind, key, turnId ?? null, JSON.stringify(detail), await clock(client)],
        )
      ).rowCount === 1
    );
  }
  async function checkpoint(client: PoolClient, id: string, next: string | null | undefined) {
    await lockOwner(client);
    const policy = await get(client, id, true);
    if (!policy) return;
    const at = await clock(client);
    if (
      next &&
      (Date.parse(next) < at.getTime() + 60_000 ||
        (policy.until_at && Date.parse(next) > policy.until_at.getTime()))
    )
      throw new Error(
        'The checkpoint must be at least a minute ahead and inside the monitoring end.',
      );
    await client.query(
      'UPDATE task_monitoring SET generation=generation+1,checkpoint_cleared=COALESCE($3,checkpoint_cleared) WHERE owner_id=$1 AND task_id=$2',
      [ownerId, id, next === undefined ? null : next === null],
    );
  }
  async function control(
    client: PoolClient,
    id: string,
    action: 'pause' | 'resume' | 'stop',
    authority: MonitoringAuthority,
  ) {
    if (authority.basis.kind === 'read')
      throw new Error('Monitoring controls need owner authority.');
    await validateInstructionRevision(client, ownerId, authority.instructionRevision);
    await lockOwner(client);
    const policy = await get(client, id, true);
    if (!policy || policy.task_state !== 'open')
      throw new Error('This monitoring objective is closed.');
    if (action === 'resume' && policy.until_at && policy.until_at <= (await clock(client)))
      throw new Error('This monitoring objective has expired.');
    await client.query(
      `UPDATE task_monitoring SET state=$3,revision=revision+1,generation=generation+1,authority=$4,task_revision=$5,held_reason=NULL
      WHERE owner_id=$1 AND task_id=$2`,
      [
        ownerId,
        id,
        action === 'resume' ? 'active' : action === 'pause' ? 'paused' : 'stopped',
        JSON.stringify({
          ...authority,
          bindings: policy.authority.bindings,
          apiUsd: policy.authority.apiUsd,
          apiRules: policy.authority.apiRules,
        }),
        policy.current_revision,
      ],
    );
  }
  async function capacity(client: PoolClient, at: Date) {
    return (
      await client.query<Capacity>(
        `SELECT task_id,kind,turn_id,created_at,detail
      FROM task_monitoring_results WHERE owner_id=$1 AND created_at>$2
      AND kind IN ('cycle','request','source') ORDER BY created_at`,
        [ownerId, new Date(at.getTime() - 7 * 86400_000)],
      )
    ).rows;
  }
  function boundWindow(
    rows: Capacity[],
    at: Date,
    window: number,
    maximum: number,
    label: string,
    value: (row: Capacity) => number = () => 1,
    extra = 1,
  ) {
    const recent = rows.filter((row) => row.created_at.getTime() > at.getTime() - window);
    if (recent.reduce((sum, row) => sum + value(row), 0) + extra > maximum)
      throw new MonitoringLimitError(
        `Monitoring reached its ${label} limit.`,
        new Date((recent[0]?.created_at.getTime() ?? at.getTime()) + window + 1000),
      );
  }
  async function cycle(
    client: PoolClient,
    id: string,
    key: string,
    turnId?: string,
    generation?: number,
  ) {
    const current = await eligible(client, id);
    if (!current) return undefined;
    const { policy, at } = current;
    if (
      turnId &&
      !(await client.query('SELECT 1 FROM turns WHERE id=$1 AND owner_id=$2', [turnId, ownerId]))
        .rowCount
    )
      throw new MonitoringLimitError('This monitoring turn is unavailable.');
    if (generation !== undefined && policy.generation !== generation) return false;
    const prior = await client.query(
      `SELECT detail FROM task_monitoring_results
      WHERE owner_id=$1 AND task_id=$2 AND kind='cycle' AND key=$3`,
      [ownerId, id, key],
    );
    if (prior.rowCount) return false;
    const busy = await client.query(
      `SELECT 1 FROM task_monitoring_results r JOIN turns u ON u.id=r.turn_id AND u.owner_id=r.owner_id
      WHERE r.owner_id=$1 AND r.kind='cycle' AND u.status IN ('queued','running')
      AND ($2::uuid IS NULL OR u.id<>$2) LIMIT 1`,
      [ownerId, turnId ?? null],
    );
    if (busy.rowCount)
      throw new MonitoringLimitError(
        'Another automatic monitoring cycle is active.',
        new Date(at.getTime() + 60_000),
      );
    const rows = (await capacity(client, at)).filter((row) => row.kind === 'cycle');
    const urgent = Boolean(policy.urgent_until && policy.urgent_until > at);
    for (const [limits, selected] of [
      [policy.limits, rows.filter((row) => row.task_id === id)],
      [ownerLimits, rows],
    ] as const) {
      boundWindow(selected, at, 7 * 86400_000, limits.cyclesWeek, 'weekly execution');
      boundWindow(
        selected,
        at,
        86400_000,
        urgent ? Math.max(limits.urgentCycles, limits.cyclesDay) : limits.cyclesDay,
        'daily execution',
      );
      boundWindow(
        selected,
        at,
        3600_000,
        urgent ? limits.urgentCycles : limits.cyclesHour,
        'hourly execution',
      );
      if (urgent)
        boundWindow(
          selected,
          at,
          limits.urgentWindowMs,
          limits.urgentCycles,
          'urgent-window execution',
        );
    }
    const latest = rows.filter((row) => row.task_id === id).at(-1);
    const spacing = urgent
      ? Math.max(policy.limits.urgentModelIntervalMs, ownerLimits.urgentModelIntervalMs)
      : Math.max(policy.limits.modelIntervalMs, ownerLimits.modelIntervalMs);
    if (latest && latest.created_at.getTime() + spacing > at.getTime())
      throw new MonitoringLimitError(
        'Monitoring checks are too close together.',
        new Date(latest.created_at.getTime() + spacing),
      );
    await record(client, id, 'cycle', key, turnId, {
      revision: policy.revision,
      generation: policy.generation,
      deadline: at.getTime() + Math.min(policy.limits.cycleMs, ownerLimits.cycleMs),
    });
    return policy;
  }
  async function linkCycle(client: PoolClient, id: string, key: string, turnId: string) {
    await client.query(
      `UPDATE task_monitoring_results SET turn_id=$4
      WHERE owner_id=$1 AND task_id=$2 AND kind='cycle' AND key=$3 AND turn_id IS NULL`,
      [ownerId, id, key, turnId],
    );
  }
  async function begin(client: PoolClient, id: string, turnId: string) {
    const current = await eligible(client, id);
    if (!current) return undefined;
    let entry = (
      await client.query<Capacity>(
        `SELECT detail,created_at FROM task_monitoring_results
      WHERE owner_id=$1 AND task_id=$2 AND kind='cycle' AND turn_id=$3`,
        [ownerId, id, turnId],
      )
    ).rows[0];
    if (!entry) {
      await cycle(client, id, `turn:${turnId}`, turnId);
      entry = (
        await client.query<Capacity>(
          `SELECT detail,created_at FROM task_monitoring_results
        WHERE owner_id=$1 AND task_id=$2 AND kind='cycle' AND turn_id=$3`,
          [ownerId, id, turnId],
        )
      ).rows[0]!;
    }
    const { policy, at } = current;
    if (
      entry.detail.revision !== policy.revision ||
      (!entry.detail.started && entry.detail.generation !== policy.generation)
    )
      throw new MonitoringLimitError('This monitoring checkpoint was replaced.');
    const deadline = Math.min(
      entry.detail.deadline!,
      entry.created_at.getTime() + Math.min(policy.limits.cycleMs, ownerLimits.cycleMs),
    );
    if (deadline <= at.getTime())
      throw new MonitoringLimitError('This monitoring cycle has timed out.');
    await client.query(
      `UPDATE task_monitoring_results SET detail=detail || '{"started":true}'::jsonb
      WHERE owner_id=$1 AND task_id=$2 AND kind='cycle' AND turn_id=$3`,
      [ownerId, id, turnId],
    );
    return { policy, remainingMs: deadline - at.getTime() };
  }
  async function request(
    client: PoolClient,
    id: string,
    turnId: string,
    maximum: number | null | (() => number | null),
    bound?: RequestBound,
  ) {
    const admitted = await begin(client, id, turnId);
    if (!admitted) return false;
    const { policy } = admitted;
    const at = await clock(client);
    if (!bound || !Number.isSafeInteger(bound.maximumTokens) || bound.maximumTokens < 1)
      throw new MonitoringLimitError(
        'This monitoring model request has no enforceable token bound.',
      );
    const maximumUsd =
      bound.billing === 'subscription' ? 0 : typeof maximum === 'function' ? maximum() : maximum;
    if (maximumUsd === null || !Number.isFinite(maximumUsd) || maximumUsd < 0)
      throw new MonitoringLimitError('This metered monitoring request has no known price bound.');
    if (maximumUsd > 0 && policy.limits.apiUsd === 0)
      throw new MonitoringLimitError(
        'Paid API expenditure is not authorised for this monitoring objective.',
      );
    if (maximumUsd > 0) {
      if (policy.authority.apiRules === undefined)
        throw new MonitoringLimitError(
          'Paid API expenditure needs current explicit owner authorisation.',
        );
      await validateInstructionRevision(client, ownerId, { rules: policy.authority.apiRules });
    }
    const rows = (await capacity(client, at)).filter((row) => row.kind === 'request');
    const inCycle = rows.filter((row) => row.turn_id === turnId);
    if (inCycle.length >= Math.min(policy.limits.requestsCycle, ownerLimits.requestsCycle))
      throw new MonitoringLimitError('This monitoring cycle reached its model-request limit.');
    if (
      inCycle.reduce((n, row) => n + (row.detail.maximumTokens ?? 0), 0) + bound.maximumTokens >
      Math.min(policy.limits.tokensCycle, ownerLimits.tokensCycle)
    )
      throw new MonitoringLimitError('This monitoring cycle reached its token capacity limit.');
    for (const [limits, selected] of [
      [policy.limits, rows.filter((row) => row.task_id === id)],
      [ownerLimits, rows],
    ] as const) {
      boundWindow(selected, at, 7 * 86400_000, limits.requestsWeek, 'weekly model-request');
      boundWindow(
        selected,
        at,
        7 * 86400_000,
        limits.tokensWeek,
        'weekly token capacity',
        (row) => row.detail.maximumTokens ?? 0,
        bound.maximumTokens,
      );
      if (maximumUsd > 0)
        boundWindow(
          selected,
          at,
          7 * 86400_000,
          limits.apiUsd,
          'metered API reservation',
          (row) => row.detail.maximumUsd ?? 0,
          maximumUsd,
        );
    }
    const key = randomUUID();
    await record(client, id, 'request', key, turnId, {
      maximumTokens: bound.maximumTokens,
      maximumUsd,
      billing: bound.billing,
    });
    return key;
  }
  async function settleRequest(client: PoolClient, id: string, key: string, tokens?: number) {
    if (tokens === undefined || !Number.isSafeInteger(tokens) || tokens < 1) return;
    await lockOwner(client);
    await client.query(
      `UPDATE task_monitoring_results
      SET detail=detail || jsonb_build_object('maximumTokens',$4::bigint,'settled',true)
      WHERE owner_id=$1 AND task_id=$2 AND kind='request' AND key=$3 AND NOT detail ? 'settled'`,
      [ownerId, id, key, tokens],
    );
  }
  async function source(
    client: PoolClient,
    id: string,
    generation: number,
    resource = `task:${id}`,
  ) {
    const current = await eligible(client, id);
    if (!current) return undefined;
    const { policy, at } = current;
    if (policy.generation !== generation) return false;
    const key = resource.startsWith('https://') ? new URL(resource).origin : resource;
    const blocked = (
      await client.query<{ retry_at: Date | null }>(
        `SELECT max((detail->>'retryAt')::timestamptz) AS retry_at
      FROM task_monitoring_results WHERE owner_id=$1 AND kind='source' AND detail->>'resource'=$2`,
        [ownerId, key],
      )
    ).rows[0]?.retry_at;
    if (blocked && blocked > at)
      throw new MonitoringLimitError('The monitored source requested a delay.', blocked);
    const rows = (await capacity(client, at)).filter((row) => row.kind === 'source');
    const urgent = Boolean(policy.urgent_until && policy.urgent_until > at);
    for (const [limits, selected] of [
      [policy.limits, rows.filter((row) => row.task_id === id)],
      [ownerLimits, rows],
    ] as const) {
      boundWindow(selected, at, 7 * 86400_000, limits.readsWeek, 'weekly source-read');
      boundWindow(
        selected,
        at,
        86400_000,
        urgent ? Math.max(limits.readsDay, limits.urgentReadsDay) : limits.readsDay,
        'daily source-read',
      );
    }
    const last = rows.filter((row) => row.task_id === id).at(-1);
    const intervalMs = urgent
      ? Math.max(policy.limits.urgentSourceIntervalMs, ownerLimits.urgentSourceIntervalMs)
      : Math.max(policy.limits.sourceIntervalMs, ownerLimits.sourceIntervalMs);
    if (last && last.created_at.getTime() + intervalMs > at.getTime())
      throw new MonitoringLimitError(
        'Monitoring source checks are too close together.',
        new Date(last.created_at.getTime() + intervalMs),
      );
    await record(client, id, 'source', String(generation), undefined, { resource: key });
    return { policy, at, intervalMs };
  }
  async function sourceBackoff(client: PoolClient, id: string, generation: number, retryAt: Date) {
    await lockOwner(client);
    await client.query(
      `UPDATE task_monitoring_results SET detail=detail || jsonb_build_object('retryAt',$4::text)
      WHERE owner_id=$1 AND task_id=$2 AND kind='source' AND key=$3`,
      [ownerId, id, String(generation), retryAt.toISOString()],
    );
  }
  async function saveResult(
    client: PoolClient,
    id: string,
    result: MonitoringResult | undefined,
    save: () => Promise<string>,
  ) {
    const policy = await get(client, id);
    if (!policy) {
      if (result) throw new Error('A result identity needs a monitored task.');
      return { id: await save(), inserted: true };
    }
    const current = await eligible(client, id);
    if (!result)
      throw new Error('Monitored findings need a stable source, event and result identity.');
    const parsed = monitoringResultInput.parse(result);
    if (!current!.policy.sources.includes(parsed.source))
      throw new Error('This source is outside the monitoring grant.');
    const key = createHash('sha256').update(JSON.stringify(parsed)).digest('hex');
    const prior = (
      await client.query<{ message_id: string | null }>(
        `SELECT message_id FROM task_monitoring_results
      WHERE owner_id=$1 AND task_id=$2 AND kind='result' AND key=$3`,
        [ownerId, id, key],
      )
    ).rows[0];
    if (prior) {
      if (!prior.message_id)
        throw new Error('This result was already recorded; its message was removed.');
      return { id: prior.message_id, inserted: false };
    }
    const messageId = await save();
    await client.query(
      `INSERT INTO task_monitoring_results(owner_id,task_id,kind,key,message_id,detail,created_at)
      VALUES($1,$2,'result',$3,$4,$5,$6)`,
      [ownerId, id, key, messageId, JSON.stringify(parsed), await clock(client)],
    );
    return { id: messageId, inserted: true };
  }
  return {
    initialize,
    get,
    configure,
    eligible,
    record,
    clock,
    defaults,
    ownerLimits,
    checkpoint,
    control,
    cycle,
    linkCycle,
    begin,
    request,
    settleRequest,
    source,
    sourceBackoff,
    saveResult,
  };
}
