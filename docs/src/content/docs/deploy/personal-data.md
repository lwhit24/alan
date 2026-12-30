---
title: Personal data warehouse foundation
description: Test isolated warehouse permissions and deterministic ingestion before production onboarding.
---

The personal PostgreSQL/n8n foundation is installed. Following the approved PR #26 recovery, the owner approved and completed PR #29 activation, storing 37 account observations and starting restricted private SQL MCP. The owner’s iMessage acceptance returned 37 accounts and unknown bank-source refresh time for all 37. The workflow remains inactive, Alan was preserved and no transactions were ingested. Balance and transaction preparation is separate; further authenticated reads and persistence require their own approval. See [Private SQL and account observations](/deploy/private-sql-ingestion/).

## Database permissions

`deployment/personal-data/schema.sql` initialises a new, empty personal PostgreSQL database using `psql` with `ON_ERROR_STOP=1`. It creates non-login capability roles without passwords:

| Role           | Allowed                                                                   | Refused                                                         |
| -------------- | ------------------------------------------------------------------------- | --------------------------------------------------------------- |
| `alan_ingest`  | Select, insert and update source registry, run ledger and staging records | Delete, DDL and administration                                  |
| `alan_analyst` | Select the curated `analysis.ingestion_health` view                       | Raw staging reads, writes, schema creation and temporary tables |

The bootstrap revokes public access to the target database and public schema. It is one-time: existing roles or schemas make the transaction fail. Do not apply it to Nod's database. The installed stack uses a separate PostgreSQL instance, so an analytical login cannot discover Nod's internal databases. Provider credentials, ingestion, SQL transport and server/network changes require their own review and approval.

The staging table uses a composite source/type/record key. It keeps source revision, source refresh, retrieval and ingestion timestamps separately. Payloads remain private. The parameterised upsert accepts repeated or revised records and refuses older revisions or retrievals. Unknown source refresh remains null. Where a provider has no reliable revision timestamp, establish its reconciliation contract before ingestion.

The run ledger stores bounded failure classes. A later failure preserves the last successful retrieval. The health view exposes no payloads, account labels, endpoints or credentials. It includes oldest/latest available source refresh and a count of records with unknown freshness. A source's newest record cannot establish full coverage.

## Capacity and installation preparation

`deployment/personal-data/audit.py` is a read-only Linux/Docker capacity collector for the actual VPS. It reports CPU count, memory, Docker filesystem space, bounded container resource fields and operations snapshot-marker counts. It also checks whether Docker and named volumes reside on the root filesystem, without reporting their paths. It excludes names, IDs, paths, environment values, addresses and unknown service labels. Review its output before sharing it. A snapshot marker does not prove a valid backup; this collector cannot verify Hostinger's backup settings.

Run only the reviewed, checksum-verified revision in the existing VPS console. Running it on a Cloud development computer does not audit production. It installs nothing and changes no services.

The candidate `deployment/personal-data/compose.yaml` defines a separate `alan-personal-data` project: PostgreSQL 17 for the warehouse, a separate PostgreSQL 17 instance for n8n, and n8n 3.7.6. Images are pinned to the digests used by disposable CI. The containers have memory limits of 512, 256 and 1536 MiB, and CPU limits of 0.5, 0.25 and one. The n8n Node heap is limited to 1024 MiB. Both networks are internal; databases have no published ports, and n8n binds only to host loopback port 5679. No provider egress or public editor is configured.

The manifest is preparation for an empty, offline installation. It is not installed by an ordinary Alan release. The approved dispatcher pins Alan's host layout and application image set; it has no capacity-audit or personal-infrastructure operation. Installing this project requires a separately reviewed bounded infrastructure helper and explicit production approval. Keep the current controller, SSH, firewall, federation and Alan configuration unchanged.

Secret file paths are under `/etc/alan-personal-data/secrets`. Passwords and the n8n encryption key are entered or generated privately on the VPS after approval. Local Compose secrets do not remap file ownership: files n8n reads must be readable by container UID 1000. The n8n database login is separate from its bootstrap administrator and has no superuser, role-creation or database-creation rights. Its initializer accepts only a 64-character lowercase hexadecimal generated password. That shared password file needs owner UID 1000, group GID 70 and mode 0440 so n8n and the pinned Alpine PostgreSQL initializer can read it; the encryption key remains mode 0400. Never put real credentials in the manifest, exports, Git or chat. The candidate boot test uses only disposable synthetic files and volumes.

