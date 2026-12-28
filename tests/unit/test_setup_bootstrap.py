import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SETUP_DIR = ROOT / "setup"
if not (SETUP_DIR / "server.py").is_file():
    pytest.skip("The admin test image does not mount setup sources", allow_module_level=True)

SERVER_SPEC = importlib.util.spec_from_file_location(
    "mailu_setup_server", SETUP_DIR / "server.py"
)
setup_server = importlib.util.module_from_spec(SERVER_SPEC)
SERVER_SPEC.loader.exec_module(setup_server)
setup_server.app.config["TESTING"] = True
setup_server.build_app(str(SETUP_DIR))


class MemoryRedis:
    def __init__(self):
        self.values = {}

    def set(self, key, value):
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(setup_server, "db", MemoryRedis())
    return setup_server.app.test_client()


def test_wizard_links_local_stylesheet_and_renders_bootstrap_5_markup(client):
    response = client.get("/")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    stylesheet_url = f"{setup_server.app.static_url_path}/bootstrap.min.css"
    assert f'href="{stylesheet_url}"' in html
    assert 'class="card-header bg-info text-dark"' in html
    assert 'class="btn-check"' in html
    assert 'class="btn btn-outline-primary" for="webmail-roundcube"' in html
    assert 'class="btn btn-outline-primary" for="webmail-snappymail"' in html


def test_invalid_submission_renders_bootstrap_alert(client):
    response = client.post(
        "/submit",
        data={"bind4": "invalid", "subnet": "192.168.203.0/24"},
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Configured IPv4 address is invalid" in html
    assert 'class="alert alert-danger"' in html


def test_valid_submission_renders_bootstrap_confirmation(client):
    response = client.post(
        "/submit",
        data={
            "flavor": "compose",
            "root": "/mailu",
            "domain": "example.com",
            "postmaster": "admin",
            "tls_flavor": "cert",
            "auth_ratelimit_ip": "5",
            "auth_ratelimit_user": "50",
            "message_ratelimit_pd": "200",
            "site_name": "Mailu",
            "website": "https://mailu.io",
            "admin_enabled": "true",
            "api_token": "",
            "bind4": "192.168.203.1",
            "subnet": "192.168.203.0/24",
            "hostnames": "mail.example.com",
            "webmail_enabled": "false",
            "resolver_enabled": "true",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Your configuration was generated" in html
    assert "Step 1 - Download your configuration files" in html
    assert 'class="card-header bg-success text-white"' in html
