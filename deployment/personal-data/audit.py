import json
import os
import subprocess
from pathlib import Path


SERVICES = {'server', 'browser', 'workspace', 'postgres', 'runtime', 'workspace-network', 'https', 'n8n', 'warehouse', 'n8n-db'}


def project(info, containers, memory, disk, snapshots):
    return {
        'version': 1,
        'cpu_count': int(info['NCPU']),
        'memory_total_mib': int(info['MemTotal']) // 1048576,
        'memory_available_mib': int(memory['MemAvailable']) // 1024,
        'docker_disk_available_mib': int(disk['available']) // 1048576,
        'docker_disk_total_mib': int(disk['total']) // 1048576,
        'docker_on_root_filesystem': disk.get('root_filesystem'),
        'named_volume_count': disk.get('volume_count'),
        'named_volumes_on_root_filesystem': disk.get('root_volume_count'),
        'containers': [{
            'service': (item.get('Config', {}).get('Labels') or {}).get('com.docker.compose.service') if (item.get('Config', {}).get('Labels') or {}).get('com.docker.compose.service') in SERVICES else 'other',
            'running': item['State']['Running'] is True,
            'health': (item['State'].get('Health') or {}).get('Status') if (item['State'].get('Health') or {}).get('Status') in {'healthy', 'unhealthy', 'starting'} else 'none',
            'memory_limit_mib': int(item['HostConfig'].get('Memory', 0)) // 1048576,
            'cpu_limit': int(item['HostConfig'].get('NanoCpus', 0)) / 1000000000,
            'volume_count': sum(mount.get('Type') == 'volume' for mount in item.get('Mounts', [])),
            'host_port_count': sum(len(ports or []) for ports in (item.get('NetworkSettings', {}).get('Ports') or {}).values()),
            'n8n_image': item.get('Config', {}).get('Image', '').split('@')[0].split(':')[0] in {'n8nio/n8n', 'docker.n8n.io/n8nio/n8n'},
        } for item in containers],
        'operations_snapshot_complete_markers': snapshots,
        'off_host_backup_verified': False,
        'encryption_at_rest_verified': False,
        'personal_data_installed_by_this_audit': False,
    }


def docker(*args):
    result = subprocess.run(['docker', '--host=unix:///var/run/docker.sock', *args], capture_output=True, timeout=30, check=True)
    if len(result.stdout) > 4 * 1024 * 1024:
        raise ValueError('audit_response_limit')
    return result.stdout


def collect():
    info = json.loads(docker('info', '--format', '{{json .}}'))
    identities = docker('ps', '-aq').decode().split()
    if len(identities) > 100:
        raise ValueError('audit_container_limit')
    containers = json.loads(docker('inspect', *identities)) if identities else []
    memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
    usage = os.statvfs(info['DockerRootDir'])
    root_device = os.stat('/').st_dev
    volumes = {mount['Source'] for item in containers for mount in item.get('Mounts', []) if mount.get('Type') == 'volume'}
    disk = {
        'available': usage.f_bavail * usage.f_frsize,
        'total': usage.f_blocks * usage.f_frsize,
        'root_filesystem': os.stat(info['DockerRootDir']).st_dev == root_device,
        'volume_count': len(volumes),
        'root_volume_count': sum(os.stat(path).st_dev == root_device for path in volumes),
    }
    snapshots = Path('/var/lib/alan-operations/snapshots')
    count = sum((path / 'snapshot/complete.json').is_file() for path in snapshots.iterdir()) if snapshots.exists() else 0
    return project(info, containers, memory, disk, count)


if __name__ == '__main__':
    try:
        print(json.dumps({'ok': True, **collect()}, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        report = {'ok': False, 'reason': 'capacity_audit_failed', 'error_class': type(error).__name__}
        if isinstance(error, subprocess.CalledProcessError):
            report['exit_status'] = error.returncode
            operation = error.cmd[2] if len(error.cmd) > 2 else 'unknown'
            report['operation'] = operation if operation in {'info', 'ps', 'inspect'} else 'unknown'
        print(json.dumps(report))
        raise SystemExit(1)
