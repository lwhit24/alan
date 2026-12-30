const endpoint = 'https://www.lunchflow.app/api/v1/accounts';
const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/;
const refuse = (code, http_status) => Object.assign(new Error(code), { code, http_status });

export function accountBatch(response, { sourceId, batchId, expectedCount, retrievedAt }) {
  if (
    !uuid.test(sourceId) ||
    !uuid.test(batchId) ||
    !Number.isInteger(expectedCount) ||
    expectedCount < 0 ||
    expectedCount > 1000 ||
    !Number.isFinite(Date.parse(retrievedAt))
  )
    throw refuse('invalid_collection_request');
  if (
    !response ||
    !Array.isArray(response.accounts) ||
    response.accounts.length !== expectedCount ||
    response.total !== expectedCount
  )
    throw refuse('account_coverage_changed');
  const ids = new Set();
  const records = response.accounts.map((account) => {
    if (
      !account ||
      typeof account !== 'object' ||
      Array.isArray(account) ||
      !Number.isSafeInteger(account.id) ||
      account.id < 0 ||
      ids.has(account.id)
    )
      throw refuse('account_identifier_contract_changed');
    ids.add(account.id);
    return {
      source_record_id: String(account.id),
      source_updated_at: null,
      source_refreshed_at: null,
      payload: account,
    };
  });
  return {
    source_id: sourceId,
    batch_id: batchId,
    record_type: 'account',
    retrieved_at: retrievedAt,
    complete: true,
    scope: {
      endpoint: 'accounts',
      coverage: 'response_total_matches',
      reported_total: response.total,
    },
    records,
  };
}

export async function collectAccounts(
  input,
  { url = endpoint, now = () => new Date().toISOString() } = {},
) {
  if (typeof input.key !== 'string' || !/^[\x21-\x7e]{1,4096}$/.test(input.key))
    throw refuse('invalid_credential');
  let response;
  try {
    response = await fetch(url, {
      headers: { 'x-api-key': input.key, Accept: 'application/json' },
      redirect: 'manual',
      signal: AbortSignal.timeout(20000),
    });
  } catch {
    throw refuse('provider_transport_error');
  }
  if (response.status !== 200) {
    await response.body?.cancel();
    throw refuse(
      response.status >= 300 && response.status < 400
        ? 'provider_redirect_refused'
        : 'provider_http_error',
      response.status,
    );
  }
  if (response.headers.get('content-type')?.split(';')[0].trim() !== 'application/json') {
    await response.body?.cancel();
    throw refuse('response_content_type', 200);
  }
  const parts = [];
  let size = 0;
  try {
    for await (const part of response.body) {
      size += part.length;
      if (size > 1048576) throw refuse('response_size_limit', 200);
      parts.push(part);
    }
  } catch (error) {
    if (error.code === 'response_size_limit') throw error;
    throw refuse('provider_timeout');
  }
  let value;
  try {
    value = JSON.parse(Buffer.concat(parts).toString('utf8'));
  } catch {
    throw refuse('response_json_invalid', 200);
  }
  return accountBatch(value, { ...input, retrievedAt: now() });
}

if (import.meta.main) {
  try {
    const parts = [];
    let size = 0;
    for await (const part of process.stdin) {
      size += part.length;
      if (size > 8192) throw refuse('collection_request_limit');
      parts.push(part);
    }
    const input = JSON.parse(Buffer.concat(parts).toString('utf8'));
    if (
      Object.keys(input).some(
        (key) => !['key', 'sourceId', 'batchId', 'expectedCount'].includes(key),
      )
    )
      throw refuse('invalid_collection_request');
    process.stdout.write(JSON.stringify(await collectAccounts(input)) + '\n');
  } catch (error) {
    process.stdout.write(
      JSON.stringify({
        ok: false,
        code: /^(?:invalid_|account_|provider_|response_|collection_)/.test(error.code ?? '')
          ? error.code
          : 'collection_failed',
        http_status: Number.isInteger(error.http_status) ? error.http_status : null,
      }) + '\n',
    );
    process.exitCode = 1;
  }
}
