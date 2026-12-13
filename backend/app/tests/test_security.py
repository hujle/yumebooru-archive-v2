from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def _get_csrf(client):
    client.get("/login")
    cookie = client.cookies.get("csrf_token") or ""
    return cookie.split(".", 1)[0]


def _login_admin(client):
    csrf = _get_csrf(client)
    r = client.post(
        "/login",
        data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


@pytest.fixture(autouse=True)
def _seed_admin_and_tables():
    """Ensure tables exist before each test and the seeded admin is present."""
    from app.models import Base, engine

    Base.metadata.create_all(bind=engine)
    from app.main import seed_admin

    seed_admin()
    yield


def test_file_info_escapes_path_xss(tmp_path, monkeypatch):
    """Reflected XSS in /file-info: the path must be HTML-escaped."""
    import html
    from urllib.parse import quote

    archive = tmp_path / "archive"
    archive.mkdir()
    monkeypatch.setattr(settings, "archive_root_dir", archive)
    filename = "file&'quote.txt"
    (archive / filename).write_text("x")
    with TestClient(app) as client:
        r = client.get(f"/file-info?path={quote(filename)}")
        assert r.status_code == 200
        assert filename not in r.text
        assert html.escape(filename) in r.text


def test_file_info_rejects_directory_traversal():
    with TestClient(app) as client:
        r = client.get("/file-info?path=archive/../../etc/passwd")
        assert r.status_code in (400, 404)


def test_spreadsheet_csv_formula_prefix_is_neutralised():
    """CSV cells that look like formulas must be prefixed with a single quote."""
    from uuid import uuid4

    from app.models import Fangame, GameEngine, SessionLocal

    with SessionLocal() as db:
        engine_name = f"RPG Maker 2000 {uuid4().hex[:8]}"
        engine = GameEngine(name=engine_name)
        db.add(engine)
        db.flush()
        game = Fangame(
            title="=cmd|' /C calc'!A0",
            author="@SUM(A1:A10)",
            engine=engine.name,
            status="ARCHIVED",
        )
        db.add(game)
        db.commit()
        game_id = game.id

    with TestClient(app) as client:
        r = client.get("/spreadsheet.csv")
        assert r.status_code == 200
        body = r.content.decode("utf-8-sig")
        assert "'=cmd|' /C calc'!A0" in body
        assert "'@SUM(A1:A10)" in body


def test_changelog_rss_escapes_xml_metacharacters():
    """RSS feed must XML-escape titles/summaries so public input cannot forge items."""
    from uuid import uuid4

    from app.models import ChangelogAction, ChangelogEntry, Fangame, GameEngine, SessionLocal

    with SessionLocal() as db:
        engine_name = f"RPG Maker 2000 {uuid4().hex[:8]}"
        engine = GameEngine(name=engine_name)
        db.add(engine)
        db.flush()
        game = Fangame(
            title="Evil</item><item>Injected",
            engine=engine.name,
            status="ARCHIVED",
        )
        db.add(game)
        db.flush()
        db.add(
            ChangelogEntry(
                action=ChangelogAction.ADDED,
                title=game.title,
                fangame_id=game.id,
                summary="Author updated. ]]> </item>",
            )
        )
        db.commit()

    with TestClient(app) as client:
        r = client.get("/changelog.rss")
        assert r.status_code == 200
        assert "</item><item>Injected" not in r.text
        assert "Evil&lt;/item&gt;&lt;item&gt;Injected" in r.text
        assert "&lt;/item&gt;" in r.text


def test_submit_rejects_javascript_url():
    """External/download URLs must use http(s) schemes only."""
    with TestClient(app) as client:
        csrf = _get_csrf(client)
        r = client.post(
            "/submit",
            data={
                "kind": "NEW_GAME",
                "title": "Bad Game",
                "author": "A",
                "description": "D",
                "external_url": "javascript:alert(1)",
                "source_url": "javascript:alert(3)",
                "contributor_name": "X",
                "contributor_contact": "x@example.com",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r.status_code == 200
        assert "http" in r.text.lower()


def test_version_upload_requires_upload_permission():
    """Adding/replacing a version file requires PERM_UPLOAD_FILES."""
    from uuid import uuid4

    from app.auth import hash_password
    from app.models import Fangame, FangameVersion, GameEngine, SessionLocal, User

    with SessionLocal() as db:
        editor = User(
            username="editor-only",
            email="editor@example.com",
            password_hash=hash_password("password"),
            is_active=True,
            permissions=2,  # EDIT_ENTRIES only
        )
        engine_name = f"RPG Maker 2000 {uuid4().hex[:8]}"
        engine = GameEngine(name=engine_name)
        db.add(engine)
        db.add(editor)
        db.flush()
        game = Fangame(
            title="Target",
            engine=engine.name,
            status="ARCHIVED",
        )
        db.add(game)
        db.flush()
        db.add(
            FangameVersion(
                fangame_id=game.id,
                version="1.0",
                status="ARCHIVED",
            )
        )
        db.commit()
        game_id = game.id
        engine_id = engine.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        r = client.post(
            "/login",
            data={
                "username": "editor-only",
                "password": "password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        r = client.post(
            f"/admin/games/{game_id}/versions",
            data={
                "version": "1.1",
                "language": "",
                "status": "ARCHIVED",
                "engine_id": engine_id,
                "csrf_token": csrf,
            },
            files={"file": ("empty.zip", b"PK\x05\x06", "application/zip")},
        )
        assert r.status_code == 403


def test_data_browser_exposes_data_dir_but_shields_the_database(tmp_path, monkeypatch):
    """Admins may manage everything in data/ except the app's db.sqlite."""
    from uuid import uuid4

    import app.services.data_browser as data_browser
    from app.auth import hash_password
    from app.models import SessionLocal, User

    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "torrents").mkdir()
    (data_root / "db.sqlite").write_bytes(b"SQLite format 3\x00private database\x00")
    monkeypatch.setattr(data_browser, "DATA_ROOT", data_root)

    # The whole data directory is browsable, with the database hidden from it.
    target, entries = data_browser.list_data_directory()
    assert target == data_browser._data_root()
    names = [entry["name"] for entry in entries]
    assert "torrents" in names
    assert "db.sqlite" not in names

    # The database file is unreachable directly, via traversal, or by deletion.
    for attempted in ("db.sqlite", "torrents/../db.sqlite"):
        with pytest.raises(data_browser.DataBrowserError):
            data_browser.resolve_data_path(attempted)
    with pytest.raises(data_browser.DataBrowserError):
        data_browser.delete_data_path("db.sqlite")
    assert (data_root / "db.sqlite").is_file()

    # The HTTP route refuses the database file as well.
    username = f"data-viewer-{uuid4().hex[:8]}"
    with SessionLocal() as db:
        db.add(
            User(
                username=username,
                email=f"{username}@example.com",
                password_hash=hash_password("password"),
                is_active=True,
                permissions=1 << 7,  # ACCESS_ARCHIVE_DATA
            )
        )
        db.commit()

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        r = client.post(
            "/login",
            data={
                "username": username,
                "password": "password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        r = client.get("/admin/data", params={"path": "db.sqlite"})
        assert r.status_code == 400


def test_login_without_csrf_is_rejected():
    with TestClient(app) as client:
        r = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password"},
            follow_redirects=False,
        )
        assert r.status_code == 403


def test_cors_does_not_allow_wildcard_with_credentials():
    """With no explicit origins, CORS middleware should not be installed."""
    assert settings.cors_allowed_origins == ""
    # A preflight from an arbitrary origin should not receive allow-credentials.
    with TestClient(app) as client:
        r = client.options(
            "/",
            headers={
                "Origin": "https://attacker.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in r.headers
