import { warehouseWorkflow } from './n8n-workflow.mjs';

export async function observationsWorkflow() {
  const base = await warehouseWorkflow();
  return {
    name: 'Alan private account observations',
    active: false,
    nodes: [
      {
        id: 'start',
        name: 'Manual start',
        type: 'n8n-nodes-base.manualTrigger',
        typeVersion: 1,
        position: [0, 0],
        parameters: {},
      },
      {
        id: 'read',
        name: 'Read private snapshot',
        type: 'n8n-nodes-base.readWriteFile',
        typeVersion: 1.1,
        position: [200, 0],
        parameters: {
          operation: 'read',
          fileSelector: '/tmp/alan-personal-input/batch.json',
          options: {},
        },
      },
      {
        id: 'extract',
        name: 'Extract observation batch',
        type: 'n8n-nodes-base.extractFromFile',
        typeVersion: 1.2,
        position: [400, 0],
        parameters: {
          operation: 'fromJson',
          binaryPropertyName: 'data',
          destinationKey: 'batch',
          options: {},
        },
      },
      {
        id: 'write',
        name: 'Stage observations',
        type: 'n8n-nodes-base.postgres',
        typeVersion: 2.6,
        position: [600, 0],
        parameters: {
          operation: 'executeQuery',
          query: 'SELECT * FROM warehouse.stage_observations($1::jsonb)',
          options: {
            queryBatching: 'single',
            queryReplacement: '={{ [JSON.stringify($json.batch)] }}',
          },
        },
      },
    ],
    connections: {
      'Manual start': { main: [[{ node: 'Read private snapshot', type: 'main', index: 0 }]] },
      'Read private snapshot': {
        main: [[{ node: 'Extract observation batch', type: 'main', index: 0 }]],
      },
      'Extract observation batch': {
        main: [[{ node: 'Stage observations', type: 'main', index: 0 }]],
      },
    },
    settings: base.settings,
  };
}

if (import.meta.main)
  process.stdout.write(JSON.stringify(await observationsWorkflow(), null, 2) + '\n');
