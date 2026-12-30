import { mkdir, writeFile, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';

let input;
let stage = 'input_validation';
let failedNode;
let errorClass;

function executionResult(output) {
  for (const candidate of output.matchAll(/^\{/gm)) {
    let depth = 0;
    let quoted = false;
    let escaped = false;
    for (let index = candidate.index; index < output.length; index++) {
      const char = output[index];
      if (quoted) {
        if (escaped) escaped = false;
        else if (char === '\\') escaped = true;
        else if (char === '"') quoted = false;
      } else if (char === '"') quoted = true;
      else if (char === '{') depth++;
      else if (char === '}' && --depth === 0) {
        try {
          const value = JSON.parse(output.slice(candidate.index, index + 1));
          if (value.data?.resultData) return value;
        } catch {}
        break;
      }
    }
  }
  throw new Error();
}
try {
  const chunks = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > 5000000) throw new Error();
    chunks.push(chunk);
  }
  input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(input.workflowId)) throw new Error();
  if (
    process.env.N8N_RESTRICT_FILE_ACCESS_TO !== '/tmp/alan-personal-input' ||
    process.env.N8N_BINARY_DATA_STORAGE_PATH !== '/tmp/alan-personal-binary'
  )
    throw new Error();
  await mkdir('/tmp/alan-personal-input', { mode: 0o700 });
  if (input.action === 'import') {
    stage = 'draft_import';
    await writeFile('/tmp/alan-credentials.json', JSON.stringify(input.credentials), {
      mode: 0o600,
      flag: 'wx',
    });
    await writeFile('/tmp/alan-workflow.json', JSON.stringify([input.workflow]), {
      mode: 0o600,
      flag: 'wx',
    });
    execFileSync('n8n', ['import:credentials', '--input=/tmp/alan-credentials.json'], {
      timeout: 60000,
      maxBuffer: 8000000,
      stdio: 'pipe',
    });
    execFileSync('n8n', ['import:workflow', '--input=/tmp/alan-workflow.json'], {
      timeout: 60000,
      maxBuffer: 8000000,
      stdio: 'pipe',
    });
    process.stdout.write('{"ok":true,"stage":"draft_imported"}\n');
  } else if (input.action === 'execute') {
    stage = 'workflow_execution';
    await writeFile('/tmp/alan-personal-input/batch.json', JSON.stringify(input.batch), {
      mode: 0o600,
      flag: 'wx',
    });
    const output = execFileSync('n8n', ['execute', `--id=${input.workflowId}`, '--rawOutput'], {
      timeout: 90000,
      maxBuffer: 16000000,
      env: { ...process.env, N8N_LOG_LEVEL: 'info', N8N_LOG_OUTPUT: 'console' },
      stdio: 'pipe',
    }).toString();
    stage = 'execution_result_parsing';
    const result = executionResult(output);
    const failure = result.data?.resultData?.error;
    const node = failure?.node?.name ?? result.data.resultData.lastNodeExecuted;
    failedNode = [
      'Read private snapshot',
      'Extract observation batch',
      'Stage observations',
    ].includes(node)
      ? node
      : undefined;
    errorClass = /^[A-Z0-9]{5}$/.test(failure?.code ?? '') ? failure.code : undefined;
    if (failure) {
      stage = 'workflow_failed';
      throw new Error();
    }
    stage = 'acknowledgement_validation';
    const row =
      result.data?.resultData?.runData?.['Stage observations']?.[0]?.data?.main?.[0]?.[0]?.json;
    if (
      !row ||
      !['success', 'incomplete', 'failed'].includes(row.outcome) ||
      !Number.isInteger(row.record_count) ||
      typeof row.replayed !== 'boolean'
    )
      throw new Error();
    process.stdout.write(
      JSON.stringify({
        ok: row.outcome !== 'failed',
        stage: 'observations_staged',
        outcome: row.outcome,
        record_count: row.record_count,
        replayed: row.replayed,
        error_class: row.error_class,
      }) + '\n',
    );
    if (row.outcome === 'failed') process.exitCode = 1;
  } else throw new Error();
} catch (error) {
  process.stdout.write(
    JSON.stringify({
      ok: false,
      code: 'n8n_operation_failed',
      stage,
      failed_node: failedNode,
      error_class: errorClass,
      exit_status: Number.isInteger(error.status) ? error.status : null,
    }) + '\n',
  );
  process.exitCode = 1;
} finally {
  await Promise.all(
    [
      '/tmp/alan-personal-input',
      '/tmp/alan-personal-binary',
      '/tmp/alan-credentials.json',
      '/tmp/alan-workflow.json',
    ].map((path) => rm(path, { recursive: true, force: true })),
  );
}
