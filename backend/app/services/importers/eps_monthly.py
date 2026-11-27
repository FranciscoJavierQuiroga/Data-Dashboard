from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from app.services.importers.base import ParsedDataset
from app.services.importers.normalization import (
    clean_int,
    clean_number,
    clean_percentage,
    clean_text,
    find_column,
    fold,
    month_number,
    normalize_eps,
    normalize_header,
    normalize_indicator,
    normalize_program,
    parse_year,
)

REQUIRED_COLUMNS = {
    "eps": ("EPS",),
    "program": ("PROGRAMA",),
    "indicator": ("TIPO_INDICADOR", "TIPO INDICADOR", "INDICADOR"),
    "year": ("AÑO", "ANO", "YEAR"),
    "month": ("MES", "MONTH"),
    "value": ("VALOR_MES", "VALOR MES", "VALOR"),
}


def _read_sheet(path: Path) -> tuple[pd.DataFrame, str]:
    workbook = pd.ExcelFile(path)
    sheet = "Datos" if "Datos" in workbook.sheet_names else workbook.sheet_names[0]
    frame = pd.read_excel(path, sheet_name=sheet, header=None, dtype=object)
    return frame, sheet


def _header_index(frame: pd.DataFrame) -> int | None:
    for index in range(min(len(frame), 30)):
        headers = [normalize_header(value) for value in frame.iloc[index].tolist()]
        if "EPS" in headers and any("PROGRAMA" in header for header in headers):
            if any("MES" in header for header in headers):
                return index
    return None


def parse_eps_monthly(path: Path) -> ParsedDataset:
    parsed = ParsedDataset(dataset_type="eps_monthly")
    frame, sheet = _read_sheet(path)
    header_index = _header_index(frame)
    if header_index is None:
        parsed.add_error(
            "No se encontró la fila de encabezados. Use la plantilla mensual de EPS.",
            sheet=sheet,
        )
        return parsed

    columns = frame.iloc[header_index].tolist()
    mapping = {
        key: find_column(columns, *aliases)
        for key, aliases in REQUIRED_COLUMNS.items()
    }
    missing = [label for key, label in REQUIRED_COLUMNS.items() if mapping.get(key) is None]
    if missing:
        parsed.add_error(
            "Faltan columnas obligatorias: " + ", ".join(label[0] for label in missing),
            sheet=sheet,
        )
        return parsed

    optional = {
        "target": ("META_ANUAL", "META ANUAL"),
        "population": ("POBLACION_CORTE", "POBLACIÓN_CORTE", "POBLACION CORTE"),
        "numerator": ("NUMERADOR",),
        "denominator": ("DENOMINADOR",),
        "accumulated": ("ACUMULADO_ACTIVIDADES", "ACUMULADO ACTIVIDADES"),
        "pct": ("PCT_EJECUCION", "PCT EJECUCIÓN", "PCT EJECUCION"),
        "line_base": ("LINEA_BASE", "LÍNEA_BASE", "LINEA BASE"),
        "observations": ("OBSERVACIONES",),
    }
    optional_columns = {
        key: find_column(columns, *aliases) for key, aliases in optional.items()
    }
    positions = {header: index for index, header in enumerate(columns)}

    def cell(row: pd.Series, key: str, optional: bool = False) -> Any:
        column = optional_columns.get(key) if optional else mapping.get(key)
        if column is None:
            return None
        return row.iloc[positions[column]]

    def numeric(row: pd.Series, name: str) -> float | None:
        return clean_number(cell(row, name, optional=True))

    seen: set[tuple[str, str, str, int, int]] = set()
    periods: set[tuple[int, int]] = set()

    data_rows = frame.iloc[header_index + 1 :].iterrows()
    for offset, (_, row) in enumerate(data_rows, start=header_index + 2):
        if not any(clean_text(value) for value in row.tolist()):
            continue
        eps = normalize_eps(cell(row, "eps"))
        program_raw = clean_text(cell(row, "program"))
        indicator_raw = clean_text(cell(row, "indicator"))
        program = normalize_program(program_raw)
        indicator = normalize_indicator(indicator_raw)
        year = parse_year(cell(row, "year"))
        month = month_number(cell(row, "month"))
        value = clean_number(cell(row, "value"))

        if not eps:
            parsed.add_error("La fila no tiene EPS.", row=offset, sheet=sheet)
        if not program_raw:
            parsed.add_error("La fila no tiene programa.", row=offset, sheet=sheet)
        if not indicator_raw:
            parsed.add_error("La fila no tiene indicador.", row=offset, sheet=sheet)
        if year is None:
            parsed.add_error(
                "El año es obligatorio y debe estar entre 1900 y 2200.",
                row=offset,
                sheet=sheet,
            )
        if month is None:
            parsed.add_error(
                "El mes es obligatorio y debe ser un mes válido.",
                row=offset,
                sheet=sheet,
            )
        if value is None:
            parsed.add_error(
                "VALOR_MES es obligatorio y debe ser numérico.",
                row=offset,
                sheet=sheet,
            )

        if eps and program_raw and indicator_raw and year is not None and month is not None:
            key = (fold(eps), program, indicator, year, month)
            if key in seen:
                parsed.add_error(
                    f"Fila duplicada para {eps} / {program} / {indicator} / {year}-{month:02d}.",
                    row=offset,
                    sheet=sheet,
                )
            seen.add(key)
            periods.add((year, month))

        parsed.rows.append(
            {
                "eps": eps,
                "program": program,
                "indicator": indicator,
                "year": year,
                "month": month,
                "value": value,
                "target": numeric(row, "target"),
                "population": clean_int(cell(row, "population", optional=True)),
                "numerator": numeric(row, "numerator"),
                "denominator": numeric(row, "denominator"),
                "source_accumulated": numeric(row, "accumulated"),
                "source_pct_execution": clean_percentage(cell(row, "pct", optional=True)),
                "line_base": numeric(row, "line_base"),
                "observations": clean_text(cell(row, "observations", optional=True)),
                "source_sheet": sheet,
                "source_row": offset,
            }
        )

    if not parsed.rows:
        parsed.add_error("El archivo no contiene filas de datos.", sheet=sheet)
    if len(periods) > 1:
        parsed.add_error(
            "El archivo contiene más de un período. Suba un solo año y mes por archivo.",
            sheet=sheet,
        )

    period = next(iter(periods), (None, None))
    parsed.summary = {
        "row_count": len(parsed.rows),
        "eps": sorted({row["eps"] for row in parsed.rows if row.get("eps")}),
        "year": period[0],
        "month": period[1],
        "programs": sorted({row["program"] for row in parsed.rows if row.get("program")}),
        "indicators": sorted({row["indicator"] for row in parsed.rows if row.get("indicator")}),
        "period_count": len(periods),
    }
    return parsed
