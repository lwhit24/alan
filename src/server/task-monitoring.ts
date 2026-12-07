import { randomUUID } from 'node:crypto';
import type { Pool, PoolClient } from 'pg';
import { z } from 'zod';
import type { TrustBasis } from './trust-basis.ts';
import { validateInstructionRevision, type InstructionRevision } from './owner-instructions.ts';

export const monitoringLimits = z
  .object({
    cyclesWeek: z.number().int().min(1).max(128).default(32),
    cyclesDay: z.number().int().min(1).max(32).default(8),
    cyclesHour: z.number().int().min(1).max(12).default(4),
    requestsCycle: z.number().int().min(1).max(64).default(8),
    requestsWeek: z.number().int().min(1).max(512).default(128),
    cycleMs: z.number().int().min(1000).max(1_800_000).default(300_000),
    tokensCycle: z.number().int().min(1).max(4_000_000).default(250_000),
    tokensWeek: z.number().int().min(1).max(4_000_000).default(1_000_000),
    readsDay: z.number().int().min(1).max(480).default(96),
    readsWeek: z.number().int().min(1).max(2688).default(672),
    apiUsd: z.number().finite().min(0).max(5).default(0),
  })
  .strict();

export const monitoringInput = z
  .object({
    renewal: z.enum(['finite', 'ongoing']),
    until: z.iso.datetime({ offset: true }).nullable().optional(),
    profile: z.enum(['standard', 'research']).default('standard'),
    sources: z.array(z.string().trim().min(1).max(2000)).max(20).default([]),
    limits: monitoringLimits.partial().optional(),
    urgentUntil: z.iso.datetime({ offset: true }).nullable().optional(),
  })
  .strict();

type Limits = z.infer<typeof monitoringLimits>;
type Authority = { basis: TrustBasis; instructionRevision: InstructionRevision };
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
  authority: Authority;
  task_state: string;
  current_revision: number;
  session_id: string;
};

export function createTaskMonitoring(options: {
  pool: Pool;
  ownerId: string;
  now?: () => Date;
  defaults?: Partial<Limits>;
  ownerLimits?: Partial<Limits>;
}) {
  const { pool, ownerId } = options;
  const defaults = monitoringLimits.parse(options.defaults ?? {});
  const ownerLimits = monitoringLimits.parse({
    cyclesWeek: 128,
    cyclesDay: 32,
    cyclesHour: 8,
    requestsWeek: 512,
    tokensWeek: 4_000_000,
    readsDay: 384,
    readsWeek: 2688,
    apiUsd: 5,
    ...options.ownerLimits,
  });
  async function clock(client: Pick<PoolClient, 'query'>) {
    return (
      await client.query<{ at: Date }>('SELECT COALESCE($1::timestamptz,now()) AS at', [
        options.now?.() ?? null,
      ])
    ).rows[0]!.at;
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
        PRIMARY KEY(owner_id,task_id),
        FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
      );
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
    return (
      await client.query<Policy>(
        `SELECT m.*,m.generation::integer,t.state AS task_state,t.revision AS current_revision,t.session_id
       FROM task_monitoring m JOIN tasks t ON t.owner_id=m.owner_id AND t.id=m.task_id
       WHERE m.owner_id=$1 AND m.task_id=$2 ${lock ? 'FOR UPDATE OF m' : ''}`,
        [ownerId, id],
      )
    ).rows[0];
  }
  async function configure(client: PoolClient, id: string, raw: unknown, authority: Authority) {
    const input = monitoringInput.parse(raw);
    if (authority.basis.kind === 'read') throw new Error('Monitoring needs owner authority.');
    await validateInstructionRevision(client, ownerId, authority.instructionRevision);
    const task = (
      await client.query<{ revision: number }>(
        `SELECT t.revision FROM tasks t JOIN messages m ON m.id=t.source_message_id AND m.owner_id=t.owner_id
       WHERE t.id=$1 AND t.owner_id=$2 AND t.state='open' AND m.role='user' AND m.hidden_at IS NULL`,
        [id, ownerId],
      )
    ).rows[0];
    if (!task) throw new Error('An open owner-started task is required for monitoring.');
    const at = await clock(client);
    const until = input.until
      ? new Date(input.until)
      : input.renewal === 'finite'
        ? new Date(at.getTime() + 7 * 86400_000)
        : null;
    if (until && until <= at) throw new Error('Monitoring must end in the future.');
    const urgent = input.urgentUntil ? new Date(input.urgentUntil) : null;
    if (
      urgent &&
      (urgent <= at || urgent.getTime() > at.getTime() + 6 * 3600_000 || (until && urgent > until))
    )
      throw new Error('An urgent window must end within six hours and within the objective.');
    const limits = monitoringLimits.parse({
      ...defaults,
      ...(input.profile === 'research'
        ? { requestsCycle: 16, cycleMs: 600_000, tokensCycle: 500_000 }
        : {}),
      ...input.limits,
    });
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
    const policy = await get(client, id, true);
    if (!policy) return undefined;
    const at = await clock(client);
    if (policy.task_state !== 'open' || policy.state !== 'active')
      throw new Error('This monitoring objective is stopped or paused.');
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
      'UPDATE task_monitoring SET generation=generation+1 WHERE owner_id=$1 AND task_id=$2',
      [ownerId, id],
    );
  }
  async function control(
    client: PoolClient,
    id: string,
    action: 'pause' | 'resume' | 'stop',
    authority: Authority,
  ) {
    if (authority.basis.kind === 'read')
      throw new Error('Monitoring controls need owner authority.');
    await validateInstructionRevision(client, ownerId, authority.instructionRevision);
    const policy = await get(client, id, true);
    if (!policy || policy.task_state !== 'open')
      throw new Error('This monitoring objective is closed.');
    if (action === 'resume' && policy.until_at && policy.until_at <= (await clock(client)))
      throw new Error('This monitoring objective has expired.');
    await client.query(
      `UPDATE task_monitoring SET state=$3,revision=revision+1,generation=generation+1
      WHERE owner_id=$1 AND task_id=$2`,
      [ownerId, id, action === 'resume' ? 'active' : action === 'pause' ? 'paused' : 'stopped'],
    );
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
    requestKey: () => randomUUID(),
  };
}
