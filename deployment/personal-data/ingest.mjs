import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';

const upsert = await readFile(new URL('./records.sql', import.meta.url), 'utf8');

export async function stageBatch(pool, { sourceId, records, complete = false }) {
  if (
    !Array.isArray(records) ||
    records.length > 1000 ||
    Buffer.byteLength(JSON.stringify(records)) > 4000000
  )
    throw Object.assign(
      new Error('Warehouse batch must contain at most 1000 records and 4000000 bytes.'),
      { code: 'invalid_data' },
    );
  const runId = randomUUID();
  const client = await pool.connect();
  let startedAt;
  let committing = false;
  let reusable = true;
  try {
    await client.query('BEGIN');
    await client.query("SET LOCAL statement_timeout = '5000ms'");
    await client.query("SET LOCAL lock_timeout = '2000ms'");
    const source = await client.query(
      'SELECT source_id FROM warehouse.sources WHERE source_id=$1 AND enabled FOR UPDATE',
      [sourceId],
    );
    if (source.rowCount !== 1)
      throw Object.assign(new Error('Warehouse source is missing or disabled.'), {
        code: 'source_unavailable',
      });
    startedAt = (await client.query('SELECT clock_timestamp() AS started')).rows[0].started;
    await client.query(
      "INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,outcome) VALUES ($1,$2,$3,'running')",
      [runId, sourceId, startedAt],
    );
    for (const record of records)
      await client.query(upsert, [
        sourceId,
        record.record_type,
        record.source_record_id,
        record.source_updated_at,
        record.source_refreshed_at ?? null,
        record.retrieved_at,
        JSON.stringify(record.payload),
      ]);
    const outcome = complete === true ? 'success' : 'incomplete';
    await client.query(
      'UPDATE warehouse.sync_runs SET finished_at=clock_timestamp(),outcome=$2,record_count=$3,error_class=$4 WHERE run_id=$1',
      [runId, outcome, records.length, complete === true ? null : 'coverage_unknown'],
    );
    committing = true;
    await client.query('COMMIT');
    return { outcome, record_count: records.length };
  } catch (error) {
    if (committing) {
      reusable = false;
      error.uncertain = true;
    } else {
      try {
        await client.query('ROLLBACK');
        if (startedAt) {
          const errorClass = /^(22|23)/.test(error.code ?? '')
            ? 'invalid_data'
            : error.code === '57014'
              ? 'timeout'
              : 'unavailable';
          await client.query(
            "INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,finished_at,outcome,error_class) VALUES ($1,$2,$3,clock_timestamp(),'failed',$4)",
            [runId, sourceId, startedAt, errorClass],
          );
        }
      } catch {
        reusable = false;
      }
    }
    throw error;
  } finally {
    client.release(!reusable);
  }
}
