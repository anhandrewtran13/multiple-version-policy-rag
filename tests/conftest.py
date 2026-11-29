"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def no_inherited_site_password(monkeypatch):
    """Keep the developer's own `.env` out of the tests.

    `config.load_dotenv` runs at import, so a real `SITE_PASSWORD` would
    otherwise put every route behind a password the tests do not know and
    fail the suite on a machine that happens to serve the network. Tests
    that want the gate set it themselves.
    """
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
