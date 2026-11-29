import pytest
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from mailu import models


@pytest.mark.parametrize(('dialect', 'expected'), [
    (mysql.dialect(), 'credential_id VARBINARY(1023)'),
    (mysql.dialect(is_mariadb=True), 'credential_id VARBINARY(1023)'),
    (postgresql.dialect(), 'credential_id BYTEA'),
    (sqlite.dialect(), 'credential_id BLOB'),
])
def test_passkey_credential_id_can_be_a_primary_key(dialect, expected):
    assert expected in str(CreateTable(models.Passkey.__table__).compile(dialect=dialect))
