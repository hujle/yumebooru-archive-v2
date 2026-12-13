import os
import tempfile
from pathlib import Path

os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("DEBUG", "true")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.gettempdir()}/yume_archive_test.sqlite")

from fastapi.testclient import TestClient

from app.main import app


def _get_csrf(client):
    client.get("/login")
    cookie = client.cookies.get("csrf_token") or ""
    # The signed CSRF cookie is "<token>.<signature>"; forms/headers need the
    # token half only.
    return cookie.split(".", 1)[0]


def _stage_chunked_upload(client, csrf, content, filename="archive.zip"):
    start = client.post(
        "/api/uploads",
        json={"filename": filename, "size": len(content)},
        headers={"X-CSRF-Token": csrf},
    )
    assert start.status_code == 200
    session = start.json()

    for index in range(session["chunk_count"]):
        begin = index * session["chunk_size"]
        end = min(begin + session["chunk_size"], len(content))
        uploaded = client.put(
            f"/api/uploads/{session['upload_id']}/chunks/{index}",
            content=content[begin:end],
            headers={
                "X-CSRF-Token": csrf,
                "X-Upload-Token": session["token"],
            },
        )
        assert uploaded.status_code == 204

    complete = client.post(
        f"/api/uploads/{session['upload_id']}/complete",
        headers={
            "X-CSRF-Token": csrf,
            "X-Upload-Token": session["token"],
        },
    )
    assert complete.status_code == 204
    return session


def test_index():
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "Yume Nikki Fangames Archive" in response.text
        assert 'rel="icon" href="/static/img/favicon.ico"' in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["cloudflare-cdn-cache-control"] == "no-store"
        assert response.text.index("/static/js/theme-init.js") < response.text.index(
            'href="/static/css/style.css"'
        )


def test_changelog_summaries_are_concise_and_distinguish_online_activity():
    from datetime import datetime

    from app.models import ChangelogAction, ChangelogEntry
    from app.services.changelog import (
        group_changelog_entries,
        prepare_changelog_entries,
    )

    archive_edit = ChangelogEntry(
        action=ChangelogAction.UPDATED,
        title="Example",
        version_str="0.5",
        summary=(
            "Updated version 0.5 (English) of Example. Changes: "
            "language: French → English, file: game.zip, "
            "file_path: Example/0.5/game.zip"
        ),
    )
    online_add = ChangelogEntry(
        action=ChangelogAction.ADDED,
        title="Example",
        version_str="0.5",
        summary="Added Example version 0.5 (English) to Play Online.",
    )
    combined_add = ChangelogEntry(
        action=ChangelogAction.ADDED,
        title="Example",
        version_str="0.5",
        summary="Approved submission #1: added Example. Also made available for online play.",
    )

    prepare_changelog_entries([archive_edit, online_add, combined_add])

    assert archive_edit.display_summary == "Language and archive updated."
    assert "game.zip" not in archive_edit.display_summary
    assert online_add.display_action == "Play Online"
    assert online_add.display_summary == "Made available for online play."
    assert combined_add.display_action == "Added"
    assert combined_add.display_summary == "Also made available for online play."

    archive_edit.created_at = datetime(2026, 12, 4, 10, 0)
    online_add.created_at = datetime(2026, 12, 4, 9, 0)
    combined_add.created_at = datetime(2026, 12, 3, 10, 0)
    groups = group_changelog_entries([archive_edit, online_add, combined_add])
    assert [group["date"] for group in groups] == [
        datetime(2026, 12, 4).date(),
        datetime(2026, 12, 3).date(),
    ]
    assert [len(group["entries"]) for group in groups] == [2, 1]


def test_static_assets_are_not_marked_no_store():
    with TestClient(app) as client:
        response = client.get("/static/css/style.css")
        assert response.status_code == 200
        assert response.headers.get("cache-control") != "no-store"
        favicon = client.get("/static/img/favicon.ico")
        assert favicon.status_code == 200
        assert favicon.headers["content-type"].startswith("image/")


def test_play_catalog_shows_database_build_and_native_player_url(monkeypatch, tmp_path):
    import uuid

    from app.config import settings
    from app.models import Fangame, FangameVersion, OnlinePlayBuild, SessionLocal
    from app.services.online_play_service import sanitize_online_game_name

    player_root = tmp_path / "player"
    game_title = f"Online Catalog {uuid.uuid4().hex}"
    folder_name = sanitize_online_game_name(game_title)
    game_root = player_root / "games" / folder_name
    game_root.mkdir(parents=True)
    (player_root / "index.html").write_text(
        "<html><head></head><body>"
        '<script async type="text/javascript" src="index.js"></script>'
        "<script>createEasyRpgPlayer({ game: undefined });</script>"
        "</body></html>"
    )
    (game_root / "RPG_RT.ldb").write_text("database")
    (game_root / "RPG_RT.lmt").write_text("map tree")
    monkeypatch.setattr(settings, "online_play_root_dir", player_root)

    with TestClient(app) as client:
        with SessionLocal() as db:
            game = Fangame(title=game_title, author="Online Test Author")
            db.add(game)
            db.flush()
            version = FangameVersion(
                fangame_id=game.id,
                version="0.104",
                language="English",
                download_url="https://example.test/game.zip",
                use_for_online_play=True,
            )
            db.add(version)
            db.flush()
            build = (
                db.query(OnlinePlayBuild)
                .filter_by(folder_name=folder_name)
                .one()
            )
            build.fangame_id = game.id
            build.version_id = version.id
            build.version_label = version.version
            build.language = version.language
            db.commit()
            game_id = game.id

        response = client.get("/play", params={"q": "Online Test Author"})

        assert response.status_code == 200
        assert game_title in response.text
        assert "Online Test Author" in response.text
        assert "v0.104 (English)" in response.text
        assert 'class="search-bar"' in response.text
        assert f"/games/{game_id}" in response.text
        assert f'href="/play/{folder_name}"' in response.text
        assert "Play Online" in response.text
        player = client.get(f"/play/{folder_name}")
        assert player.status_code == 200
        # Inline scripts are blocked by the site CSP (and by whatever nonce
        # policy the CDN edge injects), so the route must externalize the
        # shell's bootstrap code; the page must not contain any inline <script>.
        assert "<script>" not in player.text
        assert f'<script src="/play/{folder_name}/inline-0.js"></script>' in player.text
        # External scripts shipped by the shell are kept as-is.
        assert 'src="index.js"' in player.text
        assert '<base href="/easyrpg/">' in player.text
        csp = player.headers["content-security-policy"]
        # 'wasm-unsafe-eval' is required for WebAssembly.instantiate and
        # 'unsafe-eval' for the embind Function() glue under the vendored
        # EasyRPG build; both apply only to the play page.
        assert "'wasm-unsafe-eval'" in csp
        assert "'unsafe-eval'" in csp
        assert "static.cloudflareinsights.com" in csp

        boot = client.get(f"/play/{folder_name}/inline-0.js")
        assert boot.status_code == 200
        assert boot.headers["content-type"].startswith("text/javascript")
        # The game name is injected into the bootstrap code, not left as the
        # shell's placeholder.
        assert f'game: "{folder_name}"' in boot.text
        assert "game: undefined" not in boot.text


