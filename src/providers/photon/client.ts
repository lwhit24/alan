import {
  ErrorCode,
  createClient,
  type AdvancedIMessage,
  type ClientOptions,
} from '@photon-ai/advanced-imessage';
import { z } from 'zod';
import { MessagingConnectionError, MessagingIdentityError } from '../../ports/messaging.ts';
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
export async function photonCall<T>(operation: string, call: () => Promise<T>): Promise<T> {
  try {
    return await call();
  } catch (cause) {
    if (cause instanceof MessagingIdentityError || cause instanceof MessagingConnectionError)
      throw cause;
    const code = cause && typeof cause === 'object' && 'code' in cause ? cause.code : undefined;
    const detail =
      (typeof code === 'string' &&
        [
          ...Object.values(ErrorCode),
          'UNAVAILABLE',
          'UNAUTHENTICATED',
          'PERMISSION_DENIED',
          'RESOURCE_EXHAUSTED',
          'DEADLINE_EXCEEDED',
          'NOT_FOUND',
        ].includes(code)) ||
      (typeof code === 'number' && Number.isSafeInteger(code))
        ? ` (${code})`
        : '';
    throw new MessagingConnectionError(`Spectrum ${operation} failed${detail}.`);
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
    refreshing ??= (async () => {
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
        throw new MessagingConnectionError(
          'Spectrum token exchange could not reach the service within 15 seconds.',
        );
      }
      if (!response.ok) {
        await response.body?.cancel();
        throw new MessagingConnectionError(
          `Spectrum token exchange failed with HTTP ${response.status}.`,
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
    })().finally(() => {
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
        autoIdempotency: false,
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
