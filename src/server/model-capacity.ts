import type { Pool, PoolClient } from 'pg';
import { subscriptionLimitText } from '../shared/model-quota.ts';

export async function subscriptionRetryAt(
  database: Pick<Pool | PoolClient, 'query'>,
  ownerId: string,
) {
  if (!(await database.query("SELECT to_regclass('model_connections') AS name")).rows[0]?.name)
    return undefined;
  const { rows } = await database.query<{ retry_at: string | null }>(
    `SELECT max(GREATEST((failure->>'retryAt')::numeric,COALESCE((failure->>'probeUntil')::numeric,0)))::text AS retry_at
     FROM model_connections c CROSS JOIN LATERAL jsonb_each(c.request_failures) f(model,failure)
     WHERE c.owner_id=$1 AND c.method='subscription' AND failure->>'reason'=$2`,
    [ownerId, subscriptionLimitText],
  );
  const retry = Number(rows[0]?.retry_at);
  return Number.isFinite(retry) && retry > Date.now() ? new Date(retry) : undefined;
}

export async function subscriptionNoticeNeeded(
  database: Pick<Pool | PoolClient, 'query'>,
  ownerId: string,
) {
  return !(
    await database.query(
      `SELECT 1 FROM messages WHERE owner_id=$1 AND role='assistant' AND text=$2
     AND created_at>COALESCE((SELECT max(created_at) FROM model_usage WHERE owner_id=$1
       AND details->>'provider'='openai' AND cost_usd IS NULL
       AND details->>'status'='succeeded' AND NOT details ? 'dispatchedRequests'
       AND COALESCE((details->>'outputTokens')::numeric,0)>0),'-infinity'::timestamptz) LIMIT 1`,
      [ownerId, subscriptionLimitText],
    )
  ).rowCount;
}
