"""Managed OpenClaw plugin release directory and atomic current symlink."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import uuid

from common import ROOT, external, read, save, timestamp

PACKAGE_DIR = 'integrations/openclaw-agentbridge'
ROOT_FILES = ('index.js', 'package.json', 'openclaw.plugin.json', 'README.md')
REQUIRED_FILES = ('index.js', 'package.json', 'openclaw.plugin.json')
_NORMALIZE_SUFFIXES = frozenset({'.js', '.mjs', '.cjs', '.json', '.yaml', '.yml', '.lock', '.md'})


def _normalized_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix in _NORMALIZE_SUFFIXES:
        try:
            data = data.decode('utf-8').replace('\r\n', '\n').encode('utf-8')
        except UnicodeDecodeError:
            pass
    return data


def plugin_content_digest(directory) -> str:
    """Compute a deterministic content digest of the OpenClaw runtime plugin files."""
    base = Path(directory)
    if base.is_symlink() or not base.is_dir():
        raise ValueError('OpenClaw plugin directory missing')
    for required in REQUIRED_FILES:
        target = base / required
        if target.is_symlink() or not target.is_file():
            raise ValueError(f'OpenClaw plugin missing required file: {required}')
    entries: dict[str, Path] = {}
    for name in ROOT_FILES:
        candidate = base / name
        if candidate.is_symlink():
            raise ValueError(f'Symlinks are forbidden in OpenClaw plugin: {name}')
        if candidate.is_file():
            entries[name] = candidate
    lib_dir = base / 'lib'
    if lib_dir.is_symlink():
        raise ValueError('Symlinks are forbidden in OpenClaw plugin lib/')
    if lib_dir.is_dir():
        for path in sorted(lib_dir.rglob('*')):
            if path.is_symlink():
                raise ValueError(f'Symlink forbidden in OpenClaw plugin: {path.relative_to(base).as_posix()}')
            if path.is_file():
                entries[path.relative_to(base).as_posix()] = path
    digest = hashlib.sha256()
    for rel in sorted(entries):
        body = _normalized_bytes(entries[rel])
        digest.update(os.fsencode(rel) + b'\x00' + hashlib.sha256(body).digest() + b'\x00')
    return digest.hexdigest()


def current_path(plugin_dir) -> Path:
    return external(plugin_dir) / 'current'


def verify_fixed_archive(host_config) -> None:
    """The isolated candidate may pass even if Gateway still points at an old archive."""
    paths = host_config.get('plugins', {}).get('load', {}).get('paths')
    matches = []
    if isinstance(paths, list):
        for entry in paths:
            if not isinstance(entry, str) or not Path(entry).is_absolute():
                continue
            base = Path(entry)
            manifest = base / 'openclaw.plugin.json'
            if manifest.is_file() and read(manifest).get('id') == 'agentbridge-interactions':
                matches.append(base)
    if len(matches) != 1 or plugin_content_digest(matches[0]) != plugin_content_digest(ROOT / PACKAGE_DIR):
        raise ValueError('Fixed OpenClaw plugin archive does not match candidate. Review Gateway maintenance before deployment')


def validate_host_config(plugin_dir, host_config) -> Path:
    """Verify OpenClaw config points at <pluginRuntimeDir>/current."""
    raw_dir = Path(plugin_dir).expanduser()
    if raw_dir.is_symlink():
        raise ValueError('Managed OpenClaw pluginRuntimeDir must not be a symlink')
    expected = current_path(raw_dir)
    paths = host_config.get('plugins', {}).get('load', {}).get('paths')
    if not isinstance(paths, list) or not any(
        isinstance(p, str) and p.strip()
        and (Path(p).expanduser().parent.resolve() / Path(p).name) == expected
        for p in paths
    ):
        raise ValueError('Reviewed host config must load the managed OpenClaw plugin current link')
    return expected


def needs_update(plugin_dir, *, root=None) -> bool:
    source = (Path(root) if root is not None else ROOT) / PACKAGE_DIR
    expected = plugin_content_digest(source)
    cur = current_path(plugin_dir)
    if not cur.exists() or not cur.is_dir():
        return True
    try:
        return plugin_content_digest(cur.resolve(strict=True)) != expected
    except (OSError, ValueError):
        return True


def _extract_plugin_tar(tar_bytes: bytes, destination: Path) -> None:
    prefix = PACKAGE_DIR + '/'
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode='r:') as archive:
        for member in archive.getmembers():
            raw_name = member.name.rstrip('/')
            if not raw_name or (member.isdir() and raw_name in {'integrations', PACKAGE_DIR}):
                continue
            if not member.name.startswith(prefix):
                raise ValueError(f'Unexpected archive member outside plugin package: {member.name}')
            rel = raw_name[len(prefix):]
            if not rel:
                continue
            parts = Path(rel).parts
            if not parts or parts[0] == 'test':
                continue
            if Path(rel).is_absolute() or '..' in parts:
                raise ValueError(f'Unsafe archive path in plugin package: {rel}')
            if member.issym() or member.islnk():
                raise ValueError(f'Unsupported link in plugin archive: {rel}')
            target = (destination / rel).resolve()
            if not target.is_relative_to(destination.resolve()):
                raise ValueError(f'Plugin archive entry escapes staging directory: {rel}')
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif member.isreg():
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise ValueError(f'Unreadable plugin archive member: {rel}')
                with extracted:
                    data = extracted.read()
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
            else:
                raise ValueError(f'Unsupported archive entry type for plugin file: {rel}')


def stage_archive(commit: str, plugin_dir, *, root=None) -> dict:
    """Extract the committed OpenClaw plugin into <pluginRuntimeDir>/releases/<commit[:12]>."""
    if not re.fullmatch(r'[0-9a-f]{40}', commit or ''):
        raise ValueError('OpenClaw plugin staging requires a full 40-character commit SHA')
    repo_root = Path(root) if root is not None else ROOT
    raw_dir = Path(plugin_dir).expanduser()
    if raw_dir.is_symlink():
        raise ValueError('Managed OpenClaw pluginRuntimeDir must not be a symlink')
    plugin_base = external(raw_dir)
    releases_dir = plugin_base / 'releases'
    releases_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = plugin_content_digest(repo_root / PACKAGE_DIR)

    release_id = commit[:12]
    release_dir = releases_dir / release_id
    staging_dir = releases_dir / f'.staging-{release_id}-{uuid.uuid4().hex}'
    staging_dir.mkdir(mode=0o700)
    try:
        metadata = repo_root / ('.gitrepo' if (repo_root / '.gitrepo').exists() else '.git')
        tar_bytes = subprocess.check_output(
            ['git', f'--git-dir={metadata}', 'archive', '--format=tar', commit, '--', PACKAGE_DIR],
            cwd=repo_root,
        )
        _extract_plugin_tar(tar_bytes, staging_dir)
        actual = plugin_content_digest(staging_dir)
        if actual != expected:
            raise ValueError('Staged OpenClaw plugin archive differs from candidate workspace')
        if release_dir.exists():
            if release_dir.is_symlink() or not release_dir.is_dir() or plugin_content_digest(release_dir) != expected:
                raise ValueError('Existing OpenClaw plugin release differs from candidate archive')
        else:
            os.replace(staging_dir, release_dir)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
    return {'release': release_id, 'path': str(release_dir), 'sha256': expected}


def switch_current(plugin_dir, release_dir, *, commit: str) -> dict:
    """Atomically swap <pluginRuntimeDir>/current -> <release_dir> and record the release."""
    if not re.fullmatch(r'[0-9a-f]{40}', commit or ''):
        raise ValueError('OpenClaw plugin switch requires a full 40-character commit SHA')
    plugin_base = external(plugin_dir)
    target = Path(release_dir).resolve(strict=True)
    releases_dir = (plugin_base / 'releases').resolve(strict=True)
    if target.parent != releases_dir:
        raise ValueError('OpenClaw plugin release must live inside managed releases directory')
    current = plugin_base / 'current'
    previous = current.resolve().name if current.is_symlink() and current.exists() else None
    tmp_link = plugin_base / ('.current-' + uuid.uuid4().hex + '.tmp')
    try:
        os.symlink(target, tmp_link)
        os.replace(tmp_link, current)
    finally:
        tmp_link.unlink(missing_ok=True)
    dir_fd = os.open(plugin_base, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    record = {
        'schema': 'agentbridge.openclaw-plugin-release.v1',
        'candidate': commit,
        'release': target.name,
        'previous': previous,
        'current': str(current),
        'switchedAt': timestamp(),
    }
    save(plugin_base / 'plugin-release.json', record)
    return record


def prune_old_releases(plugin_dir, *, keep: int = 5, protect=()) -> list[str]:
    """Best-effort cleanup of old plugin releases outside current, previous, and recent keep."""
    plugin_base = external(plugin_dir)
    releases_dir = plugin_base / 'releases'
    if not releases_dir.is_dir():
        return []
    protected = {name for name in protect if isinstance(name, str) and name}
    cur = plugin_base / 'current'
    if cur.is_symlink() and cur.exists():
        protected.add(cur.resolve().name)
    try:
        candidates = [
            p for p in releases_dir.iterdir()
            if p.is_dir() and not p.is_symlink() and re.fullmatch(r'[0-9a-f]{12}', p.name)
        ]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        removed = []
        for index, entry in enumerate(candidates):
            if index < keep or entry.name in protected:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
        return removed
    except OSError:
        return []
