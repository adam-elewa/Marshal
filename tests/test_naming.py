"""New names (MARSHAL_*, ~/.local/share/marshal, <case>/.marshal) with old-name fallbacks."""

from marshal_app.config import Settings, case_state_dir, default_data_dir


def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    for k in ("PORT", "DATA_DIR", "DB_PATH"):
        monkeypatch.delenv("MARSHAL_" + k, raising=False)
        monkeypatch.delenv("MARSHALOSS_" + k, raising=False)


def test_new_env_prefix_and_legacy_fallback(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    monkeypatch.setenv("MARSHALOSS_PORT", "7111")
    assert Settings().port == 7111                      # old name still read
    monkeypatch.setenv("MARSHAL_PORT", "7222")
    assert Settings().port == 7222                      # new name wins


def test_data_dir_new_by_default_old_if_only_old_exists(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    new = tmp_path / ".local" / "share" / "marshal"
    assert default_data_dir() == new                    # fresh install
    (tmp_path / ".marshaloss").mkdir()
    assert default_data_dir() == tmp_path / ".marshaloss"   # existing install keeps working
    new.mkdir(parents=True)
    assert default_data_dir() == new                    # once moved, the new one wins


def test_database_file_name_fallback(monkeypatch, tmp_path):
    _home(monkeypatch, tmp_path)
    s = Settings(data_dir=tmp_path)
    assert s.database_path == tmp_path / "marshal.db"
    (tmp_path / "marshal_oss.db").write_bytes(b"")
    assert s.database_path == tmp_path / "marshal_oss.db"
    (tmp_path / "marshal.db").write_bytes(b"")
    assert s.database_path == tmp_path / "marshal.db"


def test_case_state_dir(tmp_path):
    assert case_state_dir(tmp_path) == tmp_path / ".marshal"
    (tmp_path / ".marshaloss").mkdir()
    assert case_state_dir(tmp_path) == tmp_path / ".marshaloss"
    (tmp_path / ".marshal").mkdir()
    assert case_state_dir(tmp_path) == tmp_path / ".marshal"
