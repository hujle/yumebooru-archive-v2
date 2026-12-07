from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Fangame, FangameStatus, FangameVersion, VersionStatus
from app.services.storage import sanitize_name

DEFAULT_SOURCE = Path("/mnt/hdd/Yume Nikki Fangames Archive")
ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".zip",
    ".rar",
    ".7z",
    ".lzh",
    ".lha",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
)
EXECUTABLE_SUFFIXES = (".exe", ".msi", ".dmg", ".iso", ".bin")
DOCUMENT_SUFFIXES = (".txt", ".md", ".nfo", ".rtf", ".html", ".htm", ".pdf")
LANGUAGE_NAMES = {
    "arabic",
    "bahasa indonesia",
    "brazilian portuguese",
    "chinese",
    "dutch",
    "english",
    "esperanto",
    "french",
    "german",
    "indonesian",
    "italian",
    "japanese",
    "korean",
    "polish",
    "portuguese",
    "russian",
    "simplified chinese",
    "spanish",
    "thai",
    "toki pona",
    "traditional chinese",
    "turkish",
    "vietnamese",
}


@dataclass(frozen=True)
class VersionPlan:
    version: str
    language: str
    is_translation: bool
    file_path: str | None
    file_size: int | None


@dataclass(frozen=True)
class GamePlan:
    title: str
    versions: tuple[VersionPlan, ...]


@dataclass(frozen=True)
class CopyResult:
    files_copied: int
    bytes_copied: int


def _natural_key(value: str) -> tuple[tuple[int, object], ...]:
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part.casefold())
        for part in re.split(r"(\d+)", value)
    )


def _version_label(value: str) -> str:
    label = re.sub(
        r"^\s*ver(?:sion)?\.?\s*", "", value, flags=re.IGNORECASE
    ).strip()
    return (label or "Unknown Version")[:120]


def _is_language_directory(path: Path) -> bool:
    return path.name.casefold().replace("_", " ") in LANGUAGE_NAMES


def _is_document(path: Path) -> bool:
    return path.suffix.casefold() in DOCUMENT_SUFFIXES


def _primary_file(files: Iterable[Path]) -> Path | None:
    candidates = [path for path in files if path.is_file() and not _is_document(path)]
    if not candidates:
        return None

    def priority(path: Path) -> tuple[int, int, int, str]:
        name = path.name.casefold()
        suffix = next((ext for ext in ARCHIVE_SUFFIXES if name.endswith(ext)), "")
        archive_rank = (
            0
            if suffix
            else 1
            if path.suffix.casefold() in EXECUTABLE_SUFFIXES
            else 2
        )
        patch_rank = int(
            any(word in name for word in ("patch", "bugfix", "soundtrack", "music"))
        )
        return archive_rank, patch_rank, -path.stat().st_size, path.as_posix().casefold()

    return min(candidates, key=priority)


def _files_below(directory: Path) -> list[Path]:
    return sorted(
        (path for path in directory.rglob("*") if path.is_file()),
        key=lambda path: path.as_posix().casefold(),
    )


def _version_plan(
    source_root: Path,
    version_dir: Path,
    *,
    language: str = "",
    is_translation: bool = False,
    files: Iterable[Path] | None = None,
) -> VersionPlan:
    primary = _primary_file(files if files is not None else _files_below(version_dir))
    version = _version_label(version_dir.name)
    file_path = None
    if primary:
        if is_translation:
            file_path = _canonical_translation_file_path(
                source_root, primary, version_dir, version, language
            )
        else:
            file_path = _canonical_original_file_path(
                source_root, primary, version_dir, version, language
            )
    return VersionPlan(
        version=version,
        language=language,
        is_translation=is_translation,
        file_path=file_path,
        file_size=primary.stat().st_size if primary else None,
    )


def _canonical_original_file_path(
    source_root: Path,
    source_file: Path,
    version_dir: Path,
    version: str,
    language: str,
) -> str:
    relative = version_dir.relative_to(source_root)
    suffix = source_file.relative_to(version_dir)
    canonical = (
        Path(relative.parts[0], "Original", sanitize_name(version))
        if len(relative.parts) >= 3
        else version_dir
    )
    if language:
        canonical /= sanitize_name(language)
        suffix = Path(*suffix.parts[1:])
    return (canonical / suffix).as_posix()


