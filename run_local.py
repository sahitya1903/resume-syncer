


from __future__ import annotations

import argparse
import base64
import os
import re
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

SELENIUM_SCRIPT = 'selenium_script.py'
UPLOAD_SCRIPT = 'upload_to_gdrive.py'
SECRETS_FILE = '.secrets'

RESUME_KEY = re.compile(r'OVERLEAF_URL(?:_(\w+))?')
INLINE_COMMENT = re.compile(r'\s+#')
QUOTES = ('"', "'")


class SyncError(Exception):
    pass


def _closing_quote(text, quote):
    i = 0
    while i < len(text):
        if text[i] == '\\':
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def parse_secrets(content):
    secrets = {}
    lines = iter(content.splitlines())
    for raw in lines:
        line = raw.strip().lstrip('﻿')
        if not line or line.startswith('#') or '=' not in line:
            continue

        key, val = (part.strip() for part in line.split('=', 1))
        if key.startswith('export '):
            key = key[len('export '):].strip()
        if not key:
            continue

        quote = val[:1]
        if quote not in QUOTES:
            val = INLINE_COMMENT.split(val, maxsplit=1)[0].rstrip()
        else:
            chunks, rest = [], val[1:]
            while True:
                end = _closing_quote(rest, quote)
                if end >= 0:
                    chunks.append(rest[:end])
                    trailer = rest[end + 1:].strip()
                    if trailer and not trailer.startswith('#'):
                        raise SyncError(
                            f'{key}: unexpected text after the closing {quote} '
                            f'({trailer[:40]!r}). Multi-line JSON must be wrapped '
                            f"in single quotes, since it contains unescaped \".")
                    break
                chunks.append(rest)
                nxt = next(lines, None)
                if nxt is None:
                    raise SyncError(f'{key}: unterminated {quote} quote')
                rest = nxt
            val = '\n'.join(chunks)

        if key in secrets:
            raise SyncError(f'{key}: defined more than once')
        secrets[key] = val
    return secrets


def load_secrets(path):
    secrets = {}
    if path is not None:
        try:
            with open(path, encoding='utf-8') as f:
                secrets = parse_secrets(f.read())
        except FileNotFoundError:
            raise SyncError(
                f'{path} not found. Create it from .secrets.example, or export '
                f'the OVERLEAF_URL* variables and pass --no-secrets-file.')
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o077:
            print(f'Warning: {path} is group/world readable '
                  f'({mode:04o}). Run: chmod 600 {path}', file=sys.stderr)

    env_keys = (k for k in os.environ if k.startswith(('OVERLEAF_URL', 'GDRIVE_')))
    merged = {k: os.environ[k] for k in env_keys}
    merged.update(secrets)
    return merged


def lookup(secrets, base, suffix, fallback=True):
    value = secrets.get(f'{base}{suffix}')
    if value or not fallback:
        return value
    return secrets.get(base)


def drive_link(secrets, suffix):
    return lookup(secrets, 'GDRIVE_LINK', suffix, fallback=not suffix)


def service_account(secrets, suffix):
    inline = lookup(secrets, 'GDRIVE_SERVICE_ACCOUNT', suffix)
    if inline:
        return inline

    path = lookup(secrets, 'GDRIVE_SERVICE_ACCOUNT_FILE', suffix)
    if path:
        expanded = os.path.expanduser(path)
        try:
            with open(expanded, encoding='utf-8') as f:
                return f.read()
        except OSError as exc:
            raise SyncError(f'cannot read service-account file {expanded}: {exc}')

    encoded = lookup(secrets, 'GDRIVE_SERVICE_ACCOUNT_B64', suffix)
    if encoded:
        try:
            return base64.b64decode(encoded, validate=True).decode('utf-8')
        except Exception as exc:
            raise SyncError(f'GDRIVE_SERVICE_ACCOUNT_B64 is not valid base64: {exc}')
    return None


SENSITIVE = re.compile(r'SERVICE_ACCOUNT|KEY|TOKEN|SECRET|PASSWORD|LINK')


