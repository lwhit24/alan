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
    const identity = await client.query(`SELECT
      current_user = session_user
      AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
      AND pg_has_role(current_user, 'alan_analyst', 'MEMBER')
      AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles other
        WHERE other.rolname NOT IN (current_user, 'alan_analyst')
          AND pg_has_role(current_user, other.oid, 'MEMBER')
      ) AS safe
      FROM pg_catalog.pg_roles r WHERE r.rolname = current_user`);
    if (identity.rows[0]?.safe !== true)
      throw Object.assign(new Error('Warehouse queries require an exclusively analytical login.'), {
        code: '42501',
      });
    await client.query('SET LOCAL ROLE alan_analyst');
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
      await client.query('DISCARD ALL');
      client.release();
    } catch {
      client.release(true);
    }
  }
}
