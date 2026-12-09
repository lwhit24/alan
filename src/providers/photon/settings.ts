import { isIP } from 'node:net';
import { z } from 'zod';
import { ChannelSetupFailure, type ChannelSetupVerifier } from '../../ports/channel-settings.ts';
import { photonConfiguration, photonEnvironment } from './config.ts';
import { createPhotonClient, type PhotonClientOptions } from './client.ts';

export function createPhotonSetupVerifier(
  fallback: ChannelSetupVerifier,
  options: PhotonClientOptions = {},
): ChannelSetupVerifier {
  return {
    async verify(provider, input) {
      if (provider !== 'imessage') return fallback.verify(provider, input);
      const parsed = photonConfiguration
        .safeExtend({ webhookUrl: z.url().max(2048).optional() })
        .safeParse(input);
      if (!parsed.success) throw new ChannelSetupFailure('invalid_input');
      const { webhookUrl, ...config } = parsed.data;
      if (webhookUrl) {
        const url = new URL(webhookUrl);
        if (
          url.protocol !== 'https:' ||
          url.username ||
          url.password ||
          url.search ||
          url.hash ||
          url.pathname !== '/api/webhooks/imessage' ||
          isIP(url.hostname.replace(/^\[|\]$/g, '')) ||
          !url.hostname.includes('.') ||
          /(^|\.)(localhost|local|internal|test|invalid)$/.test(url.hostname)
        )
          throw new ChannelSetupFailure('invalid_input');
      }
      const client = createPhotonClient(config, options);
      try {
        await client.verify();
      } catch (cause) {
        throw new ChannelSetupFailure(
          'verification_failed',
          cause instanceof Error ? cause.message : 'Spectrum token verification failed.',
        );
      } finally {
        await client.close();
      }
      return {
        environment: photonEnvironment(config),
        summary: {
          provider: 'imessage',
          enabled: true,
          accountName: 'Spectrum Stable (shared)',
          accountHandle: config.phone,
          allowedHandles: config.ownerHandles,
          mode: 'webhook',
          webhookStatus: 'manual_setup',
          ...(webhookUrl ? { webhookUrl } : {}),
        },
      };
    },
    async register(provider, configuration) {
      if (provider !== 'imessage') await fallback.register?.(provider, configuration);
    },
    async unregister(provider, environment) {
      if (provider !== 'imessage') await fallback.unregister?.(provider, environment);
    },
  };
}
