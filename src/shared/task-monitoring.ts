import { z } from 'zod';

export const monitoringResultInput = z
  .object({
    source: z.string().trim().min(1).max(2000),
    event: z.string().trim().min(1).max(256),
    kind: z.string().trim().min(1).max(100),
    revision: z.string().trim().min(1).max(256).default('original'),
  })
  .strict();

export type MonitoringResult = z.input<typeof monitoringResultInput>;
