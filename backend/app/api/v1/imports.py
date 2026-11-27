from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, EditorUser
from app.core.config import settings
from app.db.models import Eps, ImportBatch, User
from app.schemas.common import Page
from app.schemas.imports import ImportCommitResult, ImportRead, RejectRequest
from app.services.common import commit, get_or_404, log_audit, paginate
from app.services.eps_harness import validate_eps_submission
from app.services.eps_template import build_eps_monthly_template
from app.services.import_service import apply_dataset, rollback_import
from app.services.importers.normalization import fold, normalize_eps
from app.services.importers.pipeline import DATASET_TYPES, detect_dataset_type, parse_dataset

router = APIRouter(prefix="/imports", tags=["imports"])


def _safe_name(filename: str) -> str:
    base = Path(filename).name
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base) or "archivo.xlsx"


def _resolve_eps_for_actor(
    db: DbSession,
    actor: User,
    eps_id: int | None,
    required: bool,
) -> Eps | None:
    if actor.role == "eps_user":
        if actor.eps_id is None:
            raise HTTPException(status_code=403, detail="El usuario no tiene una EPS asignada")
        if eps_id is not None and eps_id != actor.eps_id:
            raise HTTPException(status_code=403, detail="No puede operar sobre otra EPS")
        return get_or_404(db, Eps, actor.eps_id, "EPS")
    if actor.role not in {"admin", "editor"}:
        raise HTTPException(status_code=403, detail="No tiene permisos para cargar datos")
    if eps_id is None:
        if required:
            raise HTTPException(status_code=422, detail="Seleccione la EPS")
        return None
    return get_or_404(db, Eps, eps_id, "EPS")


def _find_eps_by_name(db: DbSession, name: str) -> Eps | None:
    wanted = fold(normalize_eps(name))
    for eps in db.scalars(select(Eps).where(Eps.active.is_(True))).all():
        if fold(normalize_eps(eps.name)) == wanted:
            return eps
    return None


def _can_access_batch(actor: User, batch: ImportBatch) -> bool:
    if actor.role in {"admin", "editor"}:
        return True
    return actor.role == "eps_user" and batch.eps_id == actor.eps_id


def _set_batch_validation(batch: ImportBatch, parsed) -> None:
    batch.row_count = len(parsed.rows) + len(parsed.consolidado_rows)
    batch.error_count = len(parsed.errors)
    batch.warning_count = len(parsed.warnings)
    batch.summary = parsed.summary
    batch.errors = parsed.errors
    batch.warnings = parsed.warnings
    batch.preview = parsed.preview
    batch.quality_report = parsed.summary.get("quality", {})
    batch.period_year = parsed.summary.get("year")
    batch.period_month = parsed.summary.get("month")


def _prepare_batch(
    db: DbSession, path: Path, original_name: str, dataset_type: str, user_id: int
) -> ImportBatch:
    content = path.read_bytes()
    batch = ImportBatch(
        filename=str(path),
        original_name=original_name,
        sha256=hashlib.sha256(content).hexdigest(),
        dataset_type=dataset_type,
        status="uploaded",
        uploaded_by_id=user_id,
    )
    db.add(batch)
    db.flush()
    return batch


