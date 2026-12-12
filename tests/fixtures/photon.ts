import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
export async function photonFixture(
  createNative?: (
    input: import('@photon-ai/advanced-imessage').ClientOptions,
  ) => import('../../src/providers/photon/client.ts').PhotonNativeClient,
) {
  const { createPhotonTransport } = await import('../../src/providers/photon/index.ts');
  const { photonEnvironment } = await import('../../src/providers/photon/config.ts');
  const { TypedEventStream } = await import('@photon-ai/advanced-imessage');
  const config = {
    projectId: 'synthetic-spectrum-project',
    projectSecret: 'synthetic-project-secret',
    webhookSecret: 'synthetic-spectrum-signature-secret',
    phone: '+447700900001',
    ownerHandles: ['+447700900002', 'owner@example.invalid'],
  };
  let now = Date.parse('2037-01-01T12:00:00Z');
  const calls: { kind: string; args: unknown[] }[] = [];
  let tokenRequests = 0;
  let declared = 4;
  let data: Uint8Array = new Uint8Array([1, 2, 3, 4]);
  let foreign = false;
  let nativeOverrides: Partial<import('@photon-ai/advanced-imessage').Message> = {};
  let breakSend = false;
  let options: import('@photon-ai/advanced-imessage').ClientOptions | undefined;
  const chat = `iMessage;-;${config.ownerHandles[0]}`;
  const attachment = () => ({
    guid: 'synthetic-file',
    fileName: 'image.png',
    mimeType: 'image/png',
    totalBytes: declared,
    isHidden: false,
    isOutgoing: false,
  });
  const native = (id: string) =>
    ({
      guid: id,
      sendErrorCode: 0,
      chatGuids: [foreign ? 'iMessage;-;+447700900099' : chat],
      sender: { address: config.ownerHandles[0], service: 'iMessage' },
      isFromMe: false,
      destinationCallerId: config.phone,
      content: { attachments: [attachment()] },
      appliedReactions: [{ isFromMe: true, reaction: { kind: 'like' } }],
      ...nativeOverrides,
      ...(foreign ? { chatGuids: ['iMessage;-;+447700900099'] } : {}),
    }) as unknown as import('@photon-ai/advanced-imessage').Message;
  const record = (kind: string, args: unknown[]) => {
    calls.push({ kind, args });
  };
  const client: import('../../src/providers/photon/client.ts').PhotonNativeClient = {
    messages: {
      get: async (id) => {
        record('get', [id]);
        return native(id);
      },
      sendText: async (...args) => {
        record('text', args);
        if (breakSend)
          throw Object.assign(new Error('synthetic private provider content must not escape'), {
            code: 'UNAVAILABLE',
          });
        return native(`sent-${calls.filter((call) => call.kind === 'text').length}`);
      },
      sendAttachment: async (...args) => {
        record('file', args);
        return native('sent-file');
      },
      setReaction: async (...args) => {
        record('reaction', args);
        return native('reaction-id');
      },
    },
    chats: {
      markRead: async (...args) => {
        record('read', args);
      },
    },
    attachments: {
      upload: async (...args) => {
        record('upload', args);
        return {
          attachment: attachment(),
        } as unknown as import('@photon-ai/advanced-imessage').UploadAttachmentResult;
      },
      downloadStream: (id) => {
        record('download', [id]);
        return new TypedEventStream(
          (async function* () {
            yield {
              type: 'header' as const,
              info: attachment() as import('@photon-ai/advanced-imessage').AttachmentInfo,
            };
            yield { type: 'primaryChunk' as const, data };
          })(),
        );
      },
    },
    close: async () => {
      record('close', []);
    },
  };
  const dependencies: import('../../src/providers/photon/client.ts').PhotonClientOptions = {
    now: () => now,
    fetch: async (url, init) => {
      tokenRequests++;
      assert.equal(
        url,
        `https://spectrum.photon.codes/projects/${config.projectId}/imessage/tokens`,
      );
      assert.equal(init?.redirect, 'error');
      assert.equal(
        new Headers(init?.headers).get('authorization'),
        `Basic ${Buffer.from(`${config.projectId}:${config.projectSecret}`).toString('base64')}`,
      );
      return Response.json({
        succeed: true,
        data: { type: 'shared', token: 'synthetic-rpc-token', expiresIn: 3600 },
      });
    },
    createClient: (input) => {
      options = input;
      return createNative?.(input) ?? client;
    },
  };
  const transport = createPhotonTransport(photonEnvironment(config), dependencies);
  const body = (content: unknown = { type: 'text', text: 'synthetic owner message' }) => ({
    event: 'messages',
    space: { id: chat, type: 'dm', phone: config.phone },
    message: {
      id: 'incoming-1',
      direction: 'inbound',
      sender: { id: config.ownerHandles[0] },
      timestamp: new Date(now).toISOString(),
      content,
    },
  });
  const spectrumBody = (content?: unknown) => ({
    event: 'messages',
    message: {
      ...body(content).message,
      platform: 'iMessage',
      sender: { id: config.ownerHandles[0], platform: 'iMessage' },
      space: {
        id: `any;-;${config.ownerHandles[0]}`,
        platform: 'iMessage',
        type: 'dm',
        phone: 'shared',
      },
    },
  });
  const stableBody = (content?: unknown) => {
    const value = spectrumBody(content);
    return {
      ...value,
      space: { ...value.message.space, platform: 'imessage' },
      message: {
        ...value.message,
        space: { ...value.message.space, platform: 'imessage' },
      },
    };
  };
  const request = (
    value: unknown = body(),
    timestamp = String(now / 1000),
    secret = config.webhookSecret,
  ) => {
    const raw = Buffer.from(JSON.stringify(value));
    return {
      channelId: 'imessage',
      method: 'POST',
      body: raw,
      query: {},
      headers: {
        'x-spectrum-timestamp': timestamp,
        'x-spectrum-signature': `v0=${createHmac('sha256', secret).update(`v0:${timestamp}:`).update(raw).digest('hex')}`,
      },
    };
  };
  const incoming = async (content?: unknown) =>
    (await transport.receive(request(body(content)))).messages![0];
  return {
    transport,
    config,
    calls,
    body,
    spectrumBody,
    stableBody,
    request,
    incoming,
    client,
    dependencies,
    environment: photonEnvironment(config),
    native,
    tokenRequests: () => tokenRequests,
    options: () => options,
    setNow: (value: number) => {
      now = value;
    },
    now: () => now,
    setNative: (value: Partial<import('@photon-ai/advanced-imessage').Message>) => {
      nativeOverrides = value;
    },
    setForeign: (value: boolean) => {
      foreign = value;
    },
    setBytes: (value: Uint8Array, size = value.length) => {
      data = value;
      declared = size;
    },
    failSend: () => {
      breakSend = true;
    },
  };
}