def build_masker(secrets):
    values = set()
    for key, value in secrets.items():
        if not SENSITIVE.search(key):
            continue
        for piece in [value, *value.splitlines()]:
            piece = piece.strip()
            if len(piece) >= 8:
                values.add(piece)
    ordered = sorted(values, key=len, reverse=True)

    def mask(text):
        for value in ordered:
            if value in text:
                text = text.replace(value, '***')
        return text

    return mask


def discover(secrets):
    resumes, origins = {}, {}
    for key, value in secrets.items():
        match = RESUME_KEY.fullmatch(key)
        if not match:
            if key.startswith('OVERLEAF_URL'):
                print(f'Warning: ignoring {key}; expected OVERLEAF_URL or '
                      f'OVERLEAF_URL_<NAME>', file=sys.stderr)
            continue
        if not value.strip():
            print(f'Warning: ignoring {key}; value is empty', file=sys.stderr)
            continue

        name = (match.group(1) or 'resume').lower()
        if name in resumes:
            raise SyncError(
                f'{key} and {origins[name]} both resolve to the resume name '
                f'"{name}". Rename one of them.')
        resumes[name], origins[name] = value.strip(), key
    return resumes


def read_skip(path):
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return False

    skip = False
    for line in text.splitlines():
        key, sep, value = line.partition('=')
        if sep and key.strip() == 'skip':
            skip = value.strip().strip('"\'').lower() == 'true'
    return skip


