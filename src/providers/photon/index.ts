import { isMessageReaction } from '../../shared/emoji.ts';
import { channelTiming } from '../../ports/failure-log.ts';
import { createHash, createHmac, randomUUID, timingSafeEqual } from 'node:crypto';
import { iMessageAdapter, iMessageFormatConverter } from '@photon-ai/chat-adapter-imessage';
import {
  NotFoundError,
  type Message,
  type SettableMessageReaction,
} from '@photon-ai/advanced-imessage';
import { logRepeatedFailure } from '../../ports/failure-log.ts';
import { splitChannelText } from '../../shared/text.ts';
import { z } from 'zod';
import {
  MessagingAttachmentError,
  MessagingConnectionError,
  MessagingIdentityError,
  type InboundMessage,
  type MessagingTransport,
} from '../../ports/messaging.ts';
import { createPhotonClient, photonCall, type PhotonClientOptions } from './client.ts';
import { photonAccount, photonHandle, readPhotonConfiguration } from './config.ts';

const nativeId = z
  .string()
  .min(1)
  .max(512)
  .regex(/^[A-Za-z0-9_.:;@/+%=-]+$/);
const webhookPlatform = z.enum(['iMessage', 'imessage']).transform(() => 'iMessage' as const);
const space = z.object({
  id: z.string().min(1).max(512),
  platform: webhookPlatform.optional(),
  type: z.literal('dm').optional(),
  phone: z.string().max(254).optional(),
});
const envelope = z.object({
  event: z.literal('messages'),
  space: space.optional(),
  message: z.object({
    id: nativeId,
    platform: webhookPlatform.optional(),
    direction: z.literal('inbound').optional(),
    sender: z.object({ id: photonHandle, platform: webhookPlatform.optional() }),
    timestamp: z.string().max(100).optional(),
    content: z.unknown(),
    space: space.partial({ id: true }).optional(),
  }),
});
type Rejection =
  | 'envelope'
  | 'event'
  | 'message_id'
  | 'direction'
  | 'platform'
  | 'sender'
  | 'owner'
  | 'space'
  | 'line'
  | 'direct_message'
  | 'timestamp'
  | 'content'
  | 'empty_content'
  | 'signature'
  | 'json'
  | 'native_lookup'
  | 'native_not_found'
  | 'native_message_id'
  | 'native_flags'
  | 'native_chat'
  | 'native_sender'
  | 'native_line';
function rejected(stage: Rejection): undefined {
  logRepeatedFailure('photon_inbound_rejected', stage, { code: stage });
  return undefined;
}
function dmPeer(guid: string) {
  const match = /^(?:iMessage|any);-;(.+)$/.exec(guid);
  return match ? photonHandle.safeParse(match[1]).data : undefined;
}
const file = z.object({
  type: z.enum(['attachment', 'voice']),
  id: nativeId.optional(),
  name: z.string().min(1).max(255).optional(),
  mimeType: z
    .string()
    .min(1)
    .max(200)
    .regex(/^[a-zA-Z0-9.+-]+\/[a-zA-Z0-9.+-]+$/),
  size: z.number().int().nonnegative().optional(),
});
const reactions: Record<string, SettableMessageReaction['kind']> = {
  '❤️': 'love',
  '❤': 'love',
  '👍': 'like',
  '👎': 'dislike',
  '😂': 'laugh',
  '‼️': 'emphasize',
  '‼': 'emphasize',
  '❓': 'question',
};
const limit = 50 * 1024 * 1024;
const logger = {
  debug() {},
  info() {},
  warn() {},
  error() {},
  child() {
    return logger;
  },
};

