import pytest

from mailu import models, setup_tokens


@pytest.mark.parametrize('field,value', [
    ('password', 'replacement-hash'),
    ('enabled', False),
    ('global_admin', True),
])
def test_account_changes_revoke_setup_links(create_user_and_token, field, value):
    user, _ = create_user_and_token()
    token, _ = setup_tokens.issue(user, 600)
    models.db.session.commit()
    setattr(user, field, value)
    models.db.session.commit()
    assert setup_tokens.lookup(token) is None
    assert not setup_tokens.consume(token)


def test_unrelated_edit_preserves_setup_link(create_user_and_token):
    user, _ = create_user_and_token()
    token, _ = setup_tokens.issue(user, 600)
    models.db.session.commit()
    user.comment = 'Updated'
    models.db.session.commit()
    assert setup_tokens.consume(token)
