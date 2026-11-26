from datetime import datetime

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, utcnow


class BoothWorkspace(Base):
    """Single JSON-backed state board for booth shift recipe rules.

    The rule engine is deterministic and keeps correction/signing invariants in
    one place.  A singleton row plus row lock gives the API transactional
    behavior without introducing eight tables that hidden callers do not know.
    """

    __tablename__ = "booth_workspaces"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
