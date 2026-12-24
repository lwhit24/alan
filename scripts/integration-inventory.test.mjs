import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { integrationInventory } from './integration-inventory.mjs';

test('inventory excludes private fields and does not promote connected status into validation', () => {
  const privateValue = 'private-owner@example.invalid/secret-destination';
  const input = ['outlook', 'outlook', 'mcp-' + 'a'.repeat(24), privateValue].map((slug) => ({
    slug,
    status: 'connected',
    accountEmail: privateValue,
    accountName: privateValue,
    connectionId: privateValue,
    description: privateValue,
    accessPaths: [
      { kind: 'mcp', endpoint: privateValue, id: privateValue },
      { kind: privateValue },
    ],
    checkedAt: privateValue,
  }));
  const result = integrationInventory(input);
  assert.equal(JSON.stringify(result).includes(privateValue), false);
  assert.equal(result.otherConnections, 1);
  assert.deepEqual(
    result.accounts.map((account) => account.ordinal),
    [1, 2, 1],
  );
  assert.equal(result.accounts[2].service, 'manual_mcp');
  assert.ok(
    result.accounts.every(
      (account) =>
        !account.retrievalVerified && !account.identityVerified && !account.imessageVerified,
    ),
  );
  assert.deepEqual(result.accounts[0].access, ['mcp']);
});

test('malformed input cannot echo private parser context into diagnostics', () => {
  const privateValue = 'private-owner@example.invalid';
  for (const input of ['{"' + privateValue, JSON.stringify([{ status: privateValue }])]) {
    const result = spawnSync(process.execPath, ['scripts/integration-inventory.mjs'], {
      input,
      encoding: 'utf8',
    });
    assert.equal(result.status, 1);
    assert.equal(result.stdout, '');
    assert.equal(result.stderr.includes(privateValue), false);
  }
});
