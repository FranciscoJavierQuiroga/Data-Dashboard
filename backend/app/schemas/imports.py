from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ImportSummary(BaseModel):
    dataset_type: str
    row_count: int
    error_count: int
    warning_count: int
    summary: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    preview: list[dict[str, Any]] = []


class ImportRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    original_name: str
    sha256: str
    dataset_type: str
    status: str
    row_count: int
    error_count: int
    warning_count: int
    summary: dict[str, Any]
    errors: list[dict[str, Any]]
    warnings: list[str]
    preview: list[dict[str, Any]]
    uploaded_by_id: int | None
    eps_id: int | None = None
    eps_name: str | None = None
    period_year: int | None = None
    period_month: int | None = None
    reviewed_by_id: int | None = None
    reviewed_at: datetime | None = None
    review_notes: str | None = None
    quality_report: dict[str, Any] = {}
    created_at: datetime
    committed_at: datetime | None


class ImportCommitResult(BaseModel):
    batch: ImportRead
    inserted: int
    updated: int
    skipped: int


class RejectRequest(BaseModel):
    notes: str = ""
