import importlib.util
from pathlib import Path

import pytest
from socrate.system import _coerce_value


MODULE_PATH = Path(__file__).resolve().parents[2] / "core/dovecot/fts_settings.py"
spec = importlib.util.spec_from_file_location("fts_settings", MODULE_PATH)
fts_settings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fts_settings)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"), ("false", "off"), ("0", "off"), ("no", "off"),
        ("on", "en"), ("true", "en"), ("1", "en"),
        ("en, da", "en,da"), ("", "en"), (None, "en"),
    ],
)
def test_fts_languages_match_migration_and_startup(raw, expected):
    # Migration reads the raw environment; startup reads the coerced value.
    assert fts_settings.normalize_languages(raw) == expected
    assert fts_settings.normalize_languages(_coerce_value(raw)) == expected
