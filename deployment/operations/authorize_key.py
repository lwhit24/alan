#!/usr/bin/python3 -I
import base64
import ipaddress
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, '/usr/local/lib/alan-operations')

from protocol import Refused, require


def private_address(value):
    address = ipaddress.ip_address(value)
    return address in ipaddress.ip_network('100.64.0.0/10') if address.version == 4 else address in ipaddress.ip_network('fd7a:115c:a1e0::/48')


def authorize_key(arguments, lookup):
    require(len(arguments) == 3 and len(arguments[0]) <= 160, 'ssh_connection_arguments')
    connection, kind, encoded = arguments
    endpoints = connection.split()
    require(len(endpoints) == 4, 'ssh_connection_endpoints')
    local, local_port, remote, remote_port = endpoints
    require(private_address(remote) and private_address(local), 'ssh_private_source')
    require(remote_port.isdigit() and local_port.isdigit() and 0 < int(remote_port) <= 65535 and 0 < int(local_port) <= 65535, 'ssh_connection_port')
    require(kind == 'ssh-ed25519' and len(encoded) <= 128, 'ssh_key_type')
    try:
        key = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise Refused('ssh_key_encoding') from None
    prefix = struct.pack('>I', 11) + b'ssh-ed25519' + struct.pack('>I', 32)
    require(len(key) == len(prefix) + 32 and key.startswith(prefix), 'ssh_key_format')
    peer = lookup(remote, remote_port)
    tags = set(peer.get('Node', {}).get('Tags', []))
    require(bool(tags & {'tag:alan-ops-inspect', 'tag:alan-ops-deploy'}) and 'tag:alan-production' not in tags, 'ssh_peer_identity')
    require(peer.get('Node', {}).get('Expired') is not True, 'ssh_peer_expired')
    return 'restrict ssh-ed25519 ' + encoded


def lookup(remote, port):
    policy_path = Path('/etc/alan-operations/policy.json')
    require(policy_path.stat().st_uid == 0 and not policy_path.stat().st_mode & 0o022, 'ssh_policy_permissions')
    policy = json.loads(policy_path.read_bytes())
    executable = Path(policy['tailscale_binary'])
    require(executable.stat().st_uid == 0 and not executable.stat().st_mode & 0o022, 'tailscale_permissions')
    address = '[' + remote + ']:' + port if ':' in remote else remote + ':' + port
    result = subprocess.run([str(executable), *policy['tailscale_socket'], 'whois', '--json', address], capture_output=True, timeout=10, check=False, env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root'})
    require(result.returncode == 0 and len(result.stdout) <= 131072, 'tailscale_peer_lookup')
    return json.loads(result.stdout)


if __name__ == '__main__':
    try:
        require(os.getuid() == 0, 'ssh_authorizer_root_only')
        print(authorize_key(sys.argv[1:], lookup))
    except BaseException:
        raise SystemExit(1)
