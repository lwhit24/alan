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

export const monitoringLimits = z
  .object({
    cyclesWeek: z.number().int().min(1).max(128).default(32),
    cyclesDay: z.number().int().min(1).max(32).default(8),
    cyclesHour: z.number().int().min(1).max(12).default(4),
    requestsCycle: z.number().int().min(1).max(64).default(8),
    requestsWeek: z.number().int().min(1).max(512).default(128),
    cycleMs: z.number().int().min(1000).max(1_800_000).default(300_000),
    tokensCycle: z.number().int().min(1).max(4_000_000).default(250_000),
    tokensWeek: z.number().int().min(1).max(4_000_000).default(1_000_000),
    readsDay: z.number().int().min(1).max(480).default(96),
    readsWeek: z.number().int().min(1).max(2688).default(672),
    sourceIntervalMs: z.number().int().min(60_000).max(86_400_000).default(900_000),
    modelIntervalMs: z.number().int().min(60_000).max(86_400_000).default(60_000),
    urgentModelIntervalMs: z.number().int().min(60_000).max(86_400_000).default(300_000),
    urgentCycles: z.number().int().min(1).max(48).default(12),
    urgentReadsDay: z.number().int().min(1).max(480).default(240),
    urgentSourceIntervalMs: z.number().int().min(60_000).max(86_400_000).default(60_000),
    urgentWindowMs: z.number().int().min(60_000).max(86_400_000).default(21_600_000),
    apiUsd: z.number().finite().min(0).max(5).default(0),
  })
  .strict();

const limitOverrides = z
  .object(
    Object.fromEntries(
      Object.entries(monitoringLimits.shape).map(([key, value]) => [
        key,
        value.removeDefault().optional(),
      ]),
    ) as { [K in keyof typeof monitoringLimits.shape]: z.ZodOptional<z.ZodNumber> },
  )
  .strict();

export const monitoringInput = z
  .object({
    renewal: z.enum(['finite', 'ongoing']),
    until: z.iso.datetime({ offset: true }).nullable().optional(),
    profile: z.enum(['standard', 'research']).default('standard'),
    sources: z.array(z.string().trim().min(1).max(2000)).max(20).default([]),
    limits: limitOverrides.optional(),
    urgentUntil: z.iso.datetime({ offset: true }).nullable().optional(),
  })
  .strict();

export const monitoringPatchInput = z
  .object({
    renewal: monitoringInput.shape.renewal.optional(),
    until: monitoringInput.shape.until,
    profile: monitoringInput.shape.profile.removeDefault().optional(),
    sources: monitoringInput.shape.sources.removeDefault().optional(),
    limits: monitoringInput.shape.limits,
    urgentUntil: monitoringInput.shape.urgentUntil,
  })
  .strict();
