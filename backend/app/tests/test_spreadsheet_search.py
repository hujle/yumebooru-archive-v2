"""Regression tests for the CSP-safe spreadsheet search.

The search must not use htmx ``js:`` expressions: those are evaluated with
Function(), which the strict script-src CSP blocks (Uncaught EvalError),
silently breaking search. Search state travels via a real form instead.
"""

from fastapi.testclient import TestClient

from app.main import app


def test_spreadsheet_search_uses_form_not_eval_expressions():
    with TestClient(app) as client:
        response = client.get("/spreadsheet")
        assert response.status_code == 200
        html = response.text
        # No eval-requiring htmx attributes anywhere on the page.
        assert "hx-vals='js:" not in html
        assert 'js:{"' not in html
        # Search is a GET form whose triggers stay declarative.
        assert '<form id="spreadsheet-filter"' in html
        assert 'action="/spreadsheet"' in html
        assert 'method="get"' in html
        assert 'hx-trigger="submit, keyup changed delay:250ms from:#search' in html
        # CSP must remain strict (no unsafe-eval).
        csp = response.headers.get("content-security-policy", "")
        assert "unsafe-eval" not in csp


def test_spreadsheet_htmx_fragment_filters_and_paginates():
    with TestClient(app) as client:
        response = client.get(
            "/spreadsheet",
            headers={"HX-Request": "true"},
            params={"q": "zzz-no-such-title"},
        )
        assert response.status_code == 200
        assert "No entries found." in response.text
        # Fragment responses contain the table, not the full page chrome.
        assert "<h1" not in response.text
