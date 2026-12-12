import {
  ErrorCode,
  createClient,
  type AdvancedIMessage,
  type ClientOptions,
} from '@photon-ai/advanced-imessage';
import { z } from 'zod';
import { performance } from 'node:perf_hooks';
import { AsyncLocalStorage } from 'node:async_hooks';
import { createHash } from 'node:crypto';
import {
  MessagingAttachmentError,
  MessagingConnectionError,
  MessagingIdentityError,
} from '../../ports/messaging.ts';
import type { PhotonConfiguration } from './config.ts';

export type PhotonNativeClient = {
  messages: Pick<
    AdvancedIMessage['messages'],
    'get' | 'sendText' | 'sendAttachment' | 'setReaction'
  >;
  chats: Pick<AdvancedIMessage['chats'], 'markRead'>;
  attachments: Pick<AdvancedIMessage['attachments'], 'upload' | 'downloadStream'>;
  close(): Promise<void>;
};
export type PhotonClientOptions = {
  fetch?: typeof fetch;
  createClient?: (input: ClientOptions) => PhotonNativeClient;
  now?: () => number;
};
const tokens = z.object({
  succeed: z.literal(true),
  data: z.object({
    type: z.literal('shared'),
    token: z.string().min(1).max(16_384),
    expiresIn: z
      .number()
      .positive()
      .max(7 * 86400),
  }),
});
const mutation = new AsyncLocalStorage<string>();
export function photonMutation<T>(key: string, call: () => Promise<T>): Promise<T> {
  return mutation.run(key, call);
}
const operations = new Set([
  'message lookup',
  'reply lookup',
  'reaction lookup',
  'acknowledgement',
  'read',
  'tapback',
  'send',
  'reaction',
  'attachment upload',
  'attachment download',
  'token exchange',
]);
export async function photonCall<T>(
  operation: string,
  call: () => Promise<T>,
  key?: string,
): Promise<T> {
  const started = performance.now();
  let outcome = 'success';
  try {
    return await (key ? photonMutation(key, call) : call());
  } catch (cause) {
    outcome = 'failure';
    const error = cause && typeof cause === 'object' ? (cause as Record<string, unknown>) : {};
    const code =
      typeof error.code === 'string' &&
      [
        ...Object.values(ErrorCode),
        'token_http',
        'token_transport',
        'token_response',
        'UNAVAILABLE',
        'UNAUTHENTICATED',
        'PERMISSION_DENIED',
        'RESOURCE_EXHAUSTED',
        'DEADLINE_EXCEEDED',
        'NOT_FOUND',
      ].includes(error.code as ErrorCode)
        ? error.code
        : 'unknown';
    const grpcCode =
      Number.isInteger(error.grpcCode) &&
      Number(error.grpcCode) >= 0 &&
      Number(error.grpcCode) <= 16
        ? error.grpcCode
        : undefined;
    const context =
      error.context && typeof error.context === 'object'
        ? (error.context as Record<string, unknown>)
        : {};
    console.error(
      JSON.stringify({
        event: 'photon_operation_failed',
        operation: operations.has(operation) ? operation : 'unknown',
        stage:
          cause instanceof MessagingIdentityError
            ? 'ownership'
            : operation === 'token exchange'
              ? 'token'
              : code === 'invalidArgument' && context.field === 'chat' && !error.cause
                ? 'sdk_validation'
                : [4, 14].includes(Number(grpcCode))
                  ? 'transport'
                  : error.cause && typeof error.cause === 'object' && 'code' in error.cause
                    ? 'rpc'
                    : error.cause
                      ? 'sdk_response'
                      : 'sdk',
        category: code,
        grpcCode,
        httpStatus:
          typeof error.status === 'number' &&
          Number.isInteger(error.status) &&
          error.status >= 100 &&
          error.status <= 599
            ? error.status
            : undefined,
        field: context.field === 'chat' ? 'chat' : undefined,
      }),
    );
    if (
      cause instanceof MessagingAttachmentError ||
      cause instanceof MessagingIdentityError ||
      cause instanceof MessagingConnectionError
    )
      throw cause;
    throw new MessagingConnectionError(
      `Spectrum ${operations.has(operation) ? operation : 'operation'} failed (${code}).`,
    );
  } finally {
    console.info(
      JSON.stringify({
        event: 'photon_operation_timing',
        operation: operations.has(operation) ? operation : 'unknown',
        outcome,
        durationMs: Math.min(120_000, Math.max(0, Math.round(performance.now() - started))),
      }),
    );
  }
}
export function createPhotonClient(config: PhotonConfiguration, options: PhotonClientOptions = {}) {
  const request = options.fetch ?? fetch;
  const now = options.now ?? Date.now;
  let saved: { token: string; expires: number; refreshAt: number } | undefined;
  let refreshing: Promise<string> | undefined;
  let client: PhotonNativeClient | undefined;
  let closed = false;
  async function token() {
    if (closed) throw new MessagingConnectionError('Spectrum connection is closed.');
    if (saved && now() < saved.refreshAt && saved.expires - now() > 1000) return saved.token;
    refreshing ??= photonCall('token exchange', async () => {
      let response: Response;
      try {
        response = await request(
          `https://spectrum.photon.codes/projects/${encodeURIComponent(config.projectId)}/imessage/tokens`,
          {
            method: 'POST',
            redirect: 'error',
            signal: AbortSignal.timeout(15_000),
            headers: {
              authorization: `Basic ${Buffer.from(`${config.projectId}:${config.projectSecret}`).toString('base64')}`,
            },
          },
        );
      } catch {
        throw Object.assign(
          new MessagingConnectionError(
            'Spectrum token exchange could not reach the service within 15 seconds.',
          ),
          { code: 'token_transport' },
        );
      }
      if (!response.ok) {
        await response.body?.cancel();
        throw Object.assign(
          new MessagingConnectionError(
            `Spectrum token exchange failed with HTTP ${response.status}.`,
          ),
          { code: 'token_http', status: response.status },
        );
      }
      const reader = response.body?.getReader();
      if (!reader) throw new MessagingConnectionError('Spectrum token exchange returned no body.');
      const chunks: Uint8Array[] = [];
      let size = 0;
      try {
        while (true) {
          const next = await reader.read();
          if (next.done) break;
          size += next.value.length;
          if (size > 64 * 1024)
            throw new MessagingConnectionError('Spectrum token response is too large.');
          chunks.push(next.value);
        }
      } finally {
        await reader.cancel().catch(() => {});
      }
      let parsed: z.infer<typeof tokens>;
      try {
        parsed = tokens.parse(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch {
        throw new MessagingConnectionError(
          'Spectrum token exchange did not return a valid shared-line token.',
        );
      }
      if (closed) throw new MessagingConnectionError('Spectrum connection is closed.');
      saved = {
        token: parsed.data.token,
        expires: now() + parsed.data.expiresIn * 1000,
        refreshAt: now() + parsed.data.expiresIn * 800,
      };
      return saved.token;
    }).finally(() => {
      refreshing = undefined;
    });
    return refreshing;
  }
  return {
    verify: token,
    async get() {
      await token();
      if (closed) throw new MessagingConnectionError('Spectrum connection is closed.');
      client ??= (options.createClient ?? createClient)({
        address: 'imessage.spectrum.photon.codes:443',
        tls: true,
        token,
        timeout: 5000,
        retry: false,
        autoIdempotency: true,
        mutationKey: (method: string) => {
          const key = mutation.getStore();
          if (!key) throw new MessagingConnectionError('Spectrum mutation identity is missing.');
          return createHash('sha256')
            .update(JSON.stringify([key, method]))
            .digest('hex');
        },
      });
      return client;
    },
    async interrupt(target: PhotonNativeClient) {
      if (client === target) client = undefined;
      await target.close();
    },
    async close() {
      closed = true;
      saved = undefined;
      await client?.close();
    },
  };
}
