from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("DEBUG", "true")
os.environ.setdefault(
    "DATABASE_URL", f"sqlite:///{tempfile.gettempdir()}/yume_archive_test.sqlite"
)

from app.config import settings
from app.models import Fangame, FangameVersion, SessionLocal
from app.services.storage import (
    build_canonical_directory,
    move_to_canonical,
    save_upload_path,
)


def test_original_language_editions_keep_separate_files(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    game = Fangame(title="Same Version, Multiple Languages")
    english = FangameVersion(version="0.10", language="English")
    french = FangameVersion(version="0.10", language="French")
    english_upload = tmp_path / "english.zip"
    french_upload = tmp_path / "french.zip"
    english_upload.write_bytes(b"English release")
    french_upload.write_bytes(b"French release")

    english_file = save_upload_path(english_upload, "game.zip", game, english)
    french_file = save_upload_path(french_upload, "game.zip", game, french)

    assert english_file.parent == build_canonical_directory(
        game.title, "0.10", "English"
    )
    assert french_file.parent == build_canonical_directory(
        game.title, "0.10", "French"
    )
    assert english_file.parent != french_file.parent
    assert english_file.read_bytes() == b"English release"
    assert french_file.read_bytes() == b"French release"


def test_original_without_language_keeps_legacy_canonical_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")

    assert build_canonical_directory("Game", "0.10", "") == (
        settings.archive_root_dir / "Game" / "Original" / "0.10"
    )


def test_setting_language_on_language_less_version_migrates_file(
    tmp_path, monkeypatch
):
    """Regression test: setting a language on a version that had no language.

    The version file lives directly in .../Original/<version>/, and the new
    language directory is nested inside the old one. The migration must not
    attempt to move the destination directory into itself.
    """
    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    db = SessionLocal()
    try:
        game = Fangame(title=".B.P")
        db.add(game)
        db.commit()
        version = FangameVersion(fangame_id=game.id, version="0.00", language="")
        db.add(version)
        db.commit()

        source = tmp_path / "game.zip"
        source.write_bytes(b"game data")
        saved = save_upload_path(source, "game.zip", game, version)
        assert saved == (
            settings.archive_root_dir / ".B.P" / "Original" / "0.00" / "game.zip"
        )

        # Simulate the admin form: language changed from "" to "Japanese".
        version.language = "Japanese"
        moved = move_to_canonical(version, game.title, "0.00", "")

        expected = (
            settings.archive_root_dir / ".B.P" / "Original" / "0.00" / "Japanese"
        )
        assert moved is not None
        assert moved == expected / "game.zip"
        assert moved.read_bytes() == b"game data"
        assert not (expected / "Japanese").exists()
        assert version.file_path == ".B.P/Original/0.00/Japanese/game.zip"
    finally:
        db.close()
