export async function queryWarehouse(pool, sql) {
  if (typeof sql !== 'string' || !sql.trim() || Buffer.byteLength(sql) > 16000)
    throw new Error('A query of at most 16000 bytes is required.');
  const client = await pool.connect();
  try {
    await client.query('BEGIN READ ONLY');
    await client.query("SET LOCAL statement_timeout = '2000ms'");
    await client.query("SET LOCAL lock_timeout = '500ms'");
    await client.query("SET LOCAL idle_in_transaction_session_timeout = '3000ms'");
    await client.query('SET LOCAL search_path = analysis, pg_catalog');
    const result = await client.query({
      text: `SELECT * FROM (${sql}) AS alan_result LIMIT 201`,
      values: [],
      queryMode: 'extended',
    });
    const rows = result.rows.slice(0, 200);
    if (Buffer.byteLength(JSON.stringify(rows)) > 256000)
      throw Object.assign(new Error('Warehouse result exceeds 256000 bytes.'), {
        code: 'result_limit',
      });
    await client.query('COMMIT');
    return { rows, truncated: result.rows.length > 200 };
  } finally {
    try {
      await client.query('ROLLBACK');
      client.release();
    } catch {
      client.release(true);
    }
  }
}