export function createPhotonTransport(
  environment: Record<string, string | undefined>,
  options: PhotonClientOptions = {},
): MessagingTransport {
  const parsed = readPhotonConfiguration(environment);
  const enabled = environment.IMESSAGE_ENABLED === 'true';
  if (!enabled || !parsed.success)
    return {
      channels: [
        {
          id: 'imessage',
          status: enabled ? 'setup_required' : 'disabled',
          missing: enabled
            ? ['Spectrum project credentials, webhook secret, shared line and owner handles']
            : [],
          allowedSenderIds: [],
        },
      ],
      receive: async () => ({ status: 404, body: {} }),
      post: async () => {
        throw new Error('iMessage is not configured.');
      },
      close: async () => {},
    };
  const config = parsed.data;
  const accountId = photonAccount(config);
  const connection = createPhotonClient(config, options);
  const adapter = new iMessageAdapter({
    projectId: config.projectId,
    projectSecret: config.projectSecret,
    webhookSecret: config.webhookSecret,
    logger,
  });
  const formatter = new iMessageFormatConverter();
  const verified = new WeakMap<InboundMessage, Promise<Message>>();
  let closed = false;
  function chat(threadId: string) {
    const value = adapter.decodeThreadId(threadId);
    if (value.phone !== config.phone || !value.chatGuid.startsWith('iMessage;-;'))
      throw new Error('The iMessage conversation is outside this channel.');
    const peer = photonHandle.safeParse(value.chatGuid.slice('iMessage;-;'.length));
    if (!peer.success || !config.ownerHandles.includes(peer.data))
      throw new Error('The iMessage peer is not an authorised owner.');
    return { guid: `any;-;${peer.data}`, peer: peer.data };
  }
  function active(input: { channelId: string; accountId: string; threadId: string }) {
    if (closed || input.channelId !== 'imessage' || input.accountId !== accountId)
      throw new Error('The iMessage channel configuration changed.');
    return chat(input.threadId);
  }
  function assertOwned(message: Message, peer: string, id: string, inbound = false) {
    const stage: Rejection | undefined =
      message.guid !== id
        ? 'native_message_id'
        : message.isAutoReply ||
            message.isSystemMessage ||
            message.isServiceMessage ||
            Boolean(message.dateRetracted)
          ? 'native_flags'
          : !message.chatGuids.some(
                (value) =>
                  dmPeer(value) === peer &&
                  (value.startsWith('iMessage;-;') || message.sender?.service === 'iMessage'),
              )
            ? 'native_chat'
            : inbound &&
                (message.isFromMe ||
                  message.sender?.service !== 'iMessage' ||
                  photonHandle.safeParse(message.sender?.address).data !== peer)
              ? 'native_sender'
              : message.destinationCallerId &&
                  ![config.phone, 'shared'].includes(message.destinationCallerId)
                ? 'native_line'
                : undefined;
    if (stage) {
      rejected(stage);
      throw new MessagingIdentityError('Spectrum message ownership could not be verified.');
    }
    return message;
  }
  async function owned(message: InboundMessage) {
    const target = active(message);
    let pending = verified.get(message);
    if (!pending) {
      pending = photonCall('message lookup', async () =>
        (async () => {
          try {
            return assertOwned(
              await (await connection.get()).messages.get(message.messageId),
              target.peer,
              message.messageId,
              true,
            );
          } catch (cause) {
            if (cause instanceof NotFoundError) {
              rejected('native_not_found');
              throw new MessagingIdentityError('Spectrum message is no longer available.');
            }
            if (!(cause instanceof MessagingIdentityError)) rejected('native_lookup');
            throw cause;
          }
        })(),
      );
      verified.set(message, pending);
    }
    return pending;
  }
  function restore(
    channelId: string,
    receipt: Record<string, unknown>,
  ): InboundMessage | undefined {
    if (closed || channelId !== 'imessage') return;
    const result = envelope.safeParse(receipt);
    if (!result.success) {
      const issue = result.error.issues[0]?.path;
      const field = issue?.[0] === 'message' ? issue[1] : issue?.[0];
      const stages: Record<string, Rejection> = {
        event: 'event',
        id: 'message_id',
        direction: 'direction',
        platform: 'platform',
        sender: 'sender',
        space: 'space',
        timestamp: 'timestamp',
        content: 'content',
      };
      return rejected(typeof field === 'string' ? (stages[field] ?? 'envelope') : 'envelope');
    }
    const value = result.data;
    if (!config.ownerHandles.includes(value.message.sender.id)) return rejected('owner');
    const spaces = [value.message.space, value.space].filter((item) => item !== undefined);
    const sourceSpace = spaces.find((item) => item.id !== undefined);
    if (!sourceSpace?.id) return rejected('space');
    const lines = spaces.flatMap((item) => (item.phone === undefined ? [] : [item.phone]));
    if (!lines.length || lines.some((line) => ![config.phone, 'shared'].includes(line)))
      return rejected('line');
    if (spaces.some((item) => item.id !== undefined && dmPeer(item.id) !== value.message.sender.id))
      return rejected('direct_message');
    const line = lines[0]!;
    const threadId = adapter.encodeThreadId({
      chatGuid: `iMessage;-;${value.message.sender.id}`,
      phone: config.phone,
    });
    const sentAt = value.message.timestamp
      ? new Date(value.message.timestamp)
      : new Date((options.now ?? Date.now)());
    if (
      !Number.isFinite(sentAt.getTime()) ||
      sentAt.getTime() > (options.now ?? Date.now)() + 300_000
    )
      return rejected('timestamp');
    const attachments: z.infer<typeof file>[] = [];
    let replyToMessageId: string | undefined;
    let nodes = 0;
    function content(input: unknown, depth = 0): Record<string, unknown> {
      if (depth > 4 || ++nodes > 32) throw new Error('Spectrum content nesting exceeds the limit.');
      const c = z.record(z.string(), z.unknown()).parse(input);
      if (c.type === 'text') return { type: 'text', text: z.string().max(100_000).parse(c.text) };
      if (c.type === 'richlink')
        return { type: 'richlink', url: z.string().max(2048).parse(c.url) };
      if (c.type === 'reply') {
        const target = z.object({ id: nativeId }).parse(c.target);
        if (replyToMessageId && replyToMessageId !== target.id)
          throw new Error('Spectrum reply targets conflict.');
        replyToMessageId = target.id;
        return { type: 'reply', target, content: content(c.content, depth + 1) };
      }
      if (c.type === 'group')
        return {
          type: 'group',
          items: z
            .array(z.object({ content: z.unknown() }))
            .max(10)
            .parse(c.items)
            .map((item) => ({ content: content(item.content, depth + 1) })),
        };
      if (c.type === 'attachment' || c.type === 'voice') {
        const attachment = file.parse(c);
        if (attachments.length >= 10)
          throw new MessagingConnectionError('Spectrum attachment count exceeds the limit.');
        if (attachment.type === 'voice' && !attachment.mimeType.startsWith('audio/'))
          throw new Error('Spectrum voice content is not audio.');
        attachments.push(attachment);
        return attachment;
      }
      return { type: 'text', text: '' };
    }
    try {
      const normal = content(value.message.content);
      const raw = {
        ...value.message,
        timestamp: sentAt.toISOString(),
        content: normal,
        space: { ...sourceSpace, phone: config.phone },
      };
      const text = adapter.parseMessage(raw).text;
      if (text.length > 100_000 || (!text.trim() && !attachments.length))
        return rejected('empty_content');
      const message: InboundMessage = {
        channelId: 'imessage',
        accountId,
        senderId: value.message.sender.id,
        messageId: value.message.id,
        threadId,
        text,
        sentAt,
        replyToMessageId,
        receipt: {
          event: 'messages',
          space: { ...sourceSpace, phone: line },
          message: { ...value.message, content: normal, timestamp: sentAt.toISOString() },
        },
      };
      message.attachments = attachments.map((attachment, index) => ({
        name: (
          attachment.name ?? (attachment.type === 'voice' ? 'voice-note' : 'attachment')
        ).replace(/[\\/]/g, '_'),
        mimeType: attachment.mimeType,
        size: attachment.size ?? 0,
        voice: attachment.type === 'voice',
        read: async (signal) =>
          photonCall('attachment download', async () => {
            const deadline = AbortSignal.any([
              ...(signal ? [signal] : []),
              AbortSignal.timeout(30_000),
            ]);
            deadline.throwIfAborted();
            const source = await owned(message);
            deadline.throwIfAborted();
            const files = source.content.attachments.filter((item) => !item.isHidden);
            const actual = attachment.id
              ? files.find((item) => item.guid === attachment.id)
              : files[index];
            if (
              !actual ||
              actual.isOutgoing ||
              actual.mimeType !== attachment.mimeType ||
              (attachment.size && actual.totalBytes !== attachment.size) ||
              (attachment.name && actual.fileName !== attachment.name)
            )
              throw new MessagingConnectionError(
                'Spectrum attachment ownership or metadata changed.',
              );
            if (actual.totalBytes > limit) throw new MessagingAttachmentError(limit);
            const downloadClient = await connection.get();
            deadline.throwIfAborted();
            const stream = downloadClient.attachments.downloadStream(actual.guid);
            const abort = () => {
              void stream.close();
            };
            deadline.addEventListener('abort', abort, { once: true });
            const bytes: Uint8Array[] = [];
            let size = 0;
            let header = false;
            try {
              for await (const frame of stream) {
                deadline.throwIfAborted();
                if (frame.type === 'header') {
                  if (
                    header ||
                    frame.info.guid !== actual.guid ||
                    frame.info.totalBytes !== actual.totalBytes
                  )
                    throw new MessagingConnectionError(
                      'Spectrum attachment stream metadata changed.',
                    );
                  header = true;
                } else if (frame.type === 'primaryChunk') {
                  if (!header)
                    throw new MessagingConnectionError('Spectrum attachment stream has no header.');
                  size += frame.data.length;
                  if (size > limit) throw new MessagingAttachmentError(limit);
                  bytes.push(frame.data);
                }
              }
              deadline.throwIfAborted();
              if (!header || !size || size !== actual.totalBytes)
                throw new MessagingConnectionError('Spectrum attachment stream was truncated.');
              return Buffer.concat(bytes);
            } finally {
              deadline.removeEventListener('abort', abort);
              await stream.close();
            }
          }),
      }));
      return message;
    } catch {
      return rejected('content');
    }
  }
  return {
    channels: [
      {
        id: 'imessage',
        status: 'configured',
        missing: [],
        accountId,
        allowedSenderIds: config.ownerHandles,
        supportsAttachments: true,
        persistentAcknowledgements: true,
      },
    ],
    restore,
    async receive(request) {
      const signatureStarted = performance.now();
      if (closed || request.channelId !== 'imessage' || request.method !== 'POST')
        return { status: 405, body: {} };
      if (request.body.length > 256 * 1024) return { status: 413, body: {} };
      const timestamp = request.headers['x-spectrum-timestamp'];
      const signature = request.headers['x-spectrum-signature'];
      if (
        typeof timestamp !== 'string' ||
        !/^\d{1,12}$/.test(timestamp) ||
        typeof signature !== 'string' ||
        !/^v0=[a-f0-9]{64}$/.test(signature) ||
        Math.abs((options.now ?? Date.now)() / 1000 - Number(timestamp)) > 300
      ) {
        rejected('signature');
        return { status: 401, body: {} };
      }
      const expected = `v0=${createHmac('sha256', config.webhookSecret).update(`v0:${timestamp}:`).update(request.body).digest('hex')}`;
      if (!timingSafeEqual(Buffer.from(signature), Buffer.from(expected))) {
        rejected('signature');
        return { status: 401, body: {} };
      }
      channelTiming('imessage', 'signature', performance.now() - signatureStarted);
      const event = request.headers['x-spectrum-event'];
      if (event && event !== 'messages') {
        rejected('event');
        return { status: 204, body: '' };
      }
      let value: unknown;
      try {
        value = JSON.parse(Buffer.from(request.body).toString('utf8'));
      } catch {
        rejected('json');
        return { status: 400, body: {} };
      }
      const message = restore('imessage', value as Record<string, unknown>);
      return { status: 200, body: {}, messages: message ? [message] : [] };
    },
    async validateInbound(message) {
      await owned(message);
    },
    async acknowledge(message, kind) {
      if (kind !== 'read') return;
      const target = active(message);
      await owned(message);
      await photonCall(
        'read',
        async () => {
          await (await connection.get()).chats.markRead(target.guid);
        },
        `${accountId}:${message.messageId}:read`,
      );
    },
    canDeliverLiteral({ text, literal }) {
      return formatter.fromMarkdown(text).includes(literal);
    },
    async post(input) {
      const target = active(input);
      const client = await connection.get();
      if (input.replyToMessageId)
        await photonCall('reply lookup', async () =>
          assertOwned(
            await client.messages.get(nativeId.parse(input.replyToMessageId)),
            target.peer,
            input.replyToMessageId!,
          ),
        );
      const parts = splitChannelText(formatter.fromMarkdown(input.text)).filter((part) =>
        part.trim(),
      );
      const ids: string[] = [];
      const deliveryKey = input.idempotencyKey ?? randomUUID();
      const send = async (
        kind: string,
        operation: (key: string, replyTo?: string) => Promise<Message>,
      ) => {
        await input.beforePart?.();
        active(input);
        const key = createHash('sha256')
          .update(JSON.stringify([accountId, deliveryKey, ids.length, kind]))
          .digest('hex');
        const sent = await photonCall(
          'send',
          () => operation(key, ids.length ? undefined : input.replyToMessageId),
          key,
        );
        if (!sent.guid) {
          console.error(
            JSON.stringify({
              event: 'photon_operation_failed',
              operation: 'send',
              stage: 'sdk_response',
              category: 'missing_message_id',
            }),
          );
          throw new Error('Spectrum did not confirm message acceptance.');
        }
        ids.push(nativeId.parse(sent.guid));
        await input.onPart?.(sent.guid);
        if (sent.sendErrorCode) {
          console.error(
            JSON.stringify({
              event: 'photon_operation_failed',
              operation: 'send',
              stage: 'delivery',
              category: 'send_error',
              nativeStatus:
                Number.isSafeInteger(sent.sendErrorCode) &&
                sent.sendErrorCode >= 0 &&
                sent.sendErrorCode <= 65535
                  ? sent.sendErrorCode
                  : undefined,
            }),
          );
          throw new Error(
            `Spectrum returned send error ${Number.isSafeInteger(sent.sendErrorCode) ? sent.sendErrorCode : 'unknown'}.`,
          );
        }
      };
      for (const part of parts)
        await send('text', (clientMessageId, replyTo) =>
          client.messages.sendText(target.guid, part, { clientMessageId, replyTo }),
        );
      for (const attachment of input.attachments ?? []) {
        active(input);
        if (attachment.size > limit) throw new MessagingAttachmentError(limit);
        const bytes = await attachment.read(AbortSignal.timeout(60_000));
        if (bytes.length > limit) throw new MessagingAttachmentError(limit);
        if (!bytes.length || (attachment.size && bytes.length !== attachment.size))
          throw new Error('The outgoing iMessage file is incomplete.');
        await input.beforePart?.();
        active(input);
        let timer: ReturnType<typeof setTimeout> | undefined;
        const timeout = new Promise<never>((_resolve, reject) => {
          timer = setTimeout(() => {
            void connection.interrupt(client).catch(() => {});
            reject(
              new Error(
                'Spectrum attachment upload timed out after 60 seconds; acceptance is uncertain.',
              ),
            );
          }, 60_000);
        });
        let uploaded: Awaited<ReturnType<typeof client.attachments.upload>>;
        try {
          uploaded = await Promise.race([
            photonCall(
              'attachment upload',
              () => client.attachments.upload({ data: bytes, fileName: attachment.name }),
              `${accountId}:${deliveryKey}:${ids.length}:upload`,
            ),
            timeout,
          ]);
        } finally {
          clearTimeout(timer);
        }
        await send('attachment', (clientMessageId, replyTo) =>
          client.messages.sendAttachment(target.guid, uploaded.attachment.guid, {
            clientMessageId,
            replyTo,
            isAudioMessage: attachment.voice,
          }),
        );
      }
      if (!ids.length) throw new Error('iMessage needs text or a file.');
      return { id: ids[0], ids };
    },
    async react(input) {
      const target = active(input);
      input.signal?.throwIfAborted();
      if (input.reaction !== null && !isMessageReaction(input.reaction)) return 'unsupported';
      const desired: SettableMessageReaction | undefined = input.reaction
        ? reactions[input.reaction]
          ? { kind: reactions[input.reaction] }
          : { kind: 'emoji', emoji: input.reaction }
        : undefined;
      const client = await connection.get();
      const message = await photonCall('reaction lookup', async () =>
        assertOwned(await client.messages.get(input.messageId), target.peer, input.messageId),
      );
      const own = message.appliedReactions
        .filter((item) => item.isFromMe)
        .map((item) => item.reaction);
      if (own.length > 8) throw new Error('Spectrum returned too many own reactions.');
      const same = (value: { kind: string; emoji?: string }) =>
        desired &&
        value.kind === desired.kind &&
        (value.kind !== 'emoji' || value.emoji === desired.emoji);
      for (const value of own) {
        if (same(value)) continue;
        if (
          !['love', 'like', 'dislike', 'laugh', 'emphasize', 'question', 'emoji'].includes(
            value.kind,
          ) ||
          (value.kind === 'emoji' && !isMessageReaction(value.emoji))
        )
          throw new Error('Spectrum returned an unsupported own reaction.');
        input.signal?.throwIfAborted();
        await photonCall(
          'reaction',
          () =>
            client.messages.setReaction(
              target.guid,
              input.messageId,
              value as SettableMessageReaction,
              false,
            ),
          `${accountId}:${input.messageId}:remove:${randomUUID()}`,
        );
      }
      if (desired && !own.some(same)) {
        input.signal?.throwIfAborted();
        await photonCall(
          'reaction',
          () => client.messages.setReaction(target.guid, input.messageId, desired, true),
          `${accountId}:${input.messageId}:set:${randomUUID()}`,
        );
      }
      return 'sent';
    },
    async close() {
      closed = true;
      await connection.close();
    },
  };
}
