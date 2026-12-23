"""Run the standalone purge helper against a temporary Compose installation."""
import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/purge_user.sh'


@pytest.fixture
def installation(tmp_path, monkeypatch):
    if not SCRIPT.exists():
        pytest.skip('scripts not mounted in admin image')
    (tmp_path / 'data').mkdir()
    mail = tmp_path / 'mail'
    mail.mkdir()
    docker = tmp_path / 'docker'
    docker.write_text("""#!/bin/sh
case "$*" in
    "compose ps admin --format=json") echo '{"ID":"admin"}' ;;
    "compose ps -q imap") echo imap ;;
    "inspect "*) cat mounts ;;
    "compose exec -T admin flask mailu config-export "*)
        case " $* " in
            *" --full "*) cat full ;;
            *) cat compact ;;
        esac
        exit "$EXPORT_STATUS" ;;
    "compose exec "*"webmail test -e /data/roundcube.db") exit "$WEBMAIL_STATUS" ;;
    *) exit 99 ;;
esac
""")
    docker.chmod(0o755)
    (tmp_path / 'mounts').write_text(json.dumps([{'Mounts': [
        {'Destination': '/' + name, 'Source': str(tmp_path / name)} for name in ('mail', 'data')
    ]}]))
    monkeypatch.setenv('PATH', f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv('EXPORT_STATUS', '0')
    monkeypatch.setenv('WEBMAIL_STATUS', '0')
    monkeypatch.chdir(tmp_path)
    return mail


def run_purge(users):
    Path('full').write_text(json.dumps({'user': users}))
    # The default export omits enabled=True.
    Path('compact').write_text(json.dumps({'user': [
        {'email': u['email']} if u.get('enabled') is True else u for u in users
    ]}))
    return subprocess.run(['bash', SCRIPT], capture_output=True, text=True)


@pytest.mark.parametrize('webmail', [True, False])
def test_exact_purge_targets(installation, monkeypatch, webmail):
    monkeypatch.setenv('WEBMAIL_STATUS', '0' if webmail else '1')
    mail = installation
    disabled = mail / 'example.org/rh/bob'
    orphan = mail / 'example.org/pi/gone'
    for home in (disabled, orphan, mail / 'example.org/hc/alice', mail / 'example.net/4z/alice',
                 mail / 'run/dovecot/sieve-execute', mail / 'usr/lib/modules', mail / 'etc/kw/other',
                 mail / 'example.org/xx/stale', mail / 'example.org/zz/bob'):
        for name in ('mail/cur/message', 'indexes/index', '.dovecot.sieve'):
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    outside = mail.parent / 'outside'
    (outside / 'linked').mkdir(parents=True)
    (mail / 'example.net/ws').symlink_to(outside)
    (mail / 'example.net/2b').mkdir()
    (mail / 'example.net/2b/orphan').symlink_to(outside)
    (mail / 'run/kw/hidden').mkdir(parents=True)
    before = {p for p in mail.rglob('*') if p.is_file()}
    result = run_purge([{'email': 'alice@example.org', 'enabled': True},
                        {'email': 'alice@example.net', 'enabled': True},
                        {'email': 'bob@example.org', 'enabled': False}])
    assert result.returncode == 0 and not result.stderr, result
    assert before == {p for p in mail.rglob('*') if p.is_file()}
    commands = [shlex.split(line) for line in result.stdout.splitlines() if line and not line.startswith('#')]
    assert len(commands) == 2
    targets = [Path(command[command.index('rm') + 2]) for command in commands]
    assert {p for target in targets for p in target.rglob('*') if p.is_file()} == {
        home / name for home in (disabled, orphan)
        for name in ('mail/cur/message', 'indexes/index', '.dovecot.sieve')
    }
    for home, email in [(disabled, 'bob@example.org'), (orphan, 'gone@example.org')]:
        expected = ['rm', '-rf', str(home)]
        if home == disabled:
            expected = 'docker compose exec -T admin flask mailu user-delete -r'.split() + [email, '&&'] + expected
        if webmail:
            expected += '&& docker compose exec -T webmail su mailu -c'.split() + [
                f'/var/www/roundcube/bin/deluser.sh --host=front {email}']
        assert expected in commands


def test_only_active_mailboxes(installation):
    (installation / 'example.org/hc/alice').mkdir(parents=True)
    result = run_purge([{'email': 'alice@example.org', 'enabled': True}])
    assert result.returncode == 0
    assert result.stdout.strip() == 'Nothing to clean up.'


def test_empty_export_aborts(installation):
    (installation / 'example.org/pi/gone').mkdir(parents=True)
    result = run_purge([])
    assert result.returncode != 0
    assert not result.stdout


@pytest.mark.parametrize('bad_user', [{}, {'enabled': None}, {'enabled': 'false'}, {'enabled': False, 'email': ''}])
def test_invalid_export_aborts(installation, bad_user):
    (installation / 'example.org/pi/gone').mkdir(parents=True)
    result = run_purge([{'email': 'alice@example.org', 'enabled': True},
                        {'email': 'bob@example.org', **bad_user}])
    assert result.returncode != 0
    assert 'rm -rf' not in result.stdout and 'user-delete' not in result.stdout


def test_failed_export_aborts_even_with_output(installation, monkeypatch):
    monkeypatch.setenv('EXPORT_STATUS', '1')
    (installation / 'example.org/pi/gone').mkdir(parents=True)
    result = run_purge([{'email': 'alice@example.org', 'enabled': True}])
    assert result.returncode != 0
    assert 'rm -rf' not in result.stdout


def test_purge_user_export_includes_enabled_accounts(app, tmp_path):
    runner = app.test_cli_runner()
    for email in ('active@example.org', 'disabled@example.org'):
        assert runner.invoke(args=['mailu', 'user', 'add', email]).exit_code == 0
    assert runner.invoke(args=['mailu', 'user-delete', 'disabled@example.org']).exit_code == 0

    output = tmp_path / 'users.json'
    result = runner.invoke(args=['mailu', 'config-export', '--full', '-j', '-o', str(output),
                                 'user.email', 'user.enabled'])
    assert result.exit_code == 0, result.output
    assert {u['email']: u['enabled'] for u in json.loads(output.read_text())['user']} == {
        'active@example.org': True, 'disabled@example.org': False,
    }
