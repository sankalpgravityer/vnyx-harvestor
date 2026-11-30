import os

import harvester


def test_env_file_fills_missing_keys_only(tmp_path, monkeypatch):
    f = tmp_path / "harvester.env"
    f.write_text("# c\nSTOCK_API_URL=https://s.example\nSTOCK_API_KEY='k1'\nEBAY_CLIENT_ID=\nexport X_KEEP=new\n")
    monkeypatch.delenv("STOCK_API_URL", raising=False)
    monkeypatch.delenv("STOCK_API_KEY", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.setenv("X_KEEP", "old")
    harvester.load_env_files([str(f), str(tmp_path / "missing.env")])
    assert os.environ["STOCK_API_URL"] == "https://s.example"
    assert os.environ["STOCK_API_KEY"] == "k1"
    assert "EBAY_CLIENT_ID" not in os.environ
    assert os.environ["X_KEEP"] == "old"
