#!/usr/bin/env python3
"""One-time importer: YumeWiki.xml -> archive SQLite database.

Reads a MediaWiki export (YumeWiki.xml) and the archive database copy
(db.sqlite) and writes into the database:

  * metadata for games that already exist (engine, author, description,
    release year, alt titles) -- existing non-NULL values are NEVER touched;
  * games that exist on the wiki but not in the database -- inserted with
    status 'MISSING' (no archived files);
  * versions listed on the wiki (Downloads tables / Gamebox) that are not in
    the database yet -- inserted with status 'MISSING';
  * NULL engine / release_year on existing versions matched to a wiki entry,
    and empty language on MISSING versions matched to a translated entry.

Safety: the database is integrity-checked before and after, copied to a
timestamped backup first, and every write happens inside a single transaction
that is rolled back on any error. No schema changes are made.

Usage:
    python3 backend/scripts/import_wiki_metadata.py            # apply
    python3 backend/scripts/import_wiki_metadata.py --dry-run  # report only
    python3 backend/scripts/import_wiki_metadata.py --db PATH --xml PATH
"""
from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MW_NS = {"mw": "http://www.mediawiki.org/xml/export-0.11/"}

# Languages accepted when reading "Languages" cells of translation tables.
KNOWN_LANGUAGES = {
    "arabic", "bahasa indonesia", "brazilian portuguese", "chinese",
    "czech", "dutch", "english", "esperanto", "finnish", "french", "german",
    "hindi", "hungarian", "indonesian", "italian", "japanese", "korean",
    "malay", "polish", "portuguese", "russian", "spanish", "swedish", "thai",
    "toki pona", "turkish", "ukrainian", "vietnamese",
}

# Cells that look like versions but are not.
NOT_A_VERSION = {
    "", "unknown", "deleted", "missing", "n/a", "na", "none", "tbd", "//",
    "reupload", "update", "patch", "?", "unreleased", "cancelled", "lost",
    "tba", "various", "other", "...",
}

# Manual equivalence rules (normalized wiki page title -> normalized DB title).
# Every pair below was verified manually against wiki content and the
# archived file paths before being added.
# Keys/values are norm_title() results (punctuation becomes spaces).
MANUAL_ALIASES = {
    "systemic rem": "systemicrem システミック レム",  # wiki "SYSTEMIC\\rem"
    "reach": "リーチ reach",                          # wiki "Reach"
    "yume nikki ps": "yume nikki ps1",
    "witoru": "witoru neta dream",
    "yume nikki ver 1 00": "yume nikki version 1 00 mod",
    "yume nikki mod ified project": "yume nikki mod ified",
    # apostrophes normalize to spaces: "Sister's" -> "sister s"
    "sister s dream art de reve": "art de reve sister s dream",
}

# Wiki pages describing a game archived under more than one DB title.
# Key: normalized wiki title; value: extra normalized DB titles that receive
# metadata backfill only (version rows go to the primary match alone).
SECONDARY_MATCHES = {
    "sister s dream art de reve": ["art de reve"],
}


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def norm_title(s: str) -> str:
    """Normalize a game title for matching: NFKC, casefold, strip accents and
    punctuation. Falls back to the stripped string when nothing alphanumeric
    survives (titles made only of symbols, e.g. ``◎``)."""
    s = unicodedata.normalize("NFKC", s)
    nfd = unicodedata.normalize("NFD", s)
    s = "".join(c for c in nfd if not unicodedata.combining(c))
    s = s.casefold()
    stripped = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped or s.strip()


