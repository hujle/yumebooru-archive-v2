from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.services.online_play_service import OnlinePlayError, deploy_online_game


def _player_root(tmp_path: Path) -> Path:
    root = tmp_path / "player"
    extra = root / "extra"
    extra.mkdir(parents=True)
    (extra / "easyrpg.soundfont").write_bytes(b"soundfont")
    (extra / "gencache").touch()
    (extra / "gencache").chmod(0o755)
    return root


def test_deploy_extracts_nested_game_and_replaces_build(tmp_path, monkeypatch):
    root = _player_root(tmp_path)
    archive = tmp_path / "upload.zip"
    archive.touch()
    game_root = tmp_path / "archive-extract" / "Wrapper" / "Actual Game"
    game_root.mkdir(parents=True)
    (game_root / "rPg_Rt.LdB").write_text("database")
    (game_root / "RPG_RT.LMT").write_text("map tree")
    (game_root / "music").mkdir()
    (game_root / "music" / "theme.mid").write_text("music")
    old_build = root / "games" / "my_game"
    old_build.mkdir(parents=True)
    (old_build / "old-file").write_text("old")

    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "unar":
            destination = Path(args[2]) / "Wrapper" / "Actual Game"
            destination.mkdir(parents=True)
            for entry in game_root.iterdir():
                if entry.is_dir():
                    (destination / entry.name).mkdir(parents=True)
                    for child in entry.iterdir():
                        (destination / entry.name / child.name).write_bytes(
                            child.read_bytes()
                        )
                else:
                    (destination / entry.name).write_bytes(entry.read_bytes())
        else:
            (Path(kwargs["cwd"]) / "index.json").write_text("{}")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("app.services.online_play_service.subprocess.run", fake_run)

    folder_name = deploy_online_game(archive, "My Game", root)

    assert folder_name == "my_game"
    assert not (old_build / "old-file").exists()
    deployed = root / "games" / folder_name
    assert (deployed / "RPG_RT.LMT").read_text() == "map tree"
    assert (deployed / "Music" / "theme.mid").read_text() == "music"
    assert (deployed / "easyrpg.soundfont").read_bytes() == b"soundfont"
    assert (deployed / "index.json").is_file()
    assert calls[0][0][:2] == ["unar", "-o"]
    assert calls[0][0][2].endswith("/extracted")
    assert calls[0][0][3:] == ["-f", str(archive.resolve())]
    assert calls[0][1]["check"] is True
    assert not Path(calls[0][0][2]).exists()
    assert calls[1][0] == [str((root / "extra" / "gencache").resolve())]
    assert calls[1][1]["cwd"].parent == deployed.parent
    assert calls[1][1]["cwd"].name.startswith(".my_game.staging-")
    assert calls[1][1]["check"] is True
    assert not calls[1][1]["cwd"].exists()


def test_invalid_archive_preserves_existing_build_and_cleans_staging(
    tmp_path, monkeypatch
):
    root = _player_root(tmp_path)
    archive = tmp_path / "not-a-game.zip"
    archive.touch()
    old_build = root / "games" / "dream"
    old_build.mkdir(parents=True)
    (old_build / "index.json").write_text("old cache")

    def fake_run(args, **kwargs):
        if args[0] == "unar":
            Path(args[2]).mkdir(exist_ok=True)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("app.services.online_play_service.subprocess.run", fake_run)

    with pytest.raises(OnlinePlayError, match="RPG Maker 2000/2003"):
        deploy_online_game(archive, "Dream", root)

    assert (old_build / "index.json").read_text() == "old cache"
    assert not list((root / "games").glob(".dream.staging-*"))


def test_multiple_game_roots_are_rejected(tmp_path, monkeypatch):
    root = _player_root(tmp_path)
    archive = tmp_path / "two-games.zip"
    archive.touch()

    def fake_run(args, **kwargs):
        if args[0] == "unar":
            extraction = Path(args[2])
            for name in ("Game One", "Game Two"):
                game_root = extraction / name
                game_root.mkdir()
                (game_root / "RPG_RT.ldb").write_text("database")
                (game_root / "RPG_RT.lmt").write_text("map tree")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("app.services.online_play_service.subprocess.run", fake_run)

    with pytest.raises(OnlinePlayError, match="multiple RPG Maker game roots"):
        deploy_online_game(archive, "Dream", root)

    assert not (root / "games" / "dream").exists()
    assert not list((root / "games").glob(".dream.staging-*"))


def test_cache_failure_reports_output_and_preserves_existing_build(
    tmp_path, monkeypatch
):
    root = _player_root(tmp_path)
    archive = tmp_path / "broken-cache.zip"
    archive.touch()
    game_root = tmp_path / "extract" / "Nested"
    game_root.mkdir(parents=True)
    (game_root / "RPG_RT.ldb").write_text("database")
    (game_root / "RPG_RT.lmt").write_text("map tree")
    old_build = root / "games" / "dream"
    old_build.mkdir(parents=True)
    (old_build / "index.json").write_text("old cache")

    def fake_run(args, **kwargs):
        if args[0] == "unar":
            destination = Path(args[2]) / "Nested"
            destination.mkdir()
            (destination / "RPG_RT.ldb").write_text("database")
            (destination / "RPG_RT.lmt").write_text("map tree")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        raise subprocess.CalledProcessError(
            1, args, output="cache output", stderr="cache failed"
        )

    monkeypatch.setattr("app.services.online_play_service.subprocess.run", fake_run)

    with pytest.raises(OnlinePlayError, match="cache failed"):
        deploy_online_game(archive, "Dream", root)

    assert (old_build / "index.json").read_text() == "old cache"
    assert not list((root / "games").glob(".dream.staging-*"))
