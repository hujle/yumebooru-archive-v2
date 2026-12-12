"""Minimal server-side pagination helpers for server-rendered pages."""

from __future__ import annotations

import math
from dataclasses import dataclass
from urllib.parse import urlencode

DEFAULT_PAGE_SIZE = 25


@dataclass(frozen=True)
class Pagination:
    page: int
    pages: int
    total: int
    per_page: int

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def window(self) -> list[int | None]:
        """Page numbers to render; None marks an ellipsis gap."""
        if self.pages <= 7:
            return list(range(1, self.pages + 1))
        valid = set(range(1, self.pages + 1))
        candidates = sorted(
            {1, self.pages, self.page - 1, self.page, self.page + 1} & valid
        )
        window: list[int | None] = [candidates[0]]
        for candidate in candidates[1:]:
            if candidate - window[-1] > 1:
                window.append(None)
            window.append(candidate)
        return window


def paginate(
    items: list, page: int = 1, per_page: int = DEFAULT_PAGE_SIZE
) -> tuple[list, Pagination]:
    """Slice items for the given 1-based page and build a Pagination object.

    Out-of-range pages are clamped to the valid range so links never 404.
    """
    total = len(items)
    pages = max(1, math.ceil(total / per_page))
    page = min(max(page, 1), pages)
    start = (page - 1) * per_page
    return items[start : start + per_page], Pagination(
        page=page, pages=pages, total=total, per_page=per_page
    )


def pagination_prefix(route: str, **params: object) -> str:
    """Build the query-string prefix that page links are appended to.

    Empty (None or "") params are skipped, so e.g.
    ``pagination_prefix("/spreadsheet", q="foo", missing_only="")`` returns
    ``"/spreadsheet?q=foo&"`` and page links add ``page=N`` to it.

    The result always ends with ``?`` or ``&`` so callers can safely append
    ``page=N`` without corrupting the last query parameter.
    """
    query = urlencode(
        {
            key: value
            for key, value in params.items()
            if value is not None and value != ""
        }
    )
    return f"{route}?{query}&" if query else f"{route}?"