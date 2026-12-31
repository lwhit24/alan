import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { chmod, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import { createServer } from 'node:http';
import test from 'node:test';
import pg from 'pg';
import { queryWarehouse } from './query.mjs';
import { warehouseWorkflow } from './n8n-workflow.mjs';
import { stageBatch } from './ingest.mjs';
import { observationsWorkflow } from './observations-workflow.mjs';
import { accountBatch, collectAccounts } from './accounts-collector.mjs';
import { createSqlMcp } from './sql-mcp.mjs';
import { probeFinancialContract } from './financial-contract.mjs';
import { collectFinancialCapture } from './financial-collector.mjs';
import { financialWorkflow } from './financial-workflow.mjs';
import { createSqlMcp as createFinancialSqlMcp } from './sql-mcp-financial.mjs';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { ownerFetch } from '../../src/providers/discovered/remote.ts';

const exec = promisify(execFile);
const privateInput = (args, input) =>
  new Promise((resolve, reject) => {
    const child = spawn('docker', ['--host=unix:///var/run/docker.sock', ...args]);
    const output = [];
    const errors = [];
    let size = 0;
    child.stdout.on('data', (part) => {
      size += part.length;
      if (size > 1048576) child.kill();
      else output.push(part);
    });
    child.stderr.on('data', (part) => {
      if (Buffer.concat(errors).length < 65536) errors.push(part);
    });
    child.on('error', reject);
    child.on('close', (code) =>
      resolve({
        code,
        stdout: Buffer.concat(output).toString(),
        stderr: Buffer.concat(errors).toString(),
      }),
    );
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify(input));
  });

const docker = async (...args) => {
  try {
    return (await exec('docker', ['--host=unix:///var/run/docker.sock', ...args])).stdout.trim();
  } catch (error) {
    error.stdout = String(error.stdout ?? '').slice(-6000);
    throw error;
  }
};

