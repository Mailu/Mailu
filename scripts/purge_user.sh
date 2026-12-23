#!/bin/sh
# Keep the helper self-contained for installations that download just this file.
exec python3 - <<'PY'
import base64
import hashlib
import json
from pathlib import Path
from shlex import quote
import subprocess
import sys


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


def mailbox_shard(email):
    # Match socrate.system.mailbox_shard in the Dovecot userdb.
    digest = hashlib.blake2s(email.encode(), digest_size=2).digest()
    return base64.b32encode(digest).decode()[:2].lower()


def directories(parent):
    for path in parent.iterdir():
        if not path.is_symlink() and path.is_dir():
            yield path


imap = docker('compose', 'ps', '-q', 'imap')
if not imap:
    sys.exit('Run this helper in the Compose directory with Mailu running.')
mounts = json.loads(docker('inspect', imap))[0]['Mounts']
roots = [Path(m['Source']) for m in mounts if m['Destination'] == '/mail']
if len(roots) != 1 or not roots[0].is_absolute() or roots[0] == Path('/') or roots[0].is_symlink():
    sys.exit('Cannot identify the IMAP mail directory.')

# Without --full the export omits enabled=True.
export = docker('compose', 'exec', '-T', 'admin', 'flask', 'mailu', 'config-export',
                '--full', '-j', 'user.email', 'user.enabled')
users = {}
for user in json.loads(export)['user']:
    email = user.get('email')
    if (not isinstance(email, str) or email.count('@') != 1 or not all(email.split('@'))
            or email in users or not isinstance(user.get('enabled'), bool)):
        sys.exit('Invalid user in Mailu export. Aborted.')
    users[email] = user['enabled']
if not users:
    sys.exit('Mailu returned no users. Aborted.')

unknown, disabled = {}, {}
for domain in directories(roots[0]):
    if domain.name in {'etc', 'run', 'usr'} or '@' in domain.name:
        continue
    for shard in directories(domain):
        if len(shard.name) != 2:
            continue
        for home in directories(shard):
            email = f'{home.name}@{domain.name}'
            if '@' in home.name or shard.name != mailbox_shard(email):
                continue
            if email not in users:
                unknown[email] = home
            elif users[email] is False:
                disabled[email] = home

if not unknown and not disabled:
    print('Nothing to clean up.')
    sys.exit(0)

webmail = subprocess.run(['docker', 'compose', 'exec', '-T', 'webmail', 'test', '-e',
                          '/data/roundcube.db'], stderr=subprocess.DEVNULL).returncode == 0
for homes, title in [(unknown, 'delete maildirs unknown to mailu'), (disabled, 'purge disabled users')]:
    if homes:
        print(f'# To {title}, run:')
    for email, home in homes.items():
        commands = []
        if homes is disabled:
            commands.append(f'docker compose exec -T admin flask mailu user-delete -r {quote(email)}')
        commands.append(f'rm -rf {quote(str(home))}')
        if webmail:
            delete = f'/var/www/roundcube/bin/deluser.sh --host=front {quote(email)}'
            commands.append(f'docker compose exec -T webmail su mailu -c {quote(delete)}')
        print(' && '.join(commands))
PY
