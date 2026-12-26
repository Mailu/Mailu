from mailu import models


def test_config_update_resets_spam_threshold_to_configured_default(app):
    user = models.User(localpart='alice', domain_name='example.com', spam_threshold=42)
    user.set_password('password')
    models.db.session.add_all([models.Domain(name='example.com'), user])
    models.db.session.commit()

    app.config['DEFAULT_SPAM_THRESHOLD'] = 65
    result = app.test_cli_runner().invoke(
        args=['mailu', 'config-import', '--update', '-'],
        input='user:\n  - email: alice@example.com\n    -spam_threshold: null\n',
    )

    assert result.exit_code == 0, result.output
    models.db.session.refresh(user)
    assert user.spam_threshold == 65
