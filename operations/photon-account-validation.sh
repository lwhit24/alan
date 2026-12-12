#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
APP=3df5e24364d8d11070d8c8df071be64750f9849d
OLD=6f6aa0f1635e967c9bfcfe8bd438bcd3d26553fd
STATE=/var/lib/alan-deployment/photon-account-validation-v1
NAME=alan-photon-account-validation
stopped=false
scratch=
mode=${1:-run}
fail(){ printf '%s\n' "$1" >&2; exit 1; }
case "$mode" in run|check) ;; *) fail 'Use run or check.' ;; esac
test "$(id -u)" = 0
test "$(git -C /opt/alan/current rev-parse HEAD)" = "$OLD"
test -z "$(git -C /opt/alan/current status --porcelain --untracked-files=no)"
command -v alan-compose >/dev/null
for key in NOD_AUTH_TOKEN NOD_VAULT_KEY NOD_POSTGRES_PASSWORD DATABASE_URL; do
  test -z "${!key-}" || fail 'Unset shell credential overrides; retain the installation configuration.'
done
unset NOD_IMAGE_TAG NOD_ENV_FILE COMPOSE_PROJECT_NAME
compose_version=$(alan-compose version --short)
test "${compose_version#v}" = 5.8.1 || fail 'This helper requires the reviewed Docker Compose 5.8.1 CLI.'
alan-compose config --quiet
if test "$mode" = check; then
  test -f /var/lib/alan-deployment/update.lock || fail 'Existing maintenance lock is missing; check refused.'
  exec 9</var/lib/alan-deployment/update.lock
else
  install -d -m 700 /var/lib/alan-deployment
  exec 9>/var/lib/alan-deployment/update.lock
