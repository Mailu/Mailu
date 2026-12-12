"""Check full-text search settings using the Dovecot image."""

from pathlib import Path
import subprocess


script = '''
from unittest import TestCase, main

from fts_settings import normalize_languages
from socrate.system import _coerce_value


class FtsSettingsTests(TestCase):
    def test_languages_match_migration_and_startup(self):
        cases = [
            ("off", "off"), ("false", "off"), ("0", "off"), ("no", "off"),
            ("on", "en"), ("true", "en"), ("1", "en"),
            ("en, da", "en,da"), ("", "en"), (None, "en"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                # Migration reads the raw environment; startup reads the coerced value.
                self.assertEqual(normalize_languages(raw), expected)
                self.assertEqual(normalize_languages(_coerce_value(raw)), expected)


main()
'''

if __name__ == "__main__":
    subprocess.run(
        ["docker", "compose", "-f", str(Path(__file__).with_name("docker-compose.yml")),
         "exec", "-T", "-w", "/", "imap", "/app/venv/bin/python", "-"],
        input=script, text=True, check=True,
    )
