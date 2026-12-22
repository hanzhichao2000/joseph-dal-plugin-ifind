import pytest


@pytest.fixture(autouse=True)
def isolated_credential_file(tmp_path, monkeypatch):
    root = tmp_path / "credential-config"
    path = root / "joseph" / ".env"
    path.parent.mkdir(parents=True)
    path.write_text("JOSEPH_IFIND_REFRESH_TOKEN=fixture-not-used\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