def _canonical_translation_file_path(
    source_root: Path,
    source_file: Path,
    source_group: Path,
    version: str,
    language: str,
) -> str:
    relative = source_group.relative_to(source_root)
    translations_index = next(
        index
        for index, part in enumerate(relative.parts)
        if part.casefold() == "translations"
    )
    suffix = source_file.relative_to(source_group)
    canonical = (
        Path(*relative.parts[:translations_index], "Translations")
        / sanitize_name(version)
        / sanitize_name(language)
        / suffix
    )
    return canonical.as_posix()


def _original_version_plans(
    source_root: Path, original_dir: Path
) -> list[VersionPlan]:
    plans: list[VersionPlan] = []
    for version_dir in sorted(
        (path for path in original_dir.iterdir() if path.is_dir()),
        key=lambda path: _natural_key(path.name),
    ):
        files = _files_below(version_dir)
        language_dirs = [
            path
            for path in version_dir.iterdir()
            if path.is_dir() and _is_language_directory(path)
        ]
        if not language_dirs:
            plans.append(_version_plan(source_root, version_dir, files=files))
            continue

        language_files: set[Path] = set()
        for language_dir in sorted(language_dirs, key=lambda path: path.name.casefold()):
            grouped_files = _files_below(language_dir)
            language_files.update(grouped_files)
            plans.append(
                _version_plan(
                    source_root,
                    version_dir,
                    language=language_dir.name,
                    files=grouped_files,
                )
            )

        remaining_files = [path for path in files if path not in language_files]
        if remaining_files:
            plans.append(_version_plan(source_root, version_dir, files=remaining_files))
    return plans


def _translation_version_plans(
    source_root: Path, translations_dir: Path
) -> list[VersionPlan]:
    plans: list[VersionPlan] = []
    for language_dir in sorted(
        (path for path in translations_dir.iterdir() if path.is_dir()),
        key=lambda path: path.name.casefold(),
    ):
        version_dirs = sorted(
            (path for path in language_dir.iterdir() if path.is_dir()),
            key=lambda path: _natural_key(path.name),
        )
        for version_dir in version_dirs:
            plans.append(
                _version_plan(
                    source_root,
                    version_dir,
                    language=language_dir.name,
                    is_translation=True,
                )
            )

        # A small number of legacy translation folders store the release
        # archive directly in the language folder rather than in a version dir.
        direct_files = [path for path in language_dir.iterdir() if path.is_file()]
        if direct_files:
            primary = _primary_file(direct_files)
            if primary:
                plans.append(
                    VersionPlan(
                        version=_version_label(primary.stem),
                        language=language_dir.name,
                        is_translation=True,
                        file_path=_canonical_translation_file_path(
                            source_root,
                            primary,
                            language_dir,
                            _version_label(primary.stem),
                            language_dir.name,
                        ),
                        file_size=primary.stat().st_size,
                    )
                )
    return plans


def scan_archive(source_root: Path) -> list[GamePlan]:
    source_root = source_root.resolve()
    if not source_root.is_dir():
        raise ValueError(f"Legacy archive source is not a directory: {source_root}")

    games: list[GamePlan] = []
    for game_dir in sorted(
        (path for path in source_root.iterdir() if path.is_dir()),
        key=lambda path: path.name.casefold(),
    ):
        plans: list[VersionPlan] = []
        original_dir = next(
            (
                path
                for path in game_dir.iterdir()
                if path.is_dir() and path.name.casefold() == "original"
            ),
            None,
        )
        translations_dir = next(
            (
                path
                for path in game_dir.iterdir()
                if path.is_dir() and path.name.casefold() == "translations"
            ),
            None,
        )
        if original_dir:
            plans.extend(_original_version_plans(source_root, original_dir))
        if translations_dir:
            plans.extend(_translation_version_plans(source_root, translations_dir))

        ordered_plans = sorted(
            enumerate(plans),
            key=lambda item: (
                _natural_key(item[1].version),
                item[1].is_translation,
                item[1].language.casefold(),
                item[0],
            ),
        )
        games.append(GamePlan(game_dir.name, tuple(item[1] for item in ordered_plans)))
    if not games:
        raise ValueError(f"No game directories were found in {source_root}")
    return games