@router.get("", response_model=Page[ImportRead])
def list_imports(
    db: DbSession,
    actor: CurrentUser,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    dataset_type: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
) -> Page[ImportRead]:
    stmt = select(ImportBatch).order_by(ImportBatch.created_at.desc())
    if actor.role == "eps_user":
        if actor.eps_id is None:
            raise HTTPException(status_code=403, detail="El usuario no tiene una EPS asignada")
        stmt = stmt.where(ImportBatch.eps_id == actor.eps_id)
    elif actor.role not in {"admin", "editor"}:
        raise HTTPException(status_code=403, detail="No tiene permisos para ver importaciones")
    if dataset_type:
        stmt = stmt.where(ImportBatch.dataset_type == dataset_type)
    if status_filter:
        stmt = stmt.where(ImportBatch.status == status_filter)
    rows, total = paginate(db, stmt, page, page_size)
    return Page(
        items=[ImportRead.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/eps/template")
def download_eps_template(
    db: DbSession,
    actor: CurrentUser,
    year: int = Query(..., ge=1900, le=2200),
    month: int = Query(..., ge=1, le=12),
    eps_id: int | None = Query(default=None),
) -> Response:
    eps = _resolve_eps_for_actor(db, actor, eps_id, required=True)
    assert eps is not None
    content = build_eps_monthly_template(db, eps, year, month)
    filename = f"reporte_mensual_{_safe_name(eps.name)}_{year}_{month:02d}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/eps-monthly", response_model=ImportRead)
async def upload_eps_monthly(
    db: DbSession,
    actor: CurrentUser,
    file: UploadFile = File(...),
    eps_id: int | None = Form(default=None),
) -> ImportBatch:
    expected_eps = _resolve_eps_for_actor(db, actor, eps_id, required=False)
    original_name = file.filename or "reporte_mensual.xlsx"
    if not original_name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=422, detail="Solo se aceptan archivos .xlsx o .xlsm")

    content = await file.read()
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                "El archivo supera el máximo de "
                f"{settings.max_upload_bytes // (1024 * 1024)} MB"
            ),
        )

    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored = upload_dir / f"{uuid.uuid4().hex}_{_safe_name(original_name)}"
    stored.write_bytes(content)

    batch = _prepare_batch(db, stored, original_name, "eps_monthly", actor.id)
    batch.eps_id = expected_eps.id if expected_eps else None
    try:
        parsed = parse_dataset(stored, "eps_monthly", original_name)
    except Exception as exc:  # noqa: BLE001
        batch.status = "failed"
        batch.errors = [{"message": str(exc)}]
        batch.error_count = 1
        commit(db)
        raise HTTPException(
            status_code=422, detail=f"No fue posible leer el archivo: {exc}"
        ) from exc

    if expected_eps is None:
        names = {
            fold(normalize_eps(row.get("eps")))
            for row in parsed.rows
            if row.get("eps")
        }
        if len(names) == 1:
            expected_eps = _find_eps_by_name(db, next(iter(names)))
        if expected_eps is None:
            parsed.add_error(
                "No fue posible determinar la EPS del archivo. Seleccione una EPS o "
                "verifique la columna EPS."
            )
        else:
            batch.eps_id = expected_eps.id

    if expected_eps is not None:
        validate_eps_submission(db, parsed, expected_eps)

    _set_batch_validation(batch, parsed)
    batch.status = "needs_changes" if parsed.errors else "pending_review"
    log_audit(
        db,
        actor,
        "eps_upload",
        "import_batch",
        batch.id,
        after={
            "eps_id": batch.eps_id,
            "period_year": batch.period_year,
            "period_month": batch.period_month,
            "status": batch.status,
        },
    )
    commit(db)
    db.refresh(batch)
    return batch


@router.post("", response_model=ImportRead)
async def upload_import(
    db: DbSession,
    actor: EditorUser,
    file: UploadFile = File(...),
    dataset_type: str = Form("auto"),
    commit_import: bool = Form(False, alias="commit"),
) -> ImportBatch:
    if dataset_type != "auto" and dataset_type not in DATASET_TYPES:
        raise HTTPException(status_code=422, detail=f"dataset_type inválido: {dataset_type}")
    original_name = file.filename or "archivo.xlsx"
    if not original_name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=422, detail="Solo se aceptan archivos .xlsx o .xlsm")

    content = await file.read()
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                "El archivo supera el máximo de "
                f"{settings.max_upload_bytes // (1024 * 1024)} MB"
            ),
        )

    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored = upload_dir / f"{uuid.uuid4().hex}_{_safe_name(original_name)}"
    stored.write_bytes(content)

    resolved_type = dataset_type
    if resolved_type == "auto":
        try:
            resolved_type = detect_dataset_type(stored, original_name)
        except Exception as exc:  # noqa: BLE001
            stored.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if resolved_type == "eps_monthly":
        stored.unlink(missing_ok=True)
        raise HTTPException(
            status_code=422,
            detail="Use la carga mensual de EPS y el flujo de aprobación",
        )

    batch = _prepare_batch(db, stored, original_name, resolved_type, actor.id)
    try:
        parsed = parse_dataset(stored, resolved_type, original_name)
    except Exception as exc:  # noqa: BLE001
        batch.status = "failed"
        batch.errors = [{"message": str(exc)}]
        batch.error_count = 1
        commit(db)
        raise HTTPException(
            status_code=422, detail=f"No fue posible leer el archivo: {exc}"
        ) from exc

    batch.row_count = len(parsed.rows) + len(parsed.consolidado_rows)
    batch.error_count = len(parsed.errors)
    batch.warning_count = len(parsed.warnings)
    batch.summary = parsed.summary
    batch.errors = parsed.errors
    batch.warnings = parsed.warnings
    batch.preview = parsed.preview

    if not commit_import:
        batch.status = "previewed"
        commit(db)
        db.refresh(batch)
        return batch

    if parsed.errors:
        batch.status = "failed"
        commit(db)
        db.refresh(batch)
        raise HTTPException(
            status_code=422,
            detail={
                "message": "El archivo tiene errores de validación y no se importó",
                "batch_id": batch.id,
                "errors": parsed.errors,
            },
        )

    result = apply_dataset(db, parsed, batch)
    log_audit(
        db,
        actor,
        "import",
        "import_batch",
        batch.id,
        after={"inserted": result.inserted, "updated": result.updated},
    )
    commit(db)
    db.refresh(batch)
    return batch


@router.get("/{batch_id}", response_model=ImportRead)
def get_import(db: DbSession, batch_id: int, actor: CurrentUser) -> ImportBatch:
    batch = get_or_404(db, ImportBatch, batch_id, "Importación")
    if not _can_access_batch(actor, batch):
        raise HTTPException(status_code=404, detail="Importación no encontrada")
    return batch


