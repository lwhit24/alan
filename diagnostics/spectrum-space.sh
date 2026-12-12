#!/usr/bin/env bash
set -euo pipefail
umask 077
test "$(id -u)" = 0
test "$(git -C /opt/alan/current rev-parse HEAD)" = c8fa88b8ea31f444a6e15f02eebb3ddb69b8c304
test "$(alan-compose port server 4310)" = 127.0.0.1:4310
test "$(alan-compose exec -T server node -p 'require("zod/package.json").version')" = 4.6.7
test "$(alan-compose exec -T server node -e 'process.stdout.write(require("node:crypto").createHash("sha256").update(require("node:fs").readFileSync("/app/src/providers/photon/index.ts")).digest("hex"))')" = 7a0e35233e00fda76f417255875b629f0b670e4f8894b82568271ff59f3c6b84
ALAN_CAPTURE_IPS=$(alan-compose exec -T server node -e 'process.stdout.write(Object.values(require("node:os").networkInterfaces()).flatMap(items => items ?? []).filter(item => item.family === "IPv4").map(item => item.address).join(" "))')
test -n "$ALAN_CAPTURE_IPS"
export ALAN_CAPTURE_IPS
python3 -B - <<'PY'
import datetime
import json
import ipaddress
import os
import re
import socket
import struct
import sys
import time

LIMIT = 256 * 1024
HEADERS = 16 * 1024
PORT = 4310
MISSING = object()


def kind(value):
    if value is MISSING:
        return 'missing'
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, list):
        return 'array'
    return 'object'


def summary(body):
    rows = []
    issues = []
    message = body.get('message', MISSING) if isinstance(body, dict) else MISSING
    locations = [('space', body.get('space', MISSING) if isinstance(body, dict) else MISSING),
                 ('message.space', message.get('space', MISSING) if isinstance(message, dict) else MISSING)]
    for path, value in locations:
        row = {'field': path, 'expected': 'object or missing', 'actual_type': kind(value)}
        row['condition'] = 'optional_missing' if value is MISSING else 'valid' if isinstance(value, dict) else 'wrong_type'
        rows.append(row)
        if row['condition'] == 'wrong_type':
            issues.append(row.copy())
        for name, bound, literal in [('id', 512, None), ('platform', None, 'iMessage'), ('type', None, 'dm'), ('phone', 254, None)]:
            optional = name != 'id' or path == 'message.space'
            expected = 'string' + (f' equal to {literal}' if literal else f'; Unicode code point length {1 if name == "id" else 0}..{bound}')
            expected += '; optional' if optional else '; required when parent exists'
            item = {'field': path + '.' + name, 'expected': expected}
            if not isinstance(value, dict):
                item.update(actual_type='not_observed', condition='parent_missing' if value is MISSING else 'parent_not_object')
                rows.append(item)
                continue
            actual = value.get(name, MISSING)
            item['actual_type'] = kind(actual)
            if actual is MISSING:
                condition = 'optional_missing' if optional else 'required_missing'
            elif not isinstance(actual, str):
                condition = 'wrong_type'
            elif literal is not None:
                condition = 'valid' if actual == literal else 'literal_mismatch'
            else:
                length = len(actual)
                condition = 'empty_string' if name == 'id' and length == 0 else 'too_long' if length > bound else 'valid'
            item['condition'] = condition
            if name == 'type' and isinstance(actual, str):
                item['value_category'] = actual if actual in ('dm', 'group') else 'other_string'
            if name == 'platform' and isinstance(actual, str):
                item['value_category'] = actual if actual in ('iMessage', 'imessage', 'SMS', 'RCS') else 'other_string'
            rows.append(item)
            if condition not in ('valid', 'optional_missing'):
                issues.append(item.copy())
    ids = [space.get('id', MISSING) for _, space in locations if isinstance(space, dict)]
    selector = ('not_reached_due_to_space_schema_issue' if issues else
                'parent_message_not_object' if not isinstance(message, dict) else
                'id_present' if any(isinstance(value, str) and value for value in ids) else
                'no_id_in_either_location')
    return {'diagnostic': 'spectrum_space_structure', 'root_type': kind(body),
            'message_type': kind(message), 'fields': rows,
            'space_schema_issues': issues, 'space_id_selection': selector}


