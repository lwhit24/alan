import { readFile } from 'node:fs/promises';

export async function warehouseWorkflow() {
  return {
    name: 'Alan personal data staging',
    active: false,
    nodes: [
      {
        id: 'input',
        name: 'Validated records',
        type: 'n8n-nodes-base.executeWorkflowTrigger',
        typeVersion: 1.1,
        position: [0, 0],
        parameters: { inputSource: 'passthrough' },
      },
      {
        id: 'write',
        name: 'Stage source record',
        type: 'n8n-nodes-base.postgres',
        typeVersion: 2.6,
        position: [240, 0],
        parameters: {
          operation: 'executeQuery',
          query: await readFile(new URL('./records.sql', import.meta.url), 'utf8'),
          options: {
            queryBatching: 'transaction',
            queryReplacement:
              '={{ [$json.source_id, $json.record_type, $json.source_record_id, $json.source_updated_at, $json.source_refreshed_at ?? null, $json.retrieved_at, JSON.stringify($json.payload)] }}',
          },
        },
      },
    ],
    connections: {
      'Validated records': { main: [[{ node: 'Stage source record', type: 'main', index: 0 }]] },
    },
    settings: {
      executionOrder: 'v1',
      executionTimeout: 60,
      saveDataErrorExecution: 'none',
      saveDataSuccessExecution: 'none',
      saveManualExecutions: false,
      saveExecutionProgress: false,
    },
  };
}

if (import.meta.main)
  process.stdout.write(JSON.stringify(await warehouseWorkflow(), null, 2) + '\n');
