import hashlib
import os
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

revision = 'b12ae207c1bbb7b2290889c8c7f58115cafecf78'
checksums = {'install.py': 'a769fcad2eef5079faa0768b3aa5ae00147e5b6a0785f483f7f5d7834dbcff08', 'compose.yaml': '3f94e7ee6530e606392df4a1a13ef3727c7536cbd4918ba10d2257c8cd6f98be', 'schema.sql': '10c44764f55e9e523513de54690a74e0ea03e1027bee518ca51d8eb22b8afd40', 'n8n-init.sh': '1f96b010da0e9d7f23eacc32c3c5ad32358d4fbe80f1cad4b73f9c12298ece0f'}

def download_package(base_url="https://raw.githubusercontent.com/lwhit24/alan/" + revision + "/deployment/personal-data/"):
    contents = {}
    for name, checksum in checksums.items():
        url = base_url + name
        with urllib.request.urlopen(url, timeout=30) as response:
            value = response.read(65537)
        if len(value) > 65536 or hashlib.sha256(value).hexdigest() != checksum:
            raise SystemExit("Installer package checksum verification failed; no helper was executed.")
        contents[name] = value
    return contents


def main():
    if os.geteuid() != 0:
        raise SystemExit("Use the existing VPS root console.")
    if any(path.exists() or path.is_symlink() for path in [Path("/opt/alan-personal-data"), Path("/etc/alan-personal-data"), Path("/var/lib/alan-personal-data")]):
        raise SystemExit("Installation state exists; inspect and assess recovery before another attempt.")
    existing = subprocess.run(["docker", "--host=unix:///var/run/docker.sock", "ps", "-aq", "--filter", "label=com.docker.compose.project=alan-personal-data"], capture_output=True, timeout=30)
    if existing.returncode:
        raise SystemExit("Project inspection failed with exit status " + str(existing.returncode) + "; no installation was attempted.")
    if existing.stdout.strip():
        raise SystemExit("Project containers exist; recovery assessment is required before another attempt.")
    contents = download_package()
    package = Path("/root/alan-personal-package-" + revision[:12])
    if package.is_symlink():
        raise SystemExit("Package directory is a symlink; inspection is required.")
    if not package.exists():
        package.mkdir(mode=0o700)
    info = package.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise SystemExit("Package directory ownership or permissions changed.")
    if any(item.name not in checksums for item in package.iterdir()):
        raise SystemExit("Unexpected package files; inspection is required.")
    for name, value in contents.items():
        target = package / name
        if target.is_symlink():
            raise SystemExit("Package file is a symlink.")
        if target.exists():
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or target.read_bytes() != value:
                raise SystemExit("Existing package file changed; nothing was overwritten.")
        else:
            with target.open("xb") as output:
                os.fchmod(output.fileno(), 0o400)
                output.write(value)
                output.flush()
                os.fsync(output.fileno())
    descriptor = os.open(package, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    result = subprocess.run([sys.executable, "-I", str(package / "install.py"), *['install', '--revision', 'b12ae207c1bbb7b2290889c8c7f58115cafecf78', '--backup-date', '2026-12-25', '--approve-install']])
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
