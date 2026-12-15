#!/bin/sh
set -eu
[ "${SSH_ORIGINAL_COMMAND:-}" = alan-operations ] || { printf '%s\n' '{"ok":false,"code":"ssh_command_refused"}'; exit 1; }
[ -z "${SSH_TTY:-}" ] || exit 1
exec /usr/bin/sudo -n /usr/local/libexec/alan-dispatch
