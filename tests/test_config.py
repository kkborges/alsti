import os

from src.config import load_config


def _load(tmp_path, monkeypatch, env_text):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GENERATED_CODE_DIR", str(tmp_path / "generated"))
    env_file = tmp_path / ".env"
    env_file.write_text(env_text)
    return load_config(str(env_file))


def test_system_node_path_is_not_taken_as_node_executable(tmp_path, monkeypatch):
    # NODE_PATH is Node's own module search path; it must not become the binary
    monkeypatch.setenv("NODE_PATH", "/usr/local/lib/node_modules")
    monkeypatch.setenv("GEM_PATH", "/var/lib/gems")
    config = _load(tmp_path, monkeypatch, "")
    assert config.language_paths.node is None
    assert config.language_paths.gem is None


def test_bin_variables_are_used(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, "BIN_NODE=/opt/node/bin/node\n")
    assert config.language_paths.node == "/opt/node/bin/node"
    assert config.warnings == []


def test_env_file_is_not_copied_into_os_environ(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEGEN_TEST_ONLY", raising=False)
    _load(tmp_path, monkeypatch, "BIN_GEM=/usr/bin/gem\nCODEGEN_TEST_ONLY=1\n")
    assert "CODEGEN_TEST_ONLY" not in os.environ
    assert "BIN_GEM" not in os.environ


def test_legacy_names_in_env_file_still_work_with_warning(tmp_path, monkeypatch):
    config = _load(tmp_path, monkeypatch, "NODE_PATH=/opt/node/bin/node\n")
    assert config.language_paths.node == "/opt/node/bin/node"
    assert any("NODE_PATH" in w and "BIN_NODE" in w for w in config.warnings)


def test_default_model_is_not_the_retired_one(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    config = _load(tmp_path, monkeypatch, "")
    assert config.gemini_model != "gemini-1.5-pro"
