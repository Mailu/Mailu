"""The Dovecot index rebuild must survive slow progress queries."""

import importlib.util
import pathlib
import subprocess

import pytest

SCRIPT = pathlib.Path(__file__).parents[2] / 'core' / 'dovecot' / 'rebuild_fts.py'


@pytest.fixture
def rebuild(monkeypatch):
    spec = importlib.util.spec_from_file_location('rebuild_fts', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))

    monkeypatch.setattr(module.subprocess, 'run', slow)
    return module


def test_slow_progress_queries_are_reported_as_unavailable(rebuild):
    assert rebuild.fts_watermark('a@example.com', 'INBOX') is None
    assert rebuild.mailbox_progress('a@example.com', 'INBOX') == (
        'FTS stats unavailable; mailbox status unavailable')
    assert rebuild.indexing_errors({'a@example.com'}) == set()
