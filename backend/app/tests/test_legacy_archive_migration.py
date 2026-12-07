from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("DEBUG", "true")
os.environ.setdefault(
    "DATABASE_URL", f"sqlite:///{tempfile.gettempdir()}/yume_archive_test.sqlite"
)

from scripts.migrate_legacy_archive import (
    GamePlan,
    VersionPlan,
    _database_games,
    copy_archive,
    scan_archive,
)


def test_scan_archive_maps_legacy_versions_and_translations(tmp_path: Path):
    source = tmp_path / "legacy"
    game = source / "Demo Game"
    (game / "Original" / "ver.0.2").mkdir(parents=True)
    (game / "Original" / "ver.0.2" / "game.zip").write_bytes(b"v2")
    (game / "Original" / "ver.0.2" / "README.txt").write_text("notes")
    (game / "Original" / "ver.0.10").mkdir(parents=True)
    (game / "Original" / "ver.0.10" / "game.7z").write_bytes(b"v10")
    (game / "Original" / "ver.0.12").mkdir()
    translation = game / "Translations" / "French" / "ver.0.10"
    translation.mkdir(parents=True)
    (translation / "game-fr.zip").write_bytes(b"fr")
    (game / "Legacy").mkdir()
    (game / "Legacy" / "old.zip").write_bytes(b"legacy")

    plans = scan_archive(source)

    assert len(plans) == 1
    assert plans[0].title == "Demo Game"
    assert [
        (version.version, version.language, version.is_translation)
        for version in plans[0].versions
    ] == [
        ("0.2", "", False),
        ("0.10", "", False),
        ("0.10", "French", True),
        ("0.12", "", False),
    ]
    assert plans[0].versions[0].file_path == "Demo Game/Original/0.2/game.zip"
    assert plans[0].versions[0].file_size == 2
    assert plans[0].versions[-1].file_path is None
    translation_plan = next(
        version for version in plans[0].versions if version.is_translation
    )
    assert translation_plan.file_path == (
        "Demo Game/Translations/0.10/French/game-fr.zip"
    )


def test_copy_archive_preserves_all_files_and_metadata(tmp_path: Path):
    source = tmp_path / "legacy"
    (source / "Demo" / "Original" / "ver.1").mkdir(parents=True)
    (source / "Demo" / "Original" / "ver.1" / "game.zip").write_bytes(b"release")
    (source / "Demo" / "README.txt").write_text("keep this too")
    (source / "Demo" / "Empty folder").mkdir()
    legacy_translation = source / "Demo" / "Translations" / "French" / "ver.1"
    legacy_translation.mkdir(parents=True)
    (legacy_translation / "game-fr.zip").write_bytes(b"translation")
    (legacy_translation / "notes.txt").write_text("translation notes")
    destination = tmp_path / "data" / "archive"

    result = copy_archive(source, destination)

    assert result.files_copied == 4
    assert result.bytes_copied == (
        len(b"release")
        + len("keep this too")
        + len(b"translation")
        + len("translation notes")
    )
    assert (destination / "Demo" / "Original" / "1" / "game.zip").read_bytes() == b"release"
    assert (destination / "Demo" / "README.txt").read_text() == "keep this too"
    assert (destination / "Demo" / "Empty folder").is_dir()
    assert (
        destination / "Demo" / "Translations" / "1" / "French" / "game-fr.zip"
    ).read_bytes() == b"translation"
    assert (
        destination / "Demo" / "Translations" / "1" / "French" / "notes.txt"
    ).read_text() == "translation notes"
    assert not (destination / "Demo" / "Translations" / "French").exists()


def test_original_language_editions_migrate_to_separate_canonical_paths(
    tmp_path: Path,
):
    source = tmp_path / "legacy"
    original = source / "Demo" / "Original" / "ver.0.10"
    for language, data in (("English", b"English release"), ("French", b"French release")):
        edition = original / language
        edition.mkdir(parents=True)
        (edition / "game.zip").write_bytes(data)
    destination = tmp_path / "archive"

    game_plan = scan_archive(source)[0]
    copy_archive(source, destination)

    editions = {
        version.language: version
        for version in game_plan.versions
        if version.version == "0.10"
    }
    for language, data in (("English", b"English release"), ("French", b"French release")):
        expected_relative_path = f"Demo/Original/0.10/{language}/game.zip"
        assert editions[language].file_path == expected_relative_path
        assert (destination / expected_relative_path).read_bytes() == data
    assert not (destination / "Demo" / "Original" / "ver.0.10").exists()


def test_copy_archive_normalizes_direct_translation_files(tmp_path: Path):
    source = tmp_path / "legacy"
    direct_language = source / "Demo" / "Translations" / "Toki Pona"
    direct_language.mkdir(parents=True)
    (direct_language / "flow_ver0.194_tp.zip").write_bytes(b"release")
    (direct_language / "flow_ver0.194_tp (patch).zip").write_bytes(b"patch")
    destination = tmp_path / "archive"

    plans = scan_archive(source)
    assert plans[0].versions[0].file_path == (
        "Demo/Translations/flow_ver0.194_tp/Toki_Pona/flow_ver0.194_tp.zip"
    )

    copy_archive(source, destination)

    target = destination / "Demo" / "Translations" / "flow_ver0.194_tp" / "Toki_Pona"
    assert (target / "flow_ver0.194_tp.zip").read_bytes() == b"release"
    assert (target / "flow_ver0.194_tp (patch).zip").read_bytes() == b"patch"
    assert not (destination / "Demo" / "Translations" / "Toki Pona").exists()


def test_copy_archive_refuses_collisions_without_overwriting(tmp_path: Path):
    source = tmp_path / "legacy"
    source_file = source / "Demo" / "game.zip"
    source_file.parent.mkdir(parents=True)
    source_file.write_bytes(b"source")
    destination = tmp_path / "archive"
    existing_file = destination / "Demo" / "game.zip"
    existing_file.parent.mkdir(parents=True)
    existing_file.write_bytes(b"keep")

    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        copy_archive(source, destination)

    assert existing_file.read_bytes() == b"keep"


def test_database_records_use_archive_state_and_version_order():
    games = _database_games(
        [
            GamePlan(
                title="Demo",
                versions=(
                    VersionPlan("0.1", "", False,                     "Demo/Original/0.1/game.zip", 10),
                    VersionPlan("0.2", "", False, None, None),
                ),
            )
        ]
    )

    assert games[0].versions[0].status.value == "ARCHIVED"
    assert games[0].versions[0].file_size == 10
    assert games[0].versions[0].display_order == 0
    assert games[0].versions[1].status.value == "MISSING"
    assert games[0].status.value == "MIXED"