def test_online_version_selection_replaces_build_and_edit_can_disable(
    monkeypatch, tmp_path
):
    import uuid

    import app.routers.admin as admin_router
    from app.config import settings
    from app.models import ChangelogEntry, FangameVersion, OnlinePlayBuild, SessionLocal
    from app.services.online_play_service import sanitize_online_game_name

    archive_root = tmp_path / "archive"
    play_root = tmp_path / "player"
    monkeypatch.setattr(settings, "archive_root_dir", archive_root)
    monkeypatch.setattr(settings, "online_play_root_dir", play_root)
    deploy_calls = []

    def fake_deploy(archive_path, game_name, root_dir):
        folder = sanitize_online_game_name(game_name)
        game_dir = Path(root_dir) / "games" / folder
        game_dir.mkdir(parents=True, exist_ok=True)
        (game_dir / "RPG_RT.ldb").write_text("database")
        (game_dir / "RPG_RT.lmt").write_text("map tree")
        (game_dir / "index.json").write_text("{}")
        deploy_calls.append((archive_path, folder))
        return folder

    monkeypatch.setattr(admin_router, "deploy_online_game", fake_deploy)
    game_title = f"Online Selection {uuid.uuid4().hex}"

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "test-admin-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303
        created_game = client.post(
            "/admin/games",
            data={"title": game_title, "status": "MISSING", "csrf_token": csrf},
            follow_redirects=False,
        )
        game_id = int(created_game.headers["location"].split("/")[3])

        version_ids = []
        for version_text in ("0.1", "0.2"):
            created_version = client.post(
                f"/admin/games/{game_id}/versions",
                data={
                    "version": version_text,
                    "language": "English",
                    "status_value": "ARCHIVED",
                    "use_for_online_play": "true",
                    "csrf_token": csrf,
                },
                files={"file": ("game.zip", b"archive data", "application/zip")},
                follow_redirects=False,
            )
            assert created_version.status_code == 303
            with SessionLocal() as db:
                version = (
                    db.query(FangameVersion)
                    .filter_by(fangame_id=game_id, version=version_text)
                    .one()
                )
                version_ids.append(version.id)

        with SessionLocal() as db:
            versions = (
                db.query(FangameVersion)
                .filter_by(fangame_id=game_id)
                .order_by(FangameVersion.id)
                .all()
            )
            assert [version.use_for_online_play for version in versions] == [
                False,
                True,
            ]
            build = db.query(OnlinePlayBuild).filter_by(fangame_id=game_id).one()
            assert build.version_id == version_ids[1]
            assert build.version_label == "0.2"
            assert build.language == "English"
            version_changes = (
                db.query(ChangelogEntry)
                .filter_by(version_id=version_ids[1])
                .all()
            )
            assert len(version_changes) == 1
            assert version_changes[0].summary == "Also updated online-play build."
        changelog = client.get("/changelog").text
        recent_changes = client.get("/").text
        assert "Also made available for online play." in changelog
        assert "Also updated the online-play build." in changelog
        assert "Also made available for online play." in recent_changes
        assert "Also updated the online-play build." in recent_changes
        assert "Added version" not in changelog
        assert "Changes:" not in changelog

        reordered = client.post(
            f"/admin/games/{game_id}/versions/reorder",
            data={
                "version_ids": f"{version_ids[1]},{version_ids[0]}",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert reordered.status_code == 303
        with SessionLocal() as db:
            ordered_versions = (
                db.query(FangameVersion)
                .filter_by(fangame_id=game_id)
                .order_by(FangameVersion.display_order)
                .all()
            )
            assert [version.id for version in ordered_versions] == [
                version_ids[1],
                version_ids[0],
            ]
        detail = client.get(f"/games/{game_id}").text
        assert detail.index("0.2") < detail.index("0.1")
        versions_page = client.get(f"/admin/games/{game_id}/versions").text
        assert '<th class="col-order" data-sort-default>Order</th>' in versions_page
        assert versions_page.index(
            '<td class="col-order" data-sort-value="0">'
        ) < versions_page.index(
            '<td class="col-order" data-sort-value="1">'
        )
        # The drag-and-drop reorder UI replaced the old up/down buttons.
        assert 'id="edit-version-order"' in versions_page
        assert 'id="version-order-form"' in versions_page
        assert 'name="direction"' not in versions_page
        # A missing/stale version id set is rejected instead of reordered.
        stale_order = client.post(
            f"/admin/games/{game_id}/versions/reorder",
            data={"version_ids": f"{version_ids[0]}", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert stale_order.status_code == 400

        disabled = client.post(
            f"/admin/games/{game_id}/versions/{version_ids[1]}",
            data={
                "version": "0.2",
                "language": "English",
                "is_translation": "false",
                "status_value": "ARCHIVED",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert disabled.status_code == 303
        disabled_changelog = client.get("/changelog").text
        assert '<span class="badge play-online">Play Online</span>' in disabled_changelog
        assert "Removed from online play." in disabled_changelog
        assert not (
            play_root
            / "games"
            / sanitize_online_game_name(game_title)
        ).exists()
        with SessionLocal() as db:
            assert (
                db.query(FangameVersion)
                .filter_by(id=version_ids[1])
                .one()
                .use_for_online_play
                is False
            )
            assert db.query(OnlinePlayBuild).filter_by(fangame_id=game_id).count() == 0
        assert len(deploy_calls) == 2


def test_spreadsheet_groups_games_and_expands_versions():
    import uuid

    from app.models import Fangame, FangameStatus, FangameVersion, SessionLocal, VersionStatus

    title = f"Grouped Spreadsheet {uuid.uuid4().hex}"
    with TestClient(app) as client:
        with SessionLocal() as db:
            game = Fangame(title=title, status=FangameStatus.MIXED)
            db.add(game)
            db.flush()
            game.versions.extend(
                [
                    FangameVersion(
                        version="1.0",
                        language="English",
                        status=VersionStatus.ARCHIVED,
                        display_order=0,
                    ),
                    FangameVersion(
                        version="Unknown Version with a deliberately long name",
                        language="French",
                        is_translation=True,
                        status=VersionStatus.MISSING,
                        display_order=1,
                    ),
                ]
            )
            db.commit()
            game_id = game.id

        response = client.get("/spreadsheet", params={"q": title})
        assert response.status_code == 200
        assert response.text.count(f'href="/games/{game_id}"') == 1
        assert "data-toggle-versions" in response.text
        assert response.text.index("data-toggle-versions") < response.text.index(
            f'href="/games/{game_id}"'
        )
        assert response.text.index("data-toggle-versions") < response.text.index(
            '<td class="cell-title col-title">'
        )
        assert response.text.count('data-version-row hidden') == 2
        assert "1.0" in response.text
        assert "Unknown Version with a deliberately long name" in response.text
        assert '<span class="badge mixed">MIXED</span>' in response.text
        assert "spreadsheet-versions-table" not in response.text
        assert response.text.index('class="game-row') < response.text.index(
            'class="version-row'
        )

        version_search = client.get(
            "/spreadsheet",
            params={"q": "Unknown Version with a deliberately long name"},
        )
        assert version_search.status_code == 200
        assert title in version_search.text
        assert version_search.text.count('data-version-row hidden') == 1
        assert ">1.0</td>" not in version_search.text


def test_data_browser_permission_and_safe_file_operations(monkeypatch, tmp_path):
    import uuid

    import app.services.data_browser as data_browser
    from app.auth import hash_password
    from app.models import PERM_ACCESS_ARCHIVE_DATA, SessionLocal, User

    data_root = tmp_path / "data"
    data_root.mkdir()
    (data_root / "archive").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside")
    (data_root / "outside-link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(data_browser, "DATA_ROOT", data_root)

    suffix = uuid.uuid4().hex
    denied_username = f"denied-{suffix}"
    allowed_username = f"data-{suffix}"
    with TestClient(app) as denied_client:
        with SessionLocal() as db:
            db.add(
                User(
                    username=denied_username,
                    email=f"{denied_username}@example.test",
                    password_hash=hash_password("test-password"),
                    permissions=0,
                )
            )
            db.commit()
        csrf = _get_csrf(denied_client)
        login = denied_client.post(
            "/login",
            data={
                "username": denied_username,
                "password": "test-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303
        assert denied_client.get("/admin/data").status_code == 403
        assert denied_client.get("/admin/dashboard").status_code == 403

    with TestClient(app) as client:
        with SessionLocal() as db:
            db.add(
                User(
                    username=allowed_username,
                    email=f"{allowed_username}@example.test",
                    password_hash=hash_password("test-password"),
                    permissions=PERM_ACCESS_ARCHIVE_DATA,
                )
            )
            db.commit()

        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": allowed_username,
                "password": "test-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303

        dashboard = client.get("/admin/dashboard")
        assert dashboard.status_code == 200
        assert "/admin/data" in dashboard.text
        assert "/admin/games" not in dashboard.text

        listing = client.get("/admin/data")
        assert listing.status_code == 200
        assert "archive" in listing.text
        assert "outside-link" not in listing.text
        assert client.get("/admin/data", params={"path": "../outside"}).status_code == 400
        assert client.get("/admin/data", params={"path": "outside-link"}).status_code == 400

        created = client.post(
            "/admin/data/folders",
            data={"name": "new folder", "path": "", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert created.status_code == 303
        nested_listing = client.get("/admin/data", params={"path": "new folder"})
        assert nested_listing.status_code == 200

        uploaded = client.post(
            "/admin/data/files",
            data={"path": "new folder", "csrf_token": csrf},
            files={"file": ("sample.txt", b"sample contents", "text/plain")},
            follow_redirects=False,
        )
        assert uploaded.status_code == 303
        uploaded_path = data_root / "new folder" / "sample.txt"
        assert uploaded_path.read_bytes() == b"sample contents"

        duplicate = client.post(
            "/admin/data/files",
            data={"path": "new folder", "csrf_token": csrf},
            files={"file": ("sample.txt", b"replacement", "text/plain")},
            follow_redirects=False,
        )
        assert duplicate.status_code == 303
        assert uploaded_path.read_bytes() == b"sample contents"
        duplicate_view = client.get(duplicate.headers["location"])
        assert duplicate_view.status_code == 200
        assert "already exists" in duplicate_view.text

        removed = client.post(
            "/admin/data/delete",
            data={
                "path": "new folder/sample.txt",
                "current_path": "new folder",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert removed.status_code == 303
        assert not uploaded_path.exists()

        nested_file = data_root / "new folder" / "nested.txt"
        nested_file.write_text("remove recursively")
        removed_folder = client.post(
            "/admin/data/delete",
            data={"path": "new folder", "current_path": "", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert removed_folder.status_code == 303
        assert not (data_root / "new folder").exists()
        assert not nested_file.exists()
        # db.sqlite inside the data directory stays protected: it is hidden
        # from listings, cannot be opened directly, and deletion is refused.
        fake_db = data_root / "db.sqlite"
        fake_db.write_bytes(b"SQLite format 3\x00fake database")
        listing = client.get("/admin/data")
        assert listing.status_code == 200
        assert "db.sqlite" not in listing.text
        assert client.get("/admin/data", params={"path": "db.sqlite"}).status_code == 400
        blocked = client.post(
            "/admin/data/delete",
            data={
                "path": "db.sqlite",
                "current_path": "",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert blocked.status_code == 303
        assert fake_db.is_file()
        blocked_view = client.get(blocked.headers["location"])
        assert blocked_view.status_code == 200
        assert "cannot be accessed" in blocked_view.text
        root_delete = client.post(
            "/admin/data/delete",
            data={"path": "", "current_path": "", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert root_delete.status_code == 303
        assert data_root.is_dir()


def test_submission_approval_can_build_online_version(monkeypatch, tmp_path):
    import uuid

    import app.routers.admin as admin_router
    from app.config import settings
    from app.models import (
        ChangelogEntry,
        Fangame,
        FangameVersion,
        OnlinePlayBuild,
        SessionLocal,
        Submission,
        SubmissionKind,
    )
    from app.services.online_play_service import sanitize_online_game_name

    archive_root = tmp_path / "archive"
    play_root = tmp_path / "player"
    uploads_root = tmp_path / "uploads"
    uploads_root.mkdir()
    monkeypatch.setattr(settings, "archive_root_dir", archive_root)
    monkeypatch.setattr(settings, "online_play_root_dir", play_root)

    def fake_deploy(_archive_path, title, _root_dir):
        folder_name = sanitize_online_game_name(title)
        (play_root / "games" / folder_name).mkdir(parents=True, exist_ok=True)
        return folder_name

    monkeypatch.setattr(admin_router, "deploy_online_game", fake_deploy)
    game_title = f"Reviewed Online Game {uuid.uuid4().hex}"
    submission_path = uploads_root / "reviewed.zip"
    submission_path.write_bytes(b"uploaded archive")

    with TestClient(app) as client:
        with SessionLocal() as db:
            game = Fangame(title=game_title, author="Review Author")
            db.add(game)
            db.flush()
            submission = Submission(
                kind=SubmissionKind.NEW_VERSION,
                title=game_title,
                version="1.0",
                language="English",
                file_path=str(submission_path),
            )
            db.add(submission)
            db.commit()
            game_id = game.id
            submission_id = submission.id

        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "test-admin-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303
        review_form = client.get(f"/admin/submissions/{submission_id}/review")
        assert 'name="use_for_online_play"' in review_form.text

        approval = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "fangame_id": str(game_id),
                "version": "1.0",
                "language": "English",
                "is_translation": "false",
                "use_for_online_play": "true",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert approval.status_code == 303

        with SessionLocal() as db:
            version = (
                db.query(FangameVersion)
                .filter_by(fangame_id=game_id, version="1.0")
                .one()
            )
            build = db.query(OnlinePlayBuild).filter_by(fangame_id=game_id).one()
            assert version.use_for_online_play is True
            assert build.version_id == version.id
            assert build.version_label == "1.0"
            assert build.language == "English"
            changes = (
                db.query(ChangelogEntry)
                .filter_by(version_id=version.id)
                .all()
            )
            assert len(changes) == 1
            assert "Also made available for online play." in changes[0].summary


def test_login_form():
    with TestClient(app) as client:
        response = client.get("/login")
        assert response.status_code == 200


def test_login_requires_csrf_and_rejects_external_redirects():
    from uuid import uuid4

    from app.auth import hash_password
    from app.models import SessionLocal, User

    suffix = uuid4().hex
    username = f"redirect-{suffix}"
    with SessionLocal() as db:
        db.add(
            User(
                username=username,
                email=f"{username}@example.com",
                password_hash=hash_password("test-password"),
                is_active=True,
                permissions=0,
            )
        )
        db.commit()

    with TestClient(app) as client:
        csrfless_response = client.post(
            "/login",
            data={"username": username, "password": "test-password"},
            follow_redirects=False,
        )
        assert csrfless_response.status_code == 403

        csrf = _get_csrf(client)
        for unsafe_next_url in (
            "https://attacker.example/",
            "//attacker.example/",
            r"/\attacker.example/",
        ):
            external_redirect = client.post(
                "/login",
                data={
                    "username": username,
                    "password": "test-password",
                    "next_url": unsafe_next_url,
                    "csrf_token": csrf,
                },
                follow_redirects=False,
            )
            assert external_redirect.status_code == 303
            assert external_redirect.headers["location"] == "/"

        local_redirect = client.post(
            "/login",
            data={
                "username": username,
                "password": "test-password",
                "next_url": "/archive",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert local_redirect.status_code == 303
        assert local_redirect.headers["location"] == "/archive"


def test_forgot_password_does_not_disclose_reset_url_when_email_fails(monkeypatch):
    from uuid import uuid4

    from app.auth import hash_password
    from app.models import SessionLocal, User

    suffix = uuid4().hex
    email = f"reset-{suffix}@example.com"
    with SessionLocal() as db:
        db.add(
            User(
                username=f"reset-{suffix}",
                email=email,
                password_hash=hash_password("old-password"),
                is_active=True,
                permissions=0,
            )
        )
        db.commit()

    sent_urls: list[str] = []

    def failed_email_delivery(_email, _username, reset_url):
        sent_urls.append(reset_url)
        return False, f"SMTP unavailable: {reset_url}"

    monkeypatch.setattr(
        "app.routers.auth.send_password_reset_email",
        failed_email_delivery,
    )

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        existing_account_response = client.post(
            "/forgot-password",
            data={"email": email, "csrf_token": csrf},
        )
        unknown_account_response = client.post(
            "/forgot-password",
            data={"email": f"missing-{suffix}@example.com", "csrf_token": csrf},
        )

    assert existing_account_response.status_code == 200
    assert "If the email exists, a reset link has been sent." in existing_account_response.text
    assert sent_urls
    assert sent_urls[0] not in existing_account_response.text
    assert existing_account_response.text == unknown_account_response.text
    with SessionLocal() as db:
        user = db.query(User).filter_by(email=email).one()
        assert user.reset_token_hash is None


def test_password_reset_link_accepts_database_datetime():
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.auth import create_password_reset_token_for_user, hash_password
    from app.models import SessionLocal, User

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        with SessionLocal() as db:
            suffix = uuid4().hex
            user = User(
                username=f"reset-{suffix}",
                email=f"reset-{suffix}@example.com",
                password_hash=hash_password("old-password"),
                is_active=True,
                permissions=0,
            )
            db.add(user)
            db.flush()
            token = create_password_reset_token_for_user(user)
            db.commit()

        response = client.get("/reset-password", params={"token": token})

        assert response.status_code == 200
        assert "Reset Password" in response.text

        reset_response = client.post(
            "/reset-password",
            data={
                "token": token,
                "password": "new-password",
                "password_confirm": "new-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert reset_response.status_code == 303
        assert reset_response.headers["location"] == "/login"

        with SessionLocal() as db:
            user = db.query(User).filter_by(email=f"reset-{suffix}@example.com").one()
            expired_token = create_password_reset_token_for_user(user)
            user.reset_token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()

        expired_response = client.get(
            "/reset-password", params={"token": expired_token}
        )
        assert expired_response.status_code == 200
        assert "Invalid or expired reset token" in expired_response.text


def test_submission_form_has_upload_progress():
    with TestClient(app) as client:
        response = client.get("/submit")
        assert response.status_code == 200
        assert 'enctype="multipart/form-data"' in response.text
        assert 'class="upload-progress"' in response.text
        assert 'aria-label="File upload progress"' in response.text


def test_legacy_auth_login_redirect():
    with TestClient(app) as client:
        response = client.get("/auth/login", follow_redirects=False)
        assert response.status_code in (301, 307)


def test_admin_login_and_game_crud():
    with TestClient(app) as client:
        csrf = _get_csrf(client)
        r = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers.get("location") == "/admin/dashboard"

        # create game
        r = client.post(
            "/admin/games",
            data={
                "title": "Dream Diary",
                "author": "TestAuthor",
                "release_year": 2020,
                "status": "MISSING",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "/admin/games/" in r.headers.get("location", "")
        game_id = r.headers["location"].split("/")[3]

        version_form = client.get(f"/admin/games/{game_id}/versions/new")
        assert version_form.status_code == 200
        assert 'class="upload-progress"' in version_form.text

        # games list
        r = client.get("/admin/games")
        assert r.status_code == 200
        assert "Dream Diary" in r.text

        # spreadsheet
        r = client.get("/spreadsheet")
        assert r.status_code == 200
        assert "Dream Diary" in r.text


def test_chunked_upload_admin_version_and_public_submission(monkeypatch, tmp_path):
    from uuid import uuid4

    import app.routers.uploads as upload_router
    import app.services.chunked_uploads as chunked_uploads
    from app.config import settings
    from app.models import Fangame, FangameVersion, SessionLocal, Submission

    monkeypatch.setattr(chunked_uploads, "CHUNK_SIZE_BYTES", 4)
    monkeypatch.setattr(upload_router, "CHUNK_SIZE_BYTES", 4)
    monkeypatch.setattr(settings, "uploads_tmp_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")

    game_title = f"Chunked game {uuid4().hex}"
    submission_title = f"Chunked submission {uuid4().hex}"
    admin_file = b"admin chunked zip payload"
    direct_file = b"legacy single-request upload"
    submission_file = b"public chunked zip payload"

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "test-admin-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303

        create_game = client.post(
            "/admin/games",
            data={
                "title": game_title,
                "author": "TestAuthor",
                "status_value": "MISSING",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert create_game.status_code == 303
        game_id = int(create_game.headers["location"].split("/")[3])

        admin_upload = _stage_chunked_upload(client, csrf, admin_file)
        create_version = client.post(
            f"/admin/games/{game_id}/versions",
            data={
                "version": "1.0",
                "status_value": "MISSING",
                "chunked_upload_id": admin_upload["upload_id"],
                "chunked_upload_token": admin_upload["token"],
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert create_version.status_code == 303

        direct_version = client.post(
            f"/admin/games/{game_id}/versions",
            data={
                "version": "2.0",
                "status_value": "MISSING",
                "csrf_token": csrf,
            },
            files={"file": ("direct.zip", direct_file, "application/zip")},
            follow_redirects=False,
        )
        assert direct_version.status_code == 303

        submission_upload = _stage_chunked_upload(client, csrf, submission_file)
        submission_response = client.post(
            "/submit",
            data={
                "kind": "NEW_GAME",
                "title": submission_title,
                "chunked_upload_id": submission_upload["upload_id"],
                "chunked_upload_token": submission_upload["token"],
                "csrf_token": csrf,
            },
        )
        assert submission_response.status_code == 200
        assert "awaiting review" in submission_response.text

    with SessionLocal() as db:
        game = db.get(Fangame, game_id)
        assert game is not None
        version = (
            db.query(FangameVersion)
            .filter_by(fangame_id=game_id, version="1.0")
            .one()
        )
        assert (settings.archive_root_dir / version.file_path).read_bytes() == admin_file
        direct_version = (
            db.query(FangameVersion)
            .filter_by(fangame_id=game_id, version="2.0")
            .one()
        )
        assert (settings.archive_root_dir / direct_version.file_path).read_bytes() == direct_file

        submission = db.query(Submission).filter_by(title=submission_title).one()
        assert submission.file_path is not None
        assert Path(submission.file_path).read_bytes() == submission_file


def test_chunked_upload_cannot_be_completed_with_missing_chunks(monkeypatch, tmp_path):
    import app.routers.uploads as upload_router
    import app.services.chunked_uploads as chunked_uploads
    from app.config import settings

    monkeypatch.setattr(chunked_uploads, "CHUNK_SIZE_BYTES", 4)
    monkeypatch.setattr(upload_router, "CHUNK_SIZE_BYTES", 4)
    monkeypatch.setattr(settings, "uploads_tmp_dir", tmp_path / "uploads")

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        start = client.post(
            "/api/uploads",
            json={"filename": "archive.zip", "size": 8},
            headers={"X-CSRF-Token": csrf},
        )
        assert start.status_code == 200
        session = start.json()

        first_chunk = client.put(
            f"/api/uploads/{session['upload_id']}/chunks/0",
            content=b"part",
            headers={
                "X-CSRF-Token": csrf,
                "X-Upload-Token": session["token"],
            },
        )
        assert first_chunk.status_code == 204

        complete = client.post(
            f"/api/uploads/{session['upload_id']}/complete",
            headers={
                "X-CSRF-Token": csrf,
                "X-Upload-Token": session["token"],
            },
        )
        assert complete.status_code == 409


def test_engine_catalog_and_submission_engine_rules():
    from uuid import uuid4

    from app.models import Fangame, FangameVersion, GameEngine, SessionLocal, Submission

    engine_suffix = uuid4().hex
    catalog_engine = f"Catalog Engine {engine_suffix}"
    version_engine = f"Version Engine {engine_suffix}"
    contributor_engine = f"Contributor Engine {engine_suffix}"
    game_title = f"Catalog Game {engine_suffix}"
    submission_title = f"Submitted Game {engine_suffix}"

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "test-admin-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303

        create_game = client.post(
            "/admin/games",
            data={
                "title": game_title,
                "engine": catalog_engine,
                "status_value": "MISSING",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert create_game.status_code == 303
        catalog_game_id = int(create_game.headers["location"].split("/")[3])

        version_form = client.get(
            f"/admin/games/{catalog_game_id}/versions/new"
        )
        assert version_form.status_code == 200
        assert f'<option value="{catalog_engine}">' in version_form.text
        version_create = client.post(
            f"/admin/games/{catalog_game_id}/versions",
            data={
                "version": "1.0",
                "engine": version_engine,
                "language": "English",
                "is_translation": "false",
                "status_value": "MISSING",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert version_create.status_code == 303

        submit_form = client.get("/submit")
        assert f'<option value="{catalog_engine}">' in submit_form.text
        assert f'<option value="{version_engine}">' in submit_form.text
        submission_response = client.post(
            "/submit",
            data={
                "kind": "NEW_GAME",
                "title": submission_title,
                "engine": contributor_engine,
                "csrf_token": csrf,
            },
        )
        assert submission_response.status_code == 200
        assert "awaiting review" in submission_response.text

        with SessionLocal() as db:
            catalog_game = db.get(Fangame, catalog_game_id)
            assert catalog_game.engine == catalog_engine
            catalog_version = (
                db.query(FangameVersion)
                .filter(FangameVersion.fangame_id == catalog_game_id)
                .one()
            )
            assert catalog_version.engine == version_engine
            assert (
                db.query(GameEngine)
                .filter(GameEngine.name == version_engine)
                .one_or_none()
                is not None
            )
            submission = (
                db.query(Submission)
                .filter(Submission.title == submission_title)
                .one()
            )
            submission_id = submission.id
            assert submission.engine == contributor_engine
            assert (
                db.query(GameEngine)
                .filter(GameEngine.name == contributor_engine)
                .one_or_none()
                is None
            )

        review = client.get(f"/admin/submissions/{submission_id}/review")
        assert review.status_code == 200
        assert contributor_engine in review.text
        approval = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "engine": contributor_engine,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert approval.status_code == 303

    with SessionLocal() as db:
        game = db.query(Fangame).filter(Fangame.title == submission_title).one()
        assert game.engine == contributor_engine
        assert (
            db.query(GameEngine)
            .filter(GameEngine.name == contributor_engine)
            .one_or_none()
            is None
        )
        assert (
            db.query(GameEngine)
            .filter(GameEngine.name == catalog_engine)
            .one_or_none()
            is not None
        )


def test_new_version_submission_can_change_engine_without_rewriting_history():
    from uuid import uuid4

    from app.models import (
        Fangame,
        FangameVersion,
        SessionLocal,
        Submission,
        SubmissionKind,
        SubmissionStatus,
        VersionStatus,
    )

    game_title = f"Engine Change Game {uuid4().hex}"
    old_engine = "Legacy Engine"
    new_engine = f"New Engine {uuid4().hex}"
    with SessionLocal() as db:
        game = Fangame(title=game_title, engine=old_engine)
        db.add(game)
        db.flush()
        old_version = FangameVersion(
            fangame_id=game.id,
            version="1.0",
            engine=old_engine,
            status=VersionStatus.MISSING,
        )
        submission = Submission(
            kind=SubmissionKind.NEW_VERSION,
            title=game_title,
            version="2.0",
            language="English",
            engine=new_engine,
            status=SubmissionStatus.PENDING,
        )
        db.add_all([old_version, submission])
        db.commit()
        game_id = game.id
        old_version_id = old_version.id
        submission_id = submission.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "test-admin-password",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert login.status_code == 303
        approval = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "fangame_id": str(game_id),
                "version": "2.0",
                "language": "English",
                "engine": new_engine,
                "is_translation": "false",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert approval.status_code == 303

        game_page = client.get(f"/games/{game_id}")
        assert old_engine in game_page.text
        assert new_engine in game_page.text

    with SessionLocal() as db:
        game = db.get(Fangame, game_id)
        assert game.engine == old_engine
        versions = (
            db.query(FangameVersion)
            .filter(FangameVersion.fangame_id == game_id)
            .order_by(FangameVersion.id)
            .all()
        )
        assert len(versions) == 2
        assert versions[0].id == old_version_id
        assert [version.engine for version in versions] == [old_engine, new_engine]


def test_new_game_submission_can_be_merged_into_selected_game(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import settings
    from app.models import (
        Fangame,
        FangameStatus,
        SessionLocal,
        Submission,
        SubmissionKind,
        SubmissionStatus,
    )

    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    monkeypatch.setattr(settings, "uploads_tmp_dir", tmp_path / "uploads")
    settings.archive_root_dir.mkdir()
    settings.uploads_tmp_dir.mkdir()
    game_title = f"Merge Target {uuid4().hex}"
    upload_path = settings.uploads_tmp_dir / "submitted-version.zip"
    upload_path.write_bytes(b"submitted version data")

    with SessionLocal() as db:
        game = Fangame(title=game_title, status=FangameStatus.MISSING)
        db.add(game)
        db.flush()
        game_id = game.id
        submission = Submission(
            kind=SubmissionKind.NEW_GAME,
            title=game_title,
            version="2.0",
            language="English",
            file_path=str(upload_path),
            status=SubmissionStatus.PENDING,
        )
        db.add(submission)
        db.commit()
        submission_id = submission.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        review_form = client.get(f"/admin/submissions/{submission_id}/review")
        assert review_form.status_code == 200
        assert f"{game_title} (#{game_id})" in review_form.text

        response = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "fangame_search": f"{game_title} (#{game_id})",
                "version": "2.0",
                "language": "English",
                "is_translation": "false",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    with SessionLocal() as db:
        matching_games = db.query(Fangame).filter(Fangame.title == game_title).all()
        assert len(matching_games) == 1
        assert len(matching_games[0].versions) == 1
        merged_version = matching_games[0].versions[0]
        assert merged_version.version == "2.0"
        assert merged_version.file_path is not None
        assert (settings.archive_root_dir / merged_version.file_path).read_bytes() == b"submitted version data"


def test_new_version_without_target_creates_game_version_and_changelog(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import settings
    from app.models import (
        ChangelogEntry,
        Fangame,
        SessionLocal,
        Submission,
        SubmissionKind,
        SubmissionStatus,
    )

    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    monkeypatch.setattr(settings, "uploads_tmp_dir", tmp_path / "uploads")
    settings.archive_root_dir.mkdir()
    settings.uploads_tmp_dir.mkdir()
    game_title = f"Unlisted Version Game {uuid4().hex}"
    upload_path = settings.uploads_tmp_dir / "submitted-version.zip"
    upload_path.write_bytes(b"new game version data")

    with SessionLocal() as db:
        submission = Submission(
            kind=SubmissionKind.NEW_VERSION,
            title=game_title,
            version="1.0",
            language="English",
            file_path=str(upload_path),
            status=SubmissionStatus.PENDING,
        )
        db.add(submission)
        db.commit()
        submission_id = submission.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        response = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "version": "1.0",
                "language": "English",
                "is_translation": "false",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

        with SessionLocal() as db:
            games = db.query(Fangame).filter(Fangame.title == game_title).all()
            assert len(games) == 1
            assert len(games[0].versions) == 1
            version = games[0].versions[0]
            assert version.version == "1.0"
            assert version.file_path is not None
            assert (settings.archive_root_dir / version.file_path).read_bytes() == b"new game version data"
            change = (
                db.query(ChangelogEntry)
                .filter(ChangelogEntry.fangame_id == games[0].id)
                .one()
            )
            assert change.version_str == "1.0"
            assert change.staff_username == "admin"

        assert game_title in client.get("/spreadsheet").text
        assert game_title in client.get("/changelog").text


def test_submission_fulfills_existing_missing_version(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import settings
    from app.models import (
        ChangelogAction,
        ChangelogEntry,
        Fangame,
        FangameStatus,
        FangameVersion,
        SessionLocal,
        Submission,
        SubmissionKind,
        SubmissionStatus,
        VersionStatus,
    )
    from app.services.storage import build_canonical_directory

    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    monkeypatch.setattr(settings, "uploads_tmp_dir", tmp_path / "uploads")
    settings.archive_root_dir.mkdir()
    settings.uploads_tmp_dir.mkdir()
    game_title = f"Missing Version Game {uuid4().hex}"
    upload_path = settings.uploads_tmp_dir / "submitted-version.zip"
    upload_path.write_bytes(b"fulfilled version data")

    with SessionLocal() as db:
        game = Fangame(title=game_title, status=FangameStatus.MISSING)
        db.add(game)
        db.flush()
        missing_version = FangameVersion(
            fangame_id=game.id,
            version="1.0",
            language="Japanese",
            is_translation=False,
            status=VersionStatus.MISSING,
        )
        db.add(missing_version)
        db.flush()
        game_id = game.id
        version_id = missing_version.id
        submission = Submission(
            kind=SubmissionKind.NEW_VERSION,
            title=game_title,
            version="1.0",
            language="Japanese",
            file_path=str(upload_path),
            status=SubmissionStatus.PENDING,
        )
        db.add(submission)
        db.commit()
        submission_id = submission.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        response = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "fangame_id": str(game_id),
                "version": "1.0",
                "language": "Japanese",
                "is_translation": "false",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    with SessionLocal() as db:
        versions = (
            db.query(FangameVersion)
            .filter(FangameVersion.fangame_id == game_id)
            .all()
        )
        assert len(versions) == 1
        fulfilled_version = versions[0]
        assert fulfilled_version.id == version_id
        assert fulfilled_version.status == VersionStatus.ARCHIVED
        assert fulfilled_version.is_translation is False
        assert fulfilled_version.file_path is not None
        assert (
            settings.archive_root_dir / fulfilled_version.file_path
        ).parent == build_canonical_directory(
            game_title, "1.0", "Japanese", is_translation=False
        )
        assert (
            settings.archive_root_dir / fulfilled_version.file_path
        ).read_bytes() == b"fulfilled version data"
        assert db.get(Fangame, game_id).status == FangameStatus.ARCHIVED
        change = (
            db.query(ChangelogEntry)
            .filter(ChangelogEntry.version_id == version_id)
            .one()
        )
        assert change.action == ChangelogAction.FULFILLED
        assert change.version_id == version_id


def test_metadata_submission_without_a_matching_game_stays_pending():
    from uuid import uuid4

    from app.models import SessionLocal, Submission, SubmissionKind, SubmissionStatus

    title = f"Unknown Metadata Target {uuid4().hex}"
    with SessionLocal() as db:
        submission = Submission(
            kind=SubmissionKind.METADATA,
            title=title,
            status=SubmissionStatus.PENDING,
        )
        db.add(submission)
        db.commit()
        submission_id = submission.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303
        response = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={"action": "APPROVE", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert response.status_code == 400

    with SessionLocal() as db:
        assert db.get(Submission, submission_id).status == SubmissionStatus.PENDING


def test_metadata_submission_title_change_migrates_archived_files(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import settings
    from app.services.storage import build_canonical_directory
    from app.models import (
        Fangame,
        FangameStatus,
        FangameVersion,
        SessionLocal,
        Submission,
        SubmissionKind,
        SubmissionStatus,
        VersionStatus,
    )

    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    old_title = f"Old Game Title {uuid4().hex}"
    new_title = f"Corrected Game Title {uuid4().hex}"
    old_file = build_canonical_directory(old_title, "1.0", "English") / "game.zip"
    old_file.parent.mkdir(parents=True)
    old_file.write_bytes(b"existing archive file")

    with SessionLocal() as db:
        game = Fangame(title=old_title, status=FangameStatus.ARCHIVED)
        db.add(game)
        db.flush()
        version = FangameVersion(
            fangame_id=game.id,
            version="1.0",
            language="English",
            file_path=old_file.relative_to(settings.archive_root_dir).as_posix(),
            file_size=old_file.stat().st_size,
            status=VersionStatus.ARCHIVED,
        )
        submission = Submission(
            kind=SubmissionKind.METADATA,
            title=new_title,
            status=SubmissionStatus.PENDING,
        )
        db.add_all([version, submission])
        db.commit()
        game_id = game.id
        submission_id = submission.id
        version_id = version.id

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303
        response = client.post(
            f"/admin/submissions/{submission_id}/review",
            data={
                "action": "APPROVE",
                "fangame_id": str(game_id),
                "fangame_search": old_title,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    with SessionLocal() as db:
        game = db.get(Fangame, game_id)
        version = db.get(FangameVersion, version_id)
        assert game.title == new_title
        assert version.file_path is not None
        new_file = settings.archive_root_dir / version.file_path
        assert new_file.exists()
        assert new_file.read_bytes() == b"existing archive file"
        assert not old_file.exists(), (version.file_path, list(settings.archive_root_dir.rglob("*")))


def test_version_routes_reject_version_from_another_game():
    from uuid import uuid4

    from app.models import Fangame, FangameStatus, FangameVersion, SessionLocal, VersionStatus

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        with SessionLocal() as db:
            game_a = Fangame(title=f"Parent A {uuid4().hex}", status=FangameStatus.MISSING)
            game_b = Fangame(title=f"Parent B {uuid4().hex}", status=FangameStatus.MISSING)
            db.add_all([game_a, game_b])
            db.flush()
            version = FangameVersion(
                fangame_id=game_b.id,
                version="1.0",
                status=VersionStatus.MISSING,
            )
            db.add(version)
            db.commit()
            game_a_id = game_a.id
            version_id = version.id

        wrong_parent_url = f"/admin/games/{game_a_id}/versions/{version_id}"
        assert client.get(f"{wrong_parent_url}/edit").status_code == 404
        assert client.post(
            wrong_parent_url,
            data={
                "version": "2.0",
                "language": "",
                "is_translation": "false",
                "status_value": "MISSING",
                "csrf_token": csrf,
            },
        ).status_code == 404
        assert client.post(
            f"{wrong_parent_url}/delete",
            data={"csrf_token": csrf},
        ).status_code == 404

        with SessionLocal() as db:
            assert db.get(FangameVersion, version_id) is not None


def test_deleting_version_preserves_shared_archive_until_last_reference(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import settings
    from app.models import Fangame, FangameStatus, FangameVersion, SessionLocal, VersionStatus
    from app.services.storage import build_canonical_directory

    monkeypatch.setattr(settings, "archive_root_dir", tmp_path / "archive")
    title = f"Shared Archive Game {uuid4().hex}"
    archive_file = build_canonical_directory(title, "1.0", "English") / "game.zip"
    archive_file.parent.mkdir(parents=True)
    archive_file.write_bytes(b"shared archive data")

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        with SessionLocal() as db:
            games = [
                Fangame(title=title, status=FangameStatus.ARCHIVED),
                Fangame(title=title, status=FangameStatus.ARCHIVED),
            ]
            db.add_all(games)
            db.flush()
            versions = [
                FangameVersion(
                    fangame_id=game.id,
                    version="1.0",
                    language="English",
                    file_path=archive_file.relative_to(settings.archive_root_dir).as_posix(),
                    status=VersionStatus.ARCHIVED,
                )
                for game in games
            ]
            db.add_all(versions)
            db.commit()
            game_ids = [game.id for game in games]
            version_ids = [version.id for version in versions]

        deleted_first = client.post(
            f"/admin/games/{game_ids[0]}/versions/{version_ids[0]}/delete",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert deleted_first.status_code == 303
        assert archive_file.read_bytes() == b"shared archive data"

        deleted_last = client.post(
            f"/admin/games/{game_ids[1]}/delete",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert deleted_last.status_code == 303
        assert not archive_file.exists()


def test_user_management_rejects_duplicate_email_on_create_and_update():
    from uuid import uuid4

    from app.models import SessionLocal, User

    email = f"{uuid4().hex}@example.test"
    username_a = f"user_{uuid4().hex[:12]}"
    username_b = f"user_{uuid4().hex[:12]}"

    with TestClient(app, raise_server_exceptions=False) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        create_a = client.post(
            "/admin/users",
            data={
                "username": username_a,
                "email": email,
                "password": "password-a",
                "is_active": "true",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert create_a.status_code == 303
        with SessionLocal() as db:
            user_a = db.query(User).filter(User.username == username_a).one()
            user_a_id = user_a.id

        create_b = client.post(
            "/admin/users",
            data={
                "username": username_b,
                "email": email,
                "password": "password-b",
                "is_active": "true",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert create_b.status_code == 400

        with SessionLocal() as db:
            user_b = User(
                username=username_b,
                email=f"{uuid4().hex}@example.test",
                password_hash="already-hashed",
                is_active=True,
                permissions=0,
            )
            db.add(user_b)
            db.commit()
            user_b_id = user_b.id

        update_b = client.post(
            f"/admin/users/{user_b_id}",
            data={
                "username": username_b,
                "email": email,
                "password": "",
                "is_active": "true",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert update_b.status_code == 400
        with SessionLocal() as db:
            assert db.get(User, user_a_id).email == email
            assert db.get(User, user_b_id).email != email


def test_regenerate_torrent_returns_compact_message(monkeypatch):
    monkeypatch.setattr(
        "app.routers.admin.regenerate_master_torrent",
        lambda: (Path("archive.torrent"), "magnet:?xt=urn:btih:test"),
    )

    with TestClient(app) as client:
        csrf = _get_csrf(client)
        login = client.post(
            "/login",
            data={"username": "admin", "password": "test-admin-password", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert login.status_code == 303

        response = client.post(
            "/admin/regenerate-torrent",
            data={"csrf_token": csrf},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.text == (
            '<p class="torrent-status-message" role="status">Torrent regenerated.</p>'
        )


def test_spreadsheet_csv():
    with TestClient(app) as client:
        response = client.get("/spreadsheet.csv")
        assert response.status_code == 200
        assert "Alternative Titles" in response.text


def test_changelog_rss():
    with TestClient(app) as client:
        response = client.get("/changelog.rss")
        assert response.status_code == 200
        assert "<channel>" in response.text


def test_browse_root():
    with TestClient(app) as client:
        response = client.get("/browse")
        assert response.status_code == 200


def test_invalid_download_path():
    with TestClient(app) as client:
        response = client.get("/download/../etc/passwd")
        assert response.status_code in (404, 400)
