"""The read-only llama subagent's workspace jail (audit W6-1, W6-2): symlinks are not followed, the
skip list applies to direct paths as well as walks, and --url names a loopback host only. The
script is loaded by path and its ROOT is pointed at a temporary directory."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".agents" / "scripts" / "llama_subagent.py"


@pytest.fixture
def jail(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("llama_subagent_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    root = (tmp_path / "repo").resolve()
    (root / "src").mkdir(parents=True)
    (root / "data").mkdir()
    (root / ".git").mkdir()
    (root / "src" / "ok.py").write_text("NEEDLE here\n")
    (root / "data" / "account.json").write_text("NEEDLE secret\n")
    (root / ".git" / "config").write_text("NEEDLE git\n")
    monkeypatch.setattr(mod, "ROOT", root)
    return mod, root, tmp_path


# ---- direct paths: the skip list and symlinks (W6-2, W6-1) --------------------------------

def test_a_direct_path_into_a_skipped_directory_is_refused(jail):
    mod, root, _ = jail
    for rel in ("data/account.json", ".git/config", "./data/account.json"):
        with pytest.raises(ValueError, match="skipped"):
            mod._safe_path(rel)
        assert mod.run_tool("read_file", {"path": rel, "start_line": 1, "end_line": 5}
                            ).startswith("tool error")


def test_a_direct_read_of_an_ordinary_file_still_works(jail):
    mod, root, _ = jail
    out = mod.run_tool("read_file", {"path": "src/ok.py", "start_line": 1, "end_line": 5})
    assert "NEEDLE here" in out


def test_a_symlinked_file_is_refused_by_read_and_skipped_by_grep(jail):
    mod, root, tmp = jail
    outside = tmp / "outside.txt"
    outside.write_text("NEEDLE outside\n")
    (root / "link.txt").symlink_to(outside)
    assert mod.run_tool("read_file", {"path": "link.txt", "start_line": 1, "end_line": 5}
                        ).startswith("tool error")
    grep = mod.run_tool("grep_text", {"path": ".", "needle": "outside"})
    assert "outside" not in grep and "link.txt" not in grep


def test_a_symlinked_directory_is_not_walked(jail):
    mod, root, tmp = jail
    outside_dir = tmp / "elsewhere"
    outside_dir.mkdir()
    (outside_dir / "f.txt").write_text("NEEDLE elsewhere\n")
    (root / "linked").symlink_to(outside_dir)
    assert mod.run_tool("grep_text", {"path": ".", "needle": "elsewhere"}) == "(no matches)"
    assert mod.run_tool("list_files", {"dir_path": "."}).find("linked") == -1


def test_a_grep_of_the_repo_never_reads_data_or_git(jail):
    mod, root, _ = jail
    out = mod.run_tool("grep_text", {"path": ".", "needle": "NEEDLE"})
    assert "src/ok.py" in out and "data/" not in out and ".git/" not in out


def test_a_path_that_escapes_the_repo_is_refused(jail):
    mod, root, _ = jail
    with pytest.raises(ValueError, match="escapes"):
        mod._safe_path("../outside.txt")


# ---- --url names a loopback host (W6-2) --------------------------------------------------

@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/v1", "http://localhost:8080/v1/",
                                 "http://[::1]:8080/v1", "https://127.0.0.2/v1"])
def test_a_loopback_url_is_accepted(url):
    spec = importlib.util.spec_from_file_location("llama_subagent_url", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert mod._loopback_url(url) == url.rstrip("/")


@pytest.mark.parametrize("url", ["http://example.com/v1", "http://0.0.0.0:8080/v1",
                                 "http://192.168.1.10:8080/v1", "ftp://127.0.0.1/v1",
                                 "http:///v1"])
def test_a_non_loopback_url_is_refused(url):
    spec = importlib.util.spec_from_file_location("llama_subagent_url2", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    with pytest.raises(ValueError):
        mod._loopback_url(url)
