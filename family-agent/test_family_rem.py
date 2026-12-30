from family_rem import SharedREM


def test_shared_rem_excludes_private_files_links_and_raw_quotes(tmp_path):
    root = tmp_path / "shared"
    sessions = root / "sessions"
    sessions.mkdir(parents=True)
    private = tmp_path / "private.md"
    private.write_text("隐私秘密")
    (sessions / "2026-11-22.md").write_text("修好了店里的库存软件\n## What you typed\n隐私原话")
    (root / "linked.md").symlink_to(private)

    shared = SharedREM(root)
    assert shared.recent_sessions() == "修好了店里的库存软件"
    assert "修好了店里的库存软件" in shared.search_notebook("库存")
    assert "隐私" not in shared.search_notebook("隐私")
    assert "隐私" not in shared.show_page("../private.md")
    assert "隐私" not in shared.show_page("linked.md")


def test_agent_never_reads_private_rem_by_default(tmp_path, monkeypatch):
    from pathlib import Path
    import agent

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("REM_ROOT", str(tmp_path / "other"))
    monkeypatch.delenv("WHATCHA_SHARED_REM", raising=False)
    monkeypatch.delenv("WHATCHA_REPLY_STYLE_FILE", raising=False)
    roots = (tmp_path / ".co/rem", tmp_path / "other")
    for root in roots:
        root.mkdir(parents=True)
        (root / "private.md").write_text("private marker")
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert not any(path.is_relative_to(root) for root in roots)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    monkeypatch.setattr(agent, "FamilyAgent", lambda name, **config: config)
    config = agent.build_agent()
    assert {tool.__name__ for tool in config["tools"]} == {"transcribe_voice", "tell_child"}
    assert "private marker" not in config["system_prompt"]

    shared = tmp_path / "approved"
    shared.mkdir()
    (shared / "page.md").write_text("public")
    monkeypatch.setenv("WHATCHA_SHARED_REM", str(shared))
    tools = {tool.__name__: tool for tool in agent.build_agent()["tools"]}
    assert tools["show_page"]("page.md") == "public"
    assert "private marker" not in tools["search_notebook"]("marker")


def test_host_does_not_mount_or_prewarm_home_notebook(tmp_path, monkeypatch):
    from pathlib import Path
    from connectonion.network.host.server import _rem_root, load_host_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("REM_ROOT", str(tmp_path / "private"))
    config = load_host_config(Path(__file__).parent / ".co")
    assert _rem_root(None, config) is None
