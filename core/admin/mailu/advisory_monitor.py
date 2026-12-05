#!/usr/bin/env python3
"""Poll Mailu advisories; acknowledged delivery uses at-least-once semantics."""
import argparse
import errno
import fcntl
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = 'https://api.github.com/repos/Mailu/Mailu/security-advisories'
# GitHub's Link header uses the repository's immutable numeric ID.
API_REPOSITORY_PATH = '/repositories/49386559/security-advisories'
ID = re.compile(r'^GHSA-[23456789cfghjmpqrvwx]{4}-[23456789cfghjmpqrvwx]{4}-[23456789cfghjmpqrvwx]{4}$')
MAX_BODY = 4 * 1024 * 1024
MAX_PAGES = 20
READ_TIMEOUT = 5
REQUEST_DEADLINE = 30


class MonitorError(Exception):
    pass


class CommitUncertain(MonitorError):
    pass


class DeliveryError(MonitorError):
    pass


class TransientError(MonitorError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, 'redirect blocked', headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def valid_api_url(url):
    target = urllib.parse.urlsplit(url)
    base = urllib.parse.urlsplit(API)
    tail = target.path.removeprefix(base.path + '/')
    allowed_path = target.path in (base.path, API_REPOSITORY_PATH) or (target.path.startswith(base.path + '/') and ID.fullmatch(tail))
    return (target.scheme == base.scheme and target.netloc == base.netloc and
            allowed_path and not target.fragment and not target.username and not target.password)


def next_link(header, current):
    """Parse link-values and parameters without interpreting quoted text as syntax."""
    if not header:
        return None
    token = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
    pos, found = 0, []
    length = len(header)
    while pos < length:
        while pos < length and header[pos] in ' \t':
            pos += 1
        if pos >= length or header[pos] != '<':
            raise MonitorError('invalid pagination link')
        end = header.find('>', pos + 1)
        if end < 0 or '<' in header[pos + 1:end]:
            raise MonitorError('invalid pagination link')
        uri, pos = header[pos + 1:end], end + 1
        relations = []
        while True:
            while pos < length and header[pos] in ' \t':
                pos += 1
            if pos == length or header[pos] == ',':
                break
            if header[pos] != ';':
                raise MonitorError('invalid pagination link')
            pos += 1
            while pos < length and header[pos] in ' \t':
                pos += 1
            match = token.match(header, pos)
            if not match:
                raise MonitorError('invalid pagination link')
            name, pos = match.group().lower(), match.end()
            while pos < length and header[pos] in ' \t':
                pos += 1
            if pos >= length or header[pos] != '=':
                raise MonitorError('invalid pagination link')
            pos += 1
            while pos < length and header[pos] in ' \t':
                pos += 1
            if pos < length and header[pos] == '"':
                pos += 1
                value = []
                while pos < length and header[pos] != '"':
                    if header[pos] == '\\':
                        pos += 1
                        if pos >= length:
                            raise MonitorError('invalid pagination link')
                    if ord(header[pos]) < 32 or ord(header[pos]) == 127:
                        raise MonitorError('invalid pagination link')
                    value.append(header[pos]); pos += 1
                if pos == length:
                    raise MonitorError('invalid pagination link')
                pos += 1
                value = ''.join(value)
            else:
                match = token.match(header, pos)
                if not match:
                    raise MonitorError('invalid pagination link')
                value, pos = match.group(), match.end()
            if name == 'rel':
                relations.append(value)
        if len(relations) > 1:
            raise MonitorError('ambiguous pagination relation')
        if relations and 'next' in relations[0].lower().split():
            try:
                target = urllib.parse.urljoin(current, uri)
                if not valid_api_url(target) or urllib.parse.urlsplit(target).path not in (urllib.parse.urlsplit(API).path, API_REPOSITORY_PATH):
                    raise MonitorError('pagination link leaves the trusted API endpoint')
            except ValueError as exc:
                raise MonitorError('invalid pagination link') from exc
            found.append(target)
        if pos < length:
            pos += 1
            if not header[pos:].strip():
                raise MonitorError('invalid pagination link')
    if len(found) > 1:
        raise MonitorError('ambiguous pagination link')
    return found[0] if found else None


def request_json(url, token=None):
    if not valid_api_url(url):
        raise MonitorError('request leaves the trusted API endpoint')
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'mailu-advisory-monitor/0.2',
               'X-GitHub-Api-Version': '2022-11-28'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, headers=headers)
    deadline = time.monotonic() + REQUEST_DEADLINE
    chunks, size = [], 0
    with urllib.request.build_opener(NoRedirect).open(req, timeout=READ_TIMEOUT) as response:
        if response.status != 200:
            raise TransientError('GitHub returned an unexpected HTTP status')
        link = ','.join(value for value in response.headers.get_all('Link', []) if value.strip())
        while True:
            if time.monotonic() >= deadline:
                raise TransientError('GitHub response deadline exceeded')
            chunk = response.read1(min(65536, MAX_BODY + 1 - size))
            if not chunk:
                if getattr(response, 'length', None) not in (None, 0):
                    raise TransientError('truncated GitHub response')
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_BODY:
                raise MonitorError('GitHub response exceeds the size limit')
    if time.monotonic() >= deadline:
        raise TransientError('GitHub response deadline exceeded')
    try:
        return json.loads(b''.join(chunks)), next_link(link, url)
    except (ValueError, RecursionError) as exc:
        raise MonitorError('GitHub returned invalid JSON') from exc


