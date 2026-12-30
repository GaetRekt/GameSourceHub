"""Memory-bounded Git transport for very large GameSourceHub exports.

The Gitea/GitHub Contents API embeds the *entire* file as Base64 JSON; at
hundreds of MiB it can exhaust the process or exceed proxy request limits.
This implementation builds a commit using Git plumbing without checking out
remote blobs and pushes it over the regular smart Git protocol. The remote
keeps the same file paths and raw URLs expected by GameDeck.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

_GIT_TIMEOUT_SECONDS = 3600
_MAX_ERROR_CHARS = 900


def _remote_url(cfg: dict) -> str:
    if str(cfg.get('kind') or '') != 'gitea':
        raise ValueError('Le transport Git volumineux est disponible seulement pour Gitea.')
    base = str(cfg.get('base_url') or '').rstrip('/')
    parsed = urlsplit(base)
    if (parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError('Publication Git : configure une URL Gitea HTTPS sans identifiants ni paramètres.')
    owner, repo = str(cfg.get('owner') or ''), str(cfg.get('repo') or '')
    if not owner or not repo or '/' in owner or '/' in repo or '\\' in owner + repo:
        raise ValueError('Publication Git : propriétaire ou dépôt invalide.')
    return base + '/' + quote(owner, safe='') + '/' + quote(repo.removesuffix('.git'), safe='') + '.git'


def _verb(args: list[str]) -> str:
    """Git sub-command of ``args`` for messages (« fetch », not the leading ``-c``)."""
    it = iter(args)
    for arg in it:
        if arg == '-c':
            next(it, None)
        elif not arg.startswith('-'):
            return arg
    return 'git'


def _run(root: Path, args: list[str], *, env: dict[str, str], timeout: int = 120,
         allow_failure: bool = False) -> str:
    try:
        # v0.1.212: core.bigFileThreshold=16m makes hash-object and pack-objects stream
        # every export above 16 MiB. With Git's 512 MiB default a 325 MiB catalogue was
        # read whole into RAM (peak 329 MiB for hash-object, 338 MiB for the push) instead
        # of ~12 MiB. gc/maintenance are pointless in a throw-away repository.
        proc = subprocess.run(['git', '-c', 'credential.helper=', '-c', 'core.askPass=' + env['GIT_ASKPASS'],
                               '-c', 'core.bigFileThreshold=16m', '-c', 'gc.auto=0',
                               '-c', 'maintenance.auto=false', *args], cwd=root, env=env, text=True, capture_output=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'Git : délai dépassé ({timeout} s) pour {_verb(args)}.') from exc
    except OSError as exc:
        raise RuntimeError(f'Git indisponible : {exc}. Reconstruis le conteneur avec Git installé.') from exc
    if proc.returncode and not allow_failure:
        # Credentials are supplied exclusively through GIT_ASKPASS; never put them
        # into arguments or URLs. Keep command output bounded for UI/logging.
        detail = (proc.stderr or proc.stdout or f'exit={proc.returncode}').strip()[-_MAX_ERROR_CHARS:]
        raise RuntimeError(f'Git {_verb(args)} : {detail}')
    return proc.stdout.strip() if not proc.returncode else ''


def _git_env(token: str, askpass: Path, *, username: str = 'oauth2') -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': str(askpass),
        'GSH_GIT_USERNAME': username, 'GSH_GIT_PASSWORD': token,
        'GIT_AUTHOR_NAME': 'GameSourceHub Publisher', 'GIT_AUTHOR_EMAIL': 'gamesourcehub@localhost.invalid',
        'GIT_COMMITTER_NAME': 'GameSourceHub Publisher', 'GIT_COMMITTER_EMAIL': 'gamesourcehub@localhost.invalid',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_LFS_SKIP_SMUDGE': '1',
    })
    return env


def _check_path(relative_path: str) -> str:
    path = str(relative_path or '').replace('\\', '/')
    parts = path.split('/')
    if (not path or path.startswith('/') or '\x00' in path
            or any(part in {'', '.', '..', '.git'} for part in parts)
            or any(re.search(r'[\x00-\x1f]', part) for part in parts)):
        raise ValueError(f'Chemin de publication Git invalide : {path[:100]}')
    return path


def publish_git_batch(cfg: dict, files: list[tuple[Path, str]], *,
                      log: Callable[[str], None] | None = None,
                      remote_url: str | None = None) -> list[dict]:
    """Publish exports atomically to one Gitea branch with bounded RAM.

    ``remote_url`` is an internal test hook, never derived from HTTP payloads;
    production always uses the validated HTTPS Gitea URL from saved config.
    """
    if not shutil.which('git'):
        raise RuntimeError('Git est absent du conteneur. Reconstruis avec le Dockerfile de cette version.')
    if not files:
        return []
    branch = str(cfg.get('branch') or 'main').strip()
    if not branch or branch.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_.\-/]+', branch):
        raise ValueError('Nom de branche Git invalide.')
    remote = remote_url if remote_url is not None else _remote_url(cfg)
    prepared = [(path, _check_path(remote_path)) for path, remote_path in files]
    if len({name for _, name in prepared}) != len(prepared):
        raise ValueError('Chemins distants dupliqués pendant la publication Git.')

    with tempfile.TemporaryDirectory(prefix='gsh-publish-git-') as tmp:
        root = Path(tmp)
        askpass = root / 'askpass.sh'
        # No token written to disk, argv, Git config or remote URL.
        askpass.write_text('#!/bin/sh\ncase "$1" in *Username*) printf "%s" "$GSH_GIT_USERNAME";; *) printf "%s" "$GSH_GIT_PASSWORD";; esac\n', encoding='utf-8')
        askpass.chmod(0o700)
        env = _git_env(str(cfg.get('token') or ''), askpass,
                       username=str(os.getenv('GSH_PUBLISH_GIT_USERNAME') or cfg.get('git_username') or cfg.get('owner') or 'oauth2'))
        _run(root, ['init', '-q'], env=env)
        _run(root, ['remote', 'add', 'origin', remote], env=env)
        _run(root, ['check-ref-format', f'refs/heads/{branch}'], env=env)
        if log:
            log(f'📦 Gros export : transport Git (sans Base64), {len(prepared)} fichier(s)')
        # v0.1.212: an empty repository (or a new branch) is a first commit, like the
        # Contents API which creates the branch, instead of a « couldn't find remote ref ».
        heads = _run(root, ['ls-remote', '--heads', 'origin', f'refs/heads/{branch}'],
                     env=env, timeout=300)
        parent = ''
        if any(line.split('\t')[-1] == f'refs/heads/{branch}' for line in heads.splitlines()):
            # Shallow + blobless fetch: only existing commits/trees are necessary.
            # The remote already owns its old blobs, and no checkout is performed.
            _run(root, ['-c', 'protocol.version=2', 'fetch', '--no-tags', '--depth=1',
                        '--filter=blob:none', 'origin', f'refs/heads/{branch}'],
                 env=env, timeout=_GIT_TIMEOUT_SECONDS)
            parent = _run(root, ['rev-parse', '--verify', 'FETCH_HEAD'], env=env)
            _run(root, ['read-tree', f'{parent}^{{tree}}'], env=env, timeout=300)
        elif log:
            log(f'🌱 Branche {branch} absente du dépôt distant : premier commit')
        results = []
        changed = False
        for file_path, path in prepared:
            if not file_path.is_file():
                raise FileNotFoundError(f'Export à publier introuvable : {file_path.name}')
            blob = _run(root, ['hash-object', '-w', '--', str(file_path)],
                        env=env, timeout=_GIT_TIMEOUT_SECONDS)
            existing = _run(root, ['ls-files', '--stage', '--', path], env=env)
            old_sha = existing.split()[1] if existing else ''
            action = 'unchanged' if old_sha == blob else ('updated' if old_sha else 'created')
            if action != 'unchanged':
                _run(root, ['update-index', '--add', '--cacheinfo', f'100644,{blob},{path}'], env=env)
                changed = True
            results.append({'remote_path': path, 'action': action, 'status': 200, 'transport': 'git'})
            if log:
                log(f'📄 {path} : {action} ({file_path.stat().st_size / (1024**2):.1f} MiB)')
        if not changed:
            return results
        # --missing-ok: the unchanged blobs of the remote tree are deliberately absent
        # (blobless fetch). Without it write-tree checks that every blob exists and the
        # partial-clone machinery downloads all of them, i.e. the whole published catalogue.
        tree = _run(root, ['write-tree', '--missing-ok'], env=env)
        commit = _run(root, ['commit-tree', tree, *(['-p', parent] if parent else []),
                             '-m', 'Update GameSourceHub exports'], env=env)
        _run(root, ['-c', 'pack.threads=1', '-c', 'pack.window=0',
                    '-c', 'pack.windowMemory=32m', '-c', 'pack.deltaCacheSize=16m',
                    '-c', 'core.compression=1', 'push', '--porcelain', 'origin',
                    f'{commit}:refs/heads/{branch}'], env=env, timeout=_GIT_TIMEOUT_SECONDS)
        if log:
            log(f'✅ Publication Git validée : commit {commit[:12]}')
        return results