@router.post("/{batch_id}/commit", response_model=ImportCommitResult)
def commit_import(db: DbSession, batch_id: int, actor: EditorUser) -> ImportCommitResult:
    batch = get_or_404(db, ImportBatch, batch_id, "Importación")
    if batch.dataset_type == "eps_monthly":
        raise HTTPException(
            status_code=409, detail="Use la aprobación de cargas mensuales de EPS"
        )
    if batch.status == "committed":
        raise HTTPException(status_code=409, detail="La importación ya fue confirmada")
    path = Path(batch.filename)
    if not path.exists():
        raise HTTPException(status_code=410, detail="El archivo original ya no está disponible")
    parsed = parse_dataset(path, batch.dataset_type, batch.original_name)
    if parsed.errors:
        batch.status = "failed"
        batch.errors = parsed.errors
        batch.error_count = len(parsed.errors)
        batch.warnings = parsed.warnings
        batch.warning_count = len(parsed.warnings)
        batch.summary = parsed.summary
        commit(db)
        raise HTTPException(
            status_code=422,
            detail={
                "message": "El archivo tiene errores de validación y no se importó",
                "batch_id": batch.id,
                "errors": parsed.errors,
            },
        )
    result = apply_dataset(db, parsed, batch)
    log_audit(
        db,
        actor,
        "import_commit",
        "import_batch",
        batch.id,
        after={"inserted": result.inserted, "updated": result.updated},
    )
    commit(db)
    db.refresh(batch)
    return ImportCommitResult(batch=ImportRead.model_validate(batch), **result.__dict__)


@router.post("/{batch_id}/approve", response_model=ImportCommitResult)
def approve_eps_import(
    db: DbSession, batch_id: int, actor: EditorUser
) -> ImportCommitResult:
    batch = get_or_404(db, ImportBatch, batch_id, "Importación")
    if batch.dataset_type != "eps_monthly":
        raise HTTPException(status_code=409, detail="La importación no es mensual de EPS")
    if batch.status != "pending_review":
        raise HTTPException(
            status_code=409,
            detail="Solo se pueden aprobar cargas pendientes de revisión",
        )
    if batch.eps_id is None:
        raise HTTPException(status_code=409, detail="La carga no tiene EPS asignada")
    eps = get_or_404(db, Eps, batch.eps_id, "EPS")
    path = Path(batch.filename)
    if not path.exists():
        raise HTTPException(status_code=410, detail="El archivo original ya no está disponible")

    parsed = parse_dataset(path, batch.dataset_type, batch.original_name)
    validate_eps_submission(db, parsed, eps)
    _set_batch_validation(batch, parsed)
    if parsed.errors:
        batch.status = "needs_changes"
        commit(db)
        raise HTTPException(
            status_code=422,
            detail={
                "message": "El archivo tiene errores de validación y no se importó",
                "batch_id": batch.id,
                "errors": parsed.errors,
            },
        )

    result = apply_dataset(db, parsed, batch)
    batch.reviewed_by_id = actor.id
    batch.reviewed_at = datetime.now(UTC)
    log_audit(
        db,
        actor,
        "eps_approve",
        "import_batch",
        batch.id,
        after={"inserted": result.inserted, "updated": result.updated},
    )
    commit(db)
    db.refresh(batch)
    return ImportCommitResult(batch=ImportRead.model_validate(batch), **result.__dict__)


@router.post("/{batch_id}/reject", response_model=ImportRead)
def reject_eps_import(
    db: DbSession, batch_id: int, payload: RejectRequest, actor: EditorUser
) -> ImportBatch:
    batch = get_or_404(db, ImportBatch, batch_id, "Importación")
    if batch.dataset_type != "eps_monthly":
        raise HTTPException(status_code=409, detail="La importación no es mensual de EPS")
    if batch.status not in {"pending_review", "needs_changes"}:
        raise HTTPException(status_code=409, detail="La carga no está pendiente de revisión")
    batch.status = "rejected"
    batch.reviewed_by_id = actor.id
    batch.reviewed_at = datetime.now(UTC)
    batch.review_notes = payload.notes.strip()
    log_audit(
        db,
        actor,
        "eps_reject",
        "import_batch",
        batch.id,
        after={"notes": batch.review_notes},
    )
    commit(db)
    db.refresh(batch)
    return batch


@router.post("/{batch_id}/rollback", response_model=ImportRead)
def rollback(db: DbSession, batch_id: int, actor: EditorUser) -> ImportBatch:
    batch = get_or_404(db, ImportBatch, batch_id, "Importación")
    try:
        reverted = rollback_import(db, batch)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log_audit(
        db,
        actor,
        "rollback",
        "import_batch",
        batch.id,
        before={"status": "committed"},
        after={"status": "rolled_back", "reverted": reverted},
    )
    commit(db)
    db.refresh(batch)
    return batch
