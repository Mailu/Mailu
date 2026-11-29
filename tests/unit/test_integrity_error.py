"""Integrity constraint violations must reach callers as IntegrityError."""

import types

import pytest
import sqlalchemy
from sqlalchemy.exc import IntegrityError

from mailu import models


def _context(code, driver='pg8000'):
    error = Exception({'S': 'ERROR', 'C': code, 'M': 'violation'})
    return types.SimpleNamespace(
        dialect=types.SimpleNamespace(driver=driver),
        sqlalchemy_exception=sqlalchemy.exc.ProgrammingError('INSERT', {}, error),
        original_exception=error,
        statement='INSERT', parameters={}, is_disconnect=False,
    )


@pytest.mark.parametrize('code', ['23503', '23502', '23514'])
def test_pg8000_integrity_violations_become_integrity_errors(code):
    result = models._pg8000_integrity_errors(_context(code))
    assert isinstance(result, IntegrityError)


@pytest.mark.parametrize('code, driver', [('42601', 'pg8000'), ('23503', 'psycopg')])
def test_other_errors_and_drivers_are_left_alone(code, driver):
    assert models._pg8000_integrity_errors(_context(code, driver)) is None


def test_foreign_key_violation_raises_integrity_error(app):
    if models.db.engine.dialect.name == 'sqlite':
        models.db.session.execute(sqlalchemy.text('PRAGMA foreign_keys=ON'))
    with pytest.raises(IntegrityError):
        models.db.session.execute(
            models.User.__table__.insert().values(
                email='nobody@missing.example', localpart='nobody',
                domain_name='missing.example', password='x',
            )
        )
        models.db.session.flush()
    models.db.session.rollback()
