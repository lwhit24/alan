import { execFileSync } from 'node:child_process';
import { lstat, readFile, rm } from 'node:fs/promises';
import { timingSafeEqual } from 'node:crypto';

const path = '/tmp/alan-ingestion-credential.json';
process.umask(0o077);
let stage = 'credential_input';
try {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of process.stdin) {
    bytes += chunk.length;
    if (bytes > 5000000) throw new Error();
    chunks.push(chunk);
  }
  const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  if (
    !['check', 'execute'].includes(input.action) ||
    !/^[A-Za-z0-9_-]{1,64}$/.test(input.credentialId) ||
    !/^[a-f0-9]{64}$/.test(input.ingestPassword) ||
    process.env.N8N_RESTRICT_FILE_ACCESS_TO !== '/tmp/alan-personal-input' ||
    process.env.N8N_BINARY_DATA_STORAGE_PATH !== '/tmp/alan-personal-binary'
  )
    throw new Error();
  stage = 'credential_export';
  execFileSync(
    'n8n',
    ['export:credentials', `--id=${input.credentialId}`, '--decrypted', `--output=${path}`],
    {
      timeout: 60000,
      maxBuffer: 2000000,
      env: { ...process.env, N8N_LOG_LEVEL: 'error', N8N_LOG_OUTPUT: 'console' },
      stdio: 'pipe',
    },
  );
  stage = 'credential_contract';
  const metadata = await lstat(path);
  if (
    !metadata.isFile() ||
    metadata.isSymbolicLink() ||
    metadata.uid !== process.getuid() ||
    (metadata.mode & 0o777) !== 0o600 ||
    metadata.size > 1000000
  )
    throw new Error();
  const credentials = JSON.parse(await readFile(path, 'utf8'));
  const expected = {
    host: 'warehouse',
    port: 5432,
    database: 'personal',
    user: 'personal_ingest',
    password: input.ingestPassword,
    ssl: 'disable',
  };
  const credential = credentials[0];
  if (
    credentials.length !== 1 ||
    credential.id !== input.credentialId ||
    credential.type !== 'postgres' ||
    !credential.data ||
    JSON.stringify(Object.keys(credential.data).sort()) !==
      JSON.stringify(Object.keys(expected).sort()) ||
    Object.entries(expected).some(([key, value]) => {
      if (key !== 'password') return credential.data[key] !== value;
      if (typeof credential.data.password !== 'string') return true;
      const actual = Buffer.from(credential.data.password);
      const known = Buffer.from(value);
      return actual.length !== known.length || !timingSafeEqual(actual, known);
    })
  )
    throw new Error();
  await rm(path, { force: true });
  if (input.action === 'check') {
    process.stdout.write('{"ok":true,"stage":"ingestion_credential_verified"}\n');
  } else {
    stage = 'workflow_execution';
    const output = execFileSync('node', ['/legacy-runner.mjs'], {
      input: JSON.stringify({
        action: 'execute',
        workflowId: input.workflowId,
        batch: input.batch,
      }),
      timeout: 105000,
      maxBuffer: 1000000,
      stdio: 'pipe',
    });
    const result = JSON.parse(output.toString('utf8'));
    if (
      !result ||
      typeof result.ok !== 'boolean' ||
      result.stage !== 'observations_staged' ||
      !['success', 'incomplete', 'failed'].includes(result.outcome) ||
      !Number.isInteger(result.record_count) ||
      typeof result.replayed !== 'boolean' ||
      (result.error_class !== null && !/^[A-Z0-9]{5}$/.test(result.error_class))
    )
      throw new Error();
    process.stdout.write(
      JSON.stringify({
        ok: result.ok,
        stage: result.stage,
        outcome: result.outcome,
        record_count: result.record_count,
        replayed: result.replayed,
        error_class: result.error_class,
      }) + '\n',
    );
  }
} catch (error) {
  let errorClass;
  if (stage === 'workflow_execution') {
    try {
      const failure = JSON.parse(error.stdout.toString('utf8'));
      if (/^[A-Z0-9]{5}$/.test(failure.error_class)) errorClass = failure.error_class;
    } catch {}
  }
  process.stdout.write(
    JSON.stringify({
      ok: false,
      code:
        stage === 'credential_contract'
          ? 'ingestion_credential_changed'
          : stage === 'workflow_execution'
            ? 'n8n_operation_failed'
            : 'credential_verification_failed',
      stage,
      exit_status: Number.isInteger(error.status) ? error.status : null,
      error_class: errorClass,
    }) + '\n',
  );
} finally {
  await rm(path, { force: true });
}