def norm_version(s: str) -> str:
    """Normalize a version string for de-duplication comparisons."""
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"\(online\)", "", s, flags=re.I)
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"\[(?:https?:)?//[^\s\]]*\s+([^\]]*)\]", r"\1", s)
    s = re.sub(r"\[(?:https?:)?//[^\s\]]*\]", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.casefold()
    s = re.sub(r"^v(?:er|e?rsion)?\.?\s*", "", s)
    s = re.sub(r"\s+", "", s)
    return s.strip(".·-–— ")


def strip_wiki(text: str, drop_tables: bool = False) -> str:
    """Remove MediaWiki markup, leaving readable plain text."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.S | re.I)
    text = re.sub(r"<ref[^>]*/>", "", text, flags=re.I)
    for _ in range(6):  # innermost templates first, a few rounds for nesting
        new = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if new == text:
            break
        text = new
    text = re.sub(r"<gallery.*?</gallery>", "", text, flags=re.S | re.I)
    if drop_tables:
        text = re.sub(r"\{\|.*?\|\}", "", text, flags=re.S)
    text = re.sub(r"\[\[(?:File|Image|Category):[^\]]*\]\]", "", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"\[(?:https?:)?//[^\s\]]*\s+([^\]]*)\]", r"\1", text)
    text = re.sub(r"\[(?:https?:)?//[^\s\]]*\]", "", text)
    text = text.replace("'''", "").replace("''", "")
    text = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[\[([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    return text


def extract_year(text: str) -> int | None:
    m = re.search(r"\b((?:19|20)\d{2})\s*[-/.]\s*\d{1,2}\b", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\b((?:19|20)\d{2})\b", text)
    return int(m.group(1)) if m else None


def truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value[:limit] if len(value) > limit else value


# ---------------------------------------------------------------------------
# Wiki parsing
# ---------------------------------------------------------------------------

def iter_templates(text: str):
    """Yield (full_text, inner_text) for every {{...}} invocation, tracking
    nested braces so templates inside templates are handled correctly."""
    for m in re.finditer(r"\{\{", text):
        depth = 0
        i = m.end()
        while i < len(text) - 1:
            if text.startswith("{{", i):
                depth += 1
                i += 2
            elif text.startswith("}}", i):
                if depth == 0:
                    yield text[m.start():i + 2], text[m.end():i]
                    break
                depth -= 1
                i += 2
            else:
                i += 1


def split_params(inner: str) -> list[tuple[str, str]]:
    """Split a template body on top-level '|' characters."""
    parts, depth, bracket, cur = [], 0, 0, []
    for ch in inner:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket -= 1
        if ch == "|" and depth <= 0 and bracket <= 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    out = []
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            out.append((k.strip().lower(), v.strip()))
        else:
            out.append(("", part.strip()))
    return out


def parse_gamebox(text: str) -> dict[str, str] | None:
    """Return the parameter dict of the first {{Gamebox}} on the page."""
    for _full, inner in iter_templates(text):
        params = split_params(inner)
        if not params:
            continue
        # The template name is the first positional chunk, possibly followed
        # by a newline (e.g. "Gamebox\n| name = ...").
        first_key, first_val = params[0]
        head = first_val if first_key == "" else first_key
        head = head.strip().split("\n", 1)[-1].strip().lower()
        if head != "gamebox":
            continue
        result: dict[str, str] = {}
        for k, v in params[1:]:
            if k and k not in result:
                result[k] = v
        return result
    return None


def extract_engine(box: dict[str, str]) -> str | None:
    raw = box.get("engine")
    if not raw:
        return None
    m = re.search(r"\{\{Engine\|([^}|]+)", raw)
    if m:
        return m.group(1).strip()
    return strip_wiki(raw).strip() or None


def extract_lead(text: str) -> str | None:
    """First paragraphs of the page, before any section heading."""
    lead_lines: list[str] = []
    for line in text.split("\n"):
        if re.match(r"^={2,}", line):
            break
        lead_lines.append(line)
    lead = strip_wiki("\n".join(lead_lines), drop_tables=True)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", lead) if p.strip()]
    paragraphs = [p for p in paragraphs if not p.startswith(("#REDIRECT", "__"))]
    if not paragraphs:
        return None
    return "\n\n".join(paragraphs[:2])


@dataclass
class WikiVersion:
    version: str
    year: int | None
    language: str | None  # None = original-language entry
    is_translation: bool


@dataclass
class WikiGame:
    title: str
    name: str | None = None
    japanese_name: str | None = None
    author: str | None = None
    engine: str | None = None
    language: str | None = None
    year: int | None = None
    description: str | None = None
    box_version: str | None = None
    box_year: int | None = None
    versions: list[WikiVersion] = field(default_factory=list)

    @property
    def aliases(self) -> list[str]:
        out = [self.title]
        if self.name:
            out.append(self.name)
        if self.japanese_name:
            out.append(self.japanese_name)
        return out

    def alt_titles_csv(self) -> str | None:
        candidates = [
            t for t in (self.name, self.japanese_name)
            if t and norm_title(t) != norm_title(self.title)
        ]
        return ", ".join(dict.fromkeys(candidates)) or None


def clean_version_cell(raw: str) -> str:
    v = strip_wiki(raw)
    v = re.sub(r"\([^)]*(?:19|20)\d{2}[^)]*\)", "", v)  # drop "(2026-11-29)"
    v = v.replace("\n", " ").strip()
    return re.sub(r"\s+", " ", v)


def parse_wiki_table(lines: list[str]) -> list[list[str]]:
    """Parse a wikitext table into a rectangular grid of cell texts,
    expanding rowspans into the rows they span."""
    raw_rows: list[list[tuple[str, int]]] = []
    current: list[tuple[str, int]] = []
    cell_lines: list[str] | None = None
    rowspan = 1

    def close_cell() -> None:
        nonlocal cell_lines, rowspan
        if cell_lines is not None:
            current.append(("\n".join(cell_lines).strip(), rowspan))
        cell_lines = None
        rowspan = 1

    for line in lines:
        s = line.strip()
        if s.startswith("|-"):
            close_cell()
            if current:
                raw_rows.append(current)
                current = []
            continue
        if s.startswith("!") or s.startswith("|"):
            close_cell()
            marker = s[0]
            body = s[1:]
            attrs = ""
            if "|" in body:
                attrs, body = body.split("|", 1)
            elif marker == "!":
                body = ""
            for part in attrs.split():
                if part.lower().startswith("rowspan="):
                    digits = re.sub(r"\D", "", part)
                    rowspan = int(digits) if digits else 1
            cell_lines = [body] if body else []
            continue
        if cell_lines is not None:
            cell_lines.append(line)
    close_cell()
    if current:
        raw_rows.append(current)

    grid: list[list[str]] = []
    pending: dict[int, tuple[int, str]] = {}  # col -> (rows_left, text)
    for row in raw_rows:
        cells: list[str] = []
        col = 0
        idx = 0
        while idx < len(row) or col in pending:
            if col in pending:
                left, text = pending[col]
                cells.append(text)
                if left - 1 <= 0:
                    del pending[col]
                else:
                    pending[col] = (left - 1, text)
                col += 1
                continue
            text, rs = row[idx]
            idx += 1
            cells.append(text)
            if rs > 1:
                pending[col] = (rs - 1, text)
            col += 1
        grid.append(cells)
    return grid


def _cell_languages(cell: str) -> list[str]:
    langs = []
    for line in cell.split("\n"):
        line = line.strip().lstrip("* ").strip()
        if not line:
            continue
        if norm_title(line) in KNOWN_LANGUAGES:
            langs.append(line)
    return langs


def _rows_to_versions(rows: list[list[str]], subsection: str) -> list[WikiVersion]:
    """Convert table rows into version entries, detecting the header row."""
    versions: list[WikiVersion] = []
    col_version = col_date = col_lang = -1
    header_done = False
    for row in rows:
        texts = [strip_wiki(c) for c in row]
        if not any(t.strip() for t in texts):
            continue
        if not header_done:
            lowered = [t.strip().lower() for t in texts]
            if any(l in ("version", "ver") for l in lowered):
                for i, l in enumerate(lowered):
                    if l in ("version", "ver"):
                        col_version = i
                    elif l == "date":
                        col_date = i
                    elif l in ("language", "languages"):
                        col_lang = i
                header_done = True
                continue
            # No recognizable header: guess columns from the first data row.
            col_version = 0
            col_date = -1
            col_lang = -1
            for i, t in enumerate(texts[1:], start=1):
                if col_date < 0 and re.search(r"(?:19|20)\d{2}", t):
                    col_date = i
                elif col_lang < 0 and _cell_languages(t):
                    col_lang = i
            header_done = True
            # Fall through: this row is also data.
        if col_version >= len(texts):
            continue
        version = clean_version_cell(texts[col_version])
        if not version or norm_version(version) in NOT_A_VERSION:
            continue
        year = extract_year(texts[col_date]) if 0 <= col_date < len(texts) else None
        langs = _cell_languages(texts[col_lang]) if 0 <= col_lang < len(texts) else []
        is_translation = subsection != "original"
        if langs:
            for lang in langs:
                versions.append(WikiVersion(version, year, lang, True))
        elif is_translation:
            versions.append(WikiVersion(version, year, None, True))
        else:
            versions.append(WikiVersion(version, year, None, False))
    return versions


def parse_download_section(text: str) -> list[WikiVersion]:
    """Parse all version tables inside the Downloads section of a page."""
    lines = text.split("\n")
    entries: list[WikiVersion] = []
    in_section = False
    subsection = "original"
    table_lines: list[str] | None = None

    def flush() -> None:
        nonlocal table_lines
        if table_lines is None:
            return
        entries.extend(_rows_to_versions(parse_wiki_table(table_lines), subsection))
        table_lines = None

    for line in lines:
        stripped = line.strip()
        if not in_section:
            if re.match(r"^==[^=]", stripped):
                in_section = bool(re.search(r"Download[s]?\s*==\s*$", stripped))
            continue
        if re.match(r"^==[^=]", stripped):
            break  # next level-2 section ends Downloads
        m3 = re.match(r"^===([^=].*?)===\s*$", stripped)
        if m3:
            flush()
            subsection = m3.group(1).strip().lower() or "original"
            continue
        if stripped == "{|":
            flush()
            table_lines = []
            continue
        if table_lines is not None:
            if stripped == "|}":
                flush()
                continue
            table_lines.append(line)
    flush()
    return entries


def parse_wiki_pages(xml_path: Path) -> list[WikiGame]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    games: list[WikiGame] = []
    for page in root.findall("mw:page", MW_NS):
        title = (page.findtext("mw:title", namespaces=MW_NS) or "").strip()
        rev = page.find("mw:revision", MW_NS)
        text = ""
        if rev is not None:
            text = rev.findtext("mw:text", namespaces=MW_NS) or ""
        if "{{Gamebox" not in text:
            continue
        box = parse_gamebox(text)
        if box is None:
            continue

        def unwrapped(key: str) -> str | None:
            raw = box.get(key)
            if not raw:
                return None
            val = strip_wiki(raw).strip()
            return val or None

        version_param = box.get("version", "").strip()
        box_version, box_date = version_param, None
        dm = re.search(r"\(([^)]*(?:19|20)\d{2}[^)]*)\)\s*$", version_param)
        if dm:
            box_version = version_param[: dm.start()].strip()
            box_date = dm.group(1)
        date_param = strip_wiki(box.get("date", "") or "")

        game = WikiGame(
            title=title,
            name=unwrapped("name"),
            japanese_name=unwrapped("japanesename"),
            author=truncate(unwrapped("creator"), 255),
            engine=truncate(extract_engine(box), 120),
            language=unwrapped("language"),
            year=extract_year(date_param) if date_param else None,
            description=extract_lead(text),
            box_version=clean_version_cell(box_version) if box_version else None,
            box_year=extract_year(box_date) if box_date else None,
        )
        game.versions = parse_download_section(text)
        if not game.versions and game.box_version:
            # Fall back to the single version shown in the infobox.
            game.versions = [WikiVersion(game.box_version, game.box_year, None, False)]
        # De-duplicate entries (same version + language).
        seen: set[tuple[str, str]] = set()
        unique: list[WikiVersion] = []
        for v in game.versions:
            key = (norm_version(v.version), (v.language or "").lower())
            if not key[0] or key in seen:
                continue
            seen.add(key)
            unique.append(v)
        game.versions = unique
        games.append(game)
    games.sort(key=lambda g: g.title)
    return games


# ---------------------------------------------------------------------------
# Database side
# ---------------------------------------------------------------------------

@dataclass
class DbGame:
    id: int
    title: str
    engine: str | None
    alt_titles: str | None
    author: str | None
    description: str | None
    release_year: int | None
    status: str


@dataclass
class DbVersion:
    id: int
    version: str
    language: str
    is_translation: int
    engine: str | None
    release_year: int | None
    status: str
    display_order: int


def now_stamp() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).strftime(
        "%Y-%m-%d %H:%M:%S.%f"
    )


def load_db(conn: sqlite3.Connection) -> tuple[list[DbGame], dict[int, list[DbVersion]]]:
    games = [
        DbGame(*row)
        for row in conn.execute(
            """SELECT id, title, engine, alt_titles, author, description,
                      release_year, status
               FROM fangames ORDER BY id"""
        )
    ]
    versions: dict[int, list[DbVersion]] = {}
    for row in conn.execute(
        """SELECT id, fangame_id, version, language, is_translation, engine,
                  release_year, status, display_order
           FROM fangame_versions ORDER BY fangame_id, display_order, id"""
    ):
        vid, fid, ver, lang, itr, eng, year, status, order = row
        versions.setdefault(fid, []).append(
            DbVersion(vid, ver, lang or "", itr, eng, year, status, order)
        )
    return games, versions


def match_wiki_to_db(
    wiki_games: list[WikiGame], db_games: list[DbGame]
) -> tuple[list[tuple[WikiGame, list[DbGame]]], list[WikiGame], list[str]]:
    """Match wiki pages to DB games.

    Matching tiers, in order:
      1. normalized page title / Gamebox ``name`` / ``japanesename`` versus
         normalized DB titles and alt titles;
      2. the MANUAL_ALIASES table for verified rename/equivalence cases.

    Returns (matched pairs, wiki pages with no DB game, warnings). A DB game
    is claimed by at most one wiki page; a wiki page whose only candidate DB
    games are already claimed produces a warning and is skipped (not inserted
    as a duplicate).
    """
    by_norm: dict[str, list[DbGame]] = {}
    for g in db_games:
        by_norm.setdefault(norm_title(g.title), []).append(g)
        for alt in (g.alt_titles or "").split(","):
            alt = alt.strip()
            if alt:
                by_norm.setdefault(norm_title(alt), []).append(g)

    matched: list[tuple[WikiGame, list[DbGame]]] = []
    unmatched: list[WikiGame] = []
    warnings: list[str] = []
    taken: set[int] = set()

    def candidates(keys: list[str]) -> list[DbGame]:
        found: list[DbGame] = []
        for key in keys:
            for g in by_norm.get(key, []):
                if all(g.id != f.id for f in found):
                    found.append(g)
        return found

    for wg in wiki_games:
        hits = candidates([norm_title(a) for a in wg.aliases])
        if not hits:
            manual = MANUAL_ALIASES.get(norm_title(wg.title))
            if manual:
                hits = candidates([manual])
        if not hits:
            unmatched.append(wg)
            continue
        free = [g for g in hits if g.id not in taken]
        if not free:
            warnings.append(
                f"wiki page {wg.title!r} matches only already-claimed DB games "
                f"({', '.join(g.title for g in hits)}); skipped"
            )
            continue
        primary = free[0]
        taken.add(primary.id)
        secondaries = [
            g
            for key in SECONDARY_MATCHES.get(norm_title(wg.title), [])
            for g in by_norm.get(key, [])
            if g.id not in taken
        ]
        matched.append((wg, [primary, *secondaries]))
    return matched, unmatched, warnings


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

@dataclass
class Report:
    new_games: list[str] = field(default_factory=list)
    updated_games: list[str] = field(default_factory=list)
    new_versions: dict[str, int] = field(default_factory=dict)
    version_updates: int = 0
    warnings: list[str] = field(default_factory=list)


def import_wiki(
    db_path: Path,
    xml_path: Path,
    dry_run: bool,
    make_backup: bool,
) -> int:
    if not db_path.is_file():
        print(f"ERROR: database not found: {db_path}", file=sys.stderr)
        return 1
    if not xml_path.is_file():
        print(f"ERROR: wiki export not found: {xml_path}", file=sys.stderr)
        return 1

    print(f"Parsing wiki export: {xml_path}")
    wiki_games = parse_wiki_pages(xml_path)
    print(f"  {len(wiki_games)} game pages with a Gamebox infobox")

    conn = sqlite3.connect(db_path)
    conn.isolation_level = None  # explicit transaction control below
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            print(f"ERROR: database integrity check failed: {check}", file=sys.stderr)
            return 1

        db_games, db_versions = load_db(conn)
        matched, unmatched, match_warnings = match_wiki_to_db(wiki_games, db_games)

        # Warn about duplicate wiki page titles up front.
        by_norm: dict[str, list[str]] = {}
        for wg in wiki_games:
            by_norm.setdefault(norm_title(wg.title), []).append(wg.title)
        dup_warnings = [
            f"duplicate wiki page titles: {titles}"
            for titles in by_norm.values()
            if len(titles) > 1
        ]

        report = Report(warnings=[*match_warnings, *dup_warnings])
        now = now_stamp()
        plan: list[tuple[str, tuple]] = []

        for wg, db_matches in matched:
            primary = db_matches[0]
            new_alt = wg.alt_titles_csv()

            # --- game-level metadata backfill (NULL fields only) ---
            for target in db_matches:
                t_sets: list[str] = []
                t_params: list[object] = []
                if target.engine is None and wg.engine:
                    t_sets.append("engine = ?")
                    t_params.append(wg.engine)
                if target.author is None and wg.author:
                    t_sets.append("author = ?")
                    t_params.append(wg.author)
                if target.description is None and wg.description:
                    t_sets.append("description = ?")
                    t_params.append(wg.description)
                if target.release_year is None and wg.year:
                    t_sets.append("release_year = ?")
                    t_params.append(wg.year)
                if not target.alt_titles and new_alt:
                    t_sets.append("alt_titles = ?")
                    t_params.append(new_alt)
                if t_sets:
                    t_sets.append("updated_at = ?")
                    t_params.append(now)
                    plan.append(
                        (
                            f"UPDATE fangames SET {', '.join(t_sets)} WHERE id = ?",
                            (*t_params, target.id),
                        )
                    )
                    report.updated_games.append(target.title)

            # --- version-level work on the primary match ---
            existing = db_versions.get(primary.id, [])
            existing_norms = {norm_version(v.version): v for v in existing}
            next_order = max((v.display_order for v in existing), default=-1) + 1
            inserted_for_game = 0
            for wv in wg.versions:
                nv = norm_version(wv.version)
                if nv in existing_norms:
                    ev = existing_norms[nv]
                    fixes: list[str] = []
                    fix_params: list[object] = []
                    if ev.engine is None and wg.engine:
                        fixes.append("engine = ?")
                        fix_params.append(wg.engine)
                    if ev.release_year is None and wv.year:
                        fixes.append("release_year = ?")
                        fix_params.append(wv.year)
                    if (
                        ev.status == "MISSING"
                        and not ev.language
                        and wv.language
                    ):
                        fixes.append("language = ?")
                        fix_params.append(wv.language)
                        fixes.append("is_translation = ?")
                        fix_params.append(1 if wv.is_translation else 0)
                    if fixes:
                        fixes.append("updated_at = ?")
                        fix_params.append(now)
                        plan.append(
                            (
                                f"UPDATE fangame_versions SET {', '.join(fixes)} "
                                f"WHERE id = ?",
                                (*fix_params, ev.id),
                            )
                        )
                        report.version_updates += 1
                    continue
                # New, unknown version -> record as MISSING.
                plan.append(
                    (
                        """INSERT INTO fangame_versions
                           (fangame_id, engine, version, language, is_translation,
                            file_path, file_size, md5, sha256, download_url,
                            release_year, status, use_for_online_play,
                            display_order, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL,
                                   ?, 'MISSING', 0, ?, ?, ?)""",
                        (
                            primary.id,
                            wg.engine,
                            truncate(wv.version, 120),
                            wv.language or "",
                            1 if wv.is_translation else 0,
                            wv.year,
                            next_order,
                            now,
                            now,
                        ),
                    )
                )
                existing_norms[nv] = DbVersion(
                    -1, wv.version, wv.language or "",
                    1 if wv.is_translation else 0,
                    wg.engine, wv.year, "MISSING", next_order,
                )
                next_order += 1
                inserted_for_game += 1
            if inserted_for_game:
                report.new_versions[primary.title] = inserted_for_game

        # --- brand-new games from the wiki ---
        for wg in unmatched:
            report.new_games.append(wg.title)
            plan.append(("__NEW_GAME__", (wg,)))

        # ---- report ----
        print()
        print("=" * 72)
        print("REPORT")
        print("=" * 72)
        print(f"Wiki game pages parsed      : {len(wiki_games)}")
        print(f"DB games before            : {len(db_games)}")
        print(f"Matched to existing games  : {len(matched)}")
        print(f"New games to insert        : {len(report.new_games)}")
        print(f"Games to backfill          : {len(set(report.updated_games))}")
        print(f"New version rows to insert : {sum(report.new_versions.values())}")
        print(f"Version rows to backfill   : {report.version_updates}")
        if report.new_games:
            print("\nNew games (status MISSING, files not archived):")
            for t in report.new_games:
                print(f"  + {t}")
        if report.updated_games:
            print("\nGames receiving metadata backfill:")
            for t in sorted(set(report.updated_games)):
                print(f"  ~ {t}")
        if report.new_versions:
            print("\nGames receiving new MISSING version rows:")
            for t, n in sorted(report.new_versions.items()):
                print(f"  + {t}: {n} version(s)")
        if report.warnings:
            print("\nWarnings:")
            for w in report.warnings:
                print(f"  ! {w}")

        if dry_run:
            print("\nDry run: no changes written.")
            return 0

        if make_backup:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            backup = db_path.with_name(f"{db_path.name}.bak-{stamp}")
            shutil.copy2(db_path, backup)
            print(f"\nBackup written to: {backup}")

        # ---- apply (single transaction) ----
        try:
            conn.execute("BEGIN IMMEDIATE")
            new_game_rows: list[tuple[int, WikiGame]] = []
            for sql, params in plan:
                if sql == "__NEW_GAME__":
                    wg: WikiGame = params[0]
                    cur = conn.execute(
                        """INSERT INTO fangames
                           (title, engine, alt_titles, author, description,
                            release_year, status, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'MISSING', ?, ?)""",
                        (
                            truncate(wg.title, 255),
                            wg.engine,
                            wg.alt_titles_csv(),
                            wg.author,
                            wg.description,
                            wg.year,
                            now,
                            now,
                        ),
                    )
                    new_game_rows.append((cur.lastrowid, wg))
                    continue
                conn.execute(sql, params)
            # Version rows for the brand-new games.
            for gid, wg in new_game_rows:
                order = 0
                for wv in wg.versions:
                    conn.execute(
                        """INSERT INTO fangame_versions
                           (fangame_id, engine, version, language, is_translation,
                            file_path, file_size, md5, sha256, download_url,
                            release_year, status, use_for_online_play,
                            display_order, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL,
                                   ?, 'MISSING', 0, ?, ?, ?)""",
                        (
                            gid,
                            wg.engine,
                            truncate(wv.version, 120),
                            wv.language or "",
                            1 if wv.is_translation else 0,
                            wv.year,
                            order,
                            now,
                            now,
                        ),
                    )
                    order += 1
            # Metrics refresh (single row maintained by the application).
            # Runs last so the counts include every row inserted above.
            conn.execute(
                """UPDATE archive_metrics
                   SET total_games = (SELECT COUNT(*) FROM fangames),
                       total_versions = (SELECT COUNT(*) FROM fangame_versions),
                       last_updated_at = ?,
                       updated_at = ?""",
                (now, now),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        after = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if after != "ok":
            print(f"ERROR: post-import integrity check failed: {after}", file=sys.stderr)
            return 1
        counts = (
            conn.execute("SELECT COUNT(*) FROM fangames").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM fangame_versions").fetchone()[0],
        )
        print(f"\nCommitted. DB now has {counts[0]} games / {counts[1]} versions.")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="One-time import of YumeWiki metadata into the archive DB."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=REPO_ROOT / "import" / "db.sqlite",
        help="Path to the SQLite database (default: import/db.sqlite)",
    )
    parser.add_argument(
        "--xml",
        type=Path,
        default=REPO_ROOT / "import" / "YumeWiki.xml",
        help="Path to the MediaWiki XML export (default: import/YumeWiki.xml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse, match and report without writing anything.",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip the timestamped backup copy of the database.",
    )
    args = parser.parse_args(argv)
    return import_wiki(args.db, args.xml, args.dry_run, not args.no_backup)


if __name__ == "__main__":
    sys.exit(main())