def _copy_inventory(source_root: Path) -> tuple[list[Path], list[Path], int]:
    files: list[Path] = []
    directories: list[Path] = []
    total_bytes = 0
    for current, dirnames, filenames in os.walk(source_root, followlinks=False):
        current_path = Path(current)
        for name in dirnames:
            path = current_path / name
            if path.is_symlink():
                raise ValueError(
                    f"Symbolic links are not supported in the source: {path}"
                )
            directories.append(path)
        for name in filenames:
            path = current_path / name
            if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
                raise ValueError(
                    f"Only regular files are supported in the source: {path}"
                )
            files.append(path)
            total_bytes += path.stat().st_size
    files.sort(key=lambda path: path.relative_to(source_root).as_posix().casefold())
    directories.sort(
        key=lambda path: (
            len(path.relative_to(source_root).parts),
            path.relative_to(source_root).as_posix().casefold(),
        )
    )
    return files, directories, total_bytes


def _destination_relative_path(source_root: Path, source_path: Path) -> Path | None:
    relative = source_path.relative_to(source_root)
    parts = relative.parts
    if len(parts) < 2:
        return relative

    if parts[1].casefold() == "original":
        after_root = parts[2:]
        original_root = Path(parts[0], "Original")
        if not after_root or (not source_path.is_dir() and len(after_root) < 2):
            return original_root / Path(*after_root)

        version = sanitize_name(_version_label(after_root[0]))
        suffix = after_root[1:]
        if suffix and _is_language_directory(Path(suffix[0])):
            suffix = (sanitize_name(suffix[0]), *suffix[1:])
        return original_root / version / Path(*suffix)

    if parts[1].casefold() != "translations":
        return relative

    translation_root = Path(parts[0], "Translations")
    after_root = parts[2:]
    if source_path.is_dir():
        if len(after_root) == 1:
            language_dir = source_path
            if any(language_dir.iterdir()):
                return None
            return (
                translation_root
                / "Unknown Version"
                / sanitize_name(after_root[0])
            )
        if len(after_root) >= 2:
            return (
                translation_root
                / sanitize_name(_version_label(after_root[1]))
                / sanitize_name(after_root[0])
                / Path(*after_root[2:])
            )
        return relative

    if len(after_root) >= 3:
        return (
            translation_root
            / sanitize_name(_version_label(after_root[1]))
            / sanitize_name(after_root[0])
            / Path(*after_root[2:])
        )
    if len(after_root) == 2:
        language_dir = source_root / translation_root / after_root[0]
        primary = _primary_file(
            path for path in language_dir.iterdir() if path.is_file()
        )
        version = _version_label(primary.stem) if primary else "Unknown Version"
        return (
            translation_root
            / sanitize_name(version)
            / sanitize_name(after_root[0])
            / after_root[1]
        )
    return relative


def _validate_copy_paths(
    source_root: Path, destination: Path
) -> tuple[
    Path,
    Path,
    list[tuple[Path, Path]],
    list[tuple[Path, Path]],
    int,
]:
    source_root = source_root.resolve()
    destination = destination.resolve()
    if not source_root.is_dir():
        raise ValueError(f"Legacy archive source is not a directory: {source_root}")
    if (
        source_root == destination
        or source_root.is_relative_to(destination)
        or destination.is_relative_to(source_root)
    ):
        raise ValueError("Source and destination directories must not contain one another.")

    files, directories, total_bytes = _copy_inventory(source_root)
    mapped_directories = [
        (source_dir, target_relative)
        for source_dir in directories
        if (target_relative := _destination_relative_path(source_root, source_dir))
        is not None
    ]
    mapped_files = [
        (source_file, _destination_relative_path(source_root, source_file))
        for source_file in files
    ]
    targets: dict[Path, Path] = {}
    for source_path, target_relative in [*mapped_directories, *mapped_files]:
        existing_source = targets.get(target_relative)
        if existing_source is not None:
            raise ValueError(
                "Multiple legacy paths map to the same destination: "
                f"{existing_source} and {source_path} -> {target_relative}"
            )
        targets[target_relative] = source_path

    for _, target_relative in mapped_directories:
        target = destination / target_relative
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise FileExistsError(f"Destination path is not a directory: {target}")
    for source_file, target_relative in mapped_files:
        target = destination / target_relative
        if target.exists() or target.is_symlink():
            raise FileExistsError(
                f"Refusing to overwrite an existing destination path: {target}"
            )
        parent = target.parent
        while parent != destination and parent != parent.parent:
            if parent.is_symlink():
                raise ValueError(
                    f"Symbolic links are not supported in the destination: {parent}"
                )
            if parent.exists() and not parent.is_dir():
                raise FileExistsError(
                    f"Destination parent is not a directory: {parent}"
                )
            parent = parent.parent
    return source_root, destination, mapped_files, mapped_directories, total_bytes