The owner accepts existing Hostinger whole-VPS backups as initial disaster recovery, including restoration to the latest weekly backup and loss of newer changes. Before installation, verify backups are enabled, recent and cover Docker's filesystem and all new persistent volumes. Whole-VPS restoration also rolls back Alan and other VPS changes. Another backup destination is not a Milestone 6 prerequisite. More frequent independent backups remain a later improvement; retain the existing logical backup/restore tools.

Rollback must stop only the new project and retain its volumes, encryption keys and private installation journal. Never reset Alan, restore over its database or remove volumes automatically. Installation and recovery require a concrete reviewed procedure before execution.

### Bounded root-console installer

`deployment/personal-data/install.py` is a separate, manually approved infrastructure helper. It does not extend the normal deployment dispatcher. Codex supplies the complete immutable source revision, all file checksums and exact command after review. Do not run an unpinned branch download or construct an installation command yourself.

For consoles that damage multiline pastes, `bootstrap.py` provides a single-line delivery path. The launcher verifies the bootstrap's own SHA256 in memory before executing it with isolated Python. The bootstrap retains all four PR #24 package checksums, source revision, approval flags and installation checks. It refuses any existing installation directory or project container before downloading the package, and never overwrites mismatched cached files. This is a delivery change, not permission to resume an interrupted installation.

After a cancelled or garbled paste, first check for installation state and project containers using the supplied short read-only command. Return that output for recovery assessment. Do not infer success or retry from an incomplete terminal paste. The journal is created before image pulls and container creation, so absent state and no project containers indicate the installer did not reach those stages. All original preflight, lock, checksum, collision and replay checks still run on an authorised attempt.

Installation requires root in the existing VPS console, explicit installation approval, a verified weekly-backup date no more than eight days old, Linux AMD64, Compose 5.8.1, at least four CPUs, 4096 MiB available RAM and 25600 MiB Docker filesystem space. Docker must remain on the backed-up root filesystem. Existing personal-project resources, matching n8n images, occupied loopback port 5679, changed source bytes or changed expected application state refuse installation.

The helper checks the accepted application revision `2a882720`, the existing immutable operations controller and the trusted Compose wrapper/layout. It holds the existing operations write lock. It reads container identity, image, mounts and health without requesting the application environment or owner access token. Alan's original container identities, images and mounts must match after installation.

The new project uses `/opt/alan-personal-data`, `/etc/alan-personal-data` and `/var/lib/alan-personal-data`. New passwords and the n8n encryption key are generated privately on the VPS and never printed. Ingestion and analytical login passwords stay root-private until a separately authorised connection step. No existing credentials are rotated. The helper imports no provider credential, registers no source, publishes no workflow and adds no public route or outbound network.

The warehouse schema and two scoped login roles are installed only into the new `personal` database. The analytical login has read-only defaults, a two-second statement timeout, a 500 ms lock timeout and a 16 MiB temporary-file limit. Each login has a two-connection limit. No database administrator credential is given to n8n or Alan.

The private journal is flushed before each stage. Containers are created stopped; their identities, image references and mounts are recorded before starting. Failures after that point stop only matching new containers. Volumes, keys, code and journal are retained. A failure during creation can leave stopped resources without a complete ownership record; the helper refuses to guess ownership or remove them automatically.

The supported operations are `install`, `inspect` and explicitly approved `stop`. Repeating installation refuses existing state without rotating keys or resetting data. Automatic resume is deliberately unsupported: after failure or interruption, use the supplied pinned inspection command and review its stage before any further action. An incomplete source/configuration stage may require a narrowly scoped recovery change. A stop command requires the same reviewed helper and recorded resource identities. It never deletes volumes or restores data.

### Recovery after interrupted startup

Before successful recovery, the owner reported a journal at `starting`, three matching healthy containers, complete files and no recorded failure. The approved stop command subsequently returned `stopped`, with credentials and volumes retained. The separately approved PR #26 recovery later returned `complete`, with healthy services, retained credentials, preserved application state and no real data ingested. Healthy containers alone do not prove completion of schema, login or application-preservation checks. Do not rerun the installer or remove its state.

`recover.py` prepares a one-time recovery for this stopped state. It needs separate approval for the reviewed recovery and a checksum-verified immutable launcher. It verifies the original PR #24 installer checksum and all three original payload checksums, trusted files, secret hashes/permissions, journal binding, all recorded container identities/images/mounts, no extra project containers, the existing operations lock, the original application snapshot, the original host-capacity thresholds and the accepted backup age. It rejects recorded failures, any previous recovery attempt, incomplete files, running containers or changed application state before starting.