test('bootstrap verifies real HTTP downloads and refuses corrupt or oversized payloads', async () => {
  let mode = 'valid';
  const names = new Set(['install.py', 'compose.yaml', 'schema.sql', 'n8n-init.sh']);
  const server = createServer(async (request, response) => {
    const name = request.url.slice(1);
    if (!names.has(name)) {
      response.writeHead(404).end();
      return;
    }
    const content = await readFile(new URL('./' + name, import.meta.url));
    response.end(
      mode === 'oversized'
        ? Buffer.alloc(65537)
        : mode === 'corrupt'
          ? Buffer.concat([content, Buffer.from('corrupt')])
          : content,
    );
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const address = `http://127.0.0.1:${server.address().port}/`;
  const script = `import runpy,sys
m=runpy.run_path(sys.argv[1])
if sys.argv[3]=='valid':
    assert len(m['download_package'](sys.argv[2]))==4
else:
    try:
        m['download_package'](sys.argv[2])
        raise AssertionError('unverified download accepted')
    except SystemExit as error:
        assert 'checksum verification failed' in str(error)
`;
  try {
    for (const check of ['valid', 'corrupt', 'oversized']) {
      mode = check;
      await exec('python3', [
        '-c',
        script,
        fileURLToPath(new URL('./bootstrap.py', import.meta.url)),
        address,
        check,
      ]);
    }
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test('Lunch Flow probe bounds HTTP reads, refuses redirects and excludes private data', async () => {
  const sentinel = 'synthetic-private-probe-key';
  const privateValue = 'synthetic-private-account-field';
  let mode = 'valid';
  let forwarded = 0;
  const destination = createServer((_request, response) => {
    forwarded++;
    response.end('{}');
  });
  await new Promise((resolve) => destination.listen(0, '127.0.0.1', resolve));
  const server = createServer((request, response) => {
    assert.equal(request.method, 'GET');
    assert.equal(request.url, '/accounts');
    assert.equal(request.headers['x-api-key'], sentinel);
    response.statusCode = mode === 'redirect' ? 302 : /^\d+$/.test(mode) ? Number(mode) : 200;
    response.setHeader('Content-Type', mode === 'content-type' ? 'text/html' : 'application/json');
    if (mode === 'redirect')
      response.setHeader('Location', `http://127.0.0.1:${destination.address().port}/collect`);
    if (mode === 'slow') {
      response.write('{');
      const timer = setTimeout(() => response.end('}'), 2000);
      response.on('close', () => clearTimeout(timer));
      return;
    }
    const value = {
      accounts: [{ id: mode === 'string' ? 'opaque-synthetic-id' : 1, name: privateValue }],
      total: mode === 'partial' ? 2 : 1,
    };
    if (mode === 'duplicate') value.accounts.push(value.accounts[0]);
    if (mode === 'missing-total') delete value.total;
    response.end(
      mode === 'oversized'
        ? Buffer.alloc(1048577)
        : mode === 'invalid-json'
          ? privateValue
          : mode === 'missing-accounts'
            ? JSON.stringify({ error: privateValue })
            : response.statusCode !== 200
              ? sentinel + privateValue
              : JSON.stringify(value),
    );
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const endpoint = `http://127.0.0.1:${server.address().port}/accounts`;
  const script = `import json,runpy,sys
m=runpy.run_path(sys.argv[1])
try:
    print(json.dumps(m['fetch_accounts'](sys.argv[2],sys.argv[3],timeout=0.5,deadline=0.2)))
except BaseException as error:
    print(json.dumps(m['failure_report'](error)))
`;
  try {
    for (const scenario of [
      'valid',
      'string',
      'partial',
      'missing-total',
      'redirect',
      '401',
      '403',
      '429',
      '500',
      'missing-accounts',
      'invalid-json',
      'oversized',
      'duplicate',
      'content-type',
      'slow',
    ]) {
      mode = scenario;
      const { stdout, stderr } = await exec('python3', [
        '-I',
        '-c',
        script,
        fileURLToPath(new URL('./lunchflow-probe.py', import.meta.url)),
        endpoint,
        sentinel,
      ]);
      assert.equal(stderr, '');
      assert(!stdout.includes(sentinel));
      assert(!stdout.includes(privateValue));
      const result = JSON.parse(stdout);
      if (['valid', 'string', 'partial', 'missing-total'].includes(scenario)) {
        assert.equal(result.ok, true);
        assert.equal(result.account_count, 1);
        assert.equal(result.account_id_type, scenario === 'string' ? 'string' : 'integer');
        assert.equal(
          result.reported_total_matches,
          scenario === 'missing-total' ? null : scenario !== 'partial',
        );
      } else {
        assert.equal(result.ok, false);
        if (/^\d+$/.test(scenario)) assert.equal(result.http_status, Number(scenario));
        if (scenario === 'redirect') assert.equal(result.code, 'redirect_refused');
        if (scenario === 'slow') assert.equal(result.code, 'provider_deadline');
        if (scenario === 'oversized') assert.equal(result.code, 'response_size_limit');
      }
    }
    assert.equal(forwarded, 0);
    const request = {
      sourceId: randomUUID(),
      batchId: randomUUID(),
      expectedCount: 1,
      retrievedAt: '2026-01-01T00:00:00Z',
    };
    const snapshot = accountBatch({ accounts: [{ id: 1, name: privateValue }], total: 1 }, request);
    assert.equal(snapshot.records[0].source_updated_at, null);
    assert.equal(snapshot.records[0].source_refreshed_at, null);
    assert.throws(
      () => accountBatch({ accounts: [{ id: 1 }], total: 2 }, request),
      /account_coverage_changed/,
    );
    assert.throws(
      () => accountBatch({ accounts: [{ id: null }], total: 1 }, request),
      /account_identifier_contract_changed/,
    );
  } finally {
    server.closeAllConnections();
    destination.closeAllConnections();
    await Promise.all([
      new Promise((resolve) => server.close(resolve)),
      new Promise((resolve) => destination.close(resolve)),
    ]);
  }
});

test('capacity report excludes host identities, paths, environment and unknown labels', async () => {
  const sentinel = 'private-owner-secret.example';
  const fixture = {
    info: { NCPU: 4, MemTotal: 8 * 1024 ** 3, DockerRootDir: sentinel, Name: sentinel },
    containers: [
      {
        Name: sentinel,
        Config: {
          Image: 'n8nio/n8n:3.7.6',
          Env: [sentinel],
          Labels: { 'com.docker.compose.service': sentinel },
        },
        State: { Running: true, Health: { Status: 'healthy' } },
        HostConfig: { Memory: 512 * 1024 ** 2, NanoCpus: 500000000, Binds: [sentinel] },
        Mounts: [{ Type: 'volume', Name: sentinel, Source: sentinel }],
        NetworkSettings: { Ports: { '5678/tcp': [{ HostIp: sentinel, HostPort: '5679' }] } },
      },
    ],
    memory: { MemAvailable: 4 * 1024 ** 2 },
    disk: { available: 30 * 1024 ** 3, total: 100 * 1024 ** 3 },
    snapshots: 2,
  };
  const script =
    "import json,runpy,sys; f=json.loads(sys.argv[2]); print(json.dumps(runpy.run_path(sys.argv[1])['project'](**f)))";
  const { stdout } = await exec('python3', [
    '-c',
    script,
    fileURLToPath(new URL('./audit.py', import.meta.url)),
    JSON.stringify(fixture),
  ]);
  assert.equal(stdout.includes(sentinel), false);
  const report = JSON.parse(stdout);
  assert.equal(report.memory_available_mib, 4096);
  assert.equal(report.containers[0].service, 'other');
  assert.equal(report.containers[0].n8n_image, true);
  assert.equal(report.containers[0].volume_count, 1);
  assert.equal(report.off_host_backup_verified, false);
});

test('installer guards files and private credential entry refuses terminal echo and fallback', async () => {
  const fixtures = await mkdtemp(join(dirname(process.cwd()), '.alan-installer-guard-'));
  const script = `import json,os,pty,runpy,select,shutil,signal,subprocess,sys,termios,time
from pathlib import Path
m=runpy.run_path(sys.argv[1])
source=Path(sys.argv[1]).parent
root=Path(sys.argv[2])
credential_source=Path(sys.argv[1]).with_name('lunchflow-credential.py')
credential=runpy.run_path(str(credential_source))
sentinel=b'synthetic-private-terminal-key'
pid,terminal=pty.fork()
if pid==0:
    try:
        captured=credential['read_credential']()
        assert captured.encode()==sentinel
        print(json.dumps({'captured':True}),flush=True)
        os._exit(0)
    except BaseException:
        os._exit(1)
output=b''
sent=False
finished=False
deadline=time.monotonic()+10
try:
    while time.monotonic()<deadline:
        if not select.select([terminal],[],[],0.1)[0]:
            continue
        try:
            block=os.read(terminal,4096)
        except OSError:
            break
        if not block:
            break
        output+=block
        if not sent and not termios.tcgetattr(terminal)[3] & termios.ECHO:
            os.write(terminal,sentinel+b'\\n')
            sent=True
        if b'"captured": true' in output:
            finished=True
            break
    if not finished:
        os.kill(pid,signal.SIGKILL)
    _,status=os.waitpid(pid,0)
    assert sent and finished and os.waitstatus_to_exitcode(status)==0
    assert sentinel not in output
finally:
    os.close(terminal)
probe='import runpy,sys; m=runpy.run_path(sys.argv[1]); m["read_credential"]()'
result=subprocess.run(['python3','-I','-c',probe,str(credential_source)],input=sentinel,capture_output=True)
assert result.returncode!=0 and sentinel not in result.stdout and sentinel not in result.stderr
for arguments in [[],['--approve-credential-entry'],['--approve-credential-entry='+sentinel.decode()]]:
    result=subprocess.run(['python3','-I',str(credential_source),*arguments],input=sentinel,capture_output=True)
    assert result.returncode!=0 and sentinel not in result.stdout and sentinel not in result.stderr
    assert json.loads(result.stdout)['code'] in ['credential_entry_approval_required','root_console_required','interactive_root_console_required']
for name in m['PINS']:
    shutil.copyfile(source/name,root/name)
m['payload'](root)
path=root/'compose.yaml'
path.write_bytes(path.read_bytes()+b'changed')
try:
    m['payload'](root)
    raise AssertionError('changed payload accepted')
except m['Refused'] as error:
    assert error.code=='source_checksum'
path.unlink()
path.symlink_to(source/'compose.yaml')
try:
    m['payload'](root)
    raise AssertionError('symlink accepted')
except m['Refused'] as error:
    assert error.code=='source_type'
path.unlink()
path.write_text('synthetic')
path.chmod(0o666)
try:
    m['trusted'](path,owner=os.geteuid())
    raise AssertionError('unsafe permissions accepted')
except m['Refused'] as error:
    assert error.code=='file_permissions'
`;
  try {
    await exec('python3', [
      '-c',
      script,
      fileURLToPath(new URL('./install.py', import.meta.url)),
      fixtures,
    ]);
  } finally {
    await rm(fixtures, { recursive: true, force: true });
  }
});

test('financial contract probe bounds real HTTP reads and preserves unknown financial semantics', async () => {
  const key = 'synthetic-private-financial-key';
  const secret = 'synthetic-private-financial-record';
  const requests = [];
  let mode = 'valid';
  let forwarded = 0;
  const sink = createServer((_request, response) => {
    forwarded++;
    response.end('{}');
  });
  await new Promise((resolve) => sink.listen(0, '127.0.0.1', resolve));
  const server = createServer((request, response) => {
    assert.equal(request.headers['x-api-key'], key);
    const url = new URL(request.url, 'http://localhost');
    requests.push(url.pathname + url.search);
    response.statusCode = mode === 'http' ? 429 : mode === 'redirect' ? 302 : 200;
    response.setHeader('Content-Type', mode === 'content' ? 'text/html' : 'application/json');
    if (mode === 'redirect')
      response.setHeader('Location', `http://127.0.0.1:${sink.address().port}/steal`);
    if (mode === 'large') return response.end('x'.repeat(1048577));
    if (mode === 'json') return response.end('not-json-' + secret);
    if (url.pathname.endsWith('/balance'))
      return response.end(
        JSON.stringify({ balance: { amount: 123.45, currency: 'GBP' }, private_value: secret }),
      );
    const row = {
      id: secret,
      accountId: 1,
      amount: -12.34,
      currency: 'GBP',
      date: '2026-12-29',
      isPending: false,
      description: secret,
    };
    const pending = { ...row, id: null, isPending: true };
    const inclusive = url.searchParams.get('include_pending') === 'true';
    const rows = [
      row,
      ...(inclusive ? [pending, { ...pending, description: secret + '-second' }] : []),
    ];
    if (mode === 'scope') rows[0].accountId = 2;
    if (mode === 'duplicate') rows.push({ ...row });
    if (mode === 'date') rows[0].date = '2026-12-01';
    if (mode === 'flag') rows[0].isPending = undefined;
    if (mode === 'settled-null') rows[0].id = null;
    if (mode === 'pending-filter') rows[0].isPending = true;
    response.end(
      JSON.stringify({ transactions: rows, total: mode === 'coverage' ? 100 : rows.length }),
    );
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const input = { key, accountId: 1, from: '2026-12-24', to: '2026-12-30' };
  const options = { base: `http://127.0.0.1:${server.address().port}/api/v1/` };
  try {
    const result = await probeFinancialContract(input, options);
    assert.equal(result.requests_completed, 3);
    assert.equal(result.including_pending.pending_count, 2);
    assert.equal(result.including_pending.missing_id_count, 2);
    assert.equal(result.balance.pending_inclusion, 'unknown');
    assert.equal(result.balance.source_freshness, 'unknown');
    assert.equal(result.pending_reconciliation_verified, false);
    assert.equal(result.historical_coverage_verified, false);
    assert(!JSON.stringify(result).includes(secret));
    assert(!JSON.stringify(result).includes(key));
    assert.deepEqual(requests, [
      '/api/v1/accounts/1/balance',
      '/api/v1/accounts/1/transactions?from=2026-12-24&to=2026-12-30&include_pending=false',
      '/api/v1/accounts/1/transactions?from=2026-12-24&to=2026-12-30&include_pending=true',
    ]);
    for (const [choice, field, expected] of [
      ['coverage', 'reported_total_matches', false],
      ['duplicate', 'duplicate_id_count', 1],
      ['date', 'outside_window_count', 1],
      ['settled-null', 'unidentified_settled_count', 1],
      ['pending-filter', 'unexpected_pending_count', 1],
    ]) {
      mode = choice;
      assert.equal((await probeFinancialContract(input, options)).settled[field], expected);
    }
    for (const [choice, code] of [
      ['scope', 'transaction_account_scope_mismatch'],
      ['flag', 'transaction_fields_changed'],
      ['redirect', 'provider_redirect_refused'],
      ['large', 'response_size_limit'],
      ['content', 'response_content_type'],
      ['json', 'response_json_invalid'],
      ['http', 'provider_http_error'],
    ]) {
      mode = choice;
      await assert.rejects(probeFinancialContract(input, options), (error) => {
        assert.equal(error.code, code);
        assert(!JSON.stringify(error).includes(secret));
        assert(!JSON.stringify(error).includes(key));
        if (choice === 'http') assert.equal(error.http_status, 429);
        return true;
      });
    }
    assert.equal(forwarded, 0);
    const before = requests.length;
    for (const changes of [
      { to: '2026-12-31' },
      { from: '2026-02-30' },
      { accountId: '../other' },
      { key: key + '\n' },
    ])
      await assert.rejects(
        probeFinancialContract({ ...input, ...changes }, options),
        (error) => error.code === 'financial_probe_request_invalid',
      );
    assert.equal(requests.length, before);
  } finally {
    await Promise.all([
      new Promise((resolve) => server.close(resolve)),
      new Promise((resolve) => sink.close(resolve)),
    ]);
  }
});

test('financial account choice stays on the private terminal and refuses fallback', async () => {
  const script = `import json,os,pty,runpy,select,signal,subprocess,sys,termios,time
m=runpy.run_path(sys.argv[1])
accounts=[{'account_id':str(n),'account_name':'synthetic-private-choice-\\x1b[2J','institution_name':'synthetic','currency':'GBP'} for n in [1,2]]
pid,terminal=pty.fork()
if pid==0:
    selected=m['private_choice'](accounts)
    print(json.dumps({'selection_matches':selected=='2'}),flush=True)
    os._exit(0)
output=b''
sent=False
finished=False
try:
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        readable,_,_=select.select([terminal],[],[],0.1)
        if readable:
            try:
                block=os.read(terminal,65536)
            except OSError:
                break
            if not block:
                break
            output+=block
        if not sent and not termios.tcgetattr(terminal)[3] & termios.ECHO:
            os.write(terminal,b'2\\n')
            sent=True
        if b'"selection_matches": true' in output:
            finished=True
            break
    if not finished:
        os.kill(pid,signal.SIGKILL)
    _,status=os.waitpid(pid,0)
    assert finished and sent and os.waitstatus_to_exitcode(status)==0
    assert b'\\x1b' not in output and b'\\\\u001b[2J' in output
    assert b'Account number (hidden): 2' not in output
finally:
    os.close(terminal)
code='import runpy,sys;m=runpy.run_path(sys.argv[1]);m["private_choice"]([])'
result=subprocess.run(['python3','-I','-c',code,sys.argv[1]],input=b'2\\n',capture_output=True)
assert result.returncode!=0 and b'private-choice' not in result.stdout and b'private-choice' not in result.stderr
result=subprocess.run(['python3','-I',sys.argv[1],'--revision','0'*40,'--approve-financial-contract-probe'],input=b'2\\n',capture_output=True)
assert json.loads(result.stdout)['code']=='financial_probe_approval_required'
print(json.dumps({'private_selection_verified':True}))
`;
  const { stdout } = await exec('python3', [
    '-c',
    script,
    fileURLToPath(new URL('./financial-probe.py', import.meta.url)),
  ]);
  assert.equal(JSON.parse(stdout).private_selection_verified, true);
});

test('stored inventory audit separates private terminal labels from bounded diagnostics', async () => {
  const script = `import datetime,json,os,pty,runpy,select,signal,subprocess,sys,time
m=runpy.run_path(sys.argv[1])
sentinel='synthetic-private-inventory-\\x1b[2J'
snapshot={'transaction_read_only':'on','source_enabled':True,'inventory_retrieved_at':'2026-12-30T00:00:00Z','inventory':[{'account_id':'1','payload':{'id':1,'name':sentinel,'institution_name':sentinel,'currency':'GBP','connection_id':'synthetic-private-connection','ownership':'synthetic-private-owner','parent_account_id':'2'},'source_refreshed_at':None},{'account_id':'2','payload':{'id':2,'name':'synthetic-private-second','connection_id':'synthetic-private-connection','account_type':'synthetic-private-type'},'source_refreshed_at':None}],'financial':[{'account_id':'1','transaction_count':3,'settled_count':1,'pending_count':2}],'balance_snapshot_count':1,'stored_financial_capture_count':2}
report=m['report_snapshot'](snapshot,datetime.datetime(2026,12,31,tzinfo=datetime.timezone.utc))
assert report['inventory_account_count']==2 and report['financial_account_count']==1 and report['accounts_without_financial_capture']==1
assert report['distinct_stored_connection_values']==1 and report['accounts_with_ownership_metadata']==1 and report['accounts_with_candidate_parent_metadata']==1
assert report['stored_financial_capture_count']==2 and report['visible_settled_transaction_count']==1 and report['visible_pending_transaction_count']==2
assert report['inventory_snapshot_age_band']=='one_to_seven_days'
assert not report['live_rest_inventory_verified'] and not report['intended_account_coverage_verified'] and not report['account_pot_relationships_verified']
assert 'synthetic-private' not in json.dumps(report)
assert m['age_band']('2027-01-01T00:00:00Z',datetime.datetime(2026,12,31,tzinfo=datetime.timezone.utc))=='future'
invalid={**snapshot,'transaction_read_only':'off'}
try:
    m['report_snapshot'](invalid)
    raise AssertionError('non-read-only audit accepted')
except m['Refused'] as error:
    assert error.code=='read_only_snapshot_contract'
public_read,public_write=os.pipe()
pid,terminal=pty.fork()
if pid==0:
    os.close(public_read)
    os.dup2(public_write,1)
    os.close(public_write)
    m['private_review'](snapshot)
    print(json.dumps(report),flush=True)
    os._exit(0)
os.close(public_write)
private=b''
finished=False
try:
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        ready,_,_=select.select([terminal],[],[],0.1)
        if ready:
            try:
                block=os.read(terminal,65536)
            except OSError:
                finished=True
                break
            if not block:
                finished=True
                break
            private+=block
    if not finished:
        os.kill(pid,signal.SIGKILL)
    _,status=os.waitpid(pid,0)
    public=os.read(public_read,65536)
    assert finished and os.waitstatus_to_exitcode(status)==0
    assert b'synthetic-private-inventory' in private and b'\\u001b[2J' in private and b'\\x1b' not in private
    assert b'synthetic-private' not in public and json.loads(public)==report
finally:
    os.close(terminal)
    os.close(public_read)
code='import runpy,sys;m=runpy.run_path(sys.argv[1]);m["private_review"]({})'
result=subprocess.run(['python3','-I','-c',code,sys.argv[1]],input=b'',capture_output=True)
assert result.returncode!=0 and b'private_terminal_required' in result.stderr and b'synthetic-private' not in result.stdout
print(json.dumps({'bounded_report_and_private_terminal_verified':True}))
`;
  const { stdout } = await exec('python3', [
    '-c',
    script,
    fileURLToPath(new URL('./audit-inventory.py', import.meta.url)),
  ]);
  assert.equal(JSON.parse(stdout).bounded_report_and_private_terminal_verified, true);
});

test('personal warehouse enforces real database isolation and repeatable ingestion', async (t) => {
  const container = await docker(
    'run',
    '--rm',
    '-d',
    '--pull=never',
    '-e',
    'POSTGRES_HOST_AUTH_METHOD=trust',
    '-e',
    'POSTGRES_DB=personal_test',
    '-p',
    '127.0.0.1::5432',
    'postgres:17-alpine',
  );
  const pools = [];
  try {
    let ready = false;
    for (let attempt = 0; attempt < 60; attempt++) {
      try {
        await docker(
          'exec',
          container,
          'pg_isready',
          '-h',
          '127.0.0.1',
          '-U',
          'postgres',
          '-d',
          'personal_test',
        );
        ready = true;
        break;
      } catch {
        await delay(250);
      }
    }
    assert.equal(ready, true, 'Disposable PostgreSQL did not become ready.');
    const mapping = await docker('port', container, '5432/tcp');
    assert.match(mapping, /^127\.0\.0\.1:\d+$/);
    const port = Number(mapping.split(':')[1]);
    const connect = (user, database = 'personal_test') => {
      const pool = new pg.Pool({
        host: '127.0.0.1',
        port,
        user,
        database,
        max: 1,
      });
      pools.push(pool);
      return pool;
    };
    const admin = connect('postgres');
    await docker(
      'cp',
      fileURLToPath(new URL('./schema.sql', import.meta.url)),
      `${container}:/schema.sql`,
    );
    await docker(
      'exec',
      container,
      'psql',
      '-U',
      'postgres',
      '-d',
      'personal_test',
      '-v',
      'ON_ERROR_STOP=1',
      '-f',
      '/schema.sql',
    );
    await admin.query(
      'CREATE ROLE analyst_test LOGIN IN ROLE alan_analyst; CREATE ROLE ingest_test LOGIN IN ROLE alan_ingest',
    );
    await admin.query(await readFile(new URL('./observations.sql', import.meta.url), 'utf8'));
    await admin.query(await readFile(new URL('./financial.sql', import.meta.url), 'utf8'));
    const reader = connect('analyst_test');
    const writer = connect('ingest_test');
    const source = '00000000-0000-4000-8000-000000000001';
    const workflow = await warehouseWorkflow();
    const upsert = workflow.nodes.find((node) => node.id === 'write').parameters.query;
    const record = (revision, retrieved, payload) =>
      writer.query(upsert, [
        source,
        'synthetic',
        'record-one',
        revision,
        null,
        retrieved,
        JSON.stringify(payload),
      ]);

    await t.test(
      'reader can query curated views but cannot read raw records, write, create or assume ingestion role',
      async () => {
        await writer.query('INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,$2)', [
          source,
          'synthetic',
        ]);
        const result = await queryWarehouse(reader, 'SELECT provider FROM ingestion_health');
        assert.deepEqual(result.rows, [{ provider: 'synthetic' }]);
        for (const sql of [
          'SELECT * FROM warehouse.records',
          "INSERT INTO warehouse.sources(source_id,provider) VALUES (gen_random_uuid(),'forbidden')",
          'CREATE TABLE public.forbidden(id int)',
          'CREATE TEMP TABLE forbidden(id int)',
          'SET ROLE alan_ingest',
          "COPY (SELECT 1) TO PROGRAM 'true'",
        ])
          await assert.rejects(reader.query(sql), (error) => error.code === '42501');
        await assert.rejects(
          writer.query('DELETE FROM warehouse.sources'),
          (error) => error.code === '42501',
        );
      },
    );

    await t.test(
      'upserts are idempotent, accept corrections and reject out of order revisions',
      async () => {
        await record('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', { amount: 10 });
        await record('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z', { amount: 10 });
        await record('2026-01-03T00:00:00Z', '2026-01-04T00:00:00Z', { amount: 12 });
        await record('2026-01-01T00:00:00Z', '2026-01-05T00:00:00Z', { amount: 99 });
        assert.deepEqual((await writer.query('SELECT payload FROM warehouse.records')).rows, [
          { payload: { amount: 12 } },
        ]);
        const result = await queryWarehouse(
          reader,
          'SELECT latest_source_refresh_at, records_without_source_freshness, last_successful_retrieval_at FROM ingestion_health',
        );
        assert.equal(result.rows[0].latest_source_refresh_at, null);
        assert.equal(result.rows[0].records_without_source_freshness, '1');
        assert.equal(result.rows[0].last_successful_retrieval_at, null);
      },
    );

    await t.test(
      'dynamic queries cap rows, reject stacked commands, time out and leave the connection reusable',
      async () => {
        const capped = await queryWarehouse(reader, 'SELECT generate_series(1,1000) AS n');
        assert.equal(capped.rows.length, 200);
        assert.equal(capped.truncated, true);
        await assert.rejects(
          queryWarehouse(reader, 'SELECT 1) AS escape; SELECT 2; SELECT (1'),
          (error) => error.code === '42601',
        );
        await assert.rejects(
          queryWarehouse(reader, 'SELECT pg_sleep(5)'),
          (error) => error.code === '57014',
        );
        await assert.rejects(
          queryWarehouse(reader, "SELECT repeat('x',256001)"),
          (error) => error.code === 'result_limit',
        );
        assert.deepEqual((await queryWarehouse(reader, 'SELECT 1 AS n')).rows, [{ n: 1 }]);
      },
    );
    await t.test(
      'failed sync keeps the previous success without inventing source freshness',
      async () => {
        await writer.query(
          `INSERT INTO warehouse.sync_runs(run_id,source_id,started_at,finished_at,outcome,error_class)
        VALUES ('00000000-0000-4000-8000-000000000002',$1,'2026-01-01','2026-01-02','success',NULL),
               ('00000000-0000-4000-8000-000000000003',$1,'2026-01-03','2026-01-04','failed','timeout')`,
          [source],
        );
        const { rows } = await queryWarehouse(
          reader,
          'SELECT outcome,last_successful_retrieval_at,latest_source_refresh_at FROM ingestion_health',
        );
        assert.equal(rows[0].outcome, 'failed');
        assert.equal(
          rows[0].last_successful_retrieval_at.toISOString(),
          '2026-01-02T00:00:00.000Z',
        );
        assert.equal(rows[0].latest_source_refresh_at, null);
      },
    );
    await t.test(
      'bootstrap refuses a populated database without changing existing records',
      async () => {
        await assert.rejects(
          docker(
            'exec',
            container,
            'psql',
            '-U',
            'postgres',
            '-d',
            'personal_test',
            '-v',
            'ON_ERROR_STOP=1',
            '-f',
            '/schema.sql',
          ),
        );
        assert.deepEqual((await writer.query('SELECT payload FROM warehouse.records')).rows, [
          { payload: { amount: 12 } },
        ]);
      },
    );
    await t.test(
      'batch ingestion rolls back partial writes and refuses paused sources',
      async () => {
        const batchSource = randomUUID();
        await writer.query(
          "INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,'synthetic')",
          [batchSource],
        );
        const item = {
          record_type: 'synthetic',
          source_record_id: 'batch-record',
          source_updated_at: '2026-01-01T00:00:00Z',
          retrieved_at: '2026-01-02T00:00:00Z',
          payload: { private: 'synthetic-only' },
        };
        const input = { sourceId: batchSource, records: [item] };
        assert.equal((await stageBatch(writer, input)).outcome, 'incomplete');
        assert.equal((await stageBatch(writer, { ...input, complete: true })).outcome, 'success');
        assert.equal(
          (
            await writer.query('SELECT count(*) FROM warehouse.records WHERE source_id=$1', [
              batchSource,
            ])
          ).rows[0].count,
          '1',
        );
        await assert.rejects(
          stageBatch(writer, {
            ...input,
            complete: true,
            records: [
              { ...item, payload: { private: 'must-roll-back' } },
              { ...item, source_record_id: 'x'.repeat(1001) },
            ],
          }),
          (error) => error.code === '23514',
        );
        assert.deepEqual(
          (
            await writer.query('SELECT payload FROM warehouse.records WHERE source_id=$1', [
              batchSource,
            ])
          ).rows,
          [{ payload: item.payload }],
        );
        const runs = (
          await writer.query(
            'SELECT outcome,error_class FROM warehouse.sync_runs WHERE source_id=$1 ORDER BY started_at',
            [batchSource],
          )
        ).rows;
        assert.deepEqual(runs, [
          { outcome: 'incomplete', error_class: 'coverage_unknown' },
          { outcome: 'success', error_class: null },
          { outcome: 'failed', error_class: 'invalid_data' },
        ]);
        await writer.query('UPDATE warehouse.sources SET enabled=false WHERE source_id=$1', [
          batchSource,
        ]);
        await assert.rejects(
          stageBatch(writer, input),
          (error) => error.code === 'source_unavailable',
        );
        assert.equal(
          (
            await writer.query('SELECT count(*) FROM warehouse.sync_runs WHERE source_id=$1', [
              batchSource,
            ])
          ).rows[0].count,
          '3',
        );
      },
    );
    await t.test('query adapter refuses privileged pools and clears session locks', async () => {
      await assert.rejects(queryWarehouse(admin, 'SELECT 1'), (error) => error.code === '42501');
      await assert.rejects(queryWarehouse(writer, 'SELECT 1'), (error) => error.code === '42501');
      await queryWarehouse(reader, 'SELECT pg_advisory_lock(42)');
      const result = await admin.query('SELECT pg_try_advisory_lock(42) AS acquired');
      assert.equal(result.rows[0].acquired, true);
      await admin.query('SELECT pg_advisory_unlock(42)');
    });
    await t.test(
      'observation batches preserve unknown timestamps and enforce atomic replay and pause',
      async () => {
        const observationSource = '00000000-0000-4000-8000-000000000002';
        await writer.query('INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,$2)', [
          observationSource,
          'lunchflow',
        ]);
        const batch = {
          batch_id: randomUUID(),
          source_id: observationSource,
          record_type: 'account',
          retrieved_at: '2026-01-03T12:00:00Z',
          complete: true,
          scope: { endpoint: 'accounts', coverage: 'reported_total_matches' },
          records: [
            {
              source_record_id: '1',
              source_updated_at: null,
              source_refreshed_at: null,
              payload: { id: 1, name: 'Synthetic private account', currency: 'GBP' },
            },
            {
              source_record_id: null,
              source_updated_at: null,
              source_refreshed_at: null,
              payload: { id: null, name: 'Synthetic unknown identity' },
            },
          ],
        };
        const stage = (value) =>
          writer.query('SELECT * FROM warehouse.stage_observations($1::jsonb)', [
            JSON.stringify(value),
          ]);
        assert.deepEqual((await stage(batch)).rows, [
          { outcome: 'success', record_count: 2, error_class: null, replayed: false },
        ]);
        assert.equal((await stage(batch)).rows[0].replayed, true);
        await assert.rejects(
          stage({ ...batch, scope: { changed: true } }),
          (error) => error.code === '22023',
        );
        assert.equal(
          (
            await admin.query(
              'SELECT count(*) FROM warehouse.observation_batches WHERE source_id=$1',
              [observationSource],
            )
          ).rows[0].count,
          '1',
        );
        const rows = (
          await admin.query(
            'SELECT source_record_id,source_updated_at,source_refreshed_at FROM warehouse.observations WHERE batch_id=$1 ORDER BY record_ordinal',
            [batch.batch_id],
          )
        ).rows;
        assert.deepEqual(rows, [
          { source_record_id: '1', source_updated_at: null, source_refreshed_at: null },
          { source_record_id: null, source_updated_at: null, source_refreshed_at: null },
        ]);
        const health = (
          await reader.query(
            'SELECT record_count,records_without_source_freshness FROM analysis.observation_health WHERE source_id=$1',
            [observationSource],
          )
        ).rows[0];
        assert.deepEqual(health, { record_count: 2, records_without_source_freshness: '2' });
        const invalid = {
          ...batch,
          batch_id: randomUUID(),
          records: [batch.records[0], { payload: 'invalid' }],
        };
        assert.equal((await stage(invalid)).rows[0].outcome, 'failed');
        assert.equal(
          (
            await admin.query(
              'SELECT count(*) FROM warehouse.observation_batches WHERE batch_id=$1',
              [invalid.batch_id],
            )
          ).rows[0].count,
          '0',
        );
        assert.equal(
          (
            await admin.query('SELECT record_count FROM warehouse.sync_runs WHERE run_id=$1', [
              invalid.batch_id,
            ])
          ).rows[0].record_count,
          0,
        );
        await assert.rejects(stage(invalid), (error) => error.code === '22023');
        const failedHealth = (
          await reader.query(
            'SELECT outcome,last_successful_retrieval_at FROM analysis.observation_health WHERE source_id=$1',
            [observationSource],
          )
        ).rows[0];
        assert.equal(failedHealth.outcome, 'failed');
        assert(failedHealth.last_successful_retrieval_at);
        await writer.query('UPDATE warehouse.sources SET enabled=false WHERE source_id=$1', [
          observationSource,
        ]);
        await assert.rejects(stage(batch), (error) => error.code === '42501');
        await writer.query('UPDATE warehouse.sources SET enabled=true WHERE source_id=$1', [
          observationSource,
        ]);
        for (const sql of [
          'SELECT * FROM warehouse.observations',
          'SELECT * FROM warehouse.observation_batches',
          "SELECT warehouse.stage_observations('{}'::jsonb)",
          'SET ROLE alan_observation_writer',
        ])
          await assert.rejects(reader.query(sql), (error) => error.code === '42501');
        await assert.rejects(
          writer.query('DELETE FROM warehouse.observation_batches'),
          (error) => error.code === '42501',
        );
      },
    );

    await t.test(
      'financial captures preserve exact amounts and expose only registered latest windows',
      async () => {
        const financialSource = '00000000-0000-4000-8000-000000000005';
        await writer.query('INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,$2)', [
          financialSource,
          'synthetic',
        ]);
        await writer.query('SELECT * FROM warehouse.stage_observations($1::jsonb)', [
          JSON.stringify({
            source_id: financialSource,
            batch_id: randomUUID(),
            record_type: 'account',
            retrieved_at: '2026-12-30T10:00:00Z',
            complete: true,
            scope: { synthetic: true },
            records: [
              {
                source_record_id: '1',
                source_updated_at: null,
                source_refreshed_at: null,
                payload: { id: 1 },
              },
            ],
          }),
        ]);
        const balance =
          '{"balance":{"amount":9007199254740991.000000000000000001,"currency":"GBP"}}';
        let mode = 'valid';
        const provider = createServer((request, response) => {
          assert.equal(request.headers['x-api-key'], 'synthetic-financial-capture-key');
          response.setHeader('content-type', 'application/json');
          if (request.url.includes('/balance')) return response.end(balance);
          const row =
            '{"id":"synthetic-settled","accountId":1,"amount":-12.340000000000000001,"currency":"GBP","date":"2026-12-29","isPending":false}';
          const pending =
            '{"id":null,"accountId":1,"amount":-2.000000000000000001,"currency":"GBP","date":"2026-12-30","isPending":true}';
          const rows = mode === 'mismatch' ? row.replace('"accountId":1', '"accountId":2') : row;
          response.end('{"transactions":[' + rows + ',' + pending + ',' + pending + '],"total":3}');
        });
        await new Promise((resolve) => provider.listen(0, '127.0.0.1', resolve));
        let batch;
        const input = {
          key: 'synthetic-financial-capture-key',
          sourceId: financialSource,
          batchId: randomUUID(),
          accountId: 1,
          from: '2026-12-24',
          to: '2026-12-30',
        };
        try {
          batch = await collectFinancialCapture(input, {
            base: `http://127.0.0.1:${provider.address().port}/`,
            now: () => '2026-12-30T12:00:00Z',
          });
          assert.equal(batch.records[0].payload.balance_json, balance);
          assert(batch.records[0].payload.transactions_json.includes('-12.340000000000000001'));
          mode = 'mismatch';
          await assert.rejects(
            collectFinancialCapture(input, {
              base: `http://127.0.0.1:${provider.address().port}/`,
            }),
            (error) => error.code === 'transaction_account_scope_mismatch',
          );
        } finally {
          await new Promise((resolve) => provider.close(resolve));
        }
        const stage = (value) =>
          writer.query('SELECT * FROM warehouse.stage_financial_capture($1::jsonb)', [
            JSON.stringify(value),
          ]);
        assert.equal((await stage(batch)).rows[0].replayed, false);
        assert.equal((await stage(batch)).rows[0].replayed, true);
        assert.equal(
          (
            await reader.query(
              'SELECT source_amount::text FROM analysis.balances_latest WHERE source_id=$1',
              [financialSource],
            )
          ).rows[0].source_amount,
          '9007199254740991.000000000000000001',
        );
        assert.equal(
          (
            await reader.query(
              'SELECT source_amount::text FROM analysis.settled_transactions_latest_window WHERE source_id=$1',
              [financialSource],
            )
          ).rows[0].source_amount,
          '-12.340000000000000001',
        );
        assert.equal(
          (
            await reader.query(
              'SELECT count(*) FROM analysis.pending_transactions_latest_window WHERE source_id=$1 AND source_transaction_id IS NULL',
              [financialSource],
            )
          ).rows[0].count,
          '2',
        );
        const newer = structuredClone(batch);
        newer.batch_id = randomUUID();
        newer.retrieved_at = '2026-12-30T13:00:00Z';
        newer.records[0].payload.transactions_retrieved_at = newer.retrieved_at;
        await stage(newer);
        assert.equal(
          (
            await reader.query(
              'SELECT count(*) FROM analysis.settled_transactions_latest_window WHERE source_id=$1',
              [financialSource],
            )
          ).rows[0].count,
          '1',
        );
        for (const change of ['mismatch', 'duplicate', 'settled-null', 'date', 'freshness']) {
          const invalid = structuredClone(newer);
          invalid.batch_id = randomUUID();
          if (change === 'freshness')
            invalid.records[0].source_refreshed_at = '2026-12-30T10:00:00Z';
          else {
            const data = JSON.parse(invalid.records[0].payload.transactions_json);
            if (change === 'mismatch') data.transactions[0].accountId = 2;
            if (change === 'duplicate') data.transactions.push(data.transactions[0]);
            if (change === 'settled-null') data.transactions[0].id = null;
            if (change === 'date') data.transactions[0].date = '2026-12-01';
            data.total = data.transactions.length;
            invalid.records[0].payload.transactions_json = JSON.stringify(data);
          }
          await assert.rejects(stage(invalid), (error) => error.code === '22023');
          assert.equal(
            (
              await admin.query(
                'SELECT count(*) FROM warehouse.observation_batches WHERE batch_id=$1',
                [invalid.batch_id],
              )
            ).rows[0].count,
            '0',
          );
        }
        const unregistered = structuredClone(newer);
        unregistered.batch_id = randomUUID();
        unregistered.retrieved_at = '2026-12-30T14:00:00Z';
        unregistered.records[0].payload.transactions_retrieved_at = unregistered.retrieved_at;
        await writer.query('SELECT * FROM warehouse.stage_observations($1::jsonb)', [
          JSON.stringify(unregistered),
        ]);
        assert.equal(
          (
            await reader.query(
              'SELECT capture_id FROM analysis.balances_latest WHERE source_id=$1',
              [financialSource],
            )
          ).rows[0].capture_id,
          newer.batch_id,
        );
        await writer.query('UPDATE warehouse.sources SET enabled=false WHERE source_id=$1', [
          financialSource,
        ]);
        await assert.rejects(
          stage({ ...newer, batch_id: randomUUID() }),
          (error) => error.code === '42501',
        );
        await writer.query('UPDATE warehouse.sources SET enabled=true WHERE source_id=$1', [
          financialSource,
        ]);
        for (const sql of [
          'SELECT * FROM warehouse.financial_captures',
          'SELECT * FROM warehouse.financial_latest',
          "SELECT warehouse.stage_financial_capture('{}'::jsonb)",
        ])
          await assert.rejects(reader.query(sql), (error) => error.code === '42501');
        await assert.rejects(
          writer.query(
            'INSERT INTO warehouse.financial_captures SELECT * FROM warehouse.financial_captures',
          ),
          (error) => error.code === '42501',
        );
      },
    );
    await t.test(
      'inventory audit uses a real read-only snapshot without exposing stored labels',
      async () => {
        const { stdout: query } = await exec('python3', [
          '-c',
          'import runpy,sys;m=runpy.run_path(sys.argv[1]);print(m["snapshot_query"](sys.argv[2]))',
          fileURLToPath(new URL('./audit-inventory.py', import.meta.url)),
          '00000000-0000-4000-8000-000000000005',
        ]);
        const before = (await admin.query('SELECT count(*) FROM warehouse.observation_batches'))
          .rows[0].count;
        const results = await admin.query(query);
        const snapshot = results.find((result) => result.rows[0]?.snapshot)?.rows[0].snapshot;
        assert.equal(snapshot.transaction_read_only, 'on');
        const reportCode = `import json,runpy,sys;m=runpy.run_path(sys.argv[1]);print(json.dumps(m['report_snapshot'](json.load(sys.stdin))))`;
        const child = spawn('python3', [
          '-c',
          reportCode,
          fileURLToPath(new URL('./audit-inventory.py', import.meta.url)),
        ]);
        const chunks = [];
        child.stdout.on('data', (part) => chunks.push(part));
        child.stdin.end(JSON.stringify(snapshot));
        assert.equal(await new Promise((resolve) => child.on('close', resolve)), 0);
        const report = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        assert.equal(report.inventory_account_count, 1);
        assert.equal(report.financial_account_count, 1);
        assert.equal(report.stored_financial_capture_count, 2);
        assert.equal(report.visible_settled_transaction_count, 1);
        assert.equal(report.visible_pending_transaction_count, 2);
        assert.equal(report.accounts_without_financial_capture, 0);
        assert.equal(report.provider_requests_made, 0);
        assert.equal(report.financial_records_written, 0);
        assert.equal(report.account_pot_relationships_verified, false);
        assert(!JSON.stringify(report).includes('synthetic'));
        assert.equal(
          (await admin.query('SELECT count(*) FROM warehouse.observation_batches')).rows[0].count,
          before,
        );
      },
    );
    await t.test(
      'backup restores records, freshness and grants into an isolated cluster',
      async () => {
        const fixtures = await mkdtemp(join(dirname(process.cwd()), '.alan-restore-fixture-'));
        let restored;
        try {
          const snapshot = `SELECT jsonb_build_object(
          'sources', (SELECT jsonb_agg(to_jsonb(s) ORDER BY source_id) FROM warehouse.sources s),
          'financial_captures', (SELECT jsonb_agg(to_jsonb(c) ORDER BY capture_id) FROM warehouse.financial_captures c),
          'financial_balances', (SELECT jsonb_agg(to_jsonb(b) ORDER BY source_id,account_id) FROM analysis.balances_latest b),
          'financial_coverage', (SELECT jsonb_agg(to_jsonb(c) ORDER BY source_id,account_id) FROM analysis.financial_coverage c),
          'observation_batches', (SELECT jsonb_agg(to_jsonb(b) ORDER BY batch_id) FROM warehouse.observation_batches b),
          'observations', (SELECT jsonb_agg(to_jsonb(o) ORDER BY batch_id,record_ordinal) FROM warehouse.observations o),
          'observation_health', (SELECT jsonb_agg(to_jsonb(h) ORDER BY source_id) FROM analysis.observation_health h),
          'records', (SELECT jsonb_agg(to_jsonb(r) ORDER BY source_id,record_type,source_record_id) FROM warehouse.records r),
          'runs', (SELECT jsonb_agg(to_jsonb(r) ORDER BY run_id) FROM warehouse.sync_runs r),
          'health', (SELECT jsonb_agg(to_jsonb(h) ORDER BY source_id) FROM analysis.ingestion_health h)
        ) AS snapshot`;
          const expected = (await admin.query(snapshot)).rows[0].snapshot;
          await docker(
            'exec',
            container,
            'pg_dump',
            '-U',
            'postgres',
            '-d',
            'personal_test',
            '--format=custom',
            '--create',
            '--file=/warehouse.dump',
          );
          const archive = join(fixtures, 'warehouse.dump');
          await docker('cp', `${container}:/warehouse.dump`, archive);
          await chmod(archive, 0o600);
          restored = await docker(
            'run',
            '--rm',
            '-d',
            '--pull=never',
            '--network=none',
            '-e',
            'POSTGRES_HOST_AUTH_METHOD=trust',
            'postgres:17-alpine',
          );
          let ready = false;
          for (let attempt = 0; attempt < 60; attempt++) {
            try {
              await docker(
                'exec',
                restored,
                'pg_isready',
                '-h',
                '127.0.0.1',
                '-U',
                'postgres',
                '-d',
                'postgres',
              );
              ready = true;
              break;
            } catch {
              await delay(250);
            }
          }
          assert.equal(ready, true, 'Disposable restore PostgreSQL did not become ready.');
          const restoredQuery = (user, database, sql) =>
            docker(
              'exec',
              restored,
              'psql',
              '-X',
              '-U',
              user,
              '-d',
              database,
              '-v',
              'ON_ERROR_STOP=1',
              '-At',
              '-c',
              sql,
            );
          await restoredQuery(
            'postgres',
            'postgres',
            `
          CREATE ROLE alan_ingest NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
          CREATE ROLE alan_analyst NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
          CREATE ROLE alan_observation_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
        `,
          );
          await docker('cp', archive, `${restored}:/warehouse.dump`);
          await docker(
            'exec',
            restored,
            'pg_restore',
            '-U',
            'postgres',
            '-d',
            'postgres',
            '--create',
            '--exit-on-error',
            '/warehouse.dump',
          );
          assert.deepEqual(
            JSON.parse(await restoredQuery('postgres', 'personal_test', snapshot)),
            expected,
          );
          assert.equal(
            await restoredQuery(
              'postgres',
              'postgres',
              "SELECT count(*) FROM pg_roles WHERE rolname IN ('analyst_test','ingest_test')",
            ),
            '0',
          );
          await restoredQuery(
            'postgres',
            'personal_test',
            `
          CREATE ROLE analyst_restore LOGIN IN ROLE alan_analyst;
          CREATE ROLE ingest_restore LOGIN IN ROLE alan_ingest;
          CREATE ROLE outsider_restore LOGIN;
        `,
          );
          await restoredQuery(
            'postgres',
            'personal_test',
            await readFile(new URL('./query-permissions.sql', import.meta.url), 'utf8'),
          );
          const health = await restoredQuery(
            'analyst_restore',
            'personal_test',
            'SELECT json_agg(h ORDER BY source_id) FROM analysis.ingestion_health h',
          );
          assert.deepEqual(JSON.parse(health), expected.health);
          for (const sql of [
            'SELECT * FROM warehouse.records',
            'CREATE TABLE public.forbidden(id int)',
            'CREATE TEMP TABLE forbidden(id int)',
            'SET ROLE alan_ingest',
            'DELETE FROM warehouse.records',
            'SELECT * FROM pg_catalog.pg_class',
            "SELECT pg_read_file('/etc/passwd')",
          ])
            await assert.rejects(
              restoredQuery('analyst_restore', 'personal_test', sql),
              /permission denied/,
            );
          await assert.rejects(
            restoredQuery('ingest_restore', 'personal_test', 'DELETE FROM warehouse.records'),
            /permission denied/,
          );
          await assert.rejects(
            restoredQuery('outsider_restore', 'personal_test', 'SELECT 1'),
            /permission denied/,
          );
          await restoredQuery(
            'ingest_restore',
            'personal_test',
            `UPDATE warehouse.records SET payload='{"restored":true}'::jsonb WHERE source_record_id='record-one'`,
          );
          assert.equal(
            await restoredQuery(
              'ingest_restore',
              'personal_test',
              "SELECT payload->>'restored' FROM warehouse.records WHERE source_record_id='record-one'",
            ),
            'true',
          );
          assert.deepEqual((await admin.query(snapshot)).rows[0].snapshot, expected);
        } finally {
          await Promise.all([
            ...(restored ? [docker('rm', '-f', '-v', restored)] : []),
            docker('exec', container, 'rm', '-f', '/warehouse.dump'),
            rm(fixtures, { recursive: true, force: true }),
          ]);
        }
      },
    );
    await t.test(
      'private SQL MCP supports dynamic queries with catalog and function restrictions',
      async () => {
        await admin.query(
          await readFile(new URL('./query-permissions.sql', import.meta.url), 'utf8'),
        );
        await queryWarehouse(reader, 'SELECT count(*) FROM accounts_current');
        const hosts = new Set(['127.0.0.1:1']);
        const token = '8'.repeat(64);
        const gateway = createFinancialSqlMcp({ pool: reader, token, hosts });
        await new Promise((resolve) => gateway.listen(0, '127.0.0.1', resolve));
        const origin = `http://127.0.0.1:${gateway.address().port}`;
        hosts.add(new URL(origin).host);
        const client = new Client({ name: 'synthetic-alan-private-client', version: '1.0.0' });
        try {
          const refused = await fetch(origin + '/mcp', { method: 'POST', body: '{}' });
          assert.equal(refused.status, 401);
          const crossOrigin = await fetch(origin + '/mcp', {
            method: 'POST',
            headers: { Authorization: `Bearer ${token}`, Origin: 'https://synthetic.invalid' },
            body: '{}',
          });
          assert.equal(crossOrigin.status, 403);
          await client.connect(
            new StreamableHTTPClientTransport(new URL(origin + '/mcp'), {
              requestInit: { headers: { Authorization: `Bearer ${token}` } },
              fetch: ownerFetch(origin),
            }),
          );
          assert.deepEqual((await client.listTools()).tools.map((tool) => tool.name).sort(), [
            'query_warehouse',
            'warehouse_schema',
          ]);
          const query = async (sql) => {
            const result = await client.callTool({ name: 'query_warehouse', arguments: { sql } });
            return { ...JSON.parse(result.content[0].text), failed: result.isError === true };
          };
          const schemaResult = await client.callTool({ name: 'warehouse_schema', arguments: {} });
          assert(JSON.parse(schemaResult.content[0].text).views.balances_latest);
          const result = await query(
            "SELECT count(*) AS count FROM accounts_current WHERE source_id='00000000-0000-4000-8000-000000000002'",
          );
          assert.equal(result.failed, false);
          assert.equal(result.rows[0].count, '2');
          for (const sql of [
            'SELECT * FROM warehouse.records',
            'SELECT * FROM warehouse.observations',
            'SELECT * FROM pg_catalog.pg_class',
            'SELECT pg_sleep(1)',
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT warehouse.stage_observations('{}'::jsonb)",
          ]) {
            const result = await query(sql);
            assert(result.failed);
            assert.equal(result.code, '42501');
          }
          const secret = 'synthetic-private-sql-value';
          const failure = await query(`SELECT '${secret}'::integer`);
          assert(failure.failed);
          assert(!JSON.stringify(failure).includes(secret));
          assert.equal(
            (await query('SELECT count(*) FROM generate_series(1,1000000000)')).code,
            '57014',
          );
          assert.equal(
            (await query('SELECT jsonb_agg(x) FROM generate_series(1,50000) x')).code,
            'result_limit',
          );
          const capped = await query('SELECT x FROM generate_series(1,300) x');
          assert.equal(capped.rows.length, 200);
          assert.equal(capped.truncated, true);
        } finally {
          await client.close();
          gateway.closeAllConnections();
          await new Promise((resolve) => gateway.close(resolve));
        }
      },
    );

    await t.test(
      'n8n imports and executes the actual staging subworkflow',
      { skip: !process.env.ALAN_TEST_N8N_IMAGE },
      async () => {
        const image = process.env.ALAN_TEST_N8N_IMAGE;
        const suffix = randomUUID();
        const network = `alan-n8n-test-${suffix}`;
        const volume = `alan-n8n-test-${suffix}`;
        const fixtures = await mkdtemp(join(dirname(process.cwd()), '.alan-n8n-fixture-'));
        await chmod(fixtures, 0o755);
        let connected = false;
        let createdNetwork = false;
        let createdVolume = false;
        let main;
        let sqlGateway;
        try {
          await docker('network', 'create', '--internal', network);
          createdNetwork = true;
          await docker('network', 'connect', '--alias', 'warehouse', network, container);
          connected = true;
          await docker('volume', 'create', volume);
          createdVolume = true;
          await admin.query("CREATE ROLE n8n_test LOGIN PASSWORD 'synthetic-fixture-only'");
          await admin.query('CREATE DATABASE n8n_test OWNER n8n_test');
          await admin.query('REVOKE ALL ON DATABASE n8n_test FROM PUBLIC');
          await assert.rejects(
            connect('analyst_test', 'n8n_test').query('SELECT 1'),
            (error) => error.code === '42501',
          );
          await assert.rejects(
            connect('n8n_test').query('SELECT 1'),
            (error) => error.code === '42501',
          );
          const child = { ...(await warehouseWorkflow()), id: 'AlanStagingTest01' };
          child.nodes.find((node) => node.id === 'write').credentials = {
            postgres: { id: 'AlanIngestTest001', name: 'Synthetic ingestion only' },
          };
          const record = {
            source_id: source,
            record_type: 'synthetic',
            source_record_id: 'n8n-record',
            source_updated_at: '2026-01-01T00:00:00Z',
            source_refreshed_at: null,
            retrieved_at: '2026-01-02T00:00:00Z',
            payload: { amount: '12.34', text: "Synthetic, apostrophe ' and $1" },
          };
          const parent = {
            id: 'AlanParentTest001',
            name: 'Synthetic staging acceptance',
            active: false,
            nodes: [
              {
                id: 'start',
                name: 'Start',
                type: 'n8n-nodes-base.manualTrigger',
                typeVersion: 1,
                position: [0, 0],
                parameters: {},
              },
              {
                id: 'data',
                name: 'Synthetic record',
                type: 'n8n-nodes-base.set',
                typeVersion: 3.4,
                position: [240, 0],
                parameters: { mode: 'raw', jsonOutput: JSON.stringify(record), options: {} },
              },
              {
                id: 'call',
                name: 'Stage',
                type: 'n8n-nodes-base.executeWorkflow',
                typeVersion: 1.2,
                position: [480, 0],
                parameters: {
                  source: 'database',
                  workflowId: { __rl: true, value: child.id, mode: 'id' },
                  mode: 'once',
                  options: { waitForSubWorkflow: true },
                },
              },
            ],
            connections: {
              Start: { main: [[{ node: 'Synthetic record', type: 'main', index: 0 }]] },
              'Synthetic record': { main: [[{ node: 'Stage', type: 'main', index: 0 }]] },
            },
            settings: child.settings,
          };
          const credential = [
            {
              id: 'AlanIngestTest001',
              name: 'Synthetic ingestion only',
              type: 'postgres',
              data: {
                host: 'warehouse',
                port: 5432,
                database: 'personal_test',
                user: 'ingest_test',
                password: 'synthetic-fixture-only',
                ssl: 'disable',
                maxConnections: 2,
              },
            },
          ];
          await writeFile(join(fixtures, 'credentials.json'), JSON.stringify(credential));
          await writeFile(join(fixtures, 'workflows.json'), JSON.stringify([child, parent]));
          const runtime = [
            '--pull=never',
            '--network',
            network,
            '--memory=1536m',
            '--cpus=1',
            '-v',
            `${volume}:/home/node/.n8n`,
            '-v',
            `${fixtures}:/fixtures:ro`,
            '-e',
            'DB_TYPE=postgresdb',
            '-e',
            'DB_POSTGRESDB_HOST=warehouse',
            '-e',
            'DB_POSTGRESDB_DATABASE=n8n_test',
            '-e',
            'DB_POSTGRESDB_USER=n8n_test',
            '-e',
            'DB_POSTGRESDB_PASSWORD=synthetic-fixture-only',
            '-e',
            'N8N_ENCRYPTION_KEY=synthetic-n8n-fixture-only',
            '-e',
            'N8N_DIAGNOSTICS_ENABLED=false',
            '-e',
            'N8N_LOG_LEVEL=warn',
            '-e',
            'N8N_VERSION_NOTIFICATIONS_ENABLED=false',
            '-e',
            'N8N_TEMPLATES_ENABLED=false',
            '-e',
            'N8N_LICENSE_AUTO_RENEW_ENABLED=false',
            image,
          ];
          const n8n = (...args) => docker('run', '--rm', ...runtime, ...args);
          main = await docker('run', '-d', ...runtime, 'start');
          let started = false;
          for (let attempt = 0; attempt < 90; attempt++) {
            try {
              await docker(
                'exec',
                main,
                'node',
                '-e',
                'fetch("http://127.0.0.1:5678/healthz/readiness",{signal:AbortSignal.timeout(1000)}).then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))',
              );
              started = true;
              break;
            } catch {
              await delay(500);
            }
          }
          if (!started)
            assert.fail(
              'Disposable n8n startup failed:\n' + (await docker('logs', '--tail', '50', main)),
            );
          await n8n('import:credentials', '--input=/fixtures/credentials.json');
          await n8n('import:workflow', '--input=/fixtures/workflows.json');
          const publication = await n8n('publish:workflow', `--id=${child.id}`);
          const n8nDatabase = connect('postgres', 'n8n_test');
          let published = false;
          for (let attempt = 0; attempt < 90; attempt++) {
            const result = await n8nDatabase.query(
              'SELECT 1 FROM workflow_published_version WHERE "workflowId"=$1',
              [child.id],
            );
            if (result.rowCount === 1) {
              published = true;
              break;
            }
            await delay(500);
          }
          if (!published)
            assert.fail(
              'Disposable n8n publication failed:\n' +
                publication +
                '\n' +
                (await docker('logs', '--tail', '50', main)),
            );
          await docker('stop', '--timeout=10', main);
          await docker('rm', '-v', main);
          main = undefined;
          await n8n('execute', `--id=${parent.id}`, '--rawOutput');
          await n8n('execute', `--id=${parent.id}`, '--rawOutput');
          const rows = (
            await writer.query(
              "SELECT payload,source_refreshed_at FROM warehouse.records WHERE source_record_id='n8n-record'",
            )
          ).rows;
          assert.deepEqual(rows, [{ payload: record.payload, source_refreshed_at: null }]);
          const observationSource = '00000000-0000-4000-8000-000000000003';
          await writer.query('INSERT INTO warehouse.sources(source_id,provider) VALUES ($1,$2)', [
            observationSource,
            'lunchflow',
          ]);
          const observations = { ...(await observationsWorkflow()), id: 'AlanObserveTest01' };
          observations.nodes.find((node) => node.id === 'write').credentials = child.nodes.find(
            (node) => node.id === 'write',
          ).credentials;
          const observerArgs = [
            'run',
            '--rm',
            '-i',
            '--entrypoint',
            'node',
            ...runtime.slice(0, -1),
            '--tmpfs',
            '/tmp:uid=1000,gid=1000,mode=1777,size=64m',
            '-v',
            `${fileURLToPath(new URL('./n8n-observe-run.mjs', import.meta.url))}:/runner.mjs:ro`,
            '-e',
            'N8N_RESTRICT_FILE_ACCESS_TO=/tmp/alan-personal-input',
            '-e',
            'N8N_BINARY_DATA_STORAGE_PATH=/tmp/alan-personal-binary',
            image,
            '/runner.mjs',
          ];
          const imported = await privateInput(observerArgs, {
            action: 'import',
            workflowId: observations.id,
            workflow: observations,
            credentials: credential,
          });
          assert.equal(imported.code, 0, imported.stdout + imported.stderr);
          const fakeKey = 'synthetic-private-account-collector';
          const accountResponse = {
            accounts: [
              { id: 11, name: 'Synthetic private account', currency: 'GBP' },
              { id: 12, name: 'Synthetic private pot', currency: 'GBP' },
            ],
            total: 2,
          };
          const api = createServer((request, response) => {
            assert.equal(request.headers['x-api-key'], fakeKey);
            response.setHeader('content-type', 'application/json');
            response.end(JSON.stringify(accountResponse));
          });
          await new Promise((resolve) => api.listen(0, '127.0.0.1', resolve));
          let batch;
          try {
            batch = await collectAccounts(
              {
                key: fakeKey,
                sourceId: observationSource,
                batchId: randomUUID(),
                expectedCount: 2,
              },
              {
                url: `http://127.0.0.1:${api.address().port}/accounts`,
                now: () => '2026-01-04T00:00:00Z',
              },
            );
          } finally {
            api.closeAllConnections();
            await new Promise((resolve) => api.close(resolve));
          }
          for (const replayed of [false, true]) {
            const execution = await privateInput(observerArgs, {
              action: 'execute',
              workflowId: observations.id,
              batch,
            });
            assert.equal(execution.code, 0, execution.stdout + execution.stderr);
            const ack = JSON.parse(execution.stdout);
            assert.equal(ack.record_count, 2);
            assert.equal(ack.replayed, replayed);
            assert(!execution.stdout.includes(fakeKey));
            assert(!execution.stdout.includes('Synthetic private account'));
          }
          assert.equal(
            (
              await reader.query(
                'SELECT count(*) FROM analysis.accounts_current WHERE source_id=$1',
                [observationSource],
              )
            ).rows[0].count,
            '2',
          );
          const observed = (
            await admin.query(
              'SELECT source_updated_at,source_refreshed_at FROM warehouse.observations WHERE source_id=$1',
              [observationSource],
            )
          ).rows;
          assert.equal(observed.length, 2);
          assert(
            observed.every(
              (row) => row.source_updated_at === null && row.source_refreshed_at === null,
            ),
          );
          await writer.query('UPDATE warehouse.sources SET enabled=false WHERE source_id=$1', [
            observationSource,
          ]);
          const paused = await privateInput(observerArgs, {
            action: 'execute',
            workflowId: observations.id,
            batch: { ...batch, batch_id: randomUUID() },
          });
          assert.notEqual(paused.code, 0);
          assert(!paused.stdout.includes('Synthetic private account'));
          assert.equal(
            (
              await admin.query(
                'SELECT count(*) FROM warehouse.observation_batches WHERE source_id=$1',
                [observationSource],
              )
            ).rows[0].count,
            '1',
          );
          await writer.query('UPDATE warehouse.sources SET enabled=true WHERE source_id=$1', [
            observationSource,
          ]);
          assert(
            process.env.ALAN_TEST_SQL_IMAGE,
            'Pinned SQL test runtime is required in full CI.',
          );
          const queryToken = '9'.repeat(64);
          const gatewayCode = `import pg from 'pg';import {createSqlMcp} from '/app/deployment/personal-data/sql-mcp.mjs';const pool=new pg.Pool({host:'warehouse',database:'personal_test',user:'analyst_test',max:2});const server=createSqlMcp({pool,token:'${queryToken}',hosts:new Set(['alan-personal-sql:8080','127.0.0.1:8080'])});server.listen(8080,'0.0.0.0');`;
          sqlGateway = await docker(
            'run',
            '--rm',
            '-d',
            '--pull=never',
            '--network',
            network,
            '--network-alias',
            'alan-personal-sql',
            '--user',
            '1000:1000',
            '--memory=256m',
            '--cpus=0.25',
            '--cap-drop=ALL',
            '--security-opt',
            'no-new-privileges:true',
            '--read-only',
            '-v',
            `${process.cwd()}:/app:ro`,
            '-w',
            '/app',
            process.env.ALAN_TEST_SQL_IMAGE,
            'node',
            '--input-type=module',
            '-e',
            gatewayCode,
          );
          let sqlReady = false;
          for (let attempt = 0; attempt < 60; attempt++) {
            try {
              await docker(
                'exec',
                sqlGateway,
                'node',
                '-e',
                "fetch('http://127.0.0.1:8080/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))",
              );
              sqlReady = true;
              break;
            } catch {
              await delay(250);
            }
          }
          if (!sqlReady)
            assert.fail('Private SQL gateway did not start: ' + (await docker('logs', sqlGateway)));
          assert.equal(await docker('port', sqlGateway), '');
          const clientCode = `import {Client} from '@modelcontextprotocol/sdk/client/index.js';import {StreamableHTTPClientTransport} from '@modelcontextprotocol/sdk/client/streamableHttp.js';import {ownerFetch} from '/app/src/providers/discovered/remote.ts';const origin='http://alan-personal-sql:8080';const client=new Client({name:'private-container-check',version:'1'});await client.connect(new StreamableHTTPClientTransport(new URL(origin+'/mcp'),{requestInit:{headers:{Authorization:'Bearer ${queryToken}'}},fetch:ownerFetch(origin)}));const r=await client.callTool({name:'query_warehouse',arguments:{sql:"SELECT count(*) FROM accounts_current WHERE source_id='${observationSource}'"}});const data=JSON.parse(r.content[0].text);if(r.isError||data.rows[0].count!=='2')process.exitCode=1;else console.log(JSON.stringify({ok:true,private_dns_verified:true,rows:2}));await client.close();`;
          const verification = await docker(
            'run',
            '--rm',
            '--pull=never',
            '--network',
            network,
            '--user',
            '1000:1000',
            '--memory=256m',
            '--cpus=0.25',
            '--cap-drop=ALL',
            '--security-opt',
            'no-new-privileges:true',
            '--read-only',
            '-v',
            `${process.cwd()}:/app:ro`,
            '-w',
            '/app',
            process.env.ALAN_TEST_SQL_IMAGE,
            'node',
            '--input-type=module',
            '-e',
            clientCode,
          );
          assert.equal(JSON.parse(verification).private_dns_verified, true);
        } finally {
          if (sqlGateway) await docker('rm', '-f', '-v', sqlGateway);
          if (main) await docker('rm', '-f', '-v', main);
          if (createdVolume) await docker('volume', 'rm', volume);
          if (connected) await docker('network', 'disconnect', network, container);
          if (createdNetwork) await docker('network', 'rm', network);
          await rm(fixtures, { recursive: true, force: true });
        }
      },
    );
  } finally {
    await Promise.all(pools.map((pool) => pool.end()));
    await docker('rm', '-f', '-v', container);
  }
});

test(
  'bounded installer preserves other containers, refuses replay and retains data on failure',
  { skip: !process.env.ALAN_TEST_N8N_IMAGE, timeout: 660000 },
  async () => {
    const fixtures = await mkdtemp(join(dirname(process.cwd()), '.alan-install-fixture-'));
    const project = `alan-install-test-${randomUUID()}`;
    const baseline = await docker(
      'run',
      '--rm',
      '-d',
      '--pull=never',
      '--network=none',
      'postgres:17-alpine',
      'sleep',
      'infinity',
    );
    const script = `import hashlib,hmac,json,runpy,shutil,sys,threading,contextlib,io
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
m=runpy.run_path(sys.argv[1])
recovery=runpy.run_path(str(Path(sys.argv[1]).with_name('recover.py')))
credentials=runpy.run_path(str(Path(sys.argv[1]).with_name('lunchflow-credential.py')))
api_probe=runpy.run_path(str(Path(sys.argv[1]).with_name('lunchflow-probe.py')))
root=Path(sys.argv[2])
project=sys.argv[3]
baseline_id=sys.argv[4]
source=Path(sys.argv[1]).parent
package=root/'package'
package.mkdir(mode=0o700)
for name in ['install.py',*m['PINS']]:
    shutil.copyfile(source/name,package/name)
    (package/name).chmod(0o400)
assert recovery['load_installer'](package)['PINS']==m['PINS']
package.chmod(0o755)
try:
    recovery['load_installer'](package)
    raise AssertionError('non-private recovery package accepted')
except SystemExit:
    pass
package.chmod(0o700)
assert credentials['load_installer'](package)['PINS']==m['PINS']
assert api_probe['load_installer'](package)['PINS']==m['PINS']
before=m['preserved'](m['inspect_container'](baseline_id))
def unchanged():
    info=m['inspect_container'](baseline_id)
    assert info['running']
    assert m['preserved'](info)==before
    return before
def files(config):
    result=m['payload'](source)
    result['compose.yaml']=result['compose.yaml'].replace(b'/etc/alan-personal-data',str(config).encode()).replace(b'127.0.0.1:5679:5678',b'127.0.0.1::5678')
    return result
def engine(path,name):
    path.mkdir(mode=0o700)
    return m['Installation'](path/'code',path/'config',path/'state',name)
def retained(target):
    for name in ['warehouse-data','n8n-db-data','n8n-state']:
        m['docker']('volume','inspect',target.project+'_'+name)
def analyst(target,sql):
    identity=target.matching_containers()['warehouse']['id']
    return m['docker']('exec',identity,'psql','-X','-U','personal_analyst','-d','personal','-At','-v','ON_ERROR_STOP=1','-c',sql)
api_requests=[]
api_status=200
class Provider(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_GET(self):
        if self.path.startswith('/assets/'):
            leaf=self.path.rsplit('/',1)[-1]
            assert leaf in activation['PINS']
            self.send_response(200)
            self.end_headers()
            self.wfile.write((source/leaf).read_bytes())
            return
        assert self.headers.get('x-api-key')=='synthetic-private-lunchflow-key'
        api_requests.append(self.path)
        self.send_response(api_status)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'accounts':[{'id':1,'name':'synthetic-private-api-account'}],'total':1}).encode())
server=ThreadingHTTPServer(('127.0.0.1',0),Provider)
threading.Thread(target=server.serve_forever,daemon=True).start()
endpoint='http://127.0.0.1:'+str(server.server_port)+'/accounts'
first=engine(root/'first',project)
second=engine(root/'second',project+'-failure')
third=engine(root/'third',project+'-recovery')
fourth=engine(root/'fourth',project+'-recovery-refusal')
def interrupted_start(target):
    target.configure(files(target.config),'0'*40,'2026-01-01',before)
    target.compose('create','--no-build','--pull','never',timeout=120)
    target.record['containers']={service:m['preserved'](info) for service,info in target.inventory().items()}
    target.save('starting')
    target.compose('up','-d','--no-recreate','--no-build','--pull','never','--wait','--wait-timeout','180',timeout=240)
    target.stop()
    target.load('0'*40)
try:
    result=first.install(files(first.config),'0'*40,'2026-01-01',before,unchanged)
    assert result['stage']=='complete'
    sentinel='synthetic-private-lunchflow-key'
    original_secrets=first.record['secrets'].copy()
    target=first.config/'secrets/lunchflow_api_key'
    for invalid in ['',sentinel+'\\n','x'*4097,sentinel+'\\rheader']:
        try:
            credentials['store_credential'](first,invalid,unchanged)
            raise AssertionError('unsafe credential accepted')
        except credentials['Refused'] as error:
            assert error.code=='invalid_credential'
            assert sentinel not in json.dumps({'code':error.code})
        assert not target.exists()
    result=credentials['store_credential'](first,sentinel,unchanged)
    assert result['credential_used'] is False
    assert sentinel not in json.dumps(result) and sentinel not in first.journal.read_text()
    assert target.read_text()==sentinel and target.stat().st_mode & 0o777==0o400 and target.stat().st_uid==0
    assert first.record['secrets']==original_secrets
    metadata=first.record['provider_credentials']['lunchflow']
    assert metadata['algorithm']=='pbkdf2-sha256' and metadata['iterations']==600000
    assert hmac.compare_digest(hashlib.pbkdf2_hmac('sha256',target.read_bytes(),bytes.fromhex(metadata['salt']),metadata['iterations']).hex(),metadata['verifier'])
    assert not hmac.compare_digest(hashlib.pbkdf2_hmac('sha256',b'wrong-synthetic-key',bytes.fromhex(metadata['salt']),metadata['iterations']).hex(),metadata['verifier'])
    first.check_files()
    try:
        credentials['store_credential'](first,'replacement-is-forbidden',unchanged)
        raise AssertionError('credential overwrite accepted')
    except credentials['Refused'] as error:
        assert error.code=='provider_credential_exists'
    assert target.read_text()==sentinel
    metadata['probe']={}
    try:
        api_probe['read_bound_key'](first)
        raise AssertionError('empty prior probe marker accepted')
    except api_probe['Refused'] as error:
        assert error.code=='probe_not_eligible'
    del metadata['probe']
    retained_verifier=metadata['verifier']
    metadata['verifier']='0'*64
    try:
        api_probe['execute_probe'](first,unchanged,endpoint)
        raise AssertionError('changed key binding accepted')
    except api_probe['Refused'] as error:
        assert error.code=='credential_binding_changed'
    metadata['verifier']=retained_verifier
    assert not api_requests and not metadata['used']
    target.chmod(0o644)
    try:
        api_probe['execute_probe'](first,unchanged,endpoint)
        raise AssertionError('unsafe key permissions accepted')
    except m['Refused'] as error:
        assert error.code=='file_permissions'
    target.chmod(0o400)
    assert not api_requests and not metadata['used']
    result=api_probe['execute_probe'](first,unchanged,endpoint)
    assert result['stage']=='authenticated' and result['application_preserved'] and result['credential_use_attempted']
    assert result['account_count']==1 and result['reported_total_matches']
    assert metadata['used'] and metadata['probe']['status']=='complete'
    assert api_requests==['/accounts']
    assert sentinel not in json.dumps(result) and 'synthetic-private-api-account' not in json.dumps(result)
    assert sentinel not in first.journal.read_text() and 'synthetic-private-api-account' not in first.journal.read_text()
    try:
        api_probe['execute_probe'](first,unchanged,endpoint)
        raise AssertionError('API probe replay accepted')
    except api_probe['Refused'] as error:
        assert error.code=='probe_not_eligible'
    assert api_requests==['/accounts']
    assert first.record['secrets']==original_secrets
    assert analyst(first,'SELECT count(*) FROM analysis.ingestion_health').strip()==b'0'
    try:
        analyst(first,'SELECT * FROM warehouse.records')
        raise AssertionError('raw read accepted')
    except m['Refused']:
        pass
    keys=first.record['secrets'].copy()
    try:
        first.install(files(first.config),'0'*40,'2026-01-01',before,unchanged)
        raise AssertionError('replay accepted')
    except m['Refused'] as error:
        assert error.code=='installation_already_exists'
    assert first.record['secrets']==keys
    activation=runpy.run_path(str(source/'activate.py'))
    ag=activation['Activation'].__init__.__globals__
    for key,leaf in [('CODE','activation-code'),('STATE','activation-state'),('CONFIG','activation-config')]:
        ag[key]=root/leaf
    ag['SOURCE']='http://127.0.0.1:'+str(server.server_port)+'/assets/'
    runtime_image=sys.argv[5]
    repository=source.parent.parent
    original_docker=m['docker']
    def runtime_docker(*args,**kwargs):
        if args and args[0]=='create' and runtime_image in args:
            index=args.index(runtime_image)
            args=(*args[:index],'-v',str(repository)+':/app:ro',*args[index:])
        return original_docker(*args,**kwargs)
    m['docker']=runtime_docker
    outbound=original_docker('network','create','--label','com.docker.compose.network=outbound','--label','com.docker.compose.project=activation-fixture',project+'-outbound').decode().strip()
    backend=original_docker('network','create','--internal','--label','com.docker.compose.network=backend','--label','com.docker.compose.project=activation-fixture',project+'-backend').decode().strip()
    database_fixture=original_docker('run','-d','--pull=never','--network',backend,'postgres:17-alpine','sleep','infinity').decode().strip()
    server_fixture=original_docker('run','-d','--pull=never','--network',outbound,'--user=1000:1000','--workdir=/app','-v',str(repository)+':/app:ro',runtime_image,'sleep','infinity').decode().strip()
    runtime_image=m['inspect_container'](server_fixture)['image']
    application={'revision':'fixture','containers':{'server':m['preserved'](m['inspect_container'](server_fixture)),'postgres':m['preserved'](m['inspect_container'](database_fixture))}}
    first.record['application_before']=application
    first.record['provider_credentials']['lunchflow']['probe']['account_count']=37
    m['production_snapshot']=lambda:application
    activated=activation['Activation'](m,first)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            activated.prepare('0'*40,'2026-01-01')
            original_key=(first.config/'secrets/lunchflow_api_key').read_text()
            ag['bound_key'](first,m)
            (first.config/'secrets/lunchflow_api_key').write_text('changed-synthetic-key')
            try:
                ag['bound_key'](first,m)
                raise AssertionError('changed provider key accepted')
            except activation['Refused'] as error:
                assert error.code=='credential_changed'
            (first.config/'secrets/lunchflow_api_key').write_text(original_key)
            for name in ['workflow','collect','import','execute','sql']:
                assert name not in activated.record['containers']
            activated.create('workflow',outbound,runtime_image,['--read-only','--memory=256m','--cpus=.25','--pids-limit=64','--entrypoint=node','--workdir=/app','--mount','type=bind,src='+str(ag['CODE'])+',dst=/app/deployment/personal-data,readonly'],['/app/deployment/personal-data/observations-workflow.mjs'])
            draft=activated.run('workflow')
            assert not draft['active'] and len(draft['nodes'])==4
            draft['id']=activated.record['workflow_id']
            draft['nodes'][-1]['credentials']={'postgres':{'id':activated.record['credential_id'],'name':'Synthetic ingestion only'}}
            credential=[{'id':activated.record['credential_id'],'name':'Synthetic ingestion only','type':'postgres','data':{'host':'warehouse','port':5432,'database':'personal','user':'personal_ingest','password':(first.config/'secrets/ingest_password').read_text(),'ssl':'disable'}}]
            first.sql((ag['CODE']/'observations.sql').read_bytes())
            first.sql((ag['CODE']/'query-permissions.sql').read_bytes())
            assert analyst(first,'SHOW log_min_messages').strip()==b'panic'
            sid=activated.record['source_id']
            first.sql(("INSERT INTO warehouse.sources(source_id,provider) VALUES ('"+sid+"','synthetic')").encode())
            assert activated.n8n('import',{'action':'import','workflowId':draft['id'],'workflow':draft,'credentials':credential})=={'ok':True,'stage':'draft_imported'}
            batch={'source_id':sid,'batch_id':activated.record['batch_id'],'record_type':'account','retrieved_at':'2026-01-01T00:00:00Z','complete':True,'scope':{'synthetic':True},'records':[{'source_record_id':str(n),'source_updated_at':None,'source_refreshed_at':None,'payload':{'id':n,'name':'synthetic-private-account'}} for n in range(37)]}
            result=activated.n8n('execute',{'action':'execute','workflowId':draft['id'],'batch':batch})
            assert result['ok'] and result['record_count']==37 and result['replayed'] is False
            activated.create('failure',outbound,runtime_image,['--entrypoint=node','--memory=256m','--cpus=.25','--pids-limit=64'],['-e',"process.stdout.write(JSON.stringify({ok:false,code:'provider_http_error',http_status:429,private_account:'synthetic-private-worker-value'}));process.exitCode=1"])
            try:
                activated.run('failure')
                raise AssertionError('failed worker accepted')
            except activation['Refused'] as error:
                assert error.worker_code=='provider_http_error' and error.http_status==429
                assert 'synthetic-private-worker-value' not in json.dumps(error.__dict__)
            completed=activated.start_sql()
            assert completed['private_sql_verified_from_alan'] and completed['account_count']==37
            financial=runpy.run_path(str(source/'financial-probe.py'))
            fg=financial['Probe'].__init__.__globals__
            fg['ACTIVATION']='0'*40
            fg['STATE']=root/'financial-state'
            fg['CODE']=root/'financial-code'
            fa={**activation,'STATE':ag['STATE'],'CODE':ag['CODE'],'CONFIG':ag['CONFIG']}
            first.sql(("UPDATE warehouse.sources SET provider='lunchflow' WHERE source_id='"+sid+"'").encode())
            fp=financial['Probe'](fa,m,first)
            prior,accounts=fp.context()
            assert len(accounts)==37
            first.sql(("UPDATE warehouse.sources SET enabled=false WHERE source_id='"+sid+"'").encode())
            try:
                fp.context()
                raise AssertionError('paused source accepted for financial probe')
            except financial['Refused'] as error:
                assert error.code=='source_paused_or_missing'
            first.sql(("UPDATE warehouse.sources SET enabled=true WHERE source_id='"+sid+"'").encode())
            provider_code="""import{createServer}from'node:http';createServer((q,r)=>{const u=new URL(q.url,'http://private');r.setHeader('Content-Type','application/json');if(q.headers['x-api-key']!=='synthetic-private-lunchflow-key'){r.writeHead(401);r.end('{}');return}if(u.pathname.endsWith('/balance'))r.end('{"balance":{"amount":100.000000000000000001,"currency":"GBP"}}');else{const date=new Date().toISOString().slice(0,10);const row='{"id":"synthetic-financial-private","accountId":1,"amount":-12.340000000000000001,"currency":"GBP","date":"'+date+'","isPending":false}';const pending='{"id":null,"accountId":1,"amount":-2.340000000000000001,"currency":"GBP","date":"'+date+'","isPending":true}';const rows=[row,...(u.searchParams.get('include_pending')==='true'?[pending]:[])];r.end('{"transactions":['+rows.join(',')+'],"total":'+rows.length+'}')}}).listen(8000,'0.0.0.0');"""
            provider=original_docker('run','-d','--pull=never','--log-driver=none','--network',outbound,'--network-alias=financial-provider','--entrypoint=node',runtime_image,'-e',provider_code).decode().strip()
            financial_install=None
            repeated=[]
            try:
                payload=(source/'financial-contract.mjs').read_bytes().replace(b'https://www.lunchflow.app/api/v1/',b'http://financial-provider:8000/api/v1/')
                fg['PAYLOAD_SHA256']=hashlib.sha256(payload).hexdigest()
                try:
                    fp.prepare('0'*40,prior,'1',payload+b'changed')
                    raise AssertionError('changed financial source accepted')
                except financial['Refused'] as error:
                    assert error.code=='financial_payload_checksum'
                request=fp.prepare('0'*40,prior,'1',payload)
                first.sql(("UPDATE warehouse.sources SET enabled=false WHERE source_id='"+sid+"'").encode())
                try:
                    fp.execute(request)
                    raise AssertionError('source pause after private choice ignored')
                except financial['Refused'] as error:
                    assert error.code=='source_paused_or_missing'
                assert not fp.guard.matching('probe')['running']
                first.sql(("UPDATE warehouse.sources SET enabled=true WHERE source_id='"+sid+"'").encode())
                report=fp.execute(request)
                assert report['requests_completed']==3 and report['including_pending']['missing_id_count']==1
                assert not report['financial_data_stored'] and not report['pending_reconciliation_verified']
                assert 'synthetic-financial-private' not in json.dumps(report)
                assert original_key not in (fg['STATE']/'probe.json').read_text()
                fp.stop()
                assert activated.matching('sql')['running']
                assert first.sql(b'SELECT count(*) FROM warehouse.observations').strip()==b'37'
                persistent=runpy.run_path(str(source/'persist-financial.py'))
                pg=persistent['installation_class'].__globals__
                m['directory_new'](root/'persistent-financial-area')
                pg['STATE']=root/'persistent-financial-area'/'state'
                pg['CODE']=root/'persistent-financial-area'/'code'
                working=runpy.run_path(str(source/'activate.py'))
                payloads={name:(source/name).read_bytes() for name in persistent['PINS']}
                payloads['financial-collector.mjs']=payloads['financial-collector.mjs'].replace(b'https://www.lunchflow.app/api/v1/',b'http://financial-provider:8000/api/v1/')
                pg['PINS']={name:hashlib.sha256(value).hexdigest() for name,value in payloads.items()}
                legacy={name:((source/name).read_bytes(),hashlib.sha256((source/name).read_bytes()).hexdigest()) for name in ['query.mjs','financial-contract.mjs']}
                cls=persistent['installation_class'](working)
                install=cls(m,first)
                financial_install=install
                install.prepare('0'*40,prior,'1',fp,payloads,legacy,__import__('datetime').datetime.now(__import__('datetime').timezone.utc).date().isoformat())
                financial_done=install.install(fp,fa)
                assert financial_done['financial_accounts']==1 and financial_done['balance_observations']==1
                assert financial_done['settled_count']==1 and financial_done['pending_count']==1
                assert financial_done['mcp_url_and_token_preserved'] and financial_done['private_sql_verified_from_alan']
                n8n_db=first.matching_containers()['n8n-db']['id']
                assert original_docker('exec',n8n_db,'psql','-X','-U','n8n_admin','-d','n8n','-At','-v','ON_ERROR_STOP=1','-c',"SELECT count(*) FROM execution_data WHERE data::text LIKE '%synthetic-financial-private%'").strip()==b'0'
                retained_query='SELECT count(*) FROM execution_data d JOIN execution_entity e ON e.id=d."executionId" WHERE e."workflowId"='+chr(39)+install.record['workflow_id']+chr(39)
                assert original_docker('exec',n8n_db,'psql','-X','-U','n8n_admin','-d','n8n','-At','-v','ON_ERROR_STOP=1','-c',retained_query).strip()==b'0'
                assert not activated.matching('sql')['running']
                assert first.sql(b'SELECT count(*) FROM warehouse.financial_captures').strip()==b'1'
                assert first.sql(b'SELECT source_amount::text FROM analysis.balances_latest').strip()==b'100.000000000000000001'
                assert first.sql(b'SELECT source_amount::text FROM analysis.settled_transactions_latest_window').strip()==b'-12.340000000000000001'
                assert original_key not in (pg['STATE']/'installation.json').read_text()
                repeat=runpy.run_path(str(source/'repeat-financial.py'))
                repeat_globals=repeat['repeat_class'].__globals__
                repeat_globals['CAPTURE_REVISION']='0'*40
                repeat_globals['RUNS']=root/'persistent-financial-area'/'runs'
                repeat_globals['download_payload']=lambda revision:(source/'repeat-n8n-run.mjs').read_bytes()
                capture_context={**persistent,'STATE':pg['STATE'],'CODE':pg['CODE'],'PINS':pg['PINS']}
                previous_context={**financial,'ACTIVATION':fg['ACTIVATION']}
                def repeat_operation():
                    context=repeat['repeat_class'](capture_context,runpy.run_path(str(source/'activate.py')),fa,previous_context)(m,first)
                    repeated.append(context)
                    return context
                backup_date=__import__('datetime').datetime.now(__import__('datetime').timezone.utc).date().isoformat()
                installed_receipt=(pg['STATE']/'installation.json').read_bytes()
                paused=repeat_operation()
                first.sql(("UPDATE warehouse.sources SET enabled=false WHERE source_id='"+sid+"'").encode())
                try:
                    paused.perform('1'*40,'10000000-0000-4000-8000-000000000001',backup_date)
                    raise AssertionError('paused repeated capture accepted')
                except repeat['Refused'] as error:
                    assert error.code=='source_paused_or_missing'
                assert paused.record is None
                first.sql(("UPDATE warehouse.sources SET enabled=true WHERE source_id='"+sid+"'").encode())
                for mutation in ['gateway','account']:
                    tampered=repeat_operation()
                    altered=json.loads(installed_receipt)
                    if mutation=='gateway':
                        altered['containers']['financial-sql']['networks']={}
                    else:
                        altered['account_id']='2'
                    m['atomic'](pg['STATE']/'installation.json',altered)
                    try:
                        tampered.context()
                        raise AssertionError('changed financial context accepted')
                    except BaseException as error:
                        assert getattr(error,'code',None) in ['current_sql_service_changed','initial_capture_binding_changed']
                    finally:
                        (pg['STATE']/'installation.json').write_bytes(installed_receipt)
                completed_repeat=repeat_operation()
                repeated_receipt=completed_repeat.perform('1'*40,'10000000-0000-4000-8000-000000000002',backup_date)
                assert repeated_receipt['new_capture_verified'] and repeated_receipt['settled_count']==1 and repeated_receipt['pending_count']==1
                assert not repeated_receipt['workflow_active'] and not repeated_receipt['execution_data_retained'] and repeated_receipt['ingestion_credential_verified']
                assert first.sql(b'SELECT count(*) FROM warehouse.financial_captures').strip()==b'2'
                assert first.sql(b'SELECT count(*) FROM analysis.settled_transactions_latest_window').strip()==b'1'
                saved_operation=(completed_repeat.operation_path/'operation.json').read_bytes()
                replay=repeat_operation()
                try:
                    replay.perform('1'*40,'10000000-0000-4000-8000-000000000002',backup_date)
                    raise AssertionError('repeated operation accepted')
                except repeat['Refused'] as error:
                    assert error.code=='capture_operation_exists'
                assert replay.record is None and (completed_repeat.operation_path/'operation.json').read_bytes()==saved_operation
                changed_workflow=repeat_operation()
                quoted_workflow=chr(39)+install.record['workflow_id']+chr(39)
                saved_settings=changed_workflow.workflow_query('SELECT settings::text FROM workflow_entity WHERE id='+quoted_workflow).decode().strip()
                modified_settings=json.dumps({**json.loads(saved_settings),'saveDataSuccessExecution':'all'})
                changed_workflow.workflow_query('UPDATE workflow_entity SET settings='+chr(39)+modified_settings+chr(39)+'::json WHERE id='+quoted_workflow)
                try:
                    changed_workflow.perform('1'*40,'10000000-0000-4000-8000-000000000003',backup_date)
                    raise AssertionError('workflow drift accepted')
                except repeat['Refused'] as error:
                    assert error.code=='financial_workflow_changed'
                finally:
                    changed_workflow.workflow_query('UPDATE workflow_entity SET settings='+chr(39)+saved_settings+chr(39)+'::json WHERE id='+quoted_workflow)
                assert changed_workflow.record['stage']=='stopped_after_failure' and not changed_workflow.record['requests_may_have_been_attempted']
                saved_ciphertext=completed_repeat.workflow_query('SELECT data FROM credentials_entity WHERE id='+chr(39)+install.record['credential_id']+chr(39)).decode().strip()
                bad_credentials=json.loads(json.dumps(credential))
                bad_credentials[0]['data']['user']='warehouse_admin'
                assert activated.n8n('fixture-credential-drift',{'action':'import','workflowId':draft['id'],'workflow':draft,'credentials':bad_credentials})=={'ok':True,'stage':'draft_imported'}
                altered_credential=repeat_operation()
                try:
                    altered_credential.perform('1'*40,'10000000-0000-4000-8000-000000000005',backup_date)
                    raise AssertionError('unrestricted ingestion credential accepted')
                except repeat['Refused'] as error:
                    assert error.code=='ingestion_credential_changed'
                finally:
                    escaped_ciphertext=saved_ciphertext.replace(chr(39),chr(39)+chr(39))
                    completed_repeat.workflow_query('UPDATE credentials_entity SET data='+chr(39)+escaped_ciphertext+chr(39)+' WHERE id='+chr(39)+install.record['credential_id']+chr(39))
                assert altered_credential.record['stage']=='stopped_after_failure' and not altered_credential.record['requests_may_have_been_attempted']
                uncertain=repeat_operation()
                execute_once=uncertain.n8n
                def lose_acknowledgement(name,value):
                    result=execute_once(name,value)
                    assert result['ok']
                    if value['action']=='execute':
                        raise repeat['Refused']('synthetic_acknowledgement_lost')
                    return result
                uncertain.n8n=lose_acknowledgement
                try:
                    uncertain.perform('1'*40,'10000000-0000-4000-8000-000000000004',backup_date)
                    raise AssertionError('lost acknowledgement accepted')
                except repeat['Refused'] as error:
                    assert error.code=='synthetic_acknowledgement_lost'
                assert uncertain.record['persistence_attempted'] and uncertain.record['stage']=='stopped_after_failure'
                assert all(not uncertain.matching(name)['running'] for name in uncertain.record['containers'])
                assert install.matching('financial-sql')['running'] and not activated.matching('sql')['running']
                assert first.sql(b'SELECT count(*) FROM warehouse.financial_captures').strip()==b'3'
                assert first.sql(b'SELECT count(*) FROM analysis.settled_transactions_latest_window').strip()==b'1'
                assert original_docker('exec',n8n_db,'psql','-X','-U','n8n_admin','-d','n8n','-At','-v','ON_ERROR_STOP=1','-c',retained_query).strip()==b'0'
                assert (pg['STATE']/'installation.json').read_bytes()==installed_receipt
                for operation in repeated:
                    if operation.record:
                        metadata=(operation.operation_path/'operation.json').read_text()
                        assert original_key not in metadata and 'synthetic-financial-private' not in metadata
                        assert (first.config/'secrets/ingest_password').read_text() not in metadata
                assert original_key not in json.dumps(repeated_receipt) and 'synthetic-financial-private' not in json.dumps(repeated_receipt)
                audit=runpy.run_path(str(source/'audit-inventory.py'))
                audit_globals=audit['read_source'].__globals__
                audit_globals['CAPTURE_REVISION']='0'*40
                audited_source=audit['read_source'](m,pg['STATE']/'installation.json')
                assert audited_source==sid
                snapshot=audit['read_snapshot'](m,first,audited_source)
                audit_report=audit['report_snapshot'](snapshot)
                assert audit_report['inventory_account_count']==37 and audit_report['financial_account_count']==1
                assert audit_report['accounts_without_financial_capture']==36 and audit_report['stored_financial_capture_count']==3
                assert audit_report['visible_settled_transaction_count']==1 and audit_report['visible_pending_transaction_count']==1
                assert audit_report['read_only_verified'] and audit_report['provider_requests_made']==0 and audit_report['financial_records_written']==0
                assert not audit_report['provider_credential_used'] and not audit_report['credential_decryption_performed']
                assert original_key not in json.dumps(audit_report) and 'synthetic-private' not in json.dumps(audit_report)
                assert (pg['STATE']/'installation.json').read_bytes()==installed_receipt
                assert install.matching('financial-sql')['running']
                install.rollback(fa)
                assert activated.matching('sql')['running']
                assert all(not install.matching(name)['running'] for name in install.record['containers'])
                assert first.sql(b'SELECT count(*) FROM warehouse.financial_captures').strip()==b'3'
                try:
                    install.prepare('0'*40,prior,'1',fp,payloads,legacy,__import__('datetime').datetime.now(__import__('datetime').timezone.utc).date().isoformat())
                    raise AssertionError('financial installation replay accepted')
                except persistent['Refused'] as error:
                    assert error.code=='financial_installation_exists'
                try:
                    fp.prepare('0'*40,prior,'1',payload)
                    raise AssertionError('financial probe replay accepted')
                except financial['Refused'] as error:
                    assert error.code=='probe_state_exists'
            finally:
                for operation in repeated:
                    for item in (operation.record or {}).get('containers',{}).values():
                        original_docker('rm','-f',item['id'])
                if financial_install and financial_install.record:
                    for item in financial_install.record['containers'].values():
                        original_docker('rm','-f',item['id'])
                original_docker('rm','-f',provider)
                for item in (fp.record or {}).get('containers',{}).values():
                    original_docker('rm','-f',item['id'])
            sql_info=json.loads(original_docker('inspect',activated.record['containers']['sql']['id']))[0]
            assert not sql_info['HostConfig']['PortBindings'] and sql_info['HostConfig']['ReadonlyRootfs']
            assert sql_info['HostConfig']['LogConfig']['Type']=='none'
            for item in activated.record['containers'].values():
                assert json.loads(original_docker('inspect',item['id']))[0]['HostConfig']['LogConfig']['Type']=='none'
            del activated.record['containers']['workflow']
            original_docker('rm','alan-personal-workflow')
            try:
                activated.prepare('0'*40,'2026-01-01')
                raise AssertionError('activation replay accepted')
            except activation['Refused'] as error:
                assert error.code=='activation_state_exists'
            current=activated.record['containers']['execute']
            saved_image=current['image']
            current['image']='sha256:'+'0'*64
            try:
                activated.stop()
                raise AssertionError('changed worker accepted')
            except activation['Refused'] as error:
                assert error.code=='activation_container_changed'
            current['image']=saved_image
            activated.stop()
            assert (ag['CONFIG']/'mcp_token').exists() and (ag['STATE']/'activation.json').exists()
            assert 'synthetic-private-account' not in (ag['STATE']/'activation.json').read_text()
            assert original_key not in (ag['STATE']/'activation.json').read_text()
    finally:
        for name in (activated.record or {}).get('containers',{}):
            original_docker('rm','-f',activated.record['containers'][name]['id'])
        original_docker('rm','-f',server_fixture)
        original_docker('rm','-f',database_fixture)
        original_docker('network','rm',backend,outbound)
        m['docker']=original_docker
    first.stop()
    retained(first)
    assert all(not item['running'] for item in first.matching_containers().values())
    loaded=m['Installation'](first.code,first.config,first.state,first.project)
    loaded.load('0'*40)
    try:
        loaded.load('1'*40)
        raise AssertionError('wrong installation binding accepted')
    except m['Refused'] as error:
        assert error.code=='installation_binding'
    save=second.save
    def failure(stage):
        save(stage)
        if stage=='verifying':
            second.sql(b"INSERT INTO warehouse.sources(source_id,provider) VALUES ('00000000-0000-4000-8000-000000000001','synthetic')")
            raise RuntimeError('synthetic failure after schema and login commit')
    second.save=failure
    try:
        second.install(files(second.config),'0'*40,'2026-01-01',before,unchanged)
        raise AssertionError('failure injection did not run')
    except RuntimeError:
        pass
    assert second.record['stage']=='failed'
    assert second.record['application_preserved_after_failure']
    assert all(not item['running'] for item in second.matching_containers().values())
    retained(second)
    second.compose('up','-d','--no-recreate','--no-build','--pull','never','--wait','--wait-timeout','60','warehouse',timeout=90)
    assert second.sql(b'SELECT count(*) FROM warehouse.sources').strip()==b'1'
    second.stop()
    assert second.record['secrets']
    interrupted_start(third)
    keys=third.record['secrets'].copy()
    seen=[]
    result=recovery['recover'](third,files(third.config),unchanged,seen.append)
    assert result['stage']=='complete' and result['credentials_retained']
    assert third.record['secrets']==keys
    assert third.record['recovery']['status']=='complete'
    assert seen==['recovery_starting','recovery_checking_empty','recovery_schema_applying','recovery_logins_applying','recovery_verifying']
    assert analyst(third,'SELECT count(*) FROM analysis.ingestion_health').strip()==b'0'
    try:
        analyst(third,'SELECT * FROM warehouse.records')
        raise AssertionError('recovered analyst raw read accepted')
    except m['Refused']:
        pass
    credentials['store_credential'](third,sentinel,unchanged)
    api_status=429
    try:
        api_probe['execute_probe'](third,unchanged,endpoint)
        raise AssertionError('provider HTTP failure accepted')
    except api_probe['Refused'] as error:
        report=api_probe['failure_report'](error)
        assert report['http_status']==429 and report['credential_use_attempted']
        assert sentinel not in json.dumps(report)
    assert third.record['provider_credentials']['lunchflow']['probe']['status']=='failed'
    assert api_requests==['/accounts','/accounts']
    try:
        api_probe['execute_probe'](third,unchanged,endpoint)
        raise AssertionError('failed API probe retried')
    except api_probe['Refused'] as error:
        assert error.code=='probe_not_eligible'
    assert api_requests==['/accounts','/accounts']
    third.stop()
    try:
        recovery['recover'](third,files(third.config),unchanged,seen.append)
        raise AssertionError('recovery replay accepted')
    except m['Refused'] as error:
        assert error.code=='recovery_state_not_eligible'
    assert all(not item['running'] for item in third.matching_containers().values())
    retained(third)
    interrupted_start(fourth)
    recovery['start_project'](fourth)
    fourth.sql(b"CREATE TABLE public.preserved(value text); INSERT INTO public.preserved VALUES ('synthetic-private-content');")
    fourth.stop()
    keys=fourth.record['secrets'].copy()
    seen=[]
    try:
        recovery['recover'](fourth,files(fourth.config),unchanged,seen.append)
        raise AssertionError('populated recovery accepted')
    except m['Refused'] as error:
        assert error.code=='warehouse_not_pristine'
    assert seen==['recovery_starting','recovery_checking_empty']
    assert fourth.record['stage']=='failed'
    assert fourth.record['application_preserved_after_failure']
    assert fourth.record['secrets']==keys
    assert all(not item['running'] for item in fourth.matching_containers().values())
    retained(fourth)
    recovery['start_project'](fourth)
    assert fourth.sql(b'SELECT value FROM public.preserved').strip()==b'synthetic-private-content'
    assert fourth.sql(b"SELECT count(*) FROM pg_roles WHERE rolname IN ('alan_ingest','alan_analyst','personal_ingest','personal_analyst')").strip()==b'0'
    fourth.stop()
    unchanged()
    print(json.dumps({'ok':True,'replay_refused':True,'failure_stopped':True,'data_retained':True,'original_unchanged':True,'recovery_completed':True,'populated_recovery_refused':True,'private_credential_stored':True,'api_probe_bound_and_fenced':True}))
except BaseException as error:
    if getattr(error,'stderr',None):
        print(error.stderr.decode(errors='replace')[-6000:],file=sys.stderr)
    if getattr(error,'changed_fields',None):
        for target in [first,second,third,fourth]:
            if target.record and target.record.get('containers'):
                print(json.dumps({'expected':target.record['containers'],'actual':{service:m['preserved'](info) for service,info in target.inventory().items()}}),file=sys.stderr)
    raise
finally:
    server.shutdown()
    server.server_close()
    for target in [first,second,third,fourth]:
        if (target.code/'compose.yaml').exists():
            target.compose('down','--volumes','--remove-orphans',timeout=120)
`;
    const command = process.getuid?.() === 0 ? 'python3' : 'sudo';
    const args = [
      ...(command === 'sudo' ? ['-n', 'python3'] : []),
      '-c',
      script,
      fileURLToPath(new URL('./install.py', import.meta.url)),
      fixtures,
      project,
      baseline,
      process.env.ALAN_TEST_SQL_IMAGE,
    ];
    try {
      const { stdout } = await exec(command, args, { timeout: 630000, maxBuffer: 1024 * 1024 });
      assert.equal(JSON.parse(stdout).original_unchanged, true);
      assert.equal(JSON.parse(stdout).recovery_completed, true);
      assert.equal(JSON.parse(stdout).populated_recovery_refused, true);
      assert.equal(JSON.parse(stdout).private_credential_stored, true);
      assert.equal(JSON.parse(stdout).api_probe_bound_and_fenced, true);
    } finally {
      await docker('rm', '-f', '-v', baseline);
      const cleanup = 'import shutil,sys;shutil.rmtree(sys.argv[1])';
      await exec(command, [
        ...(command === 'sudo' ? ['-n', 'python3'] : []),
        '-c',
        cleanup,
        fixtures,
      ]);
    }
  },
);
