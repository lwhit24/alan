import { createServer } from 'node:http';
import { timingSafeEqual } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import pg from 'pg';
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js';
import { queryWarehouse } from './query.mjs';

const schema = {
  schema: 'analysis',
  views: {
    ingestion_health: [
      'provider',
      'enabled',
      'outcome',
      'last_successful_retrieval_at',
      'records_without_source_freshness',
    ],
    observation_health: [
      'provider',
      'enabled',
      'outcome',
      'last_attempt_at',
      'last_successful_retrieval_at',
      'record_type',
      'last_retrieved_at',
      'coverage_complete',
      'record_count',
      'records_without_source_freshness',
    ],
    balances_latest: [
      'source_id',
      'account_id',
      'capture_id',
      'retrieved_at',
      'source_amount',
      'currency',
      'pending_inclusion',
      'source_refreshed_at',
      'amount_semantics',
    ],
    settled_transactions_latest_window: [
      'source_id',
      'account_id',
      'capture_id',
      'window_from',
      'window_to',
      'retrieved_at',
      'observation_ordinal',
      'source_transaction_id',
      'transaction_date',
      'source_amount',
      'currency',
      'merchant',
      'description',
      'source_refreshed_at',
      'spending_classification',
    ],
    pending_transactions_latest_window: [
      'source_id',
      'account_id',
      'capture_id',
      'window_from',
      'window_to',
      'retrieved_at',
      'observation_ordinal',
      'source_transaction_id',
      'transaction_date',
      'source_amount',
      'currency',
      'merchant',
      'description',
      'source_refreshed_at',
      'spending_classification',
    ],
    financial_coverage: [
      'source_id',
      'account_id',
      'window_from',
      'window_to',
      'transaction_count',
      'settled_count',
      'pending_count',
      'coverage_basis',
      'source_freshness',
      'balance_pending_inclusion',
      'historical_coverage_verified',
      'pending_reconciliation_verified',
      'account_pot_relationships_verified',
      'expenditure_model_enabled',
    ],
    accounts_current: [
      'account_id',
      'retrieved_at',
      'source_updated_at',
      'source_refreshed_at',
      'account_name',
      'institution_name',
      'currency',
      'connection_status',
    ],
  },
  source_freshness: 'unknown unless a provider refresh timestamp is present',
  financial_semantics:
    'Amounts are exact provider numerics with unverified units, signs and currency precision, not classified expenditure. Use the latest window only; pending and settled views are separate. Transfers, pot movements, repayments, balance inclusion and pending reconciliation remain unverified. Do not label source-amount totals as spending.',
};

