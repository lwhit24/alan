#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
OLD=2ed733daa22f69197fc08b6f3186d1d239bb45d5
TARGET=acae1ebcc7727c0b4a6e66a0dbdb3a55f82428b8
STATE=/var/lib/alan-deployment/pr8-$TARGET
ACTIVE=$(readlink -f /opt/alan/current)
BUILD=/opt/alan/build-$TARGET
MODE=${1:-update}
case "$MODE" in update|verify|rollback|diagnostics|counts) ;; *) printf "Use update, verify, rollback, diagnostics or counts.\n" >&2; exit 1 ;; esac
STAGE=preflight
trap 'printf "Operation stopped at stage=%s. Retain the snapshot and images; use the pinned rollback mode if needed.\n" "$STAGE" >&2' ERR
fail() { printf '%s\n' "$1" >&2; exit 1; }
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
command -v alan-compose >/dev/null
command -v python3 >/dev/null
command -v flock >/dev/null
command -v sha256sum >/dev/null
command -v curl >/dev/null
unset COMPOSE_PROJECT_NAME NOD_IMAGE_TAG NOD_ENV_FILE
for name in NOD_AUTH_TOKEN NOD_VAULT_KEY NOD_POSTGRES_PASSWORD DATABASE_URL; do
  test -z "${!name-}" || fail 'Unset shell secret/database overrides; keep the existing installation .env.'
done
compose_version=$(alan-compose version --short)
test "${compose_version#v}" = 5.8.1 || fail 'This helper requires the reviewed Docker Compose 5.8.1 CLI.'
alan-compose config --quiet
alan-compose up -d --no-deps --no-build --pull never --no-recreate --wait --wait-timeout 180 --help >/dev/null
alan-compose up -d --no-deps --no-build --pull never --force-recreate --wait --wait-timeout 180 --help >/dev/null
alan-compose stop --help >/dev/null
alan-compose start --help >/dev/null
alan-compose ps --quiet --help >/dev/null
alan-compose port --help >/dev/null
alan-compose exec -T --help >/dev/null
alan-compose logs --since 10m --no-color --no-log-prefix --help >/dev/null
install -d -m 700 /var/lib/alan-deployment
exec 9>/var/lib/alan-deployment/update.lock
flock -n 9 || fail 'Another Alan update is already running.'
test -z "$(docker ps -aq --filter name=^/alan-photon-account-validation$)" || fail 'A diagnostic container remains. Review it before updating.'

volumes() {
  docker inspect --format '{{range .Mounts}}{{if eq .Type "volume"}}{{printf "%s=%s\n" .Destination .Name}}{{end}}{{end}}' "$1" | LC_ALL=C sort
}

runtime_start() {
  alan-compose up -d --no-deps --no-build --pull never --no-recreate --wait --wait-timeout 180 browser workspace
}

quiet() {
  test "$(alan-compose exec -T postgres psql -X -U nod -d nod -Atqc "SELECT (SELECT count(*) FROM turns WHERE status='running')+(SELECT count(*) FROM approvals WHERE status='executing')+(SELECT count(*) FROM channel_outbox WHERE state='sending')")" = 0 || fail 'Active work or uncertain in-flight delivery remains. Stop work and inspect delivery before updating.'
}

snapshot_verify() {
  local snapshot=$1
  test "$(cat "$snapshot/complete")" = alan-pr8-snapshot-v1 || return 1
  test "$(cat "$snapshot/source-commit")" = "$OLD" || return 1
  (cd "$snapshot" && sha256sum --check --status checksums.sha256) || return 1
  alan-compose exec -T postgres pg_restore --list < "$snapshot/postgres.dump" > /dev/null || return 1
  alan-compose exec -T postgres pg_restore --file=/dev/null < "$snapshot/postgres.dump" || return 1
  while read -r volume; do
    test -n "$volume" || return 1
    tar -tzf "$snapshot/$volume.tar.gz" > /dev/null || return 1
  done < "$snapshot/volumes"
  cmp "$snapshot/.env" "$ACTIVE/deployment/self-host/.env" || return 1
}

