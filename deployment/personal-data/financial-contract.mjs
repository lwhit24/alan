const origin = 'https://www.lunchflow.app/api/v1/';
const fail = (code, http_status) => Object.assign(new Error(code), { code, http_status });
const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const day = (value) =>
  typeof value === 'string' &&
  /^\d{4}-\d{2}-\d{2}$/.test(value) &&
  Number.isFinite(Date.parse(value)) &&
  new Date(value).toISOString().slice(0, 10) === value;

function requestContract({ key, accountId, from, to }) {
  if (
    typeof key !== 'string' ||
    !/^[\x21-\x7e]{1,4096}$/.test(key) ||
    !Number.isSafeInteger(accountId) ||
    accountId < 0 ||
    !day(from) ||
    !day(to) ||
    from > to ||
    Date.parse(to) - Date.parse(from) > 6 * 86400000
  )
    throw fail('financial_probe_request_invalid');
}

export function inspectBalance(value) {
  if (
    !object(value) ||
    !object(value.balance) ||
    typeof value.balance.amount !== 'number' ||
    !Number.isFinite(value.balance.amount) ||
    typeof value.balance.currency !== 'string' ||
    !value.balance.currency.length ||
    value.balance.currency.length > 8
  )
    throw fail('balance_contract_changed');
  return { shape_valid: true, pending_inclusion: 'unknown', source_freshness: 'unknown' };
}

export function inspectTransactions(value, { accountId, from, to, includePending }) {
  if (
    !Number.isSafeInteger(accountId) ||
    accountId < 0 ||
    !day(from) ||
    !day(to) ||
    from > to ||
    typeof includePending !== 'boolean'
  )
    throw fail('financial_probe_request_invalid');
  if (
    !object(value) ||
    !Array.isArray(value.transactions) ||
    value.transactions.length > 1000 ||
    !Number.isInteger(value.total) ||
    value.total < 0 ||
    value.total > 1000000
  )
    throw fail('transactions_contract_changed');
  const ids = new Set();
  let pending = 0;
  let missingIds = 0;
  let missingSettledIds = 0;
  let duplicateIds = 0;
  let outsideWindow = 0;
  for (const row of value.transactions) {
    if (!object(row) || row.accountId !== accountId)
      throw fail('transaction_account_scope_mismatch');
    if (
      typeof row.isPending !== 'boolean' ||
      !day(row.date) ||
      typeof row.amount !== 'number' ||
      !Number.isFinite(row.amount) ||
      typeof row.currency !== 'string' ||
      !row.currency.length ||
      row.currency.length > 8 ||
      !(row.id === null || (typeof row.id === 'string' && row.id.length && row.id.length <= 1000))
    )
      throw fail('transaction_fields_changed');
    if (row.isPending) pending++;
    if (row.id === null) {
      missingIds++;
      if (!row.isPending) missingSettledIds++;
    } else {
      if (ids.has(row.id)) duplicateIds++;
      ids.add(row.id);
    }
    if (row.date < from || row.date > to) outsideWindow++;
  }
  return {
    record_count: value.transactions.length,
    reported_total_matches: value.total === value.transactions.length,
    pending_count: pending,
    settled_count: value.transactions.length - pending,
    missing_id_count: missingIds,
    unidentified_settled_count: missingSettledIds,
    duplicate_id_count: duplicateIds,
    outside_window_count: outsideWindow,
    unexpected_pending_count: includePending ? 0 : pending,
    source_freshness: 'unknown',
  };
}

async function responseJson(url, key) {
  let response;
  try {
    response = await fetch(url, {
      headers: { 'x-api-key': key, Accept: 'application/json' },
      redirect: 'manual',
      signal: AbortSignal.timeout(20000),
    });
  } catch (error) {
    throw fail(error.name === 'TimeoutError' ? 'provider_timeout' : 'provider_transport_error');
  }
  if (response.status !== 200) {
    await response.body?.cancel();
    throw fail(
      response.status >= 300 && response.status < 400
        ? 'provider_redirect_refused'
        : 'provider_http_error',
      response.status,
    );
  }
  if (response.headers.get('content-type')?.split(';')[0].trim() !== 'application/json') {
    await response.body?.cancel();
    throw fail('response_content_type', 200);
  }
  const parts = [];
  let size = 0;
  try {
    for await (const part of response.body) {
      size += part.length;
      if (size > 1048576) {
        throw fail('response_size_limit', 200);
      }
      parts.push(part);
    }
  } catch (error) {
    if (error.code === 'response_size_limit') throw error;
    throw fail('provider_body_transport_error');
  }
  try {
    return JSON.parse(Buffer.concat(parts).toString('utf8'));
  } catch {
    throw fail('response_json_invalid', 200);
  }
}

export async function probeFinancialContract(input, { base = origin } = {}) {
  requestContract(input);
  const path = `accounts/${input.accountId}/`;
  const balance = inspectBalance(await responseJson(new URL(path + 'balance', base), input.key));
  const transactions = async (includePending) => {
    const url = new URL(path + 'transactions', base);
    url.search = new URLSearchParams({
      from: input.from,
      to: input.to,
      include_pending: String(includePending),
    });
    const value = await responseJson(url, input.key);
    return {
      value,
      report: inspectTransactions(value, { ...input, includePending }),
    };
  };
  const settled = await transactions(false);
  const inclusive = await transactions(true);
  const inclusiveIds = new Set(
    inclusive.value.transactions.filter((row) => row.id !== null).map((row) => row.id),
  );
  const missing = new Set(
    settled.value.transactions
      .filter((row) => !row.isPending && row.id !== null && !inclusiveIds.has(row.id))
      .map((row) => row.id),
  );
  return {
    ok: true,
    stage: 'financial_contract_observed',
    requests_completed: 3,
    balance,
    settled: settled.report,
    including_pending: inclusive.report,
    settled_ids_absent_from_inclusive_count: missing.size,
    historical_coverage_verified: false,
    pending_reconciliation_verified: false,
    account_pot_relationships_verified: false,
    financial_data_stored: false,
    expenditure_model_enabled: false,
  };
}

if (import.meta.main) {
  try {
    const parts = [];
    let bytes = 0;
    for await (const part of process.stdin) {
      bytes += part.length;
      if (bytes > 8192) throw fail('financial_probe_request_invalid');
      parts.push(part);
    }
    const input = JSON.parse(Buffer.concat(parts).toString('utf8'));
    if (
      !object(input) ||
      Object.keys(input).some((name) => !['key', 'accountId', 'from', 'to'].includes(name))
    )
      throw fail('financial_probe_request_invalid');
    process.stdout.write(JSON.stringify(await probeFinancialContract(input)) + '\n');
  } catch (error) {
    const allowed = new Set([
      'financial_probe_request_invalid',
      'balance_contract_changed',
      'transactions_contract_changed',
      'transaction_account_scope_mismatch',
      'transaction_fields_changed',
      'provider_timeout',
      'provider_transport_error',
      'provider_redirect_refused',
      'provider_http_error',
      'response_content_type',
      'response_size_limit',
      'provider_body_transport_error',
      'response_json_invalid',
    ]);
    process.stdout.write(
      JSON.stringify({
        ok: false,
        code: allowed.has(error.code) ? error.code : 'financial_probe_failed',
        http_status: Number.isInteger(error.http_status) ? error.http_status : null,
      }) + '\n',
    );
    process.exitCode = 1;
  }
}
