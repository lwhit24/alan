---
title: Alan personal integrations
description: Milestone 6 integration acceptance, operational evidence, and remaining owner decisions.
---

Alan is an iMessage-first personal assistant. Milestone 6 connects useful personal information and establishes deterministic structured data ingestion. This is the persistent owner-requested milestone checklist. It does not declare integrations complete from connection status alone.

## Roadmap and boundaries

Milestones 1–5 established the platform, reliability, memory foundations, iMessage, and deployment infrastructure. Preserve those implementations and regressions.

Milestone 6 covers existing connection validation, authentication, personal data infrastructure, health, finances, location, travel, and reliable retrieval. Jarvis-style multimodal work, Alexa, wake words, smart home control, and additional interfaces are removed from the active roadmap.

Milestone 7 requires separate owner approval. Defer advanced memory evaluation, preference learning, proactive assistance, briefings, scheduling improvements, journey monitoring, financial and health insights, infrastructure alerts, Liverpool summaries, and model-efficiency optimisation. Establish source reliability first. Do not add proactive schedules during Milestone 6 validation.

The owner delegates repository development to agents, including pulls, development pushes, pull requests, and merges after required checks and review. `AGENTS.md` records this standing authorization. Branch protections remain enforced. Production deployments, release publication, paid services, credential changes, and sensitive production infrastructure changes still need separate explicit approval.

## Continuity evidence

### Current reconciliation