def run(script, *args, env=None, emit=print, mask=lambda text: text):
    if not os.path.isfile(script):
        raise SyncError(f'helper script {script} not found')

    process = subprocess.Popen(
        [sys.executable, script, *args],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    with process.stdout:
        for line in process.stdout:
            emit(mask(line.rstrip('\n')))
    return process.wait()


def sync(name, url, suffix, secrets, args, emit, mask):
    link = drive_link(secrets, suffix)
    key_json = service_account(secrets, suffix)

    if args.dry_run:
        destination = 'Google Drive' if (link and key_json) else 'nowhere'
        emit(f'[dry-run] would compile {name} from {mask(url)} '
             f'and upload to {destination}')
        return 'dry-run'

    fd, output_path = tempfile.mkstemp(prefix=f'{name}-output-')
    os.close(fd)
    try:
        emit(f'--- Compiling {name} ---')
        code = run(SELENIUM_SCRIPT, url, name, emit=emit, mask=mask,
                   env={**os.environ, 'GITHUB_OUTPUT': output_path})
        if code:
            raise SyncError(f'{SELENIUM_SCRIPT} exited with code {code}')
        unchanged = read_skip(output_path)
    finally:
        os.remove(output_path)

    if unchanged and not args.force:
        emit(f'{name} is unchanged; skipping upload (use --force to override)')
        return 'unchanged'

    missing = [
        label for label, value in
        (('GDRIVE_LINK' + suffix, link), ('GDRIVE_SERVICE_ACCOUNT', key_json))
        if not value
    ]
    if missing:
        emit(f'{name}: no upload configured ({", ".join(missing)} '
             f'not set for this resume); PDF was still compiled')
        return 'no-upload-config'

    emit(f'--- Uploading {name} to Google Drive ---')
    code = run(UPLOAD_SCRIPT, name, emit=emit, mask=mask, env={
        **os.environ,
        'GDRIVE_LINK': link,
        'GDRIVE_SERVICE_ACCOUNT_KEY': key_json,
    })
    if code:
        raise SyncError(f'{UPLOAD_SCRIPT} exited with code {code}')
    return 'uploaded'


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Compile Overleaf resumes and upload them to Google Drive.')
    parser.add_argument('--only', metavar='NAMES',
                        help='comma-separated resume names to sync')
    parser.add_argument('--list', action='store_true',
                        help='list discovered resumes and exit')
    parser.add_argument('--check', action='store_true',
                        help='validate configuration and exit')
    parser.add_argument('--force', action='store_true',
                        help='upload even when the resume is unchanged')
    parser.add_argument('--dry-run', action='store_true',
                        help='show what would happen without running anything')
    parser.add_argument('--jobs', type=int, default=1, metavar='N',
                        help='sync up to N resumes in parallel (default 1)')
    parser.add_argument('--secrets', default=SECRETS_FILE, metavar='PATH',
                        help=f'path to the secrets file (default {SECRETS_FILE})')
    parser.add_argument('--no-secrets-file', action='store_true',
                        help='read configuration from the environment only')
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error('--jobs must be at least 1')
    return args


def select(resumes, only):
    if not only:
        return resumes
    wanted = [n.strip().lower() for n in only.split(',') if n.strip()]
    unknown = [n for n in wanted if n not in resumes]
    if unknown:
        raise SyncError(
            f'unknown resume name(s): {", ".join(unknown)}. '
            f'Available: {", ".join(resumes) or "none"}')
    return {name: resumes[name] for name in wanted}


def suffix_for(name):
    return '' if name == 'resume' else f'_{name.upper()}'


def describe(name, secrets):
    suffix = suffix_for(name)
    missing = [
        label for label, value in (
            ('GDRIVE_LINK' + suffix, drive_link(secrets, suffix)),
            ('GDRIVE_SERVICE_ACCOUNT', service_account(secrets, suffix)),
        ) if not value
    ]
    state = 'compile + upload' if not missing else \
        f'compile only ({", ".join(missing)} not set)'
    return f'  {name:<16} {state}'


GDRIVE_BASES = (
    'GDRIVE_SERVICE_ACCOUNT_FILE',
    'GDRIVE_SERVICE_ACCOUNT_B64',
    'GDRIVE_SERVICE_ACCOUNT',
    'GDRIVE_LINK',
)


def orphans(secrets, resumes):
    known = {suffix_for(name) for name in resumes} | {''}
    stray = []
    for key in secrets:
        if not key.startswith('GDRIVE_'):
            continue
        for base in GDRIVE_BASES:
            if key.startswith(base):
                if key[len(base):] not in known:
                    stray.append(key)
                break
        else:
            stray.append(key)
    return stray


def main(argv=None):
    args = parse_args(argv)

    try:
        secrets = load_secrets(None if args.no_secrets_file else args.secrets)
        mask = build_masker(secrets)
        resumes = discover(secrets)
        if not resumes:
            raise SyncError('no OVERLEAF_URL or OVERLEAF_URL_<NAME> configured')
        resumes = select(resumes, args.only)
    except SyncError as exc:
        sys.exit(f'Error: {exc}')

    if args.list or args.check:
        print(f'Discovered {len(resumes)} resume(s):')
        problems = []
        for name in resumes:
            try:
                print(describe(name, secrets))
            except SyncError as exc:
                problems.append(f'{name}: {exc}')
        if args.check:
            for key in orphans(secrets, resumes):
                problems.append(f'{key} matches no configured resume (typo?)')
            for script in (SELENIUM_SCRIPT, UPLOAD_SCRIPT):
                if not os.path.isfile(script):
                    problems.append(f'helper script {script} not found')
            if problems:
                sys.exit('\nProblems:\n' + '\n'.join(f'  {p}' for p in problems))
            print('\nConfiguration looks good.')
        return 0

    results, failures = {}, {}

    def worker(item):
        name, url = item
        suffix = suffix_for(name)
        buffer = []
        emit = print if args.jobs == 1 else buffer.append
        try:
            status = sync(name, url, suffix, secrets, args, emit, mask)
        except SyncError as exc:
            emit(f'{name} FAILED: {mask(str(exc))}')
            status, failures[name] = 'failed', mask(str(exc))
        except Exception as exc:
            emit(f'{name} FAILED: {type(exc).__name__}: {mask(str(exc))}')
            status, failures[name] = 'failed', f'{type(exc).__name__}: {exc}'
        results[name] = status
        if buffer:
            print('\n'.join(buffer))
        return status

    if args.jobs == 1:
        for item in resumes.items():
            worker(item)
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(worker, resumes.items()))

    print('\n--- Summary ---')
    for name in resumes:
        print(f'  {name:<16} {results.get(name, "not run")}')
    if failures:
        sys.exit(f'\n{len(failures)} resume(s) failed: {", ".join(failures)}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
