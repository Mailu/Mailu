import pytest
from podop.table import UrlTable


def test_table_url_preserves_key_and_namespace_boundaries():
    table = UrlTable('http://admin/table/{}')
    assert table._url('folder/name', 'a@example.com') == 'http://admin/table/folder%2Fname/a%40example.com'
    for key in ('.', '..'):
        with pytest.raises(KeyError):
            table._url(key)
