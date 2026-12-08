"""`self-install --rebuild-venv` must rebuild the venv and repoint the shim."""

import os
import types

import cli


def _fake_uv(tmp_path, log):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> "{log}"\n')
    uv.chmod(0o755)
    return str(bin_dir)


def test_rebuild_venv_creates_venv_then_installs_the_project(monkeypatch, tmp_path):
    log = tmp_path / "uv.log"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", _fake_uv(tmp_path, log) + os.pathsep + os.environ["PATH"])

    venv_python = cli._rebuild_venv("/repo")

    venv_dir = str(tmp_path / ".local/share/loop_engine/venv")
    assert venv_python == os.path.join(venv_dir, "bin", "python")
    assert log.read_text().splitlines() == [
        "venv", "--python", "3.14", venv_dir,
        "pip", "install", "--python", venv_python, "-e", "/repo[dev]",
    ]


def test_rebuild_venv_clears_an_existing_venv(monkeypatch, tmp_path):
    log = tmp_path / "uv.log"
    (tmp_path / ".local/share/loop_engine/venv").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", _fake_uv(tmp_path, log) + os.pathsep + os.environ["PATH"])

    cli._rebuild_venv("/repo")

    assert "--clear" in log.read_text().splitlines()


def test_self_install_rebuild_venv_repoints_the_shim(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", _fake_uv(tmp_path, tmp_path / "uv.log")
                       + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(cli, "DATA_DIR", str(tmp_path / "data"))

    cli.cmd_self_install(types.SimpleNamespace(rebuild_venv=True))

    shim = (tmp_path / ".local/bin/loop_engine").read_text()
    assert str(tmp_path / ".local/share/loop_engine/venv/bin/python") in shim
