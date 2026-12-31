import { inspectBalance, inspectTransactions } from './financial-contract.mjs';

const origin = 'https://www.lunchflow.app/api/v1/';
const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/;
const fail = (code, http_status) => Object.assign(new Error(code), { code, http_status });
const day = (value) =>
  typeof value === 'string' &&
  /^\d{4}-\d{2}-\d{2}$/.test(value) &&
  Number.isFinite(Date.parse(value)) &&
  new Date(value).toISOString().slice(0, 10) === value;

async function readResponse(url, key, now) {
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
  let bytes = 0;
  try {
    for await (const chunk of response.body) {
      bytes += chunk.length;
      if (bytes > 1048576) throw fail('response_size_limit', 200);
      parts.push(chunk);
    }
  } catch (error) {
    if (error.code === 'response_size_limit') throw error;
    throw fail('provider_body_transport_error');
  }
  try {
    const raw = new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(parts));
    return { raw, value: JSON.parse(raw), retrievedAt: now() };
  } catch {
    throw fail('response_json_invalid', 200);
  }
}

export async function collectFinancialCapture(
  input,
  { base = origin, now = () => new Date().toISOString() } = {},
) {
  if (
    typeof input.key !== 'string' ||
    !/^[\x21-\x7e]{1,4096}$/.test(input.key) ||
    !uuid.test(input.sourceId) ||
    !uuid.test(input.batchId) ||
    !Number.isSafeInteger(input.accountId) ||
    input.accountId < 0 ||
    !day(input.from) ||
    !day(input.to) ||
    input.from > input.to ||
    Date.parse(input.to) - Date.parse(input.from) > 6 * 86400000
  )
    throw fail('financial_capture_request_invalid');
  const path = `accounts/${input.accountId}/`;
  const balance = await readResponse(new URL(path + 'balance', base), input.key, now);
  inspectBalance(balance.value);
  const url = new URL(path + 'transactions', base);
  url.search = new URLSearchParams({ from: input.from, to: input.to, include_pending: 'true' });
  const transactions = await readResponse(url, input.key, now);
  const report = inspectTransactions(transactions.value, { ...input, includePending: true });
  if (
    !report.reported_total_matches ||
    report.duplicate_id_count ||
    report.unidentified_settled_count ||
    report.outside_window_count
  )
    throw fail('financial_window_contract_changed');
  const batch = {
    source_id: input.sourceId,
    batch_id: input.batchId,
    record_type: 'financial_capture',
    retrieved_at: transactions.retrievedAt,
    complete: true,
    scope: {
      endpoint: 'balance_and_transactions',
      coverage: 'provider_reported_window_total',
      transaction_count: report.record_count,
      settled_count: report.settled_count,
      pending_count: report.pending_count,
      historical_coverage_verified: false,
      pending_reconciliation_verified: false,
      expenditure_model_enabled: false,
    },
    records: [
      {
        source_record_id: String(input.accountId),
        source_updated_at: null,
        source_refreshed_at: null,
        payload: {
          account_id: String(input.accountId),
          window_from: input.from,
          window_to: input.to,
          include_pending: true,
          balance_retrieved_at: balance.retrievedAt,
          transactions_retrieved_at: transactions.retrievedAt,
          balance_json: balance.raw,
          transactions_json: transactions.raw,
        },
      },
    ],
  };
  if (Buffer.byteLength(JSON.stringify(batch)) > 3800000)
    throw fail('financial_capture_size_limit');
  return batch;
}

if (import.meta.main) {
  try {
    const parts = [];
    let bytes = 0;
    for await (const chunk of process.stdin) {
      bytes += chunk.length;
      if (bytes > 8192) throw fail('financial_capture_request_invalid');
      parts.push(chunk);
    }
    const input = JSON.parse(Buffer.concat(parts).toString('utf8'));
    if (
      !input ||
      Object.keys(input).some(
        (key) => !['key', 'sourceId', 'batchId', 'accountId', 'from', 'to'].includes(key),
      )
    )
      throw fail('financial_capture_request_invalid');
    process.stdout.write(JSON.stringify(await collectFinancialCapture(input)) + '\n');
  } catch (error) {
    const allowed = new Set([
      'financial_capture_request_invalid',
      'financial_window_contract_changed',
      'financial_capture_size_limit',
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
        code: allowed.has(error.code) ? error.code : 'financial_collection_failed',
        http_status: Number.isInteger(error.http_status) ? error.http_status : null,
      }) + '\n',
    );
    process.exitCode = 1;
  }
}
