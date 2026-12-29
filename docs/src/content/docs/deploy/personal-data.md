---
title: Personal data warehouse foundation
description: Test isolated warehouse permissions and deterministic ingestion before production onboarding.
---

The repository contains a testable personal data staging foundation. It is not installed on the VPS and does not yet provide financial or health analytics.

## Database permissions

`deployment/personal-data/schema.sql` initialises a new, empty personal PostgreSQL database using `psql` with `ON_ERROR_STOP=1`. It creates non-login capability roles without passwords:

| Role           | Allowed                                                                   | Refused                                                         |
| -------------- | ------------------------------------------------------------------------- | --------------------------------------------------------------- |
| `alan_ingest`  | Select, insert and update source registry, run ledger and staging records | Delete, DDL and administration                                  |
| `alan_analyst` | Select the curated `analysis.ingestion_health` view                       | Raw staging reads, writes, schema creation and temporary tables |

The bootstrap revokes public access to the target database and public schema. It is one-time: existing roles or schemas make the transaction fail. Do not apply it to Nod's database. Use a separate PostgreSQL instance pending capacity review, so an analytical login cannot discover Nod's internal databases. Database creation, scoped logins, private credential entry, backups and server/network configuration remain deployment work requiring approval.

The staging table uses a composite source/type/record key. It keeps source revision, source refresh, retrieval and ingestion timestamps separately. Payloads remain private. The parameterised upsert accepts repeated or revised records and refuses older revisions or retrievals. Unknown source refresh remains null. Where a provider has no reliable revision timestamp, establish its reconciliation contract before ingestion.

The run ledger stores bounded failure classes. A later failure preserves the last successful retrieval. The health view exposes no payloads, account labels, endpoints or credentials. It includes oldest/latest available source refresh and a count of records with unknown freshness. A source's newest record cannot establish full coverage.

## Disposable verification

Run from the repository root with the local Docker socket and `postgres:17-alpine` already available:

```sh
node --test deployment/personal-data/warehouse.test.mjs
```

The test creates disposable PostgreSQL with synthetic records and capability-specific logins, then removes the container and its data. Temporary trust authentication uses a randomly assigned loopback port. Never deploy that authentication mode. Tests do not touch the normal database, call providers or consume model allowance.

Tests verify actual denials for writes, raw reads, DDL, temporary tables, role escalation and program execution. They exercise idempotency, corrections, stale revisions, unknown freshness, failed-sync accounting, query limits, timeout, stacked-command refusal and recovery after errors.

### Backup and restore contract

The same test creates a PostgreSQL custom-format dump with database creation and grants included. It restores into a second disposable PostgreSQL 17 cluster with networking disabled. The original database remains running and unchanged.

The target starts with only the two non-login capability roles recreated from the bootstrap definitions. A database dump does not include cluster login roles or passwords. The restore retains object ownership and ACLs; it does not use `--no-owner` or `--no-acl`. Synthetic analytical and ingestion logins are created separately after restoration.

The test compares all staging payloads, provenance timestamps, sources, run history and the health view. It then verifies curated reads, denied raw reads, writes, DDL, temporary tables, role escalation and ungranted database access. Ingestion updates work in the restored copy without changing the original. The private fixture directory and archives are removed afterward, along with the restored container and its volume.

For a future approved recovery procedure, preserve the dump's database name and recreate reviewed capability roles before running `pg_restore --create --exit-on-error` against a fresh isolated cluster. Do not restore over Nod or an existing warehouse. Database creation cannot share `--single-transaction`; discard a failed restore target and start again. Never use the test's trust authentication in production.

This is a synthetic logical recovery check. It does not establish encrypted off-host backup storage, key recovery, scheduled backups, retention, deletion from backups, recovery time or recovery point guarantees. Those controls and a production restoration drill remain deployment gates. Do not upload private dumps to CI or repository artifacts.

## n8n scaffold

Generate an inactive subworkflow export outside the checkout:

```sh
node deployment/personal-data/n8n-workflow.mjs > /private/path/warehouse-workflow.json
```

