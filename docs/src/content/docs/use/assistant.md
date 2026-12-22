---
title: Your assistant
description: Choose your assistant's name and understand conversation, memory and subscription usage.
---

Change the assistant's name in **Settings > General > Assistant**. This fork defaults to Alan. Nod is the underlying application. The saved name applies to conversation, task and scheduled-work prompts, onboarding suggestions and message presentation. Changing it does not grant permission to act or change your connected accounts.

Replies favour concise conversation. Ask for detailed analysis when you need it. Messaging channels prefer text; files remain available when requested or useful for the result. Progress messages should carry useful information about substantial work.

## Model requests

A straightforward conversation aims to use one model execution. An optional reaction and a complete reply can finish in that same execution. An early contextual iMessage reaction can also replace a task-start acknowledgement when a written message adds nothing. The reaction and task start can be selected in the same execution, with text retained as a fallback if the reaction cannot be delivered. A reaction made alongside other work can still require tool continuations. Tool discovery, research, task execution, safety checks, compaction and background work can also require additional requests. One conversation is not necessarily one provider request.

Ordinary chat prepares relevant memory locally. Task work retains model-assisted memory selection. The assistant can still search memory and history when local matches are insufficient; memory learning and maintenance remain enabled. Maintenance processes new eligible messages rather than treating every conversation as a reason to rewrite memory. Subscription exhaustion does not advance the reflection cursor or consume malformed-response retries. Procedure learning retains a deferred job for eligible completed work.

Subscription connections do not send active cache-warming requests. Small-context sessions also avoid active warming. Passive provider caching still applies when the provider supports it. The existing conversation coordinator can use a lighter supported reasoning effort, while task work retains its selected effort. An explicit work-model choice remains authoritative. No separate model request classifies reaction choice or reasoning effort. Supported effort levels come from the model connection; automatic reasoning behaviour within a provider remains provider-specific.

## When a ChatGPT subscription limit is reached

Alan explains the limit locally, without asking a model to rewrite the error. The app does not switch to a paid backup or another model to bypass the limit. It does not guess a reset time.

The connection records exhaustion across restarts. A durable lease permits one recovery probe at a time; another worker waits rather than probing concurrently. New requests wait behind a growing internal backoff, starting at 30 minutes. That backoff is a time to check availability again, not a claim about the provider's reset time. Safe work without committed replies, outside actions or approvals can remain queued. Work with an uncertain action keeps its recovery safeguards and requires checking the outcome before continuing.

Monitoring objectives and checkpoints remain saved. Eligible checks wait until the backoff ends, subject to their existing deadlines and permission limits. Repeated notices for the same condition are suppressed until a successful subscription response shows capacity is available again. Stop, cancellation, spending limits and expiry still apply.

## Understand the measurements

The internal `model_usage` ledger separates dispatch records from completed usage records. Dispatch records have `dispatchedRequests: 1`, no price and an operation of `request_dispatched` or `cache_warm_dispatched`. For HTTP model transports, they are recorded at the fetch boundary, including requests that later fail or are cancelled. Do not count those rows again as completed model responses or add them to estimated costs. Native SDK transports require separate transport-level validation before claiming complete wire-request accounting.

Evaluation traces expose `modelDispatches` when dispatch records are available. Historical traces without these records remain unknown rather than being reconstructed from completed calls. Provider-returned token and cache counts are distinct from local dispatch counts. API-equivalent subscription estimates are informational, not money charged or a measure of remaining subscription allowance. A cancelled request with no usage response is not evidence that the provider consumed no allowance.
