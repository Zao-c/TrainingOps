"""Published courseware and private learner bookmarks."""
from sqlalchemy import ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class CoursewareRow(Base):
    __tablename__ = "learning_courseware"

    lesson_id: Mapped[str] = mapped_column(ForeignKey("lessons.lesson_id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(160), nullable=False)
    pages: Mapped[list] = mapped_column(JSON, nullable=False)
    materials: Mapped[list] = mapped_column(JSON, nullable=False)


class ReadingRow(Base):
    __tablename__ = "learning_reading"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    lesson_id: Mapped[str] = mapped_column(ForeignKey("learning_courseware.lesson_id"), primary_key=True)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    visited: Mapped[list] = mapped_column(JSON, nullable=False)
    notes: Mapped[dict] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)


class CoursewareDraftRow(Base):
    __tablename__ = "learning_courseware_drafts"

    lesson_id: Mapped[str] = mapped_column(ForeignKey("lessons.lesson_id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    published_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(160), nullable=False)
    pages: Mapped[list] = mapped_column(JSON, nullable=False)
    materials: Mapped[list] = mapped_column(JSON, nullable=False)
