from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from myclaude.core.tools.builtin import BashTool, ListDirTool, ReadFileTool, WriteFileTool


def make_project(root: Path, name: str) -> Path:
    project = root / name
    project.mkdir()
    (project / "shared.txt").write_text(name, encoding="utf-8")
    (project / name).mkdir()
    return project


async def test_default_tools_keep_the_directory_at_construction(tmp_path, monkeypatch):
    alpha = make_project(tmp_path, "alpha")
    beta = make_project(tmp_path, "beta")
    monkeypatch.chdir(alpha)
    reader, writer, listing, shell = ReadFileTool(), WriteFileTool(), ListDirTool(), BashTool()
    monkeypatch.chdir(beta)

    assert (await reader.invoke({"path": "shared.txt"})).content == "alpha"
    assert "alpha/" in (await listing.invoke({})).content
    await writer.invoke({"path": "output.txt", "content": "written"})
    assert (alpha / "output.txt").read_text(encoding="utf-8") == "written"
    assert not (beta / "output.txt").exists()
    command = "type shared.txt" if sys.platform == "win32" else "cat shared.txt"
    assert (await shell.invoke({"command": command})).content.strip() == "alpha"
    assert Path.cwd() == beta


async def test_concurrent_tools_use_separate_projects(tmp_path, monkeypatch):
    from myclaude.core.workspace import Workspace

    daemon = make_project(tmp_path, "daemon")
    monkeypatch.chdir(daemon)
    projects = [make_project(tmp_path, name) for name in ("alpha", "beta")]
    command = "type shared.txt" if sys.platform == "win32" else "cat shared.txt"

    async def exercise(project):
        workspace = Workspace(project)
        read, listing, shell, write = await asyncio.gather(
            ReadFileTool(workspace).invoke({"path": "shared.txt"}),
            ListDirTool(workspace).invoke({}),
            BashTool(workspace).invoke({"command": command}),
            WriteFileTool(workspace).invoke({"path": "sub/result.txt", "content": project.name}),
        )
        assert read.content == shell.content.strip() == project.name
        assert not write.is_error
        assert (project / "sub" / "result.txt").read_text(encoding="utf-8") == project.name
        assert listing.content.startswith("./\n")
        assert f"{project.name}/" in listing.content
        assert str(tmp_path) not in listing.content
        assert Path.cwd() == daemon

    await asyncio.gather(*(exercise(project) for project in projects))
    assert not (daemon / "sub").exists()


@pytest.mark.parametrize("route", ["absolute", "parent", "link"])
async def test_file_tools_reject_paths_outside_project(tmp_path, monkeypatch, route):
    alpha = make_project(tmp_path, "alpha")
    beta = make_project(tmp_path, "beta")
    monkeypatch.chdir(alpha)
    if route == "absolute":
        target = beta
    elif route == "parent":
        target = Path("..") / "beta"
    else:
        target = Path("linked")
        if sys.platform == "win32":
            import _winapi
            _winapi.CreateJunction(str(beta), str(alpha / target))
        else:
            target.symlink_to(beta, target_is_directory=True)
        tree = await ListDirTool().invoke({"max_depth": 4})
        assert "beta/" not in tree.content

    with pytest.raises(PermissionError):
        await ReadFileTool().invoke({"path": str(target / "shared.txt")})
    with pytest.raises(PermissionError):
        await WriteFileTool().invoke({"path": str(target / "sub/result.txt"), "content": "unsafe"})
    with pytest.raises(PermissionError):
        await ListDirTool().invoke({"path": str(target)})
    assert not (beta / "sub").exists()