snapshot_take() {
  local snapshot="$STATE/pre-update" volume helper
  test ! -e "$snapshot" || fail 'A snapshot attempt already exists; inspect it rather than overwrite it.' || return 1
  mkdir -m 700 "$snapshot" || return 1
  cp "$ACTIVE/deployment/self-host/.env" "$snapshot/.env" || return 1
  printf '%s\n' "$OLD" > "$snapshot/source-commit" || return 1
  cp "$STATE/all-volumes.before" "$snapshot/mounts" || return 1
  alan-compose config > "$snapshot/compose.resolved.yaml" || return 1
  alan-compose exec -T postgres pg_dump -U nod -d nod --format=custom > "$snapshot/postgres.dump" || return 1
  helper=$(cat "$STATE/server.image") || return 1
  awk -F= 'NF==2 && $2!="" && $1!="/var/lib/postgresql/data" {print $2}' "$STATE/all-volumes.before" | LC_ALL=C sort -u > "$snapshot/volumes" || return 1
  while read -r volume; do
    [[ "$volume" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || fail 'Invalid volume identity.' || return 1
    docker run --rm --pull never --network none --read-only --user 0:0 --cap-drop ALL --cap-add DAC_OVERRIDE --security-opt no-new-privileges:true --mount "type=volume,src=$volume,dst=/data,readonly" --entrypoint tar "$helper" -C /data -czf - . > "$snapshot/$volume.tar.gz" || return 1
  done < "$snapshot/volumes"
  printf 'alan-pr8-snapshot-v1\n' > "$snapshot/complete" || return 1
  (cd "$snapshot" && sha256sum .env source-commit mounts compose.resolved.yaml postgres.dump volumes complete ./*.tar.gz > checksums.sha256) || return 1
  snapshot_verify "$snapshot" || return 1
  sync -f "$snapshot" || return 1
  printf '%s\n' "$snapshot" > "$STATE/snapshot" || return 1
  sync -f "$STATE" || return 1
}

server_replace() {
  alan-compose up -d --no-deps --no-build --pull never --force-recreate --wait --wait-timeout 180 server
}

image_tag() {
  python3 - "$STATE" "$1" <<'PY'
from pathlib import Path
import os, re, sys, tempfile
state = Path(sys.argv[1])
mode = sys.argv[2]
snapshot = Path(state.joinpath('snapshot').read_text().strip())
saved = snapshot.joinpath('.env').read_bytes()
p = Path('/opt/alan/current/deployment/self-host/.env')
current = p.read_bytes()
pattern = rb'(?m)^NOD_IMAGE_TAG=[^\r\n]*'
assert len(re.findall(pattern, saved)) == len(re.findall(pattern, current)) == 1, 'Expected one existing image-tag setting.'
if mode == 'verify':
    assert re.sub(pattern, b'', saved) == re.sub(pattern, b'', current), 'Non-tag configuration differs from the snapshot.'
    expected = b'NOD_IMAGE_TAG=' + state.joinpath('target-source').read_text().strip().encode()
    assert re.findall(pattern, current) == [expected], 'The target image tag is not configured.'
else:
    if mode == 'apply':
        assert current == saved, 'Configuration changed after the snapshot.'
        tag = b'NOD_IMAGE_TAG=' + state.joinpath('target-source').read_text().strip().encode()
    else:
        assert mode == 'rollback'
        tag = re.findall(pattern, saved)[0]
    updated = re.sub(pattern, lambda _: tag, current)
    assert re.sub(pattern, b'', current) == re.sub(pattern, b'', updated)
    fd, name = tempfile.mkstemp(prefix='.env.pr8-', dir=p.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, p)
    finally:
        temporary.unlink(missing_ok=True)
    print('Existing configuration retained; only its image tag was changed.')
PY
}

verify() {
  STAGE=verify
  test "$(git -C "$ACTIVE" rev-parse HEAD)" = "$TARGET"
  image_tag verify
  snapshot=$(cat "$STATE/snapshot")
  (cd "$snapshot" && sha256sum --check --status checksums.sha256)
  sha256sum --check --status "$STATE/compose-wrapper.sha256"
  server=$(alan-compose ps --quiet server)
  test -n "$server"
  test "$(docker inspect --format '{{.Image}}' "$server")" = "$(cat "$STATE/new-server.image")"
  test "$(docker inspect --format '{{.State.Health.Status}}' "$server")" = healthy
  for service in browser workspace postgres runtime workspace-network; do
    test "$(alan-compose ps --quiet "$service")" = "$(cat "$STATE/$service.container")"
  done
  for service in server browser workspace postgres runtime workspace-network; do
    container=$(alan-compose ps --quiet "$service")
    test "$(docker inspect --format '{{.State.Running}}' "$container")" = true
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container")
    test "$health" = none || test "$health" = healthy
  done
  if test -s "$STATE/https.container"; then
    test "$(alan-compose ps --quiet https)" = "$(cat "$STATE/https.container")"
  fi
  volumes "$server" > "$STATE/server-volumes.after"
  cmp "$STATE/server-volumes.before" "$STATE/server-volumes.after"
  : > "$STATE/all-volumes.after"
  for service in server browser workspace postgres runtime workspace-network https; do
    container=$(alan-compose ps --quiet "$service")
    if test -n "$container"; then volumes "$container" >> "$STATE/all-volumes.after"; fi
  done
  LC_ALL=C sort -u -o "$STATE/all-volumes.after" "$STATE/all-volumes.after"
  cmp "$STATE/all-volumes.before" "$STATE/all-volumes.after"
  docker inspect --format '{{json .Config.Env}}' "$server" > "$STATE/server-env.after.json"
  python3 - "$STATE" <<'PYENV'
from pathlib import Path
import json, sys
p = Path(sys.argv[1])
normalize = lambda name: sorted(x for x in json.loads(p.joinpath(name).read_text()) if not x.startswith('NOD_IMAGE_TAG='))
assert normalize('server-env.before.json') == normalize('server-env.after.json'), 'Container configuration changed.'
PYENV
  test "$(alan-compose exec -T postgres psql -X -U nod -d nod -Atqc "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND ((table_name='preferences' AND column_name='assistant_name') OR (table_name='messages' AND column_name='assistant_reaction_status'))")" = 2
  public=$(cat "$STATE/public-url")
  authority=$(python3 - "$public" <<'PY'
import re, sys, urllib.parse
u = urllib.parse.urlsplit(sys.argv[1])
assert u.scheme == 'https' and re.fullmatch(r'[A-Za-z0-9.-]+(?::443)?', u.netloc)
assert not u.username and not u.password and u.path in ('', '/') and not u.query and not u.fragment
print(u.netloc)
PY
)
  test "$(curl --silent --show-error --max-time 15 --output /dev/null --write-out '%{http_code}' --header "Host: $authority" http://127.0.0.1:4310/api/session)" = 401
  test "$(curl --silent --show-error --max-time 15 --output /dev/null --write-out '%{http_code}' "${public%/}/api/session")" = 401
  printf 'Verified target %s; existing non-tag configuration, runtime containers and server volumes retained.\n' "$TARGET"
}

case "$MODE" in
  counts)
    alan-compose exec -T postgres psql -X -U nod -d nod -c "SELECT CASE WHEN COALESCE((details->>'dispatchedRequests')::int,0)>0 THEN 'dispatch' ELSE 'usage' END AS kind,COALESCE(details->>'operation','unknown') AS operation,count(*) AS records,COALESCE(sum((details->>'dispatchedRequests')::int),0) AS dispatched FROM model_usage WHERE owner_id='local-development' AND created_at>=now()-interval '10 minutes' GROUP BY 1,2 ORDER BY 1,2"
    alan-compose exec -T postgres psql -X -U nod -d nod -c "WITH latest AS (SELECT id FROM turns WHERE owner_id='local-development' AND source='user' AND NOT background ORDER BY created_at DESC,id DESC LIMIT 1) SELECT COALESCE(m.details->>'operation','unknown') AS operation,count(*) AS records,COALESCE(sum((m.details->>'dispatchedRequests')::int),0) AS dispatched FROM model_usage m JOIN latest l ON l.id=m.turn_id WHERE m.owner_id='local-development' GROUP BY 1 ORDER BY 1"
    exit 0 ;;
  diagnostics)
    STAGE=diagnostics
    alan-compose logs --since 10m --no-color --no-log-prefix server 2>&1 | python3 -c '
import json, sys, math
allowed = {
 "photon_inbound_rejected": {"envelope", "event", "message_id", "direction", "platform", "sender", "owner", "space", "line", "direct_message", "timestamp", "content", "empty_content", "signature", "json", "native_lookup", "native_not_found", "native_message_id", "native_flags", "native_chat", "native_sender", "native_line"},
 "channel_inbound_dropped": {"invalid_message", "channel_inactive", "not_linked", "receipt_identity"}
}
operations = ["message lookup", "reply lookup", "reaction lookup", "acknowledgement", "read", "tapback", "send", "reaction", "attachment upload", "attachment download", "token exchange"]
categories = ["DEADLINE_EXCEEDED", "NOT_FOUND", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED", "UNAVAILABLE", "addressNotFound", "attachmentNotFound", "attachmentNotReady", "chatNotFound", "contentDuplicateExceeded", "dailyLimitExceeded", "databaseError", "duplicateMessage", "groupIconNotFound", "internalError", "invalidArgument", "messageNotFound", "missing_message_id", "networkError", "operationNotSupported", "pollNotFound", "preconditionFailed", "privateApiUnavailable", "recipientCoolingDown", "recipientLimitExceeded", "recipientLocked", "sendReceiveRatioExceeded", "send_error", "serviceUnavailable", "sharedFriendLocationNotFound", "timeout", "tokenBlocked", "tokenExpired", "token_http", "token_response", "token_transport", "unauthenticated", "unauthorized", "unknown", "uploadRateExceeded"]
def numeric(value, maximum, minimum=0):
 return type(value) in (int,float) and minimum <= value <= maximum and math.isfinite(value)
for line in sys.stdin:
 try:
  value = json.loads(line)
 except (ValueError, TypeError):
  continue
 if not isinstance(value, dict):
  continue
 event, code = value.get("event"), value.get("code")
 if isinstance(event, str) and isinstance(code, str) and code in allowed.get(event, set()):
  print(json.dumps({"event": event, "code": code}))
 elif event == "photon_operation_failed" and value.get("operation") in operations and value.get("stage") in ["ownership","token","sdk_validation","transport","rpc","sdk_response","sdk","delivery"] and value.get("category") in categories:
  result = {key: value[key] for key in ["event","operation","stage","category"]}
  for key, low, high in [("grpcCode",0,16),("httpStatus",100,599),("nativeStatus",0,65535)]:
   if type(value.get(key)) is int and low <= value[key] <= high: result[key] = value[key]
  if value.get("field") == "chat": result["field"] = "chat"
  print(json.dumps(result))
 elif event == "photon_operation_timing" and value.get("operation") in operations and value.get("outcome") in ["success","failure"] and numeric(value.get("durationMs"),120000):
  print(json.dumps({key:value[key] for key in ["event","operation","outcome","durationMs"]}))
 elif event == "channel_processing_timing" and value.get("channel") == "imessage" and value.get("stage") in ["webhook","signature","durable_intake","model_execution","outbound"] and numeric(value.get("durationMs"),86400000):
  print(json.dumps({key:value[key] for key in ["event","channel","stage","durationMs"]}))
'
    exit 0 ;;
  verify) verify; exit 0 ;;
  rollback)
    STAGE=rollback
    test "$(cat "$STATE/old-source")" = "$OLD"
    current=$(git -C "$ACTIVE" rev-parse HEAD)
    test "$current" = "$OLD" || test "$current" = "$TARGET"
    test -z "$(git -C "$ACTIVE" status --porcelain --untracked-files=no)"
    quiet
    test "$(docker image inspect --format '{{.Id}}' "$(cat "$STATE/server.image")")" = "$(cat "$STATE/server.image")"
    alan-compose stop server
    git -C "$ACTIVE" checkout --detach "$OLD"
    if test -f "$STATE/snapshot"; then image_tag rollback; fi
    old_tag=$(python3 - "$STATE" <<'PYTAG'
from pathlib import Path
import re, sys
state=Path(sys.argv[1])
backup=Path(state.joinpath('snapshot').read_text().strip())
values=re.findall(r'(?m)^NOD_IMAGE_TAG=([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})$',backup.joinpath('.env').read_text())
assert len(values)==1, 'Invalid saved image tag.'
print(values[0])
PYTAG
)
    docker image tag "$(cat "$STATE/server.image")" "nod-server:$old_tag"
    alan-compose config --quiet
    runtime_start
    server_replace
    test "$(docker inspect --format '{{.Image}}' "$(alan-compose ps --quiet server)")" = "$(cat "$STATE/server.image")"
    volumes "$(alan-compose ps --quiet server)" > "$STATE/server-volumes.rollback"
    cmp "$STATE/server-volumes.before" "$STATE/server-volumes.rollback"
    test "$(docker inspect --format '{{.State.Health.Status}}' "$(alan-compose ps --quiet server)")" = healthy
    if test -s "$STATE/https.container"; then alan-compose start https; fi
    printf 'Old server restored on current volumes. Both additive PR8 columns and current data were retained; no schema downgrade or database rewind was performed. Pre-update snapshot remains available for fresh-project disaster recovery.\n'
    exit 0 ;;
  update) ;;
  *) fail 'Use update, verify, rollback, diagnostics or counts.' ;;
esac

if test -f "$STATE/completed"; then verify; exit 0; fi
test "$(git -C "$ACTIVE" rev-parse HEAD)" = "$OLD"
test -z "$(git -C "$ACTIVE" status --porcelain --untracked-files=no)"
test "$(alan-compose port server 4310)" = 127.0.0.1:4310
test ! -f "$STATE/snapshot" || fail 'An earlier attempt reached maintenance. Use verify or rollback before starting another update.'
quiet
install -d -m 700 "$STATE"
sha256sum "$(command -v alan-compose)" > "$STATE/compose-wrapper.sha256"
printf '%s\n' "$OLD" > "$STATE/old-source"
printf '%s\n' "$TARGET" > "$STATE/target-source"
for service in server browser workspace postgres runtime workspace-network; do
  container=$(alan-compose ps --quiet "$service")
  test -n "$container"
  if test -f "$STATE/$service.container"; then
    test "$(cat "$STATE/$service.container")" = "$container"
  else
    printf '%s\n' "$container" > "$STATE/$service.container"
    docker inspect --format '{{.Image}}' "$container" > "$STATE/$service.image"
  fi
done
for service in server browser workspace; do
  test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$(cat "$STATE/$service.image")")" = linux/amd64
done
volumes "$(cat "$STATE/server.container")" > "$STATE/server-volumes.before"
: > "$STATE/all-volumes.before"
for service in server browser workspace postgres runtime workspace-network https; do
  container=$(alan-compose ps --quiet "$service")
  if test -n "$container"; then
    volumes "$container" >> "$STATE/all-volumes.before"
    if test "$service" = https; then printf '%s\n' "$container" > "$STATE/https.container"; fi
  fi
done
LC_ALL=C sort -u -o "$STATE/all-volumes.before" "$STATE/all-volumes.before"
docker inspect --format '{{json .Config.Env}}' "$(cat "$STATE/server.container")" > "$STATE/server-env.before.json"
alan-compose exec -T server node -e 'process.stdout.write(process.env.NOD_PUBLIC_URL ?? "")' > "$STATE/public-url"
test -s "$STATE/public-url"
df -h /opt/alan /var/backups/alan
docker system df

STAGE=build
git -C "$ACTIVE" fetch origin main:refs/remotes/origin/main
git -C "$ACTIVE" merge-base --is-ancestor "$TARGET" origin/main
test -z "$(git -C "$ACTIVE" diff "$OLD" "$TARGET" -- Dockerfile.browser Dockerfile.workspace package.json pnpm-lock.yaml pnpm-workspace.yaml patches src/providers/agent-browser src/providers/container-browser src/providers/docker src/providers/process.ts)" || fail 'Runtime inputs changed; server-only reuse was not qualified.'
if test -e "$BUILD"; then
  test "$(git -C "$BUILD" rev-parse HEAD)" = "$TARGET"
  test -z "$(git -C "$BUILD" status --porcelain --untracked-files=no)"
else
  git -C "$ACTIVE" worktree add --detach "$BUILD" "$TARGET"
fi
if test -f "$STATE/prepared"; then
  test "$(docker image inspect --format '{{.Id}}' "nod-server:$TARGET")" = "$(cat "$STATE/new-server.image")"
else
  docker buildx build --load --platform linux/amd64 --progress plain --file "$BUILD/deployment/self-host/Dockerfile" --tag "nod-server:$TARGET" "$BUILD"
  test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "nod-server:$TARGET")" = linux/amd64
  docker image inspect --format '{{.Id}}' "nod-server:$TARGET" > "$STATE/new-server.image"
  touch "$STATE/prepared"
fi
for service in browser workspace; do
  docker image tag "$(cat "$STATE/$service.image")" "nod-$service:$TARGET"
  test "$(docker image inspect --format '{{.Id}}' "nod-$service:$TARGET")" = "$(cat "$STATE/$service.image")"
done

test "$(readlink -f /opt/alan/current)" = "$ACTIVE"
STAGE=snapshot
quiet
if test -s "$STATE/https.container"; then alan-compose stop https; fi
alan-compose stop server browser workspace
if ! (set -Eeuo pipefail; snapshot_take); then
  rm -f "$STATE/pre-update/complete"
  alan-compose up -d --no-deps --no-build --pull never --no-recreate --wait --wait-timeout 180 browser workspace server
  if test -s "$STATE/https.container"; then alan-compose start https; fi
  fail 'Snapshot verification failed. Unchanged old containers restarted; retain the failed snapshot for inspection.'
fi
STAGE=replace
git -C "$ACTIVE" checkout --detach "$TARGET"
image_tag apply
alan-compose config --quiet
runtime_start
server_replace
if test -s "$STATE/https.container"; then alan-compose start https; fi
verify
touch "$STATE/completed"
alan-compose ps
printf 'Update complete. Check history, settings and saved connections in the web interface; send one fresh owner iMessage. Resume only the work you deliberately paused.\n'
