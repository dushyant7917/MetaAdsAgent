"""The tests never read the machine's real config/accounts.yaml: without a file there is one app, `default`, built from
the env a test passes in."""
import os

import pytest

# metaads.server reads the machine's .env into os.environ when it is imported: tests must never see the real keys and
# campaign ids, so it is pointed at no file before any test module is collected.
os.environ["METAADS_ENV_FILE"] = "/nonexistent/.env"

from metaads import accounts  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_accounts_file(monkeypatch, tmp_path):
    monkeypatch.setattr(accounts, "ACCOUNTS_FILE", tmp_path / "no-accounts.yaml")
