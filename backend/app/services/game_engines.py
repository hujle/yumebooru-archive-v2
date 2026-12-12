from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import GameEngine


def list_game_engines(db: Session) -> list[str]:
    return db.execute(select(GameEngine.name).order_by(GameEngine.name)).scalars().all()


def add_game_engine(db: Session, name: str | None) -> str | None:
    normalized_name = (name or "").strip()
    if not normalized_name:
        return None

    # Case-insensitive lookup first.
    existing = db.execute(
        select(GameEngine).where(GameEngine.name.ilike(normalized_name))
    ).scalar_one_or_none()
    if existing:
        return existing.name

    db.add(GameEngine(name=normalized_name))
    try:
        db.flush()
    except IntegrityError:
        # Another concurrent request created the same engine; pick the winner.
        db.rollback()
        existing = db.execute(
            select(GameEngine).where(GameEngine.name.ilike(normalized_name))
        ).scalar_one_or_none()
        if existing:
            return existing.name
        raise
    return normalized_name