def validate_timestamp(value):
    if not isinstance(value, str):
        raise MonitorError('advisory timestamp is missing')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise MonitorError('invalid advisory timestamp') from exc
    if parsed.tzinfo is None:
        raise MonitorError('advisory timestamp lacks a timezone')
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def safe_text(value, limit=500):
    if not isinstance(value, str):
        raise MonitorError('invalid advisory text')
    return ''.join(ch for ch in value if unicodedata.category(ch)[0] != 'C' and unicodedata.category(ch) not in ('Zl', 'Zp'))[:limit]


def optional_text(value, limit=500):
    if value is None:
        return None
    return safe_text(value, limit)


def normalize_severity(value):
    severity = 'unknown' if value is None or value == '' else value
    if severity == 'moderate':
        severity = 'medium'
    if severity not in ('critical', 'high', 'medium', 'low', 'unknown'):
        raise MonitorError('invalid advisory severity')
    return severity


def fetch_all(fetch=None, token=None):
    """Follow validated cursor links; never use partial pages for state."""
    fetch = fetch or request_json
    result, visited = {}, set()
    token = token if token is not None else os.environ.get('GITHUB_TOKEN')
    url = API + '?per_page=100&state=published&sort=created&direction=asc'
    for _ in range(MAX_PAGES):
        if url in visited:
            raise MonitorError('pagination loop')
        visited.add(url)
        batch, following = fetch(url, token)
        if not isinstance(batch, list) or len(batch) > 100:
            raise MonitorError('invalid advisory page')
        for entry in batch:
            if not isinstance(entry, dict):
                raise MonitorError('invalid advisory record')
            identifier = entry.get('ghsa_id')
            if not isinstance(identifier, str) or not ID.fullmatch(identifier):
                raise MonitorError('invalid advisory identifier')
            if identifier in result:
                raise TransientError('duplicate advisory across pages; retry')
            if entry.get('state') != 'published':
                raise MonitorError('unexpected advisory state in published feed')
            summary = safe_text(entry.get('summary'))
            if not summary:
                raise MonitorError('empty advisory summary')
            severity = normalize_severity(entry.get('severity'))
            cve = entry.get('cve_id')
            if cve is not None:
                cve = safe_text(cve, 100)
            vulnerabilities = entry.get('vulnerabilities')
            if vulnerabilities is None:
                vulnerabilities = []
            if not isinstance(vulnerabilities, list) or len(vulnerabilities) > 200:
                raise MonitorError('invalid advisory vulnerabilities')
            packages = []
            for item in vulnerabilities:
                if not isinstance(item, dict) or not isinstance(item.get('package') if item.get('package') is not None else {}, dict):
                    raise MonitorError('invalid advisory package')
                package = item.get('package') or {}
                packages.append({key: optional_text(value, 500)
                    for key, value in {'package': package.get('name'), 'ecosystem': package.get('ecosystem'),
                                       'affected': item.get('vulnerable_version_range'),
                                       'patched': item.get('patched_versions')}.items()})
            result[identifier] = {'id': identifier, 'updated_at': validate_timestamp(entry.get('updated_at')),
                'summary': summary, 'severity': severity, 'cve_id': cve, 'vulnerabilities': packages,
                'url': 'https://github.com/Mailu/Mailu/security/advisories/' + identifier}
        if not following:
            return result
        if not valid_api_url(following) or urllib.parse.urlsplit(following).path not in (urllib.parse.urlsplit(API).path, API_REPOSITORY_PATH):
            raise MonitorError('pagination link leaves the trusted API endpoint')
        url = following
    raise MonitorError('advisory pagination limit reached')


