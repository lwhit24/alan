import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const services = new Set([
  'gmail',
  'googlecalendar',
  'outlook',
  'googledrive',
  'googledocs',
  'googlesheets',
  'googlemaps',
  'youtube',
  'hostinger',
  'github',
  'cloudflare',
]);
const states = new Set(['not_configured', 'disconnected', 'connected']);
const kinds = new Set(['http', 'mcp', 'browser', 'cli']);

export function integrationInventory(connections) {
  if (!Array.isArray(connections) || connections.length > 10000)
    throw new Error('Expected a bounded /api/apps array.');
  const accounts = [];
  let otherConnections = 0;
  for (const connection of connections) {
    if (!connection || typeof connection !== 'object' || !states.has(connection.status))
      throw new Error('Invalid connection status in /api/apps response.');
    const service = services.has(connection.slug)
      ? connection.slug
      : /^mcp-[a-f0-9]{24}$/.test(connection.slug)
        ? 'manual_mcp'
        : undefined;
    if (!service) {
      otherConnections++;
      continue;
    }
    const access = Array.isArray(connection.accessPaths)
      ? [
          ...new Set(
            connection.accessPaths.map((path) => path?.kind).filter((kind) => kinds.has(kind)),
          ),
        ].sort()
      : [];
    accounts.push({
      service,
      ordinal: accounts.filter((account) => account.service === service).length + 1,
      reportedStatus: connection.status,
      reconnectRequired: connection.reconnectRequired === true,
      disconnectPending: connection.disconnectPending === true,
      access,
      identityVerified: false,
      retrievalVerified: false,
      imessageVerified: false,
    });
  }
  return { version: 1, evidence: 'configuration_only', otherConnections, accounts };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const input = readFileSync(0);
    if (input.length > 4 * 1024 * 1024) throw new Error('Input exceeds 4 MiB.');
    let connections;
    try {
      connections = JSON.parse(input.toString('utf8'));
    } catch {
      throw new Error('Input is not valid JSON.');
    }
    process.stdout.write(JSON.stringify(integrationInventory(connections), null, 2) + '\n');
  } catch (error) {
    process.stderr.write(error.message + '\n');
    process.exitCode = 1;
  }
}