def delta(first, second):
    return (first - second + (1 << 31)) % (1 << 32) - (1 << 31)


class Stream:
    def __init__(self):
        self.next = None
        self.parts = []
        self.data = bytearray()

    def add(self, sequence, payload):
        if self.next is None:
            self.next = sequence
        self.parts.append((sequence, payload))
        changed = True
        while changed:
            changed = False
            for index, (start, chunk) in enumerate(self.parts):
                offset = delta(start, self.next)
                if offset > 0:
                    continue
                self.parts.pop(index)
                remaining = chunk[-offset:] if offset < 0 else chunk
                self.data.extend(remaining)
                self.next = (self.next + len(remaining)) % (1 << 32)
                changed = True
                break
        if len(self.data) > LIMIT + HEADERS or len(self.parts) > 32 or sum(len(chunk) for _, chunk in self.parts) > LIMIT:
            raise ValueError('bounds')


def headers(data):
    end = data.find(b'\r\n\r\n')
    if end < 0:
        if len(data) > HEADERS:
            raise ValueError('headers')
        return None
    if end > HEADERS:
        raise ValueError('headers')
    lines = bytes(data[:end]).split(b'\r\n')
    values = {}
    watched = {b'content-length', b'transfer-encoding', b'content-encoding', b'content-type',
               b'x-spectrum-event', b'x-spectrum-signature', b'x-spectrum-timestamp'}
    for line in lines[1:]:
        name, sep, value = line.partition(b':')
        name = name.strip().lower()
        if not sep:
            raise ValueError('headers')
        if name in watched:
            if name in values:
                raise ValueError('duplicate_headers')
            values[name] = value.strip()
    return lines[0], values, end + 4


def request_body(data, values, start):
    if values.get(b'content-encoding', b'identity').lower() != b'identity':
        raise ValueError('content_encoding')
    if b'transfer-encoding' in values:
        if b'content-length' in values or values[b'transfer-encoding'].lower() != b'chunked':
            raise ValueError('framing')
        chunks = []
        size = 0
        while True:
            end = data.find(b'\r\n', start)
            if end < 0:
                return None
            number = bytes(data[start:end]).split(b';', 1)[0]
            if not re.fullmatch(rb'[0-9a-fA-F]{1,8}', number):
                raise ValueError('chunk_size')
            length = int(number, 16)
            start = end + 2
            if length == 0:
                return b''.join(chunks)
            size += length
            if size > LIMIT:
                raise ValueError('body_size')
            if len(data) < start + length + 2:
                return None
            if data[start + length:start + length + 2] != b'\r\n':
                raise ValueError('framing')
            chunks.append(bytes(data[start:start + length]))
            start += length + 2
    number = values.get(b'content-length', b'')
    if not re.fullmatch(rb'[0-9]{1,8}', number):
        raise ValueError('framing')
    length = int(number)
    if length > LIMIT:
        raise ValueError('body_size')
    return bytes(data[start:start + length]) if len(data) >= start + length else None


def packet(data, targets):
    if len(data) < 40 or data[0] >> 4 != 4 or data[9] != 6:
        return None
    offset = (data[0] & 15) * 4
    if offset < 20 or len(data) < offset + 20 or int.from_bytes(data[6:8], 'big') & 0x3fff:
        return None
    source_address, destination_address = data[12:16], data[16:20]
    source, destination, sequence = struct.unpack_from('!HHI', data, offset)
    inbound = destination == PORT and destination_address in targets
    outbound = source == PORT and source_address in targets
    if not inbound and not outbound:
        return None
    tcp_length = (data[offset + 12] >> 4) * 4
    if tcp_length < 20:
        return None
    end = int.from_bytes(data[2:4], 'big')
    payload = data[offset + tcp_length:end]
    if not payload:
        return None
    key = (source_address, source, destination_address) if inbound else (destination_address, destination, source_address)
    return key, inbound, sequence, payload