def _copy_file_without_overwrite(source: Path, destination: Path) -> None:
    created = False
    try:
        with source.open("rb") as source_file:
            with destination.open("xb") as destination_file:
                created = True
                shutil.copyfileobj(source_file, destination_file, length=1024**2)
        shutil.copystat(source, destination, follow_symlinks=False)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def copy_archive(source_root: Path, destination: Path) -> CopyResult:
    source_root, destination, files, directories, total_bytes = (
        _validate_copy_paths(source_root, destination)
    )
    destination.mkdir(parents=True, exist_ok=True)
    for _, target_relative in directories:
        target_dir = destination / target_relative
        target_dir.mkdir(parents=True, exist_ok=True)
    copied_bytes = 0
    for index, (source_file, target_relative) in enumerate(files, start=1):
        target = destination / target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_file_without_overwrite(source_file, target)
        copied_bytes += source_file.stat().st_size
        if index % 100 == 0 or index == len(files):
            print(
                f"Copied {index:,}/{len(files):,} files "
                f"({copied_bytes / (1024**3):.1f}/{total_bytes / (1024**3):.1f} GiB)",
                flush=True,
            )
    return CopyResult(files_copied=len(files), bytes_copied=copied_bytes)


def _game_status(versions: list[FangameVersion]) -> FangameStatus:
    statuses = {version.status for version in versions}
    if not statuses:
        return FangameStatus.MISSING
    if statuses == {VersionStatus.ARCHIVED}:
        return FangameStatus.ARCHIVED
    if statuses == {VersionStatus.MISSING}:
        return FangameStatus.MISSING
    return FangameStatus.MIXED


def _database_games(plans: list[GamePlan]) -> list[Fangame]:
    games: list[Fangame] = []
    for plan in plans:
        versions = [
            FangameVersion(
                version=item.version,
                language=item.language,
                is_translation=item.is_translation,
                file_path=item.file_path,
                file_size=item.file_size,
                status=(
                    VersionStatus.ARCHIVED
                    if item.file_path
                    else VersionStatus.MISSING
                ),
                display_order=index,
            )
            for index, item in enumerate(plan.versions)
        ]
        games.append(
            Fangame(title=plan.title, versions=versions, status=_game_status(versions))
        )
    return games


def _check_existing_titles(session: Session, plans: list[GamePlan]) -> None:
    titles = [plan.title for plan in plans]
    existing = set(
        session.scalars(select(Fangame.title).where(Fangame.title.in_(titles))).all()
    )
    if existing:
        names = ", ".join(sorted(existing, key=str.casefold)[:10])
        more = " (and more)" if len(existing) > 10 else ""
        raise ValueError(
            f"Database already contains {len(existing)} matching game title(s): "
            f"{names}{more}. No data was migrated."
        )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Copy the legacy fangame archive and register its games and versions."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE,
        help=f"Legacy archive directory (default: {DEFAULT_SOURCE})",
    )
    parser.add_argument(
        "--destination",
        type=Path,
        default=settings.archive_root_dir,
        help=f"Archive destination (default: {settings.archive_root_dir})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and validate paths without copying files or changing the database.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        plans = scan_archive(args.source)
        source, destination, files, _, total_bytes = _validate_copy_paths(
            args.source, args.destination
        )
        version_count = sum(len(plan.versions) for plan in plans)
        print(
            f"Found {len(plans):,} games, {version_count:,} versions, "
            f"and {len(files):,} files ({total_bytes / (1024 ** 3):.1f} GiB)."
        )
        if args.dry_run:
            print("Dry run complete; no files or database records were changed.")
            return 0

        from sqlalchemy import create_engine

        engine = create_engine(settings.resolved_database_url)
        try:
            with Session(engine) as session:
                _check_existing_titles(session, plans)

            result = copy_archive(source, destination)
            with Session(engine) as session:
                _check_existing_titles(session, plans)
                session.add_all(_database_games(plans))
                session.commit()
        except SQLAlchemyError as exc:
            raise RuntimeError(
                "The archive files were copied, but the database transaction failed. "
                "No database rows were committed; resolve the database error before retrying."
            ) from exc
        finally:
            engine.dispose()

        print(
            f"Migration complete: copied {result.files_copied:,} files "
            f"({result.bytes_copied / (1024 ** 3):.1f} GiB) and registered "
            f"{len(plans):,} games / {version_count:,} versions."
        )
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
