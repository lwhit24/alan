import { createHash } from 'node:crypto';
import { z } from 'zod';

export const photonHandle = z
  .string()
  .trim()
  .max(254)
  .transform((value) => value.toLowerCase())
  .pipe(
    z
      .string()
      .regex(
        /^(?:\+[1-9]\d{6,14}|[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,})$/,
      ),
  );
export const photonConfiguration = z
  .object({
    projectId: z
      .string()
      .trim()
      .regex(/^[A-Za-z0-9_-]{1,256}$/),
    projectSecret: z
      .string()
      .min(8)
      .max(4096)
      .regex(/^[^\r\n]+$/),
    webhookSecret: z
      .string()
      .min(16)
      .max(4096)
      .regex(/^[^\r\n]+$/),
    phone: z.string().regex(/^\+[1-9]\d{6,14}$/),
    ownerHandles: z.array(photonHandle).min(1).max(8),
  })
  .strict()
  .superRefine((value, ctx) => {
    if (value.ownerHandles.includes(value.phone))
      ctx.addIssue({ code: 'custom', message: 'The sending line cannot also be an owner handle.' });
  });
export type PhotonConfiguration = z.infer<typeof photonConfiguration>;
export function photonAccount(config: Pick<PhotonConfiguration, 'projectId' | 'phone'>) {
  return createHash('sha256')
    .update(JSON.stringify([config.projectId, config.phone, 'spectrum-shared']))
    .digest('hex');
}
export function photonEnvironment(value: PhotonConfiguration) {
  return {
    IMESSAGE_ENABLED: 'true',
    IMESSAGE_PROJECT_ID: value.projectId,
    IMESSAGE_PROJECT_SECRET: value.projectSecret,
    IMESSAGE_WEBHOOK_SECRET: value.webhookSecret,
    IMESSAGE_PHONE: value.phone,
    IMESSAGE_OWNER_HANDLES: JSON.stringify(value.ownerHandles),
  };
}
export function readPhotonConfiguration(environment: Record<string, string | undefined>) {
  try {
    return photonConfiguration.safeParse({
      projectId: environment.IMESSAGE_PROJECT_ID,
      projectSecret: environment.IMESSAGE_PROJECT_SECRET,
      webhookSecret: environment.IMESSAGE_WEBHOOK_SECRET,
      phone: environment.IMESSAGE_PHONE,
      ownerHandles: JSON.parse(environment.IMESSAGE_OWNER_HANDLES ?? '[]'),
    });
  } catch {
    return photonConfiguration.safeParse({});
  }
}