def fingerprint(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode()).hexdigest()


def differences(current, previous, prior_present=None):
    events = []
    for identifier, record in sorted(current.items()):
        old_hash = previous.get(identifier)
        if old_hash != fingerprint(record) or (prior_present is not None and identifier not in prior_present):
            change = 'new' if old_hash is None else ('reappeared' if prior_present is not None and identifier not in prior_present else 'updated')
            events.append(dict(record, change=change, applicability='unknown'))
    if prior_present is not None:
        for identifier in sorted(set(prior_present) - set(current)):
            events.append({'id': identifier, 'change': 'missing_from_feed', 'applicability': 'unknown',
                           'url': 'https://github.com/Mailu/Mailu/security/advisories/' + identifier})
    return events


def open_private(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise MonitorError('cannot safely open private file') from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise MonitorError('private file must be owned and inaccessible to group and others')
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_token(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise MonitorError('cannot safely open token file') from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o027):
            raise MonitorError('token file must be owned by root or the current user, without group write or other access')
        chunks, size = [], 0
        while True:
            chunk = os.read(fd, min(4096, 16385 - size))
            if not chunk:
                break
            chunks.append(chunk); size += len(chunk)
            if size > 16384:
                raise MonitorError('token file is too large')
        token = b''.join(chunks).decode('utf-8').strip()
        if not token or any(ch.isspace() or unicodedata.category(ch)[0] == 'C' for ch in token):
            raise MonitorError('token file is empty or contains whitespace/control characters')
        return token
    except UnicodeError as exc:
        raise MonitorError('token file is not UTF-8') from exc
    finally:
        os.close(fd)


def read_state(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    fd = open_private(path)
    try:
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            fd = -1
            state = json.load(stream)
        if not isinstance(state, dict) or type(state.get('schema')) is not int or state['schema'] not in (1, 2) or not isinstance(state.get('seen'), dict):
            raise ValueError('bad schema')
        if not all(isinstance(k, str) and ID.fullmatch(k) and isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v)
                   for k, v in state['seen'].items()):
            raise ValueError('bad state')
        if state['schema'] == 1:
            state = {'schema': 2, 'seen': state['seen'], 'present': list(state['seen']), 'migrated_from': 1}
        if not isinstance(state.get('present'), list) or not all(isinstance(k, str) and k in state['seen'] for k in state['present']):
            raise ValueError('bad present set')
        return state
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise MonitorError('state unreadable or invalid; refusing to reset it') from exc
    finally:
        if fd != -1:
            os.close(fd)


def save_state(path, seen, present=None):
    fd, temp = tempfile.mkstemp(prefix='.mailu-cve-', dir=path.parent)
    replaced = False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fd = -1
            json.dump({'schema': 2, 'seen': seen, 'present': sorted(present if present is not None else seen),
                       'checked_at': datetime.now(timezone.utc).isoformat()}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        replaced = True
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        if replaced:
            raise CommitUncertain('state replaced but directory sync failed; durability is uncertain') from exc
        raise
    finally:
        if fd != -1:
            os.close(fd)
        if os.path.exists(temp):
            os.unlink(temp)


def run(state_path, deliver, fetch=None, *, preview=False, initialize=False):
    """Deliver via an acknowledging callback before recording state, or preview without committing."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise MonitorError('state directory must be owned and not group/world writable')
    lock_path = path.with_name(path.name + '.lock')
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise MonitorError('cannot safely open lock file') from exc
        raise
    with os.fdopen(fd, 'r+') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise MonitorError('lock file must be private, owned and regular')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TransientError('another monitor run is active') from exc
        state = read_state(path)
        if initialize and state is not None:
            raise MonitorError('state already exists; initialization refused')
        current = (fetch or fetch_all)()
        previous = state['seen'] if state else {}
        events = differences(current, previous, state['present'] if state else None)
        if state and state.get('migrated_from') == 1:
            for event in events:
                if event['change'] == 'updated':
                    event['reason'] = 'Legacy state used a different fingerprint; an update may reflect migration.'
        if initialize:
            events = []
        if events:
            deliver(events)
        if not preview:
            seen = dict(previous)
            seen.update({identifier: fingerprint(record) for identifier, record in current.items()})
            save_state(path, seen, current)
        return events


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', required=True, help='Private state file')
    parser.add_argument('--init', action='store_true', help='Explicitly establish a baseline without notification')
    parser.add_argument('--github-token-file', help='Read a GitHub token from a protected file')
    parser.add_argument('--exec', dest='command', nargs=argparse.REMAINDER,
                        help='Run a notifier; JSON is passed on stdin and zero exit acknowledges delivery')
    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    if '--exec' in argv:
        index = argv.index('--exec')
        if len(argv) > index + 1 and argv[index + 1] == '--':
            del argv[index + 1]
    args = parser.parse_args(argv)
    if args.command == []:
        parser.error('--exec requires a command')
    if args.init and args.command:
        parser.error('--init and --exec cannot be combined')
    try:
        measurement = {}
        def fetch():
            token = read_token(args.github_token_file) if args.github_token_file else None
            data = fetch_all(token=token)
            measurement['count'] = len(data)
            return data
        def report(events):
            return {'events': events, 'checked_at': datetime.now(timezone.utc).isoformat(),
                    'source': API, 'advisory_count': measurement['count'],
                    'coverage': 'Published Mailu advisories only; image applicability unknown.'}
        def deliver(events):
            payload = json.dumps(report(events), ensure_ascii=True)
            if args.command:
                try:
                    outcome = subprocess.run(args.command, input=payload, text=True, timeout=30, check=False)
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.EACCES, errno.EISDIR, errno.ENOEXEC, errno.ENOTDIR):
                        raise MonitorError('notifier command is not executable') from exc
                    raise
                if outcome.returncode:
                    raise DeliveryError('notifier exited unsuccessfully')
            else:
                print(payload, flush=True)
        events = run(args.state, deliver, fetch=fetch, preview=not args.command and not args.init, initialize=args.init)
        if not events and not args.command:
            print(json.dumps(report([])), flush=True)
        return 0
    except CommitUncertain:
        print('State was replaced, but directory sync failed; durability is uncertain.', file=sys.stderr)
        return 3
    except urllib.error.HTTPError as error:
        retry = error.headers.get('Retry-After', '') if error.headers else ''
        suffix = f' Retry-After: {retry} seconds.' if retry.isdecimal() else ''
        print(f'GitHub HTTP error {error.code}; retry later.{suffix}', file=sys.stderr)
        return 1
    except (http.client.HTTPException, urllib.error.URLError, TimeoutError, subprocess.TimeoutExpired):
        print('Network or notifier timeout/protocol failure; state not committed.', file=sys.stderr)
        return 1
    except DeliveryError as error:
        print('Delivery error: ' + str(error), file=sys.stderr)
        return 1
    except TransientError as error:
        print('Temporary monitor error: ' + str(error), file=sys.stderr)
        return 1
    except MonitorError as error:
        print('Monitor error: ' + str(error), file=sys.stderr)
    except OSError as error:
        print(f'Local I/O failed (errno {error.errno}); state not committed unless reported otherwise.', file=sys.stderr)
        return 1
    except (ValueError, TypeError, RecursionError):
        print('Invalid data; state not committed unless reported otherwise.', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
