import argparse
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path


PROBE_REVISION = '13156e42b7e259ff2b0d863cf0f7dc0f13a03c76'
PROBE_SHA256 = 'dc2ebd0c9bc90b37e740c8fcd0dae87e5ecad249be489abf0f2ce6729524dba2'
PINS = {'financial.sql': 'fb76e5c412ff065a6e3938b5caa19442f5eff104bcd60c08ad8a6457f5c8ced7', 'financial-collector.mjs': 'a060f0fc6008cc093e5b0d02f7aede4cbb9c4e97ed0ddc31b86698080d2e8532', 'financial-workflow.mjs': '045ebdc8c7af2a4f781085089a2c06d73cfe5b13c0910214a30c98529c9b54c4', 'financial-n8n-run.mjs': '853610c6bc1cbf352030db67d67544c4937e729570d365723047cd93775aeba0', 'sql-mcp-financial.mjs': '720622bb38081c0fa7b81513b7334d85a9e1e82fb43e55d85f6d623b86c74ebd'}
STATE = Path('/var/lib/alan-financial-ingest')
CODE = Path('/opt/alan-financial-ingest')
CANDIDATE = 'alan-financial-sql-candidate'


class Refused(Exception):
    def __init__(self, code):
        self.code = code


def require(condition, code):
    if not condition:
        raise Refused(code)


def download(url, checksum):
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, 'source_redirect_refused')
        content = response.read(65537)
    require(len(content) <= 65536 and hashlib.sha256(content).hexdigest() == checksum, 'source_checksum')
    return content


def load_probe():
    content = download('https://raw.githubusercontent.com/lwhit24/alan/' + PROBE_REVISION + '/deployment/personal-data/financial-probe.py', PROBE_SHA256)
    namespace = {'__name__': 'verified_financial_probe'}
    exec(compile(content, '<verified-financial-probe>', 'exec'), namespace)
    return namespace


def accepted_backup(value):
    backup = datetime.date.fromisoformat(value)
    require(0 <= (datetime.datetime.now(datetime.timezone.utc).date()-backup).days <= 8, 'backup_date_stale')
    return value


