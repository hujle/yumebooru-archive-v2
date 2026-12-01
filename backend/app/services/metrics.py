from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ArchiveMetric, Fangame
from app.services.filesystem import calculate_archive_total_size


def refresh_archive_metrics(db: Session) -> ArchiveMetric:
    """Recalculate and persist archive totals. Returns the metric row."""
    total_bytes, total_files, total_dirs, total_gb = calculate_archive_total_size()
    games = db.execute(select(Fangame)).unique().scalars().all()
    total_versions = sum(len(g.versions) for g in games)

    metric = db.get(ArchiveMetric, 1)
    if not metric:
        metric = ArchiveMetric(id=1)
        db.add(metric)

    metric.total_size_bytes = total_bytes
    metric.total_games = len(games)
    metric.total_versions = total_versions
    metric.last_updated_at = __import__("app.models", fromlist=["now_utc"]).now_utc()
    db.commit()
    return metric
