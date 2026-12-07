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
from app.models import Fangame, FangameVersion
from app.services.storage import build_canonical_directory, save_upload_path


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