Main entering REST authentication preparation is `c94c8d90` (merged PR #27). PR #20 added isolated staging/roles, the n8n scaffold and internal query adapter; PR #21 validated actual disposable n8n execution; PR #22 validated synthetic logical database restoration and restored grants. PRs #23–26 added and delivered the approved offline infrastructure and recovery helpers. The owner has now confirmed the empty offline installation. REST ingestion and SQL access from Alan remain outstanding.

Fresh read-only [verification run 52726579415](https://github.com/lwhit24/alan/actions/runs/52726579415) reports production healthy at `2a882720` at 10:02 UTC on 30 December 2026, image-identity contract 2 and successful private-network logout. A workflow's requested revision is not evidence that the revision is deployed. Personal infrastructure is not certified as installed by an application health report.

Real-account acceptance remains owner-observed Lunch Flow MCP transaction/pending-status retrieval and authenticated Alan web access. Other integrations, REST ingestion, SQL answers and iMessage equivalence remain unvalidated. Codex's own connected tools and GitHub authentication are separate from accounts inside Alan.

The owner supplied the checksum-verified VPS audit and Hostinger backup screenshots on 29 December 2026. The audit shows sufficient headroom for the proposed resource limits, no existing n8n image, Docker on the root filesystem and all five existing named volumes there. The panel shows weekly backups enabled, with restore points dated 25 and 18 December. This supports the accepted whole-VPS backup coverage; it is not a performed restoration test. New personal volumes will be covered by subsequent backups, not retroactively by the existing restore point.

The owner accepts initial whole-VPS recovery to the latest weekly backup with possible loss of newer changes. Do not require a second backup destination to complete Milestone 6; more frequent independent backups are a later improvement. The owner subsequently approved the bounded empty offline installation; that approval does not authorise arbitrary recovery, provider access or data ingestion.

Merged PR #23 (`702ed72c`) added the offline Compose candidate, bounded read-only capacity collector, transactional batch staging and final-reply communication rule. The bounded root-console installer adds expected-state checks, a private journal, scoped credential generation, container ownership fencing and stop-only rollback. See the [warehouse guide](/deploy/personal-data/). The owner-requested proposal and exact pinned commands remain outside the repository with review artifacts. REST transport/reconciliation, n8n batch wiring, SQL access and live acceptance remain outstanding; the later owner-run partial installation is recorded below.

The owner subsequently approved the empty offline installation from merged PR #24 (`b12ae207`), including new scoped credentials and stop-only rollback. The Hostinger console damaged the multiline paste; the owner cancelled it. The first read-only follow-up returned `state=absent` with no project container lines. This is no evidence of persisted installation progress, not confirmation of a completed installation. A checksum-verified single-line bootstrap preserves the original PR #24 payload and refuses existing or partial state. Installation success was not established by that delivery change. Do not reset state, remove volumes or rotate existing credentials to work around a delivery failure.

Merged PR #25 (`19e800bb`) delivered the checksum-verified one-line bootstrap without changing the approved PR #24 payload. The owner ran it, interrupted the silent process with Ctrl+C and received an existing-state refusal on retry. The pinned inspection returned `stage=starting`, complete files, three tracked/running/healthy containers, no failed stage and no automatic resume. The owner then ran the approved pinned stop command; it returned `ok=true`, `stage=stopped`, `credentials_retained=true` and `volumes_retained=true`. At that point it was a partial installation; schema/login completion and final application-preservation verification were unconfirmed.

Merged [PR #26](https://github.com/lwhit24/alan/pull/26) (`7c0355a2`) prepared one-time stopped-project recovery. [Disposable run 52727421730](https://github.com/lwhit24/alan/actions/runs/52727421730) passed all 14 checks, with no failures or skips, including actual n8n execution and recovery/retention/refusal protections. The owner explicitly approved that recovery and stop-only rollback, then returned its final JSON: `ok=true`, `stage=complete`, `services_healthy=true`, `credentials_retained=true`, `application_preserved=true`, `real_data_ingested=false`. The empty offline installation, warehouse schema and scoped logins are now confirmed by that pinned helper's report. Re-running installation or recovery remains unsupported.

The owner confirms that a Lunch Flow API destination is available under the current plan alongside MCP, and that the current public base URL is `https://www.lunchflow.app/api/v1`. Merged [PR #27](https://github.com/lwhit24/alan/pull/27) (`c94c8d90`) prepared private root-console key entry. After all 14 disposable checks and the aggregate security gate passed, the owner ran its pinned command and returned `ok=true`, `stage=credential_stored`, `provider=lunchflow`, `credential_used=false` and `application_preserved=true`. The REST key is stored privately on the VPS with a salted verifier; no key entered this Codex session. Do not repeat credential entry or replace the key. Its account permissions remain the destination's selected toggles; newly connected accounts are not assumed authorised.

The next prepared deliverable is one explicitly authorised `GET /accounts` from the existing VPS root-console workflow, using the stored key and confirmed HTTPS host. It verifies original source/journal/key bindings, records the attempt before the request, refuses redirects and replay, bounds network time and response size, and reports only account counts, identifier types and reported-total agreement. It neither stages provider data nor changes n8n networking. REST authentication has not yet been run or validated. Official documentation requests in this Cloud session returned HTTP 403; do not infer account billing or entitlement failure from public-document access errors. Provider transaction contracts, explicit observation/reconciliation storage, transactional n8n batch wiring, egress and restricted SQL access remain outstanding before real ingestion. Do not invent source revision timestamps or stable pending transaction IDs.

### Access paths and tooling blocker

The repeated shared-browser error is `the gaas-browser node_repl sandbox cannot be disabled`, before page access. Treat this as a tooling blocker. There is no evidence that another fresh chat resolves it; do not recommend that as a remedy without new evidence.

| Work                                            | Supported path and actual dependency                                                                                                                                        |
| ----------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Code, schema, n8n import/execution and recovery | Repository work and disposable Docker/PostgreSQL/n8n tests; browser control not required                                                                                    |
| Production health and bounded diagnostics       | Approved read-only operations workflows; browser control not required                                                                                                       |
| VPS capacity, reuse and Hostinger backup state  | Current dispatcher lacks these operations; owner VPS console and hosting backup page, or a separately reviewed bounded operations upgrade                                   |
| Account inventory and catalogue                 | Alan has authenticated `/api/apps` and `/api/apps/catalog` reads. This Codex session has no authorised Alan API session; do not extract its owner key or cookies            |
| Real connector retrieval                        | A supported, properly authenticated API/tool path can suffice. An account connected inside Alan is not automatically connected to Codex                                     |
| OAuth consent and interactive UI acceptance     | Supported interactive browser or owner action in their working browser; agent control remains blocked                                                                       |
| iMessage answer equivalence                     | Requires eligible Alan model/account access and an actual channel exchange; it is not inherently dependent on agent browser control. This session has no iMessage interface |

### Historical evidence

Reviewed `AGENTS.md`, architecture, contribution guidance, deployment procedures, and the activation and image-identity incident records. Remote `main` and the clean initial checkout both resolved to `2a882720417f7464040e61b6e149dd006315357f` on 24 December 2026. Created local branch `codex/milestone-six` from that revision; the remote milestone branch did not exist.

| Check                        | Evidence                                                                    | Result                                                                                                           |
| ---------------------------- | --------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| Last application deployment  | [Run 51394291960](https://github.com/lwhit24/alan/actions/runs/51394291960) | Successful deployment of `2a882720`                                                                              |
| Post-deployment verification | [Run 51469469516](https://github.com/lwhit24/alan/actions/runs/51469469516) | Report confirms `2a882720`, healthy, image-identity contract 2                                                   |
| Filtered diagnostics         | [Run 51469515715](https://github.com/lwhit24/alan/actions/runs/51469515715) | Successful; empty event counts and timings in ten-minute window                                                  |
| Usage counts                 | [Run 51469520140](https://github.com/lwhit24/alan/actions/runs/51469520140) | Zero dispatches and usage records in ten-minute window; latest recorded owner turn had three dispatches          |
| Supported dispatch access    | GitHub CLI, authenticated owner session                                     | A new read-only verify dispatch was accepted; no permission changes needed                                       |
| Fresh verification           | [Run 51663513143](https://github.com/lwhit24/alan/actions/runs/51663513143) | Successful at 20:43 UTC on 24 December; `2a882720` healthy, image-identity contract 2, private logout successful |

Empty diagnostic windows provide no latency or typical usage evidence. Existing operations use the pinned controller `4d1b0bd13d5a2dee2b9f2f0fab3b32ad26545992`. Keep production changes behind its separate approval gate.

Initial live validation was blocked by the Cloud network policy and a separate browser-control startup failure. The first network request was not approved. The owner subsequently applied a narrow grant for Alan's domain; the current access status is recorded under Phase A. GitHub connector reads can retrieve filtered operation reports without adding a log-download hostname. Do not weaken access controls or extract the owner access key to bypass the browser limitation.

## Evidence stages

Track configured, authenticated, actual retrieval, web validation, iMessage validation, and operational reliability separately. A successful tool listing does not establish successful data retrieval. Account identity needs private verification; anonymous report ordinals cannot establish Personal versus Joint ownership.

The following inventory is owner-reported as of 24 December 2026. All independently verified account, permission, freshness, and cost fields remain open. The 817-app catalogue count is also owner-reported.

| Existing integration | Safe account scope                                 | Reported evidence                                                                        | Independent acceptance                                                          |
| -------------------- | -------------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| Gmail                | One account                                        | Connected in Alan                                                                        | Pending                                                                         |
| Google Calendar      | One account                                        | Connected in Alan                                                                        | Pending                                                                         |
| Outlook              | Personal and Joint, two separate consumer accounts | Connected in Alan                                                                        | Pending identity and selection validation                                       |
| Google Drive         | One account                                        | Connected in Alan                                                                        | Pending                                                                         |
| Google Docs          | One account                                        | Connected in Alan                                                                        | Pending                                                                         |
| Google Sheets        | One account                                        | Connected in Alan                                                                        | Pending                                                                         |
| Google Maps          | One connection                                     | Connected in Alan                                                                        | Pending actual routing and billing capabilities                                 |
| YouTube              | One account                                        | Connected in Alan                                                                        | Pending; do not assume watch history or transcripts                             |
| Hostinger            | One account                                        | Connected in Alan                                                                        | Pending read-only diagnostics and privilege audit                               |
| GitHub               | One account                                        | Connected in Alan                                                                        | Alan connection pending; this development session's GitHub access is separate   |
| Cloudflare           | One account                                        | Connected in Alan                                                                        | Pending read-only DNS and privilege audit                                       |
| Lunch Flow MCP       | Existing destination named Nod                     | Owner verified recent Monzo transaction, latest purchase, and pending status through web | Preserve working connection; complete inventory and iMessage validation pending |

For every row, record these fields privately before closing acceptance: connection provider and mechanism; verified safe account label; authenticated state; available data and operations; scopes and unnecessary permissions; historical coverage; sync interval; last successful retrieval; underlying source freshness; Alan access method; credential and consent renewal; costs and limits; privacy and deletion controls; failure recovery; reproducible web and iMessage acceptance result. Do not commit real account identifiers, records, email contents, locations, credentials, or raw tool output.

## Phase A: existing connections

The owner has now demonstrated an authenticated PC Chrome web session with the existing chat visible. A private VPS check also returned HTTP 204 when authenticating to the public login endpoint using the running server's own token. This establishes successful public authentication without token rotation or application changes. The cause of the earlier rejected browser submissions is not proven. No new provider retrieval is certified by the login screenshot.

The Cloud network grant for `alan.lewiswhitfield.co.uk` is applied and HTTPS works. Shared Cloud browser control still fails before page access with a sandbox-initialisation error. The owner's PC session does not authenticate that separate browser or restore its control tool. No supported Chrome connection is available through the current tool catalogue; do not add unrelated browser services or transfer cookies or tokens to scripts to work around it.

Continuation on 29 December 2026 verified merged PR #21 at `5baa8790` and started development from that revision. The supported shared-browser control was tested first and again failed before page access: `the gaas-browser node_repl sandbox cannot be disabled`. Both desktop runtime components are installed and remote desktop is enabled, so a missing installation is not established. Interactive web and iMessage acceptance remain open; no account sessions or credentials were transferred.

- [x] Verify remote main, initial checkout, and historical deployment evidence.
- [x] Create milestone branch and confirm supported workflow dispatch access.
- [x] Retrieve outstanding post-deployment verify, diagnostics, and count reports.
- [x] Read fresh verification result and record its revision and health.
- [ ] Restore an authorised live application inspection path without broadening production privileges.
- [ ] Validate Gmail search and retrieval, Google Calendar availability and events, and both Outlook identities, folders, calendars, explicit account selection, recurrence, cancellations, time zones, and overlaps.
- [ ] Validate Drive search, Docs reading, Sheets analysis, and practical document research. Test writes only with separately approved disposable resources.
- [ ] Validate Maps places, routes, traffic, walking, public transport, quotas, billing, and actual spending protections.
- [ ] Validate YouTube search, metadata, playlists, and permitted captions without account modifications.
- [ ] Validate Hostinger, GitHub, and Cloudflare using minimal reads; audit available administrative writes and excessive scopes.
- [ ] Discover all authorised Lunch Flow accounts dynamically. Verify Personal and Joint, parent and pot relationships, actual Virgin Money credit card, pending and settled transactions, balances, historical coverage, limits, freshness, and errors.
- [ ] Verify the same financial information through iMessage, without unnecessary task delegation or auxiliary inference.
- [ ] Establish actual Lunch Flow plan, trial/renewal date, billable connection counting, REST entitlement, simultaneous destinations, expiry consequences, and each authentication lifecycle.
- [ ] Search Alan's live catalogue for every proposed new provider before writing adapters. Source files alone do not represent its remotely supplied catalogue.
- [ ] Audit existing connector-platform and provider costs and account entitlements.

### Configuration-only inventory utility

`scripts/integration-inventory.mjs` projects an owner-held `/api/apps` JSON array into bounded technical fields. It makes no network or model calls, reads no Vault, and changes no connection.

Save the authenticated API response only in a private location outside the checkout. Run from the repository root:

```sh
node scripts/integration-inventory.mjs < /private/path/apps.json
node --test scripts/integration-inventory.test.mjs
```

The response can contain private names and endpoint URLs: never commit or upload the input. Review even the projected report before sharing. It omits identities, identifiers, timestamps, URLs, descriptions, and unknown service names. Manual MCP entries remain anonymous because identifying Lunch Flow from an arbitrary name would be unreliable. Ordinals describe input order only and are not stable account identifiers. The report cannot certify authentication, permissions, retrieval, or iMessage use.

Synthetic validation covers private-field exclusion, independent Outlook entries, anonymous MCP entries, untrusted access kinds, and parser failures without private error context. These checks do not access real connections. Documentation build and internal-link checks pass; visual browser inspection remains blocked by the Cloud browser failure.

## Phase B: shared infrastructure

The [warehouse foundation](/deploy/personal-data/) now has repository implementations for isolated database grants, private source staging, idempotent parameterised writes, run/freshness accounting, an inactive n8n subworkflow generator and a bounded analytical query adapter. Disposable PostgreSQL tests exercise actual permissions and ingestion semantics. [Run 52504768565](https://github.com/lwhit24/alan/actions/runs/52504768565) passed all eight checks with none skipped at test revision `86b26b4e`, including actual n8n 3.7.6 import, applied child publication, two parent executions and idempotent payload storage on an isolated internal network. At that stage no warehouse or n8n service was deployed. The later empty offline installation is recorded above; no provider data is ingested and no SQL MCP is connected. Production n8n execution and provider-specific financial/health models remain unvalidated.

The continuation adds a synthetic logical backup/restore contract to the existing disposable PostgreSQL suite. It compares recovered sources, payloads, provenance, sync history and freshness, then exercises restored analytical/ingestion grants and refusal of ungranted database access. The target has networking disabled and is removed after the check. Cluster logins are created separately; none are recovered from the dump. Local validation passed eight checks, including the parent, with the optional n8n subtest skipped. Disposable [run 52514261798](https://github.com/lwhit24/alan/actions/runs/52514261798) at test revision `5083b6d4` passed all nine checks with none skipped, including recovery and actual n8n execution. Encrypted off-host backups, retention/deletion, key recovery and an approved production restoration drill remain open. A PostgreSQL-only run does not newly certify n8n.

Continuation checks on 26 December 2026 initially found Alan excluded from the Cloud allowlist. The owner subsequently applied the narrow hostname grant, and HTTPS now reaches Alan. PC web authentication is also owner-demonstrated. Agent-controlled authenticated UI inspection remains blocked by the separate browser startup failure described under Phase A. Never transfer keys or cookies through chat.

Read-only [verification run 51956296021](https://github.com/lwhit24/alan/actions/runs/51956296021) confirms production remains healthy at `2a882720` with image-identity contract 2, followed by private-network logout. PR #19 is merged at `689816ee` but not deployed. The privileged dispatcher is unchanged.

The repository Compose configuration includes PostgreSQL 17 and persistent application volumes. Its `deployment/n8n` folder contains upstream internal release/feedback workflows; this is not evidence of a personal n8n installation on the VPS.

- [x] Review the actual VPS capacity/container audit and owner-provided weekly backup evidence, including root-filesystem coverage of existing named volumes.
- [x] Install the approved empty offline stack, original warehouse schema and scoped logins; receive pinned completion evidence with healthy services and preserved Alan.
- [x] Enter the separate REST key privately on the VPS and receive bounded storage evidence without exposing it to Codex.
- [x] Validate one approved read-only REST account-list request: owner returned authenticated, 37 unique integer account IDs and matching reported total; application preserved, no ingestion.
- [ ] Validate the new project's actual isolation, backup inclusion after installation and recovery capability. Existing screenshots do not prove a completed restore.
- [x] Prepare the capacity-reviewed n8n/infrastructure proposal, obtain approval and complete the pinned installation/activation.
- [ ] Establish a logically separate personal warehouse, dedicated database roles, narrowly scoped ingestion writes, encryption, retention, deletion, backups, and restoration checks.
- [ ] Reuse Nod's supported n8n and MCP features. Investigate supported deterministic access to existing app connections without extracting credentials.
- [x] Establish and validate private SQL MCP with database read-only grants, approved views/functions, query/result limits and resource controls. Alan internals and administrative credentials remain inaccessible; current coverage includes the 37-account inventory and one account with a balance snapshot and five settled transactions; financial iMessage acceptance has passed for this bounded trial.
- [ ] Implement deterministic ingestion with idempotent source IDs, pagination, retries, bounded polling, credential lifecycle, provenance, source versus retrieval timestamps, missing/revised record handling, and freshness monitoring. No model allowance consumption.

### Account observations and private SQL preparation

The owner confirmed REST API availability under the current plan and the base URL `https://www.lunchflow.app/api/v1`. The authenticated account listing validates only the accounts exposed to that key. Historical availability, full intended-account coverage, source freshness, account/pot relationships and pending/settled reconciliation remain open. The existing Lunch Flow MCP destination remains unchanged.

PR #29 merged at `8adcebadbd741d82dc564dbf718ee9fcfb0fec88` and the owner approved and ran its pinned activation on 30 December. The returned completion receipt confirms 37 account observations, unknown bank-source refresh time for all 37, preserved Alan state, private SQL verified from Alan’s actual server, an inactive n8n workflow and no transactions ingested. The owner subsequently connected **Personal Warehouse SQL** and demonstrated an iMessage answer returning 37 accounts and unknown refresh time for all 37. This closes the scoped REST → n8n → PostgreSQL → restricted SQL → iMessage account-inventory path. Historical/financial coverage and ongoing reliability remain open.

See [Private SQL and account observations](/deploy/private-sql-ingestion/) for configuration, credential handling, resource limits and stop-only rollback. Fresh read-only [application verification 52769257939](https://github.com/lwhit24/alan/actions/runs/52769257939) confirmed `2a882720` healthy with image identity contract 2 before activation. The new receipt also confirms application preservation. No credentials or private account details were supplied to Codex.

- [x] Establish a source-reviewed private MCP route from the deployed Alan server without public PostgreSQL or another hosted database.
- [x] Implement and validate native n8n, private-container MCP and activation/stop-only recovery. Disposable [run 52766985267](https://github.com/lwhit24/alan/actions/runs/52766985267) at `1f892498` passed all 17 checks with none skipped; final-head checks gate the reviewed merge.
- [x] Receive separate approval and successful completion of the one-time account-metadata ingestion, new scoped MCP bearer and private SQL service activation.
- [x] Verify the private SQL service from Alan’s actual server before giving connection instructions.
- [x] Establish the first working deterministic account-inventory path: REST → n8n → PostgreSQL → restricted SQL → iMessage.
- [x] Receive owner iMessage acceptance: 37 warehouse accounts and unknown bank-source refresh time for all 37.
- [ ] Reconcile intended bank, Personal/Joint and account/pot scope privately; 37 REST-authorised rows do not prove full intended coverage.
- [x] Complete the separately approved PR #30 financial contract probe: one privately selected account, three read-only requests, five settled rows in each transaction response, matching totals, no missing/duplicate IDs or outside-window rows, and zero pending rows. Alan was preserved and no financial records were stored.
- [x] Prepare, separately approve and deploy PR #31 at `a8865c3489c91d66100b23d75ded29043c3b9738`: one account, one balance snapshot and five settled transactions, with no pending rows; private SQL verified from Alan, original MCP URL/token preserved and workflow inactive.
- [x] Receive owner-demonstrated financial iMessage acceptance through the existing Personal Warehouse SQL connection: 37 inventory accounts, one financially covered account, one balance snapshot, five settled rows, zero pending rows, unknown freshness/balance inclusion and unverified history/reconciliation. No expenditure model is enabled.
- [ ] Verify pending transitions, full history, provider amount semantics, currency precision and account/pot relations before enabling financial interpretation or wider ingestion.

PR #31 passed all 20 disposable warehouse/n8n/root lifecycle checks with none skipped in [run 52949271369](https://github.com/lwhit24/alan/actions/runs/52949271369), including exact persistence, execution-data cleanup, private SQL cutover and retained-data restoration. The owner approved and ran the pinned command, then returned a complete production receipt confirming the counts above, preserved application state and no active workflow. These are separate synthetic-test and owner-operated production evidence. The financial path has been verified from Alan’s server; the owner’s subsequent iMessage screenshot returned the expected counts and all unknown/unverified flags, completing the first financial REST → n8n → PostgreSQL → restricted SQL → iMessage path.

- [x] Prepare, separately approve and complete the pinned PR #33 repeat at `ad988b33bb51ca6e54e99ef63d1998ff14b1259b`. The owner returned a new verified capture, exact ingestion-credential validation, no retained n8n execution data, preserved application/MCP URL/token and an inactive workflow. The latest visible window remains one financial account, one balance snapshot, five settled rows and zero pending rows.
- [x] Complete the pinned PR #34 stored-inventory audit: 37 entries, two distinct stored connection values, one financial account, 36 entries without a financial capture and two stored captures. Latest visible counts remain one balance snapshot, five settled rows and zero pending rows, with no unmatched financial account reference. The read-only audit made no provider request or financial write.
- [ ] Receive private owner confirmation of intended inventory completeness. No recognised account-type, ownership, parent or recorded source-refresh metadata was present; the stored snapshot is one to seven days old and live REST inventory remains unverified. Stored connection values do not establish bank connections or billing.
- [ ] Establish private, provenance-backed ownership and account/pot mappings before enabling financial interpretation. Do not infer them from labels or metadata absence.

## Phase C: finances and health

Keep Lunch Flow MCP for direct financial questions. Prefer its supported REST API for deterministic historical ingestion; do not create separate Monzo or Virgin Money adapters without a demonstrated gap.

- [ ] Establish provider semantics before implementing financial calculations: signs, liabilities, pending identity changes, parent balances, and internal transfers.
- [ ] Build institutions, connections, accounts, parent/pot links, balance snapshots, transactions, categories, merchants, recurrence, savings goals, holdings, pensions, and payslip records with provenance and currencies.
- [ ] Add representative regressions for transfers, pot movements, repayments, purchases, refunds, reversals, pending reconciliation, overlapping balances, liabilities, and Personal/Joint separation.
- [ ] Implement authorised backfill, overlap-based incremental reconciliation, corrections, account inventory changes, connection-health checks, and source freshness. Record per-account historical gaps.
- [ ] Connect Oura and Withings through supported catalogue/official flows. Establish consent, historical backfill, daily sync, units, time zones, revised/missing measurements, OAuth recovery, and private SQL access. Do not copy measurements into conversational memory.
- [ ] Investigate Trading 212, Scottish Widows, payslips, and other uncovered accounts. Prefer supported read-only interfaces or permitted document imports.
- [ ] Assess curated Sheets reporting only if useful. External spreadsheet sharing and raw financial replication require explicit approval.

### Lunch Flow provider findings

Checked official documentation on 24 December 2026; these describe provider support, not this account's entitlement or configuration.

- [MCP guide](https://www.lunchflow.app/docs/guides/destinations/mcp): OAuth, read-only account listing, transactions, balances, and supported holdings. Preserve the current Nod destination.
- [REST destination guide](https://www.lunchflow.app/docs/guides/destinations/api): a separate key with account toggles; newly connected accounts are not automatically authorised. Enter keys only through a private credential flow.
- [Pricing](https://www.lunchflow.app/docs/guides/account/pricing): published GBP monthly £4.99 for four connections, then £1 each; annual £29.99 for two, then £10 each. Actual plan, trial, pots, additional destinations, and expiry consequences require account evidence or provider clarification. No purchase or renewal authorised.
- [Personal API](https://www.lunchflow.app/docs/api/personal-api-overview): key header authentication; avoid optional raw provider payloads unless required, because they contain additional personal data.
- [Accounts contract](https://www.lunchflow.app/docs/api/personal-api/listAccounts): source account ID, connection ID, provider, currency, and status are exposed. Parent/pot and liability semantics remain unproven.
- [Transactions contract](https://www.lunchflow.app/docs/api/personal-api/getAccountTransactions): inclusive date ranges and optional pending records, IDs and amounts. No pagination or revision cursor is documented on this page; confirm completeness and limits rather than inventing them.
- [Balance contract](https://www.lunchflow.app/docs/api/personal-api/getAccountBalance): amount and currency; the documented response has no underlying refresh timestamp. A retrieval timestamp cannot establish source freshness.

Bank consent, bank/provider access and refresh tokens, MCP OAuth, and REST keys have distinct lifecycles. No blanket 90-day token assumption is accepted. Consent expiry, reconfirmation, automatic refresh, deterministic health status, stable IDs after reconnection, historical coverage, and simultaneous destination costs remain open.

## Phase D: location and unified travel

- [ ] Establish explicit location consent and configurable pause, retention, deletion, and revocation. Prepare OwnTracks ingestion with authenticated encrypted endpoints and replay protection after infrastructure review.
- [ ] Establish supported Apple Shortcuts events for CarPlay, arrivals/departures, and explicit destination sharing. Account for iOS background and battery limits.
- [ ] Build contextual state with observed location/time/accuracy, freshness, known places/geofences, events, commitments, inferred movement, and confirmed intentions kept distinct.
- [ ] Validate Maps first; add TomTom or other routing only for demonstrated gaps. No new billable APIs without approval.
- [ ] Establish RealTimeTrains and assess Darwin; validate a Warrington–London service, platform, delays, cancellations, and connections.
- [ ] Establish TfL and appropriate road disruption sources, including National Highways where suitable.
- [ ] Assess aviation sources, actual free allowances, licensing, coverage, hard spending controls, and relevant travel-window polling before onboarding.
- [ ] Build a unified trip with multimodal legs, bookings, places, timings, train/flight identifiers, reservations, disruption, alternatives, provenance, and confidence. Protect booking references.
- [ ] Validate itinerary extraction and current status without starting proactive journey intelligence.

## Phase E: other information

- [ ] Validate Liverpool fixtures/results and confirmed full time from reliable sources; document competition coverage and timeliness. Notifications remain Milestone 7.
- [ ] Validate existing weather retrieval and authoritative warnings where useful. No unnecessary paid weather service.
- [ ] Validate practical research combining authorised email, calendar, documents, Maps, YouTube, web evidence, and relevant warehouse aggregates.

## Authentication eligibility gate

[OpenAI's self-hosted VM guide](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms) explicitly describes remote open-source VM use, a persistent VM host ID, protected credential transfer, and VM-owned refreshes. This supports investigating the single-owner deployment rather than declaring every VPS unsupported. It does not certify Alan's current production session.

Compare its actual setup with [registration and host guidance](https://developers.openai.com/siwc/token-sharing-open-source) and [account/session protection](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions). Verify stable per-host identity, issued client/account association, protected storage, serialized refreshes, and supported initial authorisation. Do not expand model-dependent background usage until this comparison is complete. Any remediation changing credentials needs owner review; deterministic work can continue.

Source inspection finds a persistent owner-scoped UUID in `model_settings.host_id`, passed as a host URI during sign-in. The model credential schema retains the issued client ID and validates account identity; model storage uses the app-grant Vault. The documented VM onboarding procedure completes OAuth locally and transfers protected credentials. Alan's current guide instead permits a pasted remote callback. Confirm that onboarding path with the provider or implement the documented transfer path before closing eligibility. No credentials were read, moved, or changed during this review.

## Phase F: end-to-end acceptance

- [ ] Exercise every integration through eligible-model iMessage with minimal authorised real reads. Keep synthetic, web, iMessage, and reliability evidence separate.
- [ ] Validate financial MCP and SQL answers against equivalent source windows, accounting for sync delay and coverage gaps.
- [ ] Validate cross-source practical questions, historical health analysis, current location freshness, intended route disruption, train platform, TfL status, flight status, and multi-leg itinerary reconstruction.
- [ ] Test security, isolation, expiry, retries, missing data, recovery, deletion, and restoration in synthetic/disposable environments.
- [ ] Confirm costs, entitlements, admission limits, bounded polling, and provider spending protection. Fail safely at limits; no paid fallback.
- [ ] Complete the inventory fields above and record every blocked provider with a specific alternative or owner decision.
- [ ] Retain core reliability, memory, trust, iMessage, and subscription regressions. Review a focused PR, CI, qualification, and separate owner deployment approval for each release.

## Related resources

- [Approved deployment and operations](/deploy/automated-operations/)
- [Security model](/trust/security-model/)
- [Connect models](/connect/models/)

## Persistent financial preparation after PR #30

The owner returned `financial_contract_observed` with three completed requests and a valid balance shape. Both settled-only and pending-inclusive transaction requests returned five settled rows, zero pending rows, matching reported totals and no missing/duplicate IDs or outside-window records. No settled IDs were absent from the inclusive response. This supports that one account/window’s observed response contract; it does not establish behaviour with pending records, full historical availability, refresh times, monetary units or parent/pot relationships.

The next prepared trial stores one privately selected account’s balance snapshot and up to 1000 transaction observations over seven UTC date labels, using an inactive native n8n workflow and exact original response JSON. PostgreSQL parses monetary values as exact numerics. Restricted latest-window views keep pending and settled observations separate; no expenditure classification is enabled. A candidate SQL service retains the existing URL/token after private verification, with identity-bound restoration of the previous service on failure. Deployment and real financial persistence still require a separate approval. See [the operational guide](/deploy/private-sql-ingestion/).
