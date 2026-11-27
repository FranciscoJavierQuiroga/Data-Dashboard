from __future__ import annotations

from statistics import pstdev
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Eps, Indicator, MonthlyRecord, Program
from app.services.importers.base import ParsedDataset
from app.services.importers.normalization import fold, normalize_eps


def _prior_values(
    db: Session,
    eps_id: int,
    program_id: int,
    indicator_id: int,
    year: int,
    month: int,
) -> list[float]:
    return list(
        db.scalars(
            select(MonthlyRecord.value).where(
                MonthlyRecord.eps_id == eps_id,
                MonthlyRecord.program_id == program_id,
                MonthlyRecord.indicator_id == indicator_id,
                MonthlyRecord.year == year,
                MonthlyRecord.month < month,
            )
        ).all()
    )


def validate_eps_submission(
    db: Session,
    parsed: ParsedDataset,
    expected_eps: Eps,
) -> None:
    if not parsed.rows:
        parsed.add_error("El archivo no contiene filas para validar.")
        parsed.summary["quality"] = {
            "expected_indicators": 0,
            "received_indicators": 0,
            "missing_indicators": [],
            "completeness_pct": 0.0,
            "quality_score": 0,
        }
        return

    indicators = list(
        db.scalars(
            select(Indicator)
            .join(Program, Program.id == Indicator.program_id)
            .where(Indicator.active.is_(True), Program.active.is_(True))
            .order_by(Program.name, Indicator.name)
        ).all()
    )
    expected = {(indicator.program.name, indicator.name): indicator for indicator in indicators}
    expected_keys = set(expected)
    received: set[tuple[str, str]] = set()
    unknown: set[tuple[str, str]] = set()
    eps_name_key = fold(normalize_eps(expected_eps.name))
    mismatched_rows: set[int] = set()

    for row in parsed.rows:
        row_number = row.get("source_row")
        if fold(normalize_eps(row.get("eps"))) != eps_name_key:
            if row_number not in mismatched_rows:
                parsed.add_error(
                    f"La EPS del archivo ({row.get('eps')}) no coincide con la EPS autenticada "
                    f"({expected_eps.name}).",
                    row=row_number,
                )
                mismatched_rows.add(row_number)

        key = (row.get("program"), row.get("indicator"))
        if key in expected:
            received.add(key)
        else:
            unknown.add(key)
            parsed.add_error(
                f"El indicador {key[1]} del programa {key[0]} no está configurado en el catálogo.",
                row=row_number,
            )
            continue

        indicator = expected[key]
        value = row.get("value")
        target = row.get("target")
        population = row.get("population")
        numerator = row.get("numerator")
        denominator = row.get("denominator")

        if value is None:
            parsed.add_error("VALOR_MES es obligatorio.", row=row_number)
        elif value < 0:
            parsed.add_error("VALOR_MES no puede ser negativo.", row=row_number)
        if target is not None and target < 0:
            parsed.add_error("META_ANUAL no puede ser negativa.", row=row_number)
        if population is not None and population < 0:
            parsed.add_error("POBLACION_CORTE no puede ser negativa.", row=row_number)
        if numerator is not None and denominator is not None and numerator > denominator:
            parsed.add_error(
                "El numerador no puede ser mayor que el denominador.",
                row=row_number,
            )
        if indicator.kind == "cobertura":
            if target is None:
                parsed.add_error(
                    f"El indicador de cobertura {indicator.name} requiere META_ANUAL.",
                    row=row_number,
                )
            if population is None:
                parsed.add_error(
                    f"El indicador de cobertura {indicator.name} requiere POBLACION_CORTE.",
                    row=row_number,
                )

        year = row.get("year")
        month = row.get("month")
        if year is None or month is None or value is None:
            continue

        prior = _prior_values(
            db,
            expected_eps.id,
            indicator.program_id,
            indicator.id,
            year,
            month,
        )
        expected_accumulated = sum(prior) + value
        source_accumulated = row.get("source_accumulated")
        if source_accumulated is not None:
            tolerance = max(1.0, abs(expected_accumulated) * 0.01)
            if abs(source_accumulated - expected_accumulated) > tolerance:
                parsed.add_warning(
                    f"Fila {row_number}: el acumulado reportado ({source_accumulated:g}) "
                    f"no coincide con lo esperado ({expected_accumulated:g})."
                )

        source_pct = row.get("source_pct_execution")
        if source_pct is not None and target:
            expected_pct = expected_accumulated / target
            if abs(source_pct - expected_pct) > 0.02:
                parsed.add_warning(
                    f"Fila {row_number}: el porcentaje de ejecución reportado "
                    f"({source_pct:.2%}) no coincide con el calculado ({expected_pct:.2%})."
                )

        if len(prior) >= 3:
            average = sum(prior) / len(prior)
            deviation = pstdev(prior)
            if deviation > 0 and abs(value - average) > 3 * deviation:
                parsed.add_warning(
                    f"Fila {row_number}: el valor {value:g} está fuera del rango histórico "
                    f"esperado para {indicator.name}."
                )

    missing = sorted(expected_keys - received)
    for program, indicator in missing:
        parsed.add_error(f"Falta el indicador {indicator} del programa {program} para el período.")

    if unknown:
        parsed.add_warning(
            "Indicadores no configurados en el catálogo: "
            + ", ".join(f"{program} / {indicator}" for program, indicator in sorted(unknown))
        )

    expected_count = len(expected_keys)
    received_count = len(received)
    completeness = round((received_count / expected_count * 100) if expected_count else 0.0, 2)
    quality_score = max(
        0,
        min(100, round(completeness - len(parsed.errors) * 10 - len(parsed.warnings) * 2)),
    )
    quality: dict[str, Any] = {
        "expected_indicators": expected_count,
        "received_indicators": received_count,
        "missing_indicators": [f"{program} / {indicator}" for program, indicator in missing],
        "completeness_pct": completeness,
        "quality_score": quality_score,
    }
    parsed.summary.update(
        {
            "eps": expected_eps.name,
            "expected_indicators": expected_count,
            "received_indicators": received_count,
            "missing_indicators": quality["missing_indicators"],
            "completeness_pct": completeness,
            "quality_score": quality_score,
            "quality": quality,
        }
    )
