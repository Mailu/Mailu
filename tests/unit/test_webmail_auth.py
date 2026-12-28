from unittest.mock import Mock

import flask
import pytest

from mailu import utils
from mailu.internal import nginx


@pytest.mark.parametrize('port', nginx.WEBMAIL_PORTS)
def test_webmail_requires_session_token(monkeypatch, port):
    app = flask.Flask(__name__)
    app.config["AUTH_REQUIRE_TOKENS"] = False
    user = Mock(enabled=True, tokens=[])
    user.check_password.return_value = True
    monkeypatch.setattr(utils, 'verify_temp_token',
                        lambda uid, secret: uid == user.get_id() and secret == 'token-valid')
    with app.app_context():
        for secret in ('password', 'token-expired', 'a' * 32):
            assert not nginx.check_credentials(user, secret, '127.0.0.1', auth_port=port)
        assert nginx.check_credentials(user, 'token-valid', '127.0.0.1', auth_port=port)
        assert nginx.check_credentials(user, 'password', '127.0.0.1', auth_port='993')