def observe():
    flows = {}
    targets = {ipaddress.IPv4Address(value).packed for value in ('127.0.0.1 ' + os.environ.get('ALAN_CAPTURE_IPS', '')).split()}
    deadline = time.monotonic() + 120
    prefix = b'POST /api/webhooks/imessage HTTP/1.'
    with socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(3)) as capture:
        capture.settimeout(1)
        print(json.dumps({'status': 'ready', 'timeout_seconds': 120, 'capture_files': False}), flush=True)
        while time.monotonic() < deadline:
            try:
                data = capture.recv(65535)
            except socket.timeout:
                continue
            decoded = packet(data, targets)
            if decoded is None:
                continue
            key, inbound, sequence, payload = decoded
            if key not in flows:
                if not inbound or not (payload.startswith(prefix) or prefix.startswith(payload)):
                    continue
                if len(flows) >= 8:
                    flows.pop(next(iter(flows)))
                flows[key] = {'request': Stream(), 'response': Stream()}
            flow = flows[key]
            try:
                stream = flow['request' if inbound else 'response']
                stream.add(sequence, payload)
                request = headers(flow['request'].data)
                if request is None:
                    continue
                first, values, start = request
                if not first.startswith(prefix) or values.get(b'x-spectrum-event') != b'messages':
                    flows.pop(key, None)
                    continue
                if values.get(b'content-type', b'').split(b';', 1)[0].strip().lower() != b'application/json':
                    raise ValueError('content_type')
                if not re.fullmatch(rb'v0=[0-9a-f]{64}', values.get(b'x-spectrum-signature', b'')):
                    raise ValueError('signature_header')
                if not re.fullmatch(rb'[0-9]{1,12}', values.get(b'x-spectrum-timestamp', b'')):
                    raise ValueError('timestamp_header')
                body = request_body(flow['request'].data, values, start)
                response = headers(flow['response'].data)
                if response is not None:
                    status = response[0].split(b' ', 2)[1]
                    if len(status) != 3 or not status.isdigit():
                        raise ValueError('response')
                    if status.startswith(b'1'):
                        del flow['response'].data[:response[2]]
                        response = headers(flow['response'].data)
                        if response is None:
                            continue
                        status = response[0].split(b' ', 2)[1]
                    if status != b'200':
                        flows.pop(key, None)
                        continue
                    if body is not None:
                        value = json.loads(body)
                        if not isinstance(value, dict) or value.get('event') != 'messages':
                            raise ValueError('event')
                        report = summary(value)
                        report.update(observed_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
                                      backend_http_status=200, signature_verification='performed_by_unchanged_Alan_receiver_not_by_observer')
                        print(json.dumps(report, indent=2), flush=True)
                        return 0
            except (ValueError, TypeError, IndexError, RecursionError, UnicodeError):
                flows.pop(key, None)
        print(json.dumps({'status': 'no_matching_complete_backend_200_delivery_within_timeout', 'raw_data_emitted': False}), flush=True)
        return 2


if __name__ == '__main__':
    try:
        sys.exit(observe())
    except KeyboardInterrupt:
        print(json.dumps({'status': 'cancelled', 'raw_data_emitted': False}), flush=True)
        sys.exit(130)
    except OSError as error:
        print(json.dumps({'status': 'packet_observation_unavailable', 'error_type': type(error).__name__, 'errno': error.errno}), flush=True)
        sys.exit(3)
    except Exception as error:
        print(json.dumps({'status': 'observation_failed_without_raw_output', 'error_type': type(error).__name__}), flush=True)
        sys.exit(4)

PY