def installation_class(working):
    working['Activation'].__init__.__globals__['CODE'] = CODE

    class FinancialInstallation(working['Activation']):
        def save(self, stage):
            self.record['stage'] = stage
            self.m['atomic'](STATE / 'installation.json', self.record)
            print(json.dumps({'ok': True, 'stage': stage}), flush=True)

        def files(self):
            for name, checksum in self.record['files'].items():
                path = CODE / name
                self.m['trusted'](path)
                require(hashlib.sha256(path.read_bytes()).hexdigest() == checksum, 'financial_source_changed')
            self.engine.check_files()

        def create(self, *args, **kwargs):
            self.files()
            return super().create(*args, **kwargs)

        def matching(self, name):
            if name != 'financial-sql' or 'gateway_network_variants' not in self.record:
                return super().matching(name)
            expected = self.record['containers'][name]
            actual = self.m['inspect_container'](expected['id'])
            require(self.m['preserved'](actual) == {key: value for key, value in expected.items() if key != 'networks'}, 'financial_gateway_changed')
            require(self.networks(expected['id']) in self.record['gateway_network_variants'], 'financial_gateway_network_changed')
            return actual

        def run(self, name, value=None, timeout=120):
            identity = self.matching(name)['id']
            result = subprocess.run(['docker', '--host=unix:///var/run/docker.sock', 'start', '-a', '-i', identity], input=None if value is None else json.dumps(value).encode(), capture_output=True, timeout=timeout, env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'})
            require(len(result.stdout) <= 4 * 1024 * 1024, 'financial_worker_output_limit')
            try:
                output = json.loads(result.stdout)
            except (ValueError, UnicodeError):
                raise Refused('financial_worker_output_invalid') from None
            require(isinstance(output, dict), 'financial_worker_output_contract')
            status = json.loads(self.docker('inspect', '--format', '{{json .State}}', identity))
            if result.returncode or status['Running'] or status['ExitCode'] or status['OOMKilled']:
                error = Refused('financial_worker_failed')
                allowed = {'financial_capture_request_invalid','financial_window_contract_changed','financial_capture_size_limit','balance_contract_changed','transactions_contract_changed','transaction_account_scope_mismatch','transaction_fields_changed','provider_timeout','provider_transport_error','provider_redirect_refused','provider_http_error','response_content_type','response_size_limit','provider_body_transport_error','response_json_invalid','financial_collection_failed','n8n_operation_failed'}
                if output.get('code') in allowed:
                    error.worker_code = output['code']
                if type(output.get('http_status')) is int and 100 <= output['http_status'] <= 599:
                    error.http_status = output['http_status']
                if re.fullmatch('[A-Z0-9]{5}', output.get('error_class') or ''):
                    error.sqlstate = output['error_class']
                raise error
            return output

        def prepare(self, revision, prior, account, context, source_files, legacy, backup_date):
            m = self.m
            accepted_backup(backup_date)
            require(set(source_files) == set(PINS) and all(hashlib.sha256(value).hexdigest() == PINS[name] for name,value in source_files.items()), 'financial_payload_checksum')
            require(context.m['production_snapshot']() == prior['application_before'], 'application_changed')
            for path in [STATE,CODE]:
                m['trusted'](path.parent, directory=True)
                require(not path.exists() and not path.is_symlink(), 'financial_installation_exists')
                require(os.stat(path.parent).st_dev == os.stat('/').st_dev, 'financial_backup_filesystem')
            require(not self.docker('ps','-aq','--filter','name=^/alan-personal-financial-').strip(), 'financial_container_collision')
            info = json.loads(self.docker('info','--format','{"root":{{json .DockerRootDir}},"cpus":{{.NCPU}}}'))
            memory = {line.split(':')[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
            require(info['cpus'] >= 4 and memory['MemAvailable'] >= 5120 * 1024, 'financial_memory_cpu_headroom')
            disk = os.statvfs(info['root'])
            require(disk.f_bavail * disk.f_frsize >= 10 * 1024**3 and os.stat(info['root']).st_dev == os.stat('/').st_dev, 'financial_storage_headroom')
            for service in self.engine.matching_containers().values():
                for mount in service['mounts']:
                    if mount['Type'] == 'volume':
                        volume = json.loads(self.docker('volume','inspect',mount['Name']))[0]
                        require(volume['Driver'] == 'local' and not volume.get('Options') and volume['Mountpoint'] == mount['Source'] and os.stat(volume['Mountpoint']).st_dev == os.stat('/').st_dev, 'financial_volume_backup_filesystem')
            require(self.engine.sql(b"SELECT to_regclass('warehouse.financial_captures') IS NULL AND to_regprocedure('warehouse.stage_financial_capture(jsonb)') IS NULL").strip() == b't', 'financial_schema_exists')
            require(len(legacy) == 2 and all(hashlib.sha256(value).hexdigest() == checksum for value,checksum in legacy.values()), 'financial_legacy_checksum')
            m['directory_new'](STATE)
            self.record = {'version':1,'revision':revision,'backup_date':backup_date,'application_before':prior['application_before'],'containers':{},'files':{},'source_id':prior['source_id'],'account_id':str(account),'batch_id':str(uuid.uuid4()),'workflow_id':'AlanFinancial'+secrets.token_hex(8),'credential_id':prior['credential_id'],'warehouse_network':prior['warehouse_network'],'n8n_network':prior['n8n_network'],'outbound_network':prior['outbound_network'],'n8n_volume':prior['n8n_volume'],'runtime_image':prior['runtime_image'],'old_sql':prior['containers']['sql'],'old_sql_stop_attempted':False}
            self.save('financial_preparing')
            m['directory_new'](CODE)
            os.chmod(CODE,0o755)
            for name,value in source_files.items():
                m['write_new'](CODE/name,value,0o444)
                self.record['files'][name] = hashlib.sha256(value).hexdigest()
            for name,(value,checksum) in legacy.items():
                m['write_new'](CODE/name,value,0o444)
                self.record['files'][name] = checksum
            wrapper = source_files['financial-n8n-run.mjs']
            m['write_new'](CODE/'n8n-observe-run.mjs',wrapper,0o444)
            self.record['files']['n8n-observe-run.mjs'] = hashlib.sha256(wrapper).hexdigest()
            self.save('financial_prepared')

        def install(self, context, original):
            _,accounts = context.context()
            require(any(row['account_id'] == self.record['account_id'] for row in accounts), 'selected_account_changed')
            self.save('financial_schema_applying')
            self.engine.sql((CODE/'financial.sql').read_bytes())
            mount = ['--mount','type=bind,src='+str(CODE)+',dst=/app/deployment/personal-data,readonly']
            args = [*mount,'--read-only','--memory=256m','--cpus=.25','--pids-limit=64','--entrypoint=node','--workdir=/app']
            self.save('financial_workflow_preparing')
            self.create('financial-workflow',self.record['warehouse_network'],self.record['runtime_image'],args,['/app/deployment/personal-data/financial-workflow.mjs'])
            workflow = self.run('financial-workflow')
            workflow['id'] = self.record['workflow_id']
            workflow['nodes'][-1]['credentials'] = {'postgres':{'id':self.record['credential_id'],'name':'Personal warehouse ingestion'}}
            self.save('financial_draft_importing')
            require(self.n8n('financial-import',{'action':'import','workflowId':workflow['id'],'workflow':workflow}) == {'ok':True,'stage':'draft_imported'}, 'financial_draft_import_failed')
            _,accounts = context.context()
            require(any(row['account_id'] == self.record['account_id'] for row in accounts), 'selected_account_changed')
            self.save('financial_collection_attempting')
            self.create('financial-collect',self.record['outbound_network'],self.record['runtime_image'],args,['/app/deployment/personal-data/financial-collector.mjs'])
            today = datetime.datetime.now(datetime.timezone.utc).date()
            batch = self.run('financial-collect',{'key':original['bound_key'](self.engine,self.m),'sourceId':self.record['source_id'],'batchId':self.record['batch_id'],'accountId':int(self.record['account_id']),'from':(today-datetime.timedelta(days=6)).isoformat(),'to':today.isoformat()},timeout=60)
            require(batch.get('batch_id') == self.record['batch_id'] and batch.get('record_type') == 'financial_capture' and len(batch.get('records',[])) == 1, 'financial_capture_contract')
            counts = batch.get('scope',{})
            require(all(type(counts.get(name)) is int and 0 <= counts[name] <= 1000 for name in ['transaction_count','settled_count','pending_count']) and counts['settled_count']+counts['pending_count'] == counts['transaction_count'], 'financial_count_contract')
            self.record['counts'] = {name:counts[name] for name in ['transaction_count','settled_count','pending_count']}
            self.save('financial_staging')
            ack = self.n8n('financial-execute',{'action':'execute','workflowId':workflow['id'],'batch':batch})
            require(ack == {'ok':True,'stage':'observations_staged','outcome':'success','record_count':1,'replayed':False,'error_class':None}, 'financial_staging_acknowledgement_failed')
            del batch
            return self.gateway(original)

        def gateway(self, original):
            self.save('financial_gateway_creating')
            args = ['--mount','type=bind,src='+str(CODE)+',dst=/app/deployment/personal-data,readonly','--read-only','--memory=256m','--cpus=.25','--pids-limit=64','--tmpfs','/tmp:uid=1000,gid=1000,size=16m','--entrypoint=node','--workdir=/app','--restart=unless-stopped','--network-alias='+CANDIDATE,'-e','NODE_OPTIONS=--max-old-space-size=128']
            for name in ['analyst_password','mcp_token']:
                path = original['CONFIG']/name
                self.m['trusted'](path,private=True,owner=1000)
                metadata = path.lstat()
                require(stat.S_IMODE(metadata.st_mode) == 0o400 and metadata.st_gid == 1000 and re.fullmatch(b'[a-f0-9]{64}',path.read_bytes()), 'financial_sql_secret_contract')
                args += ['--mount','type=bind,src='+str(path)+',dst=/run/secrets/'+name+',readonly']
            require(hmac.compare_digest((original['CONFIG']/'analyst_password').read_bytes(),(self.engine.config/'secrets/analyst_password').read_bytes()), 'analytical_password_changed')
            identity = self.create('financial-sql',self.record['outbound_network'],self.record['runtime_image'],args,['/app/deployment/personal-data/sql-mcp-financial.mjs'])
            self.docker('network','connect',self.record['warehouse_network'],identity)
            self.remember('financial-sql',identity)
            self.docker('start',identity)
            self.save('financial_candidate_verifying')
            self.verify_sql('http://'+CANDIDATE+':8080',original)
            old = original['Activation'](self.m,self.engine)
            old.record = {'containers':{'sql':self.record['old_sql']}}
            require(old.matching('sql')['running'], 'original_sql_not_running')
            before = self.networks(identity)
            outbound = json.loads(self.docker('network','inspect',self.record['outbound_network']))[0]['Name']
            disconnected = {name:value for name,value in before.items() if name != outbound}
            aliases = sorted(set(before[outbound]['aliases']) | {CANDIDATE,'alan-personal-sql'})
            after = {**before,outbound:{'id':self.record['outbound_network'],'aliases':aliases}}
            self.record['gateway_network_variants'] = [before,disconnected,after]
            self.record['old_sql_stop_attempted'] = True
            self.save('financial_gateway_switching')
            self.docker('stop','--time=30',old.matching('sql')['id'],timeout=60)
            require(not old.matching('sql')['running'], 'original_sql_still_running')
            self.docker('network','disconnect',self.record['outbound_network'],identity)
            self.docker('network','connect',*['--alias='+alias for alias in aliases],self.record['outbound_network'],identity)
            self.remember('financial-sql',identity)
            self.save('financial_endpoint_verifying')
            self.verify_sql('http://alan-personal-sql:8080',original)
            require(self.m['production_snapshot']() == self.record['application_before'], 'application_changed')
            self.engine.check_files()
            require(all(row['running'] and row['health'] == 'healthy' for row in self.engine.matching_containers().values()), 'personal_services_not_healthy')
            self.save('complete')
            return {'ok':True,'stage':'complete','application_preserved':True,'account_count':37,'financial_accounts':1,'balance_observations':1,**self.record['counts'],'private_sql_verified_from_alan':True,'mcp_url_and_token_preserved':True,'workflow_active':False,'financial_data_ingested':True,'source_freshness':'unknown','balance_pending_inclusion':'unknown','historical_coverage_verified':False,'pending_reconciliation_verified':False,'account_pot_relationships_verified':False,'currency_precision_verified':False,'expenditure_model_enabled':False}

        def verify_sql(self, origin, original, financial=True):
            source = str(uuid.UUID(self.record['source_id']))
            account = self.record['account_id']
            require(re.fullmatch('[0-9]{1,16}',account), 'financial_account_contract')
            sql = "SELECT (SELECT count(*) FROM analysis.accounts_current) AS accounts,(SELECT count(*) FROM analysis.balances_latest WHERE source_id='"+source+"' AND account_id='"+account+"') AS balances,(SELECT count(*) FROM analysis.settled_transactions_latest_window WHERE source_id='"+source+"' AND account_id='"+account+"') AS settled,(SELECT count(*) FROM analysis.pending_transactions_latest_window WHERE source_id='"+source+"' AND account_id='"+account+"') AS pending"
            expected = {'accounts':'37','balances':'1','settled':str(self.record['counts']['settled_count']),'pending':str(self.record['counts']['pending_count'])}
            if not financial:
                sql = 'SELECT count(*) AS accounts FROM analysis.accounts_current'
                expected = {'accounts':'37'}
            script = "import{Client}from'@modelcontextprotocol/sdk/client/index.js';import{StreamableHTTPClientTransport}from'@modelcontextprotocol/sdk/client/streamableHttp.js';import{ownerFetch}from'/app/src/providers/discovered/remote.ts';let raw='';for await(const chunk of process.stdin)raw+=chunk;const i=JSON.parse(raw);const c=new Client({name:'financial-warehouse-verifier',version:'1'});const deadline=setTimeout(()=>process.exit(1),12000);deadline.unref();try{await c.connect(new StreamableHTTPClientTransport(new URL(i.origin+'/mcp'),{requestInit:{headers:{Authorization:'Bearer '+i.token}},fetch:ownerFetch(i.origin)}),{timeout:3000});const s=await c.callTool({name:'warehouse_schema',arguments:{}},undefined,{timeout:3000});const schema=JSON.parse(s.content[0].text);if(!schema.views.accounts_current||(i.financial&&(!schema.views.balances_latest||!schema.views.pending_transactions_latest_window)))throw Error();const r=await c.callTool({name:'query_warehouse',arguments:{sql:i.sql}},undefined,{timeout:3000});const result=JSON.parse(r.content[0].text);if(r.isError||JSON.stringify(result.rows[0])!==JSON.stringify(i.expected))throw Error();await c.close();clearTimeout(deadline);console.log('{\"ok\":true,\"financial_sql_verified\":true}')}catch{console.log('{\"ok\":false,\"code\":\"financial_sql_verification_failed\"}');process.exitCode=1}"
            payload = {'financial':financial,'origin':origin,'token':(original['CONFIG']/'mcp_token').read_text(),'sql':sql,'expected':expected}
            for attempt in range(10):
                if financial:
                    require(self.matching('financial-sql')['running'], 'financial_sql_not_running')
                try:
                    result = self.docker('exec','-i','--workdir=/app',self.record['application_before']['containers']['server']['id'],'env','-i','PATH=/usr/local/bin:/usr/bin:/bin','NODE_ENV=production','node','--input-type=module','-e',script,data=json.dumps(payload).encode(),timeout=15)
                    require(json.loads(result) == {'ok':True,'financial_sql_verified':True}, 'financial_sql_verification_failed')
                    return
                except self.m['Refused']:
                    if attempt == 9:
                        raise
                    time.sleep(1)

        def rollback(self, original):
            self.stop()
            if self.record.get('old_sql_stop_attempted'):
                old = original['Activation'](self.m,self.engine)
                old.record = {'containers':{'sql':self.record['old_sql']}}
                current = old.matching('sql')
                if not current['running']:
                    self.docker('start',current['id'])
                require(old.matching('sql')['running'], 'original_sql_restore_failed')
                self.verify_sql('http://alan-personal-sql:8080',original,financial=False)
            require(self.m['production_snapshot']() == self.record['application_before'], 'application_changed_after_failure')
            self.save('stopped_after_failure')

    return FinancialInstallation


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revision',required=True)
    parser.add_argument('--backup-date',required=True)
    parser.add_argument('--approve-persistent-financial-trial',action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0 and sys.stdin.isatty() and args.approve_persistent_financial_trial, 'financial_persistence_approval_required')
    require(re.fullmatch('[a-f0-9]{40}',args.revision), 'financial_revision')
    accepted_backup(args.backup_date)
    previous = load_probe()
    original = previous['load_activation']()
    working = previous['load_activation']()
    m = original['load_installer']()
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock,private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        for path in [STATE,CODE]:
            require(not path.exists() and not path.is_symlink(), 'financial_installation_exists')
        m['trusted'](previous['STATE'],directory=True,private=True)
        receipt = previous['STATE']/'probe.json'
        m['trusted'](receipt,private=True)
        observed = json.loads(receipt.read_bytes())
        report = observed.get('report',{})
        require(observed.get('revision') == PROBE_REVISION and observed.get('stage') == 'complete' and observed.get('payload_sha256') == previous['PAYLOAD_SHA256'] and report.get('ok') is True and report.get('stage') == 'financial_contract_observed' and report.get('requests_completed') == 3 and report.get('financial_data_stored') is False and report.get('balance',{}).get('shape_valid') is True, 'financial_contract_probe_not_complete')
        engine = m['Installation'](Path('/opt/alan-personal-data'),Path('/etc/alan-personal-data'),Path('/var/lib/alan-personal-data'))
        engine.load(original['INSTALLATION'])
        context = previous['Probe'](original,m,engine)
        prior,accounts = context.context()
        account = previous['private_choice'](accounts)
        source_files = {name:download('https://raw.githubusercontent.com/lwhit24/alan/'+args.revision+'/deployment/personal-data/'+name,checksum) for name,checksum in PINS.items()}
        legacy = {}
        for name,path,checksum in [('query.mjs',original['CODE']/'query.mjs',original['PINS']['query.mjs']),('financial-contract.mjs',previous['CODE']/'financial-contract.mjs',previous['PAYLOAD_SHA256'])]:
            m['trusted'](path)
            legacy[name] = (path.read_bytes(),checksum)
        cls = installation_class(working)
        installation = cls(m,engine)
        try:
            installation.prepare(args.revision,prior,account,context,source_files,legacy,args.backup_date)
            return installation.install(context,original)
        except BaseException as error:
            if installation.record:
                installation.record['failed_stage'] = installation.record['stage']
                installation.record['failure_code'] = getattr(error,'code',type(error).__name__)
                try:
                    installation.rollback(original)
                except BaseException:
                    installation.save('inspection_required')
            raise


if __name__ == '__main__':
    def interrupted(signum,frame):
        raise Refused('interrupted')
    for number in [signal.SIGHUP,signal.SIGTERM,signal.SIGINT]:
        signal.signal(number,interrupted)
    try:
        print(json.dumps(main(),sort_keys=True),flush=True)
    except BaseException as error:
        result = {'ok':False,'code':getattr(error,'code',type(error).__name__),'automatic_retry_supported':False,'credentials_and_data_retained':True}
        for field in ['worker_code','http_status','sqlstate']:
            if getattr(error,field,None) is not None:
                result[field] = getattr(error,field)
        print(json.dumps(result,sort_keys=True),flush=True)
        raise SystemExit(1)