fi
flock -n 9 || fail 'Another maintenance operation is running.'
test ! -e "$STATE/attempt.json" && test ! -L "$STATE/attempt.json" || fail 'A validation attempt already exists. Do not replay uncertain operations; review the saved results first.'
test -z "$(docker ps -aq --filter name=^/$NAME$)" || fail 'A validation container already exists.'
test "$(alan-compose port server 4310)" = 127.0.0.1:4310
server=$(alan-compose ps --quiet server)
test -n "$server"
test "$(alan-compose exec -T server id -u)" = 1000
image=$(docker inspect --format '{{.Image}}' "$server")
[[ "$image" =~ ^sha256:[a-f0-9]{64}$ ]] || fail 'The original server image ID is invalid.'
test "$(docker image inspect --format '{{.Id}}' "$image")" = "$image" || fail 'The original image is not available locally.'
alan-compose exec -T server node --input-type=module <<'JS'
import pg from 'pg';
const p=new pg.Pool({connectionString:process.env.DATABASE_URL,max:1,query_timeout:5000,connectionTimeoutMillis:5000});
let client;
try {
  client=await p.connect();
  await client.query('BEGIN READ ONLY');
  const work=await client.query("SELECT EXISTS(SELECT 1 FROM turns WHERE owner_id='local-development' AND status IN ('queued','running','waiting')) AS present");
  const claim=await client.query("SELECT EXISTS(SELECT 1 FROM channel_inbox WHERE owner_id='local-development' AND provider='imessage' AND state='discarded' AND text='' AND receipt IS NULL AND channel IS NULL AND message_id IS NULL AND turn_id IS NULL) AS present");
  const active=work.rows[0].present,possibleClaim=claim.rows[0].present;
  console.info(JSON.stringify({event:'photon_validation_preflight',compose:'5.8.1',journal:'absent',diagnostic_container:'absent',active_work:active,possible_prior_claim:possibleClaim,retry_permitted:!active&&!possibleClaim}));
  if(active||possibleClaim) process.exitCode=1;
} catch { console.error('Validation database preflight failed; another attempt is not permitted.');process.exitCode=1; }
finally {if(client){await client.query('ROLLBACK').catch(()=>{});client.release();}await p.end();}
JS
if test "$mode" = check; then exit 0; fi
scratch=$(mktemp -d)
chmod 755 "$scratch"
cleanup(){
  result=$?
  trap - EXIT
  if $stopped; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    if docker inspect --format '{{.Image}}' "$server" | cmp -s - <(printf '%s\n' "$image"); then
      alan-compose up -d --no-deps --no-build --pull never --no-recreate --wait --wait-timeout 180 server || result=1
      test "$(alan-compose ps --quiet server)" = "$server" || result=1
    else
      printf 'The original server identity changed. Refusing an automatic restart.\n' >&2
      result=1
    fi
  fi
  test -z "$scratch" || rm -rf -- "$scratch"
  printf 'Validation ended; no application images or production configuration were changed. Existing safeguards were retained.\n'
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
curl -fsS --max-time 30 "https://raw.githubusercontent.com/lwhit24/alan/$APP/src/providers/photon/index.ts" -o "$scratch/index.ts"
printf '%s  %s\n' bf13f76043194e8f72b058cec6d13841c309bea6b9ba3f87c47ef399ac99263c "$scratch/index.ts" | sha256sum -c --status
curl -fsS --max-time 30 "https://raw.githubusercontent.com/lwhit24/alan/$APP/src/providers/photon/client.ts" -o "$scratch/client.ts"
printf '%s  %s\n' d5f4818f8f2150eaccf1e5fa380b89714dc2a68ed0ce71368518fea515708567 "$scratch/client.ts" | sha256sum -c --status
curl -fsS --max-time 30 "https://raw.githubusercontent.com/lwhit24/alan/$APP/src/providers/photon/config.ts" -o "$scratch/config.ts"
printf '%s  %s\n' 2d0b713762b4dcc32d36c54647e2d9356b052fcfc9995b08986a56599397c11d "$scratch/config.ts" | sha256sum -c --status
curl -fsS --max-time 30 "https://raw.githubusercontent.com/lwhit24/alan/$APP/src/ports/failure-log.ts" -o "$scratch/failure-log.ts"
printf '%s  %s\n' ba5849e86484111dae4c100541864814d72739aee1fa7bb2db09fa6eaeec5bd8 "$scratch/failure-log.ts" | sha256sum -c --status
cat > "$scratch/probe.mts" <<'PHOTON_PROBE'
import { createClient } from '@photon-ai/advanced-imessage';
import { createServer } from 'node:http';
import { open } from 'node:fs/promises';
import pg from 'pg';
import { openVaultValue } from '/app/src/server/vault-crypto.ts';
import { parseCredentialKey } from '/app/src/providers/environment/key-store.ts';
import { createPhotonTransport } from '/app/src/providers/photon/index.ts';

const state = '/validation/attempt.json';
const pool = new pg.Pool({connectionString:process.env.DATABASE_URL,max:2,query_timeout:5000,connectionTimeoutMillis:5000});
let transport: ReturnType<typeof createPhotonTransport> | undefined;
let server: ReturnType<typeof createServer> | undefined;
let busy = false;
let finished = false;
let nativeCreated = 0;
const started = Date.now();
const results: Record<string,string> = {};
const journal = await open(state,'wx',0o600).catch(async()=>{console.info(JSON.stringify({event:'photon_validation_result',operation:'journal',outcome:'refused',durationMs:0}));await pool.end();process.exit(1)});
async function save() {
  await journal.truncate(0);
  await journal.write(JSON.stringify({version:1,results}),0,'utf8');
  await journal.sync();
}
function report(operation:string,outcome:string,at:number) {
  console.info(JSON.stringify({event:'photon_validation_result',operation,outcome,durationMs:Math.min(120000,Math.round(performance.now()-at))}));
}
async function stop(code:number) {
  if (finished) return;
  finished=true;
  clearTimeout(deadline);
  server?.close();
  server?.closeAllConnections();
  await transport?.close().catch(()=>{});
  await journal.close().catch(()=>{});
  await pool.end().catch(()=>{});
  process.exitCode=code;
}
const deadline=setTimeout(()=>{void stop(2)},120000);
process.once('SIGTERM',()=>{void stop(2)});
process.once('SIGINT',()=>{void stop(2)});
try {
  await save();
  const active = await pool.query("SELECT 1 FROM turns WHERE owner_id='local-development' AND status IN ('queued','running','waiting') LIMIT 1");
  if(active.rowCount) throw Error('active_work');
  const channels = await pool.query("SELECT owner_id,ciphertext FROM channel_settings WHERE owner_id='local-development' AND provider='imessage' AND enabled=true");
  if(channels.rowCount!==1 || channels.rows[0].owner_id!=='local-development') throw Error('configuration');
  const row=channels.rows[0];
  const settings=JSON.parse(openVaultValue(parseCredentialKey(process.env.NOD_VAULT_KEY ?? ''),['nod-channel-settings-v1',row.owner_id,'imessage'],row.ciphertext));
  transport=createPhotonTransport(settings,{createClient(options){
    const client=createClient(options);
    const get=client.messages.get.bind(client.messages);
    client.messages.get=async id=>{const value=await get(id);nativeCreated=value.dateCreated.getTime();return value;};
    return client;
  }});
  if(transport.channels[0]?.status!=='configured') throw Error('configuration');
  server=createServer((request,response)=>{
    void (async()=>{
      if(request.method!=='POST'||request.url!=='/api/webhooks/imessage'||busy||finished){response.writeHead(503).end();return;}
      busy=true;
      try {
        const parts:Buffer[]=[];let size=0;
        for await(const part of request){size+=part.length;if(size>262144){response.writeHead(413).end();return;}parts.push(Buffer.from(part));}
        const result=await transport!.receive({channelId:'imessage',method:'POST',headers:request.headers,query:{},body:Buffer.concat(parts)});
        const messages=result.messages??[];
        if(result.status!==200||messages.length!==1){response.writeHead(result.status).end();return;}
        const message=messages[0]!;
        if(message.attachments?.length||message.sentAt.getTime()<started-1000||Math.abs(Date.now()-message.sentAt.getTime())>120000){response.writeHead(422).end();return;}
        const at=performance.now();
        await transport!.validateInbound!(message);
        if(nativeCreated<started-1000||Math.abs(Date.now()-nativeCreated)>120000) throw Error('stale_native_message');
        report('ownership','verified',at);
        if(finished) throw Error('deadline');
        const source=`channel:imessage:${message.accountId}:${message.messageId}`;
        const inserted=await pool.query(`INSERT INTO channel_inbox(source_id,provider,account_id,sender_id,thread_id,text,received_at,state,owner_id,channel,receipt,acknowledgements)
          VALUES($1,'imessage',$2,$3,$4,'',$5,'discarded',$6,NULL,NULL,'{}') ON CONFLICT(source_id) DO NOTHING RETURNING source_id`,[source,message.accountId,message.senderId,message.threadId,message.sentAt,row.owner_id]);
        if(inserted.rowCount!==1){response.writeHead(409).end();return;}
        results.receipt='claimed';await save();
        response.writeHead(200,{'content-type':'application/json'}).end('{}');
        for(const operation of ['read','received','reply'] as const){
          if(finished) throw Error('deadline');
          results[operation]='started';await save();
          if(finished) throw Error('deadline');
          const beginning=performance.now();
          if(operation==='reply') await transport!.post({channelId:'imessage',accountId:message.accountId,threadId:message.threadId,text:'Alan iMessage connection test: received and replied successfully.',replyToMessageId:message.messageId,idempotencyKey:`account-validation:${source}`});
          else await transport!.acknowledge!(message,operation);
          results[operation]='accepted';await save();report(operation==='received'?'tapback':operation,'accepted',beginning);
        }
        await stop(0);clearTimeout(deadline);
      } catch (cause) {
        if(cause instanceof Error && ['stale_native_message','deadline'].includes(cause.message)) console.info(JSON.stringify({event:'photon_validation_result',operation:'receipt',outcome:'refused',category:cause.message,durationMs:0}));
        if(!response.headersSent) response.writeHead(503).end();
        results.failure='stopped_without_retry';await save().catch(()=>{});
        report('validation','stopped_without_retry',performance.now());
        await stop(1);clearTimeout(deadline);
      } finally {if(!results.receipt)busy=false;}
    })();
  });
  await new Promise<void>((resolve,reject)=>{server!.once('error',reject);server!.listen(4310,'0.0.0.0',resolve)});
  console.info(JSON.stringify({event:'photon_validation_ready',timeoutSeconds:120,instruction:'Send one fresh text iMessage from the configured owner to the existing shared line.'}));
} catch (cause) {
  const category=cause instanceof Error && ['active_work','configuration'].includes(cause.message)?cause.message:'configuration_read';
  console.info(JSON.stringify({event:'photon_validation_result',operation:'preflight',outcome:'refused',category,durationMs:0}));
  await stop(1);clearTimeout(deadline);
}

PHOTON_PROBE
chmod 644 "$scratch/"*.ts "$scratch/probe.mts"
docker cp "$server:/app/node_modules/@photon-ai/advanced-imessage/dist/index.js" "$scratch/sdk.js" >/dev/null
python3 - "$scratch/sdk.js" <<'PY'
from pathlib import Path
import hashlib,sys
p=Path(sys.argv[1]);b=p.read_bytes()
assert hashlib.sha256(b).hexdigest()=='a95717690f9cccd75e6979bc3aae64d2cdff54a3b41ccb018abbd26adc5a5bac','The installed SDK differs from the reviewed 1.0.0 build.'
s=b.decode().replace('function idempotencyMiddleware() {','function idempotencyMiddleware(mutationKey) {').replace('metadata.set("x-idempotency-key", generateIdempotencyKey());','metadata.set("x-idempotency-key", mutationKey ? mutationKey(call.method.path) : generateIdempotencyKey());').replace('factory.use(idempotencyMiddleware())','factory.use(idempotencyMiddleware(options.mutationKey))').replace('autoIdempotency: options.autoIdempotency,','autoIdempotency: options.autoIdempotency,\n    mutationKey: options.mutationKey,')
assert hashlib.sha256(s.encode()).hexdigest()=='e5d9890466a56c4d1c1d556015680cd82c6fd45219519ca020b7e3f1b96c29f5','The SDK metadata extension differs from the reviewed patch.'
p.write_text(s)
PY
chmod 644 "$scratch/sdk.js"
install -d -m 700 -o 1000 -g 1000 "$STATE"
cat > "$scratch/no-build.yaml" <<YAML
services:
  server:
    build: !reset null
    image: "$image"
    pull_policy: never
YAML
alan-compose --file "$scratch/no-build.yaml" config --format json | python3 -c '
import json,sys
s=json.load(sys.stdin)["services"]["server"]
assert "build" not in s, "The probe service still has a build definition."
assert s["pull_policy"] == "never", "The probe pull policy is not never."
assert s["image"] == sys.argv[1], "The probe image does not match the original image ID."
' "$image"
run_options=(-T --rm --no-deps --pull never --name "$NAME" --service-ports
  -v "$STATE:/validation" -v "$scratch/probe.mts:/app/photon-validation.mts:ro"
  -v "$scratch/index.ts:/app/src/providers/photon/index.ts:ro"
  -v "$scratch/client.ts:/app/src/providers/photon/client.ts:ro"
  -v "$scratch/config.ts:/app/src/providers/photon/config.ts:ro"
  -v "$scratch/failure-log.ts:/app/src/ports/failure-log.ts:ro"
  -v "$scratch/sdk.js:/app/node_modules/@photon-ai/advanced-imessage/dist/index.js:ro"
  --entrypoint node)
alan-compose --file "$scratch/no-build.yaml" run "${run_options[@]}" --help >/dev/null
alan-compose up -d --no-deps --no-build --pull never --no-recreate --wait --wait-timeout 180 --help >/dev/null
printf 'Stopping the normal server for a bounded diagnostic maintenance window. Wait for the ready message before sending one text iMessage.\n'
stopped=true
alan-compose stop server
test "$(docker image inspect --format '{{.Id}}' "$image")" = "$image"
timeout --signal=TERM --kill-after=5s 135s alan-compose --file "$scratch/no-build.yaml" run "${run_options[@]}" server --import tsx /app/photon-validation.mts
