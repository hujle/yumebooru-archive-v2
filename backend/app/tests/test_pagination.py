"""Regression tests for server-side pagination helpers and page search."""

import re
import uuid

from fastapi.testclient import TestClient

from app.main import app
from app.models import Fangame, SessionLocal, Submission, SubmissionKind, User
from app.pagination import paginate, pagination_prefix


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _purge(title_prefixes=(), submission_prefixes=(), usernames=()) -> None:
    """Remove test-seeded rows so paginated pages stay deterministic."""
    with SessionLocal() as db:
        for prefix in title_prefixes:
            db.query(Fangame).filter(
                Fangame.title.startswith(prefix)
            ).delete(synchronize_session=False)
        for prefix in submission_prefixes:
            db.query(Submission).filter(
                Submission.title.startswith(prefix)
            ).delete(synchronize_session=False)
        for username in usernames:
            db.query(User).filter(User.username == username).delete(
                synchronize_session=False
            )
        db.commit()


def _login(client) -> None:
    client.get("/login")
    cookie = client.cookies.get("csrf_token") or ""
    csrf = cookie.split(".", 1)[0]
    response = client.post(
        "/login",
        data={
            "username": "admin",
            "password": "test-admin-password",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_paginate_slices_and_clamps():
    items = list(range(10))
    page_rows, pager = paginate(items, 3, per_page=4)
    assert page_rows == [8, 9]
    assert pager.pages == 3
    assert pager.page == 3
    assert pager.has_prev and not pager.has_next
    # Out-of-range pages clamp instead of erroring.
    clamped, clamped_pager = paginate(items, 99, per_page=4)
    assert clamped == [8, 9]
    assert clamped_pager.page == 3


def test_pagination_prefix_ends_with_separator():
    assert pagination_prefix("/spreadsheet") == "/spreadsheet?"
    assert (
        pagination_prefix("/spreadsheet", q="foo", missing_only="")
        == "/spreadsheet?q=foo&"
    )
    assert pagination_prefix("/play", q="a b") == "/play?q=a+b&"
    # Appending page=N must never merge into the last parameter value.
    prefix = pagination_prefix("/spreadsheet", q="Game")
    assert prefix + "page=2" == "/spreadsheet?q=Game&page=2"


def test_spreadsheet_search_finds_games_beyond_first_page():
    suffix = _suffix()
    try:
        with TestClient(app) as client:
            with SessionLocal() as db:
                for index in range(60):
                    db.add(Fangame(title=f"Srch {suffix} {index:03d}"))
                db.commit()

            # A game that sorts far beyond page one is still findable by search.
            response = client.get("/spreadsheet", params={"q": f"Srch {suffix} 055"})
            assert response.status_code == 200
            assert f"Srch {suffix} 055" in response.text

            # Search results spanning multiple pages keep intact page links.
            response = client.get("/spreadsheet", params={"q": f"Srch {suffix}"})
            assert response.status_code == 200
            assert 'class="pagination"' in response.text
            corrupted = re.findall(r'href="[^"]*q=[^"&]*page=\d+"', response.text)
            assert corrupted == []
            # Links are HTML-escaped, so the separator appears as &amp;.
            assert f"q=Srch+{suffix}&amp;page=2" in response.text
    finally:
        _purge(title_prefixes=[f"Srch {suffix}"])


def test_pagination_jump_form_preserves_filters():
    suffix = _suffix()
    try:
        with TestClient(app) as client:
            with SessionLocal() as db:
                for index in range(30):
                    db.add(Fangame(title=f"Jump {suffix} {index:03d}"))
                db.commit()
            response = client.get("/spreadsheet", params={"q": f"Jump {suffix}"})
            assert response.status_code == 200
            assert 'class="pagination-jump"' in response.text
            assert 'name="page"' in response.text
            # The active search term is re-sent as a hidden input so jumping
            # keeps the filter applied.
            assert (
                f'<input type="hidden" name="q" value="Jump {suffix}">'
                in response.text
            )
    finally:
        _purge(title_prefixes=[f"Jump {suffix}"])


def test_admin_games_search_filters_list():
    suffix = _suffix()
    try:
        with TestClient(app) as client:
            _login(client)
            with SessionLocal() as db:
                db.add(Fangame(title=f"AdminFind {suffix} Alpha", author="Finder"))
                db.add(Fangame(title=f"AdminSkip {suffix} Beta"))
                db.commit()
            response = client.get("/admin/games", params={"q": f"AdminFind {suffix}"})
            assert response.status_code == 200
            assert f"AdminFind {suffix} Alpha" in response.text
            assert f"AdminSkip {suffix} Beta" not in response.text
            assert f'value="AdminFind {suffix}"' in response.text
    finally:
        _purge(title_prefixes=[f"AdminFind {suffix}", f"AdminSkip {suffix}"])


def test_admin_users_search_filters_list():
    from app.auth import hash_password

    suffix = _suffix()
    try:
        with TestClient(app) as client:
            _login(client)
            with SessionLocal() as db:
                db.add(
                    User(
                        username=f"seekme-{suffix}",
                        email=f"seek-{suffix}@example.test",
                        password_hash=hash_password("test-password"),
                        is_active=True,
                        permissions=0,
                    )
                )
                db.add(
                    User(
                        username=f"hideME-{suffix}",
                        email=f"hide-{suffix}@example.test",
                        password_hash=hash_password("test-password"),
                        is_active=True,
                        permissions=0,
                    )
                )
                db.commit()
            response = client.get("/admin/users", params={"q": f"seekme-{suffix}"})
            assert response.status_code == 200
            assert f"seekme-{suffix}" in response.text
            assert f"hideME-{suffix}" not in response.text
            # Email search also matches.
            response = client.get("/admin/users", params={"q": f"hide-{suffix}@"})
            assert f"hideME-{suffix}" in response.text
    finally:
        _purge(usernames=[f"seekme-{suffix}", f"hideME-{suffix}"])


def test_admin_submissions_search_filters_list():
    suffix = _suffix()
    try:
        with TestClient(app) as client:
            _login(client)
            with SessionLocal() as db:
                db.add(
                    Submission(
                        kind=SubmissionKind.NEW_GAME,
                        title=f"SubFind {suffix}",
                        version="1.0",
                        language="English",
                    )
                )
                db.add(
                    Submission(
                        kind=SubmissionKind.NEW_GAME,
                        title=f"SubSkip {suffix}",
                        version="2.0",
                        language="French",
                    )
                )
                db.commit()
            response = client.get(
                "/admin/submissions", params={"q": f"SubFind {suffix}"}
            )
            assert response.status_code == 200
            assert f"SubFind {suffix}" in response.text
            assert f"SubSkip {suffix}" not in response.text
    finally:
        _purge(submission_prefixes=[f"SubFind {suffix}", f"SubSkip {suffix}"])


def test_admin_versions_search_filters_list():
    from app.models import FangameVersion, VersionStatus

    suffix = _suffix()
    try:
        with TestClient(app) as client:
            _login(client)
            with SessionLocal() as db:
                game = Fangame(title=f"VerGame {suffix}")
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
                            version="2.0",
                            language="French",
                            status=VersionStatus.MISSING,
                            display_order=1,
                        ),
                    ]
                )
                db.commit()
                game_id = game.id
            response = client.get(
                f"/admin/games/{game_id}/versions", params={"q": "French"}
            )
            assert response.status_code == 200
            assert ">2.0<" in response.text
            assert ">1.0<" not in response.text
    finally:
        _purge(title_prefixes=[f"VerGame {suffix}"])