Only the recorded containers are started, using Compose `start` without pulling, building or recreating containers. Bounded polling checks recorded identities and health after startup; no unsupported `start --wait` option is used. Before any warehouse schema write, it verifies the dedicated database is pristine: no additional namespaces, relations, functions or non-system roles. It also requires zero n8n workflows and credentials. Missing tables or an unexpected database state refuse recovery. No credential is generated or rotated. The unchanged original schema and original two scoped login definitions are then applied using the retained private passwords. Final checks require empty staging/run/source tables, healthy matching containers and the original application snapshot.

Progress is emitted as flushed bounded JSON at each recovery stage. Any failure after recovery starts records the failed stage and attempts the same identity-fenced stop-only rollback, retaining volumes, credentials and journal. A second attempt refuses; review a failure separately. Recovery neither deletes nor restores data, imports provider credentials, enables egress, exposes SQL nor changes the working Lunch Flow MCP connection. Interrupting the console again leaves an uncertain operation requiring inspection; silence or a flashing cursor is not proof of a hang.

Hostinger whole-VPS restoration remains a separate owner action, with the accepted weekly recovery trade-off. Local stop-only rollback does not restore Alan or rewind its conversations. The installer does not purchase services, change backup scheduling, modify firewall/SSH/Tailscale, expose PostgreSQL or attach n8n to Alan.

## Private Lunch Flow REST credential preparation

The owner confirms that an API destination is available alongside MCP under the current Lunch Flow plan. A REST destination uses its own key and selected account permissions. Keep the working MCP destination and OAuth connection intact. The owner has now returned the pinned helper's successful `credential_stored` result, with `credential_used=false` and preserved application state. The key is stored privately on the VPS; no key was supplied to Codex. The owner subsequently returned a successful authenticated account-list receipt for 37 unique integer account IDs, with a matching total. Intended full account coverage remains unvalidated. Do not repeat credential entry.

`lunchflow-credential.py` prepares private credential entry in the existing VPS root console. This is a separate credential change requiring approval and an immutable checksum-verified command. Create only the separate REST destination, authorise the intended accounts, and enter its key at the hidden terminal prompt. Do not paste it into chat, a command argument, screenshots, workflow exports or Git. If the terminal cannot disable echo, the helper refuses. It also refuses piped input and arbitrary CLI arguments.

Before prompting and again before storage, the helper checks the original pinned installer and payload, completed installation journal, original secret hashes/permissions, recorded healthy containers, current Alan snapshot and existing operations lock. It refuses an existing key or credential record. It stores only a new root-owned mode-0400 file under the existing private secrets directory. The private journal records a salted PBKDF2-SHA256 verifier using 600,000 iterations and that the key has not been used. File write-back is checked with a constant-time comparison. Neither key nor verifier appears in bounded output. Original passwords and encryption keys remain unchanged.

This step makes no provider request, imports no n8n credential, changes no network and starts no workflow. The key is not mounted into a running container. Its root-disk storage follows the accepted Hostinger weekly-backup recovery trade-off. If storage or journal persistence fails, retain the file and state for assessment; do not overwrite, delete or rotate automatically. Provider revocation and credential rotation require a separate reviewed action.

Successful output reports `stage=credential_stored` and `credential_used=false`. This proves private storage, not API authentication. The next development steps are a reviewed read-only provider contract probe, transactional n8n batch wiring, approved provider egress and restricted SQL transport. The observation-based continuation preserves unknown provider revision timestamps and requires explicit account-list coverage rather than inventing revisions. See [Private SQL and account observations](/deploy/private-sql-ingestion/). A retrieval time must not be relabelled as source revision time.

The disposable test uses a real pseudoterminal to verify hidden entry without echo, and confirms noninteractive fallback refusal. Root lifecycle coverage verifies file ownership/mode, retained original secrets, bounded output and journal exclusion of the synthetic key, invalid-input rejection and overwrite refusal. No real provider credential or account is used.

## One-shot REST authentication check

`lunchflow-probe.py` prepares one explicitly approved account-list check from the existing VPS root console. Its CLI accepts only `--approve-api-probe`; there is no endpoint, credential, account or retry override. The production request is fixed to `https://www.lunchflow.app/api/v1/accounts`, which the owner confirmed from current API instructions. It uses `x-api-key`, normal HTTPS certificate verification and no redirect following. A single request has a 20-second socket timeout, a 45-second network deadline, a one-MiB response limit and a maximum of 1000 accounts. Preflight checks run before that network deadline begins.

