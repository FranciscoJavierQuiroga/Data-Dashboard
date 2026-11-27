from __future__ import annotations

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Eps, Indicator, MonthlyRecord, Program
from app.services.importers.normalization import MONTHS

HEADERS = [
    "EPS",
    "PROGRAMA",
    "TIPO_INDICADOR",
    "AÑO",
    "MES",
    "VALOR_MES",
    "META_ANUAL",
    "POBLACION_CORTE",
    "NUMERADOR",
    "DENOMINADOR",
    "ACUMULADO_ACTIVIDADES",
    "PCT_EJECUCION",
    "LINEA_BASE",
    "OBSERVACIONES",
]


def _latest_record(
    db: Session, eps_id: int, program_id: int, indicator_id: int
) -> MonthlyRecord | None:
    return db.scalar(
        select(MonthlyRecord)
        .where(
            MonthlyRecord.eps_id == eps_id,
            MonthlyRecord.program_id == program_id,
            MonthlyRecord.indicator_id == indicator_id,
        )
        .order_by(MonthlyRecord.year.desc(), MonthlyRecord.month.desc())
        .limit(1)
    )


def build_eps_monthly_template(
    db: Session,
    eps: Eps,
    year: int,
    month: int,
) -> bytes:
    indicators = list(
        db.scalars(
            select(Indicator)
            .join(Program, Program.id == Indicator.program_id)
            .where(Indicator.active.is_(True), Program.active.is_(True))
            .order_by(Program.name, Indicator.name)
        ).all()
    )

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Datos"
    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for indicator in indicators:
        previous = _latest_record(db, eps.id, indicator.program_id, indicator.id)
        sheet.append(
            [
                eps.name,
                indicator.program.name,
                indicator.name,
                year,
                MONTHS[month - 1],
                None,
                previous.target if previous else None,
                previous.population if previous else None,
                None,
                None,
                None,
                None,
                previous.line_base if previous else None,
                None,
            ]
        )

    for index, width in enumerate([22, 18, 48, 8, 14, 14, 14, 18, 14, 14, 22, 16, 14, 34], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:N{max(1, len(indicators) + 1)}"

    catalog = workbook.create_sheet("Catalogos")
    catalog.append(["PROGRAMAS", "INDICADORES", "MESES"])
    programs = sorted({indicator.program.name for indicator in indicators})
    indicator_names = [indicator.name for indicator in indicators]
    for index in range(max(len(programs), len(indicator_names), len(MONTHS))):
        catalog.append(
            [
                programs[index] if index < len(programs) else None,
                indicator_names[index] if index < len(indicator_names) else None,
                MONTHS[index] if index < len(MONTHS) else None,
            ]
        )
    catalog.column_dimensions["A"].width = 22
    catalog.column_dimensions["B"].width = 52
    catalog.column_dimensions["C"].width = 14
    catalog.sheet_state = "hidden"

    if indicators:
        last_row = len(indicators) + 1
        program_validation = DataValidation(
            type="list",
            formula1=f"'Catalogos'!$A$2:$A${max(2, len(programs) + 1)}",
            allow_blank=False,
        )
        indicator_validation = DataValidation(
            type="list",
            formula1=f"'Catalogos'!$B$2:$B${max(2, len(indicator_names) + 1)}",
            allow_blank=False,
        )
        month_validation = DataValidation(
            type="list",
            formula1=f"'Catalogos'!$C$2:$C${len(MONTHS) + 1}",
            allow_blank=False,
        )
        value_validation = DataValidation(
            type="decimal",
            operator="greaterThanOrEqual",
            formula1="0",
            allow_blank=False,
        )
        sheet.add_data_validation(program_validation)
        sheet.add_data_validation(indicator_validation)
        sheet.add_data_validation(month_validation)
        sheet.add_data_validation(value_validation)
        program_validation.add(f"B2:B{last_row}")
        indicator_validation.add(f"C2:C{last_row}")
        month_validation.add(f"E2:E{last_row}")
        value_validation.add(f"F2:F{last_row}")

    instructions = workbook.create_sheet("Instrucciones")
    lines = [
        ("Reporte mensual de tamización - EPS", True),
        ("", False),
        (f"EPS: {eps.name}", False),
        (f"Período: {MONTHS[month - 1]} {year}", False),
        ("", False),
        ("1. Diligencie una sola fila por indicador y un solo período por archivo.", False),
        ("2. No cambie los nombres de EPS, programa ni indicador.", False),
        ("3. VALOR_MES es obligatorio y debe ser un número mayor o igual a cero.", False),
        ("4. Para indicadores de cobertura, META_ANUAL y POBLACION_CORTE son obligatorios.", False),
        ("5. ACUMULADO_ACTIVIDADES y PCT_EJECUCION son opcionales; el sistema los valida.", False),
        ("6. Guarde el archivo y súbalo en la plataforma para revisión.", False),
        (
            "7. La EPS no puede aprobar sus propios datos; "
            "un administrador o analista debe hacerlo.",
            False,
        ),
        ("", False),
        ("Los datos no se publican en el tablero hasta que la carga sea aprobada.", False),
    ]
    for text, bold in lines:
        instructions.append([text])
        if bold:
            instructions["A" + str(instructions.max_row)].font = Font(bold=True, size=14)
    instructions.column_dimensions["A"].width = 100

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
