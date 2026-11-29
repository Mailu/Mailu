from mailu import models


def test_config_values_are_not_limited_to_255_characters(app):
    state = {f'user{i}@example.com': '2026-11-28T13:00:00.013730+00:00' for i in range(100)}
    models.db.session.add(models.Config(name='rspamd_quarantine_summary_state', value=state))
    models.db.session.commit()
    models.db.session.expire_all()
    assert models.db.session.get(models.Config, 'rspamd_quarantine_summary_state').value == state
    assert isinstance(models.Config.__table__.c.value.type.impl_instance, models.db.Text)


def test_address_lists_are_stored_as_text():
    for column in (models.User.forward_destination, models.Alias.destination, models.Token.ip,
                   models.Fetch.folders):
        assert isinstance(column.type.impl_instance, models.db.Text)
