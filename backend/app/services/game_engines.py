from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import GameEngine


def list_game_engines(db: Session) -> list[str]:
    return db.execute(select(GameEngine.name).order_by(GameEngine.name)).scalars().all()


def add_game_engine(db: Session, name: str | None) -> str | None:
    normalized_name = (name or "").strip()
    if not normalized_name:
        return None

    existing_engines = db.execute(select(GameEngine)).scalars().all()
    for existing in existing_engines:
        if existing.name.casefold() == normalized_name.casefold():
            return existing.name

    db.add(GameEngine(name=normalized_name))
    return normalized_name
