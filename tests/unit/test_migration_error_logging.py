"""A failed migration's error message must reach the operator.

Flask-Migrate catches the RuntimeError a migration raises and logs it through
the flask_migrate logger, so the migration environment must leave that logger
enabled when it loads its logging configuration.
"""

import logging
import pathlib

from mailu import models

MIGRATIONS = pathlib.Path(models.__file__).resolve().parent.parent / 'migrations'


def test_migration_environment_keeps_flask_migrate_logger(app):
    logger = logging.getLogger('flask_migrate')
    result = app.test_cli_runner().invoke(args=['db', 'current', '-d', str(MIGRATIONS)])
    assert result.exit_code == 0, result.output
    assert not logger.disabled
