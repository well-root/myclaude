import asyncio
import os
import sys
from pathlib import Path

import pytest

from myclaude.core.config import _apply_toml, myclaudeconfig
from myclaude.core.tools.builtin import BashTool
from myclaude.core.workspace import Workspace


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    return tmp_path


async def test_shell_no_secret_inheritance(project,monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake_marker_for_local_test")
    cmd = "set ANTHROPIC_API_KEY" if os.name == "nt" else "printenv ANTHROPIC_API_KEY"
    result = await BashTool().invoke({"command":cmd})
    assert "fake_marker_for_local_test" not in result.content


async def test_docker_fails_closed_when_unavailable(project,monkeypatch):
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"shell":{"mode":"docker","image":"alpine:3.21"}})
    monkeypatch.setenv("PATH","")
    tool = BashTool(Workspace(), shell=cfg.shell)
    result = await tool.invoke({"command":"echo unsafe > local.txt"})
    assert result.is_error and not (project/"local.txt").exists()


def test_snapshot_excludes_sensitive_hidden_and_hardlinks(project):
    from myclaude.core.shell import copy_snapshot, docker_args
    cfg = myclaudeconfig()
    repo = project / "project"
    repo.mkdir()
    (repo / "source.py").write_text("print(1)")
    (repo / ".ssh").mkdir()
    (repo / ".ssh/file").write_text("private")
    (repo / "private.key").write_text("fake")
    (repo / "alias.txt").hardlink_to(repo / "private.key")
    out = project / "copy"
    out.mkdir()
    copy_snapshot(Workspace(repo), out)
    assert [x.name for x in out.iterdir()] == ["source.py"]
    args = docker_args("docker", cfg.shell, out, "demo", "echo ok")
    for flag in ["--network=none", "--read-only", "--cap-drop=ALL", "--pull=never"]:
        assert flag in args
    assert "readonly" in str(args) and str(repo) not in str(args)


async def test_docker_driver_sees_snapshot_only_and_cleans_up(project, monkeypatch):
    from myclaude.core import shell
    import json
    repo = project / "repo"
    repo.mkdir()
    (repo / "safe.py").write_text("print('hello')")
    (repo / "private.key").write_text("fixture")
    cfg = myclaudeconfig()
    _apply_toml(cfg, {"shell":{"mode":"docker"}})
    original = shell.docker_args

    def fixture_args(exe, config, directory, name, command):
        args = original(exe, config, directory, name, command)
        check = ("import json,os,sys;print(json.dumps([os.getcwd(),os.listdir(),sys.argv[1:]]))")
        return [sys.executable, "-B", "-c", check, *args[1:]]

    monkeypatch.setattr(shell.shutil, "which", lambda command: sys.executable)
    monkeypatch.setattr(shell, "docker_args", fixture_args)
    result = await BashTool(Workspace(repo),shell=cfg.shell).invoke({"command":"echo demo"})
    assert not result.is_error
    temp, files, argv = json.loads(result.content)
    assert files == ["safe.py"] and not Path(temp).exists()
    assert "--network=none" in argv and "--read-only" in argv and "--memory=512m" in argv