const tools = [
  {
    name: 'query_warehouse',
    description:
      'Run dynamic read-only analytical SQL against approved analysis views. Source freshness can be unknown. Financial data covers only the latest observed window for captured accounts. Amounts are unclassified provider values; do not call their totals expenditure. Pending reconciliation, transfer and repayment classification and historical coverage remain unverified.',
    inputSchema: {
      type: 'object',
      properties: { sql: { type: 'string', minLength: 1, maxLength: 16000 } },
      required: ['sql'],
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'warehouse_schema',
    description: 'Describe the approved warehouse views and freshness limits.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
];

export function createSqlMcp({ pool, token, hosts }) {
  if (!/^[a-f0-9]{64}$/.test(token) || !(hosts instanceof Set) || !hosts.size)
    throw new Error('Invalid private SQL service configuration.');
  const expected = Buffer.from(`Bearer ${token}`);
  let active = 0;
  let queries = 0;
  const server = createServer(async (request, response) => {
    const reply = (status, code) => {
      response.writeHead(status, {
        'Content-Type': 'application/json',
        'Cache-Control': 'no-store',
      });
      response.end(JSON.stringify({ ok: status === 200, code }));
    };
    if (!hosts.has(request.headers.host) || request.headers.origin)
      return reply(403, 'origin_refused');
    if (request.method === 'GET' && request.url === '/healthz') return reply(200, 'ready');
    if (request.url !== '/mcp') return reply(404, 'not_found');
    const actual = Buffer.from(request.headers.authorization ?? '');
    if (actual.length !== expected.length || !timingSafeEqual(actual, expected))
      return reply(401, 'authentication_required');
    if (request.method !== 'POST') return reply(405, 'method_refused');
    if (active >= 2) return reply(503, 'query_capacity');
    active++;
    let mcp;
    response.once('close', () => {
      active--;
      void mcp?.close();
    });
    try {
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 32768) return reply(413, 'request_limit');
        chunks.push(chunk);
      }
      let body;
      try {
        body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      } catch {
        return reply(400, 'invalid_json');
      }
      mcp = new Server(
        { name: 'alan-personal-sql', version: '1.0.0' },
        { capabilities: { tools: {} } },
      );
      mcp.setRequestHandler(ListToolsRequestSchema, async () => ({ tools }));
      mcp.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
        if (params.name === 'warehouse_schema' && !Object.keys(params.arguments ?? {}).length)
          return { content: [{ type: 'text', text: JSON.stringify(schema) }] };
        const args = params.arguments;
        if (
          params.name !== 'query_warehouse' ||
          !args ||
          Object.keys(args).length !== 1 ||
          typeof args.sql !== 'string'
        )
          return {
            isError: true,
            content: [{ type: 'text', text: '{"error":"invalid_query_request"}' }],
          };
        if (queries >= 2)
          return { isError: true, content: [{ type: 'text', text: '{"error":"query_capacity"}' }] };
        queries++;
        try {
          const result = await queryWarehouse(pool, args.sql);
          return { content: [{ type: 'text', text: JSON.stringify(result) }] };
        } catch (error) {
          const code = /^(?:[A-Z0-9]{5}|result_limit)$/.test(error.code ?? '')
            ? error.code
            : 'query_unavailable';
          return {
            isError: true,
            content: [{ type: 'text', text: JSON.stringify({ error: 'query_failed', code }) }],
          };
        } finally {
          queries--;
        }
      });
      const transport = new StreamableHTTPServerTransport({
        sessionIdGenerator: undefined,
        enableJsonResponse: true,
      });
      await mcp.connect(transport);
      await transport.handleRequest(request, response, body);
    } catch {
      if (!response.headersSent) reply(500, 'request_failed');
      else response.end();
    }
  });
  server.requestTimeout = 5000;
  server.headersTimeout = 5000;
  server.keepAliveTimeout = 1000;
  server.maxRequestsPerSocket = 10;
  return server;
}

if (import.meta.main) {
  try {
    const token = await readFile('/run/secrets/mcp_token', 'utf8');
    const password = await readFile('/run/secrets/analyst_password', 'utf8');
    if (!/^[a-f0-9]{64}$/.test(password)) throw new Error('Invalid private database credential.');
    const pool = new pg.Pool({
      host: 'warehouse',
      port: 5432,
      database: 'personal',
      user: 'personal_analyst',
      password,
      max: 2,
      connectionTimeoutMillis: 2000,
      idleTimeoutMillis: 5000,
    });
    await queryWarehouse(pool, 'SELECT count(*) FROM ingestion_health');
    const server = createSqlMcp({
      pool,
      token,
      hosts: new Set([
        'alan-personal-sql:8080',
        '127.0.0.1:8080',
        'alan-financial-sql-candidate:8080',
      ]),
    });
    server.listen(8080, '0.0.0.0', () =>
      process.stdout.write('{"ok":true,"service":"personal-sql"}\n'),
    );
    const stop = () => server.close(() => void pool.end().then(() => process.exit()));
    process.on('SIGTERM', stop);
    process.on('SIGINT', stop);
  } catch {
    process.stderr.write('{"ok":false,"code":"sql_startup_refused"}\n');
    process.exit(1);
  }
}