It accepts validated records from another workflow and uses the existing Postgres node with parameters and transaction batching. It contains no model calls, schedules, provider endpoints or credential identifiers. Execution output persistence is disabled in the export; verify the actual instance settings before sensitive use.

The generated SQL is tested against PostgreSQL. The optional n8n contract test first starts a normal disposable server to initialise its credential-encryption state. It imports the generated child workflow and a synthetic credential, requests publication and waits for the running server to apply it. It then stops the server and executes twice through a parent workflow. This checks real parameter expression evaluation, payload preservation and duplicate prevention. Its n8n application database has a separate owner; analytical credentials cannot connect to it, and that owner cannot connect to the warehouse. The test uses an internal Docker network without external egress and deletes its fixture files, volume and network afterward. Default encryption and key rotation stay enabled; a CLI import on a completely fresh 3.7.6 database otherwise fails because no active encryption key exists yet.

The GitHub CI job loads the official Linux AMD64 n8n 3.7.6 image pinned by digest and sets `ALAN_TEST_N8N_IMAGE`. You can run that same test locally by loading that image and setting the variable before the test command. Without it, the n8n subtest is skipped: the PostgreSQL tests alone do not establish n8n execution. Only a successful disposable CI result establishes that version's contract; no production instance or real credentials are validated by it. The current Cloud environment could not unpack the image within its Docker disk limit, so it relies on disposable CI for this check.

After infrastructure approval, import as a draft and privately select a dedicated ingestion credential. Never use Nod's database credential or an administrator credential. Register an authorised source first. Validate provider input, timestamps, paging and coverage before calling the subworkflow. The n8n 3.7.6 CLI execution used here resolves a published child; manual editor executions can use drafts. The test publishes only its synthetic child; the generated export stays inactive. Publishing or running real ingestion requires the corresponding owner approval.

This staging step is not a complete ingestion workflow. Provider backfills, cursors, pagination, retries, consent monitoring, account semantics and retention/deletion jobs remain. Do not publish or run real ingestion based only on synthetic SQL checks.

References: [n8n Postgres parameters](https://docs.n8n.io/integrations/builtin/app-nodes/n8n-nodes-base.postgres/#use-query-parameters), [Alan's existing n8n connection](/use/n8n/).

## Restricted query adapter

`query.mjs` exports `queryWarehouse(pool, sql)` for later use with a supported SQL access method. Supply only a dedicated analytical login. It starts a read-only transaction, sets statement/lock/idle timeouts and a fixed search path, uses extended queries, and limits output to 200 rows and 256 KB. The byte limit applies after receiving rows; it is not a database memory cap. Server resource limits and bounded-column views remain necessary before exposure.

Database grants enforce the write boundary even outside the adapter. The adapter refuses privileged, ingestion or additional-role memberships, lowers each transaction to the analytical role and clears session state before releasing the connection. It is not an MCP server or authenticated application access, and it is not exposed to Alan. Supported SQL MCP selection requires catalogue inspection. Before connection, restrict accessible functions/catalog information, bound pools, configure transport authentication and resource limits, and review analytical views separately for financial, joint, health and location permissions. Operational reports must use bounded error codes rather than raw database messages.

## Deployment gates

- Audit actual VPS capacity, containers, volumes, n8n and backups through authorised read-only access. The operations dispatcher has no general capacity-inspection operation; do not expand it to gain application access.
- Obtain approval for an isolated database/n8n deployment, restricted networking, scoped logins, encryption, backups, restoration and deletion controls.
- Validate n8n import and deterministic execution in a disposable instance, then onboard provider credentials privately through supported flows.
- Validate provider semantics and historical coverage before derived financial/health views. Preserve Lunch Flow MCP; this foundation does not require bank reconnection.
- Validate through iMessage only after authenticated Alan access and eligible model configuration are established.

## Related resources

- [Milestone 6 checklist](/deploy/milestone-six/)
- [Approved deployment and operations](/deploy/automated-operations/)