The helper verifies the original immutable installer and payload, completed journal, original private secrets, recorded healthy containers, original Alan snapshot and existing operations lock. The stored API-key file must remain root-owned, group zero, mode 0400, regular and bounded. Its salted PBKDF2 verifier must match the private journal's expected algorithm, iteration count and formats. A changed key, unsafe permission, unexpected state or prior probe refuses before a request.

Before the HTTP request, the helper flushes a private attempt marker and marks the credential as used. Success and failure are recorded separately while the installation stays `complete`. A killed process can leave `attempting`; a failed journal write can leave uncertain audit state. Re-running always refuses an existing attempt, including failed or interrupted attempts. Never clear the marker, rotate the key or retry automatically; return the bounded result for a separately reviewed next action.

Successful output reports `stage=authenticated`, the account count, a fixed identifier-type label and whether an available reported total matches the returned list. The helper accepts integer and opaque string identifiers without exposing them. Zero accounts can indicate an empty authorised destination. A matching total proves agreement with that response, not complete bank coverage, history, balances, consent health or transaction semantics. The response body, account names, IDs, institutions and key stay out of reports and the private journal. Only bounded audit fields are retained.

Failure reports preserve HTTP status or a fixed transport/error class and numeric transport errno when available, without raw messages or response bodies. HTTP 401, 403 and 429 are not interpreted as billing failures. Redirects to any host are refused without forwarding the key. Unexpected content, malformed JSON, duplicate/invalid identifiers, oversized responses and timeout refuse acceptance. No unknown response shape becomes silent empty success.

The account-list request runs on the host through this bounded owner-approved operation. It does not give n8n Internet access, expose a database/editor, register a source, fetch transactions or balances, write warehouse records, publish a workflow, change Alan or touch the working MCP connection. It does not claim a working ingestion pipeline. The next development dependency after authenticated listing is explicit provider observation/reconciliation semantics and transactional n8n batch wiring, followed by reviewed egress and restricted SQL transport.

Disposable HTTP checks exercise real local requests with synthetic keys and account fields, including header placement, redirect non-forwarding, error/status retention, malformed/oversized responses and a network deadline. Root lifecycle checks verify the actual private-file/KDF binding, permissions, successful audit persistence, failed-request persistence and refusal of both successful and failed replay. Tests make no live provider request and do not use real accounts or credentials.

## Transactional batch staging

`ingest.mjs` exports `stageBatch(pool, { sourceId, records, complete })` for a deterministic runner using a dedicated ingestion login. It locks an enabled source, stages at most 1000 records and 4 MB, and commits records and successful run accounting together. Unknown coverage defaults to `incomplete`; only an explicitly established complete window can be recorded as successful. The count records submitted input rows, including repeat observations.

A database error rolls back partial writes. After a confirmed rollback it attempts to record a bounded failure class, while retaining the original failure for private diagnosis. A lost commit acknowledgement is marked uncertain, destroys the connection and is never retried automatically. A failed connection can prevent failure-ledger persistence; absence of a run is not success. The source's previous successful retrieval remains available.

The module is not yet wired to the n8n child or Lunch Flow REST. Provider response schemas, timestamp semantics, account authorisation, completeness and cursors still need validation. Do not invent a provider revision timestamp to satisfy staging. The existing n8n child remains a row-staging primitive; pause its execution separately until it uses the source-fenced batch path.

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

This is a synthetic logical recovery check. It does not establish encrypted off-host backup storage, key recovery, scheduled backups, retention, deletion from backups, recovery time or recovery point guarantees. The accepted Hostinger weekly whole-VPS recovery is the initial disaster-recovery mechanism; more frequent independent backups remain a later improvement. A production restoration drill remains unperformed. Do not upload private dumps to CI or repository artifacts.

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
- Verify the accepted Hostinger weekly backup coverage before real installation; independent off-host backups are a later improvement.
- Validate through iMessage only after authenticated Alan access and eligible model configuration are established.

## Related resources

- [Milestone 6 checklist](/deploy/milestone-six/)
- [Approved deployment and operations](/deploy/automated-operations/)

The owner ran the approved probe and returned `stage=authenticated`, `account_count=37`, `account_id_type=integer`, `reported_total_matches=true`, `application_preserved=true` and `real_data_ingested=false`. Do not rerun the one-shot probe. The [next ingestion package](/deploy/private-sql-ingestion/) reuses the privately stored key after verifying this receipt. No credential is available to the Codex session.
