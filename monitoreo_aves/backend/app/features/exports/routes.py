from __future__ import annotations

from collections import Counter, defaultdict
from copy import copy
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from math import ceil, log
import re
from statistics import mean

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.legend import Legend
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.drawing.line import LineProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.text import CharacterProperties, Paragraph, ParagraphProperties
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from ...core import database
from ...domain import models

try:
    from backend.analisisCientifico import (
        DETECCIONES_MINIMAS_SEMANA, ESTADOS_DECIDIDOS, ETIQUETAS_CONFIANZA, FILTRO_RUIDO,
        LIMITES_CONFIANZA, MIN_REVISIONES_ESPECIES, _wilson, nombre_cientifico as _scientific_name,
    )
except ModuleNotFoundError:
    from analisisCientifico import (
        DETECCIONES_MINIMAS_SEMANA, ESTADOS_DECIDIDOS, ETIQUETAS_CONFIANZA, FILTRO_RUIDO,
        LIMITES_CONFIANZA, MIN_REVISIONES_ESPECIES, _wilson, nombre_cientifico as _scientific_name,
    )


router = APIRouter(prefix="/exports", tags=["exports"])

REPORT_VERSION = "1.2"
EXCEL_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

COLOR_DARK = "1F3328"
COLOR_GREEN = "2F6F4E"
COLOR_GREEN_LIGHT = "DDEADF"
COLOR_EARTH = "B88A2B"
COLOR_EARTH_LIGHT = "F5ECD7"
COLOR_RED = "B5483A"
COLOR_RED_LIGHT = "F7DEDA"
COLOR_BLUE_LIGHT = "DCEAF4"
COLOR_GREY = "E7ECE8"
COLOR_WHITE = "FFFFFF"
COLOR_TEXT = "243129"
COLOR_MUTED = "65736A"
COLOR_LINE = "D9E0DA"
FONT_NAME = "Arial"  # existe en Windows, macOS y Numbers; Aptos y Calibri solo con Office

FORMAT_DATETIME = "dd/mm/yyyy hh:mm:ss"
FORMAT_DATE = "dd/mm/yyyy"
FORMAT_INTEGER = "#,##0"
FORMAT_PERCENT = "0.0%"

THIN_BORDER = Border(
    bottom=Side(style="thin", color=COLOR_LINE),
)
ILLEGAL_EXCEL_CHARACTERS = re.compile(r"[\x00-\x08\x0B-\x0C\x0E-\x1F]")

REVIEW_LABELS = {
    "unreviewed": "Sin revisar",
    "validated": "Validada",
    "corrected": "Corregida",
    "noise": "Ruido",
    "doubtful": "Dudosa",
    "discarded": "Descartada",
}

REVIEW_FILLS = {
    "Sin revisar": PatternFill("solid", fgColor=COLOR_GREY),
    "Validada": PatternFill("solid", fgColor=COLOR_GREEN_LIGHT),
    "Corregida": PatternFill("solid", fgColor=COLOR_BLUE_LIGHT),
    "Ruido": PatternFill("solid", fgColor=COLOR_EARTH_LIGHT),
    "Dudosa": PatternFill("solid", fgColor=COLOR_EARTH_LIGHT),
    "Descartada": PatternFill("solid", fgColor=COLOR_RED_LIGHT),
}


def _font(**options) -> Font:
    return Font(**{"name": FONT_NAME, "size": 10, "color": COLOR_TEXT, **options})


def _safe_text(value: object | None) -> str:
    """Limpia texto de usuario para que Excel no lo interprete como fórmula."""
    if value is None:
        return ""
    text = ILLEGAL_EXCEL_CHARACTERS.sub("", str(value))
    if text.startswith(("=", "+", "-", "@")):
        return f"'{text}"
    return text


def _event_location(item) -> str:
    deployment = getattr(item, "deployment", None)
    site = deployment.site if deployment is not None else None
    if site is not None and site.name:
        return site.name
    device = getattr(item, "device", None)
    return device.location if device and device.location else "Desconocida"


def _clean_species_name(value: str | None) -> str:
    if not value:
        return "Desconocido"
    parts = value.split("_", 1)
    clean = parts[1] if len(parts) == 2 else parts[0]
    return clean.replace("_", " ").strip() or "Desconocido"


def _review_status(detection: models.Detection) -> str:
    return detection.review.status if detection.review else "unreviewed"


def _effective_species(detection: models.Detection) -> str:
    status = _review_status(detection)
    if (
        status == "corrected"
        and detection.review
        and detection.review.corrected_species
    ):
        return _clean_species_name(detection.review.corrected_species)
    if status == "noise":
        return "Ruido ambiente"
    if status == "discarded":
        return "Registro descartado"
    return _clean_species_name(detection.species)


def _is_valid_bird_detection(detection: models.Detection) -> bool:
    if _review_status(detection) in {"noise", "doubtful", "discarded"}:
        return False

    return not re.search(FILTRO_RUIDO, _effective_species(detection), re.IGNORECASE)


def _excel_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _date_range(
    date_from: date | None,
    date_to: date | None,
) -> tuple[datetime | None, datetime | None]:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail="date_from no puede ser posterior a date_to",
        )

    start = datetime.combine(date_from, time.min) if date_from else None
    end = (
        datetime.combine(date_to + timedelta(days=1), time.min)
        if date_to
        else None
    )
    return start, end


def _apply_filters(
    query,
    model,
    start,
    end,
    device_id,
    site_id=None,
    deployment_id=None,
):
    if start is not None:
        query = query.filter(model.timestamp >= start)
    if end is not None:
        query = query.filter(model.timestamp < end)
    if device_id is not None:
        query = query.filter(model.device_id == device_id)
    if site_id is not None:
        query = query.filter(
            model.deployment.has(models.Deployment.site_id == site_id)
        )
    if deployment_id is not None:
        query = query.filter(model.deployment_id == deployment_id)
    # Mismo criterio que el analisis (analisisBiodiversidad.DETECCIONES_UNICAS): un evento heredado
    # guardado dos veces (con y sin ".wav") cuenta una sola vez; la base de datos no se modifica.
    claves = [model.deployment_id, model.timestamp, func.replace(model.filename, ".wav", "")]
    if model is models.Detection:
        claves.insert(2, model.species)
    return query.filter(model.id.in_(select(func.min(model.id)).group_by(*claves)))


def _style_title(
    worksheet,
    title: str,
    subtitle: str,
    last_column: int,
) -> None:
    """Cabecera de la hoja. Se llama con los anchos de columna ya fijados."""
    worksheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
    worksheet["A1"] = title
    worksheet["A1"].fill = PatternFill("solid", fgColor=COLOR_DARK)
    worksheet["A1"].font = _font(size=16, bold=True, color=COLOR_WHITE)
    worksheet["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    worksheet.row_dimensions[1].height = 36

    # El subtitulo ocupa un ancho legible (no las 29 columnas) y la fila crece con el texto.
    span, width = 1, worksheet.column_dimensions["A"].width
    while span < last_column and width < 110:
        span += 1
        width += worksheet.column_dimensions[get_column_letter(span)].width
    if span > 1:
        worksheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=span)
    worksheet["A2"] = _safe_text(subtitle)
    worksheet["A2"].font = _font(color=COLOR_MUTED)
    worksheet["A2"].alignment = Alignment(
        horizontal="left", vertical="center", wrap_text=True, indent=1
    )
    worksheet.row_dimensions[2].height = 12 + 13 * ceil(len(subtitle) / width)
    worksheet.row_dimensions[3].height = 8


def _style_header_row(worksheet, row: int, columns: int, first_column: int = 1) -> None:
    for column in range(first_column, first_column + columns):
        cell = worksheet.cell(row=row, column=column)
        cell.font = _font(bold=True, color=COLOR_WHITE)
        cell.fill = PatternFill("solid", fgColor=COLOR_GREEN)
        cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True, indent=1)
    worksheet.row_dimensions[row].height = 32


def _style_body(
    worksheet,
    first_row: int,
    last_row: int,
    columns: int,
    formats: dict[int, str] | None = None,
    first_column: int = 1,
) -> None:
    """Estilo de los datos: numeros a la derecha (tambien su cabecera) y texto a la izquierda."""
    formats = formats or {}
    for column in range(first_column, first_column + columns):
        # Copiar un estilo por columna es mucho mas rapido que asignarlo en miles de celdas.
        styles: dict[bool, object] = {}
        for row in range(first_row, last_row + 1):
            cell = worksheet.cell(row, column)
            numeric = isinstance(cell.value, (int, float))
            if numeric not in styles:
                cell.font = _font()
                cell.border = THIN_BORDER
                cell.alignment = Alignment(
                    horizontal="right" if numeric else "left", vertical="center", indent=1
                )
                if column in formats:
                    cell.number_format = formats[column]
                styles[numeric] = copy(cell._style)
            else:
                cell._style = copy(styles[numeric])
        if True in styles:
            worksheet.cell(first_row - 1, column).alignment = Alignment(
                horizontal="right", vertical="center", wrap_text=True, indent=1
            )


def _add_table(worksheet, name: str, header_row: int, last_row: int, columns: int) -> None:
    """Tabla de Excel (filtros y orden); el aspecto lo ponen los estilos de celda."""
    table = Table(
        displayName=name,
        ref=f"A{header_row}:{get_column_letter(columns)}{last_row}",
    )
    table.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=False)
    worksheet.add_table(table)


def _set_column_widths(
    worksheet,
    headers: list[str],
    rows: list[list[object]],
    requested_widths: dict[int, float] | None = None,
) -> None:
    requested_widths = requested_widths or {}
    for index, header in enumerate(headers, start=1):
        sample_values = [
            str(row[index - 1])
            for row in rows[:150]
            if index - 1 < len(row) and row[index - 1] is not None
        ]
        automatic = max([len(header), *(len(value) for value in sample_values)])
        width = requested_widths.get(index, min(max(automatic + 2, 10), 38))
        worksheet.column_dimensions[get_column_letter(index)].width = width


def _create_table_sheet(
    workbook: Workbook,
    name: str,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[object]],
    table_name: str,
    widths: dict[int, float] | None = None,
    formats: dict[int, str] | None = None,
):
    worksheet = workbook.create_sheet(name)
    _set_column_widths(worksheet, headers, rows, widths)
    _style_title(worksheet, title, subtitle, len(headers))

    header_row = 4
    for column, header in enumerate(headers, start=1):
        worksheet.cell(row=header_row, column=column, value=header)
    _style_header_row(worksheet, header_row, len(headers))

    for row in rows:
        worksheet.append(
            [_safe_text(value) if isinstance(value, str) else value for value in row]
        )

    if rows:
        last_row = header_row + len(rows)
        _style_body(worksheet, header_row + 1, last_row, len(headers), formats)
        _add_table(worksheet, table_name, header_row, last_row, len(headers))
    else:
        worksheet.merge_cells(
            start_row=header_row + 2,
            start_column=1,
            end_row=header_row + 2,
            end_column=min(4, len(headers)),
        )
        empty_cell = worksheet.cell(row=header_row + 2, column=1)
        empty_cell.value = "No hay datos para los filtros seleccionados."
        empty_cell.font = _font(italic=True, color=COLOR_MUTED)

    worksheet.freeze_panes = "A5"
    return worksheet


def _finish_chart(chart, title: str, category_title: str, value_title: str) -> None:
    """Aspecto comun de los graficos. Se llama con los datos ya cargados."""
    chart.title = title
    chart.title.overlay = False
    chart.title.tx.rich.p[0].pPr = ParagraphProperties(
        defRPr=CharacterProperties(sz=1200, b=True, solidFill=COLOR_DARK)
    )
    chart.width, chart.height = 17, 8.5
    chart.legend = None
    chart.x_axis.title = category_title
    chart.y_axis.title = value_title
    for axis in (chart.x_axis, chart.y_axis):
        axis.delete = False  # openpyxl 3.1 no lo escribe y Excel oculta los ejes
        axis.title.overlay = False
        axis.txPr = RichText(
            p=[Paragraph(
                pPr=ParagraphProperties(defRPr=CharacterProperties(sz=900, solidFill=COLOR_MUTED)),
                endParaRPr=CharacterProperties(sz=900),
            )]
        )
    chart.y_axis.majorGridlines.spPr = GraphicalProperties(
        ln=LineProperties(solidFill=COLOR_LINE)
    )
    for series in chart.series:
        if isinstance(chart, BarChart):
            series.graphicalProperties.solidFill = COLOR_GREEN
        else:
            series.graphicalProperties.line.solidFill = COLOR_GREEN
            series.graphicalProperties.line.width = 28000
            series.smooth = False


def _species_chart(species_sheet, species_count: int) -> BarChart:
    """Diez especies con mas detecciones, de mayor a menor."""
    last_row = 4 + min(species_count, 10)
    chart = BarChart()
    chart.type = "bar"
    chart.gapWidth = 45
    chart.add_data(
        Reference(species_sheet, min_col=3, min_row=4, max_row=last_row),
        titles_from_data=True,
    )
    chart.set_categories(Reference(species_sheet, min_col=1, min_row=5, max_row=last_row))
    _finish_chart(chart, "Especies más detectadas (n.º de detecciones)", "Especie", "Detecciones")
    chart.x_axis.scaling.orientation = "maxMin"
    chart.x_axis.title = chart.y_axis.title = None  # ya lo dice el titulo
    chart.y_axis.crosses = "max"  # al invertir el orden, mantiene la escala abajo
    chart.dataLabels = DataLabelList(
        showVal=True, showSerName=False, showCatName=False, showLegendKey=False, showPercent=False
    )
    return chart


def _activity_chart(activity_sheet) -> LineChart:
    chart = LineChart()
    chart.add_data(
        Reference(activity_sheet, min_col=3, min_row=4, max_row=28),
        titles_from_data=True,
    )
    chart.set_categories(Reference(activity_sheet, min_col=1, min_row=5, max_row=28))
    _finish_chart(chart, "Actividad por hora del día", "Hora", "Detecciones")
    return chart


def _confidence_bars(worksheet, cells: str) -> None:
    worksheet.conditional_formatting.add(
        cells,
        DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color="A9CDB5"),
    )


def _mean_attribute(
    items: list[models.AudioMetric],
    attribute: str,
) -> float | None:
    values = [
        float(value)
        for item in items
        if (value := getattr(item, attribute, None)) is not None
    ]
    return round(mean(values), 4) if values else None


def _biodiversity_indices(
    detections: list[models.Detection],
) -> tuple[int, int, float, float, float | None, str]:
    event_count = len(detections)
    counts = Counter(_effective_species(item) for item in detections)
    species_count = len(counts)

    if event_count == 0:
        return 0, 0, 0.0, 0.0, None, "SIN DATOS"

    proportions = [count / event_count for count in counts.values()]
    shannon = -sum(value * log(value) for value in proportions if value > 0)

    if event_count > 1:
        dominance = sum(count * (count - 1) for count in counts.values()) / (
            event_count * (event_count - 1)
        )
        simpson = 1 - dominance
    else:
        simpson = 0.0

    pielou = shannon / log(species_count) if species_count > 1 else None

    return (
        event_count,
        species_count,
        round(shannon, 3) + 0.0,  # evita mostrar -0,000 con una sola especie
        round(simpson, 3),
        round(pielou, 3) if pielou is not None else None,
        "DESCRIPTIVO",
    )


def _build_detection_sheet(
    workbook: Workbook,
    detections: list[models.Detection],
    audio_by_event: dict[tuple[int, str], models.AudioMetric],
    base_url: str,
):
    headers = [
        "ID",
        "Fecha y hora",
        "Fecha",
        "Hora",
        "Nodo",
        "Ubicación",
        "Especie BirdNET",
        "Especie efectiva",
        "Nombre científico",
        "Confianza",
        "Revisión",
        "Especie corregida",
        "Revisor",
        "Nota",
        "Inicio BirdNET (s)",
        "Fin BirdNET (s)",
        "Amplitud RMS",
        "Calidad de captura",
        "Archivo WAV",
        "Enlace WAV",
    ]
    rows: list[list[object]] = []

    for detection in detections:
        timestamp = _excel_datetime(detection.timestamp)
        review = detection.review
        metric = audio_by_event.get(
            (detection.deployment_id, detection.filename)
        )
        rows.append(
            [
                detection.id,
                timestamp,
                timestamp.date() if timestamp else None,
                timestamp.time() if timestamp else None,
                detection.device.name if detection.device else detection.device_id,
                _event_location(detection),
                _clean_species_name(detection.species),
                _effective_species(detection),
                _scientific_name(_effective_species(detection)),
                detection.confidence,
                REVIEW_LABELS.get(_review_status(detection), _review_status(detection)),
                (
                    _clean_species_name(review.corrected_species)
                    if review and review.corrected_species
                    else ""
                ),
                review.reviewer if review else "",
                review.note if review else "",
                detection.audio_start_seconds,
                detection.audio_end_seconds,
                detection.amplitude,
                metric.quality_status if metric else "Sin telemetría",
                detection.filename,
                "Abrir WAV" if detection.filename else "",
            ]
        )

    worksheet = _create_table_sheet(
        workbook,
        "Detecciones",
        "Detecciones registradas",
        (
            "La especie efectiva incorpora las correcciones humanas sin modificar "
            "la clasificación original de BirdNET."
        ),
        headers,
        rows,
        "TablaDetecciones",
        {
            1: 9,
            2: 20,
            3: 12,
            4: 11,
            5: 21,
            6: 22,
            7: 27,
            8: 27,
            9: 27,
            10: 12,
            11: 14,
            12: 27,
            13: 17,
            14: 36,
            15: 17,
            16: 17,
            17: 15,
            18: 19,
            19: 38,
            20: 15,
        },
        {
            2: FORMAT_DATETIME,
            3: FORMAT_DATE,
            4: "hh:mm:ss",
            10: FORMAT_PERCENT,
            15: "0.00",
            16: "0.00",
            17: "0.0000",
        },
    )

    if rows:
        last_row = 4 + len(rows)
        for row_number in range(5, last_row + 1):
            worksheet.cell(row_number, 9).font = _font(italic=True)

            review_cell = worksheet.cell(row_number, 11)
            review_cell.fill = REVIEW_FILLS.get(
                review_cell.value,
                PatternFill("solid", fgColor=COLOR_GREY),
            )

            quality_cell = worksheet.cell(row_number, 18)
            quality_status = str(quality_cell.value or "").casefold()
            quality_cell.fill = PatternFill(
                "solid",
                fgColor=(
                    COLOR_GREEN_LIGHT
                    if quality_status == "ok"
                    else COLOR_GREY
                    if quality_status in {"unknown", "sin telemetría"}
                    else COLOR_EARTH_LIGHT
                ),
            )

            detection = detections[row_number - 5]
            filename = detection.filename
            if filename:
                link_cell = worksheet.cell(row_number, 20)
                link_cell.hyperlink = (
                    f"{base_url}/detections/{detection.id}/audio"
                )
                link_cell.font = _font(color="0563C1", underline="single")

        _confidence_bars(worksheet, f"J5:J{last_row}")
    return worksheet


def _build_species_sheet(
    workbook: Workbook,
    valid_detections: list[models.Detection],
):
    grouped: dict[str, list[models.Detection]] = defaultdict(list)
    for detection in valid_detections:
        grouped[_effective_species(detection)].append(detection)

    rows = []
    for species, items in sorted(
        grouped.items(),
        key=lambda item: (-len(item[1]), item[0].casefold()),
    ):
        reviewed = sum(_review_status(item) != "unreviewed" for item in items)
        rows.append(
            [
                species,
                _scientific_name(species),
                len(items),
                mean(item.confidence for item in items),
                reviewed,
                len(items) - reviewed,
            ]
        )

    worksheet = _create_table_sheet(
        workbook,
        "Especies",
        "Resumen por especie",
        (
            "Incluye detecciones válidas; excluye ruido, registros dudosos y "
            "descartados por revisión humana."
        ),
        [
            "Especie efectiva",
            "Nombre científico",
            "Detecciones",
            "Confianza media",
            "Revisadas",
            "Pendientes",
        ],
        rows,
        "TablaEspecies",
        {1: 32, 2: 28, 3: 15, 4: 18, 5: 14, 6: 14},
        {3: FORMAT_INTEGER, 4: FORMAT_PERCENT},
    )

    if rows:
        last_row = 4 + len(rows)
        for row_number in range(5, last_row + 1):
            worksheet.cell(row_number, 2).font = _font(italic=True)
        _confidence_bars(worksheet, f"D5:D{last_row}")
        worksheet.add_chart(_species_chart(worksheet, len(rows)), "H4")

    return worksheet, rows


def _build_activity_sheet(
    workbook: Workbook,
    valid_detections: list[models.Detection],
):
    by_hour: dict[int, list[models.Detection]] = {
        hour: [] for hour in range(24)
    }
    for detection in valid_detections:
        by_hour[detection.timestamp.hour].append(detection)

    rows: list[list[object]] = []
    for hour in range(24):
        items = by_hour[hour]
        species = sorted({_effective_species(item) for item in items})
        rows.append(
            [
                f"{hour:02d}:00",
                f"{hour:02d}:00 - {hour:02d}:59",
                len(items),
                mean(item.confidence for item in items) if items else None,
                len(species),
                ", ".join(species),
            ]
        )

    worksheet = _create_table_sheet(
        workbook,
        "Actividad horaria",
        "Actividad acústica por hora",
        (
            "Distribución agregada por hora del día para el periodo incluido "
            "en el informe."
        ),
        [
            "Hora",
            "Tramo horario",
            "Detecciones",
            "Confianza media",
            "Especies activas",
            "Taxones identificados",
        ],
        rows,
        "TablaActividadHoraria",
        {1: 11, 2: 19, 3: 15, 4: 18, 5: 18, 6: 70},
        {4: FORMAT_PERCENT},
    )
    for row_number in range(5, 5 + len(rows)):
        species_cell = worksheet.cell(row_number, 6)
        species_cell.alignment = Alignment(
            horizontal="left", vertical="center", wrap_text=True, indent=1
        )
        worksheet.row_dimensions[row_number].height = max(
            16, 4 + 13 * ceil(len(species_cell.value or "") / 70)
        )
    worksheet.add_chart(_activity_chart(worksheet), "H4")
    return worksheet, rows


def _build_biodiversity_sheet(
    workbook: Workbook,
    valid_detections: list[models.Detection],
    audio_metrics: list[models.AudioMetric],
):
    detections_by_context: dict[
        tuple[int | None, int], list[models.Detection]
    ] = defaultdict(list)
    metrics_by_context: dict[
        tuple[int | None, int], list[models.AudioMetric]
    ] = defaultdict(list)
    context_labels: dict[tuple[int | None, int], tuple[str, str]] = {}

    for detection in valid_detections:
        device_id = int(detection.device_id)
        context = (
            detection.deployment.site_id if detection.deployment else None,
            device_id,
        )
        node_name = (
            detection.device.name
            if detection.device and detection.device.name
            else f"Nodo {device_id}"
        )
        location = _event_location(detection)
        context_labels[context] = (node_name, location)
        detections_by_context[context].append(detection)

    for metric in audio_metrics:
        if metric.acoustic_metrics_version != "maad-v2":
            continue
        device_id = int(metric.device_id)
        context = (
            metric.deployment.site_id if metric.deployment else None,
            device_id,
        )
        node_name = (
            metric.device.name
            if metric.device and metric.device.name
            else f"Nodo {device_id}"
        )
        location = _event_location(metric)
        context_labels[context] = (node_name, location)
        metrics_by_context[context].append(metric)

    contexts = sorted(
        set(detections_by_context) | set(metrics_by_context),
        key=lambda context: (
            context_labels[context][1].casefold(),
            context_labels[context][0].casefold(),
            context[1],
        ),
    )
    rows: list[list[object]] = []
    for context in contexts:
        node_name, location = context_labels[context]
        event_count, species_count, shannon, simpson, pielou, scope = (
            _biodiversity_indices(detections_by_context[context])
        )
        metrics = metrics_by_context[context]
        rows.append(
            [
                node_name,
                location,
                scope,
                event_count,
                species_count,
                shannon,
                simpson,
                pielou,
                _mean_attribute(metrics, "rms"),
                _mean_attribute(metrics, "aci"),
                _mean_attribute(metrics, "adi"),
                _mean_attribute(metrics, "aei"),
                _mean_attribute(metrics, "bio"),
                _mean_attribute(metrics, "ndsi"),
                _mean_attribute(metrics, "ht"),
                _mean_attribute(metrics, "hf"),
                _mean_attribute(metrics, "h"),
            ]
        )

    headers = [
        "Nodo",
        "Zona",
        "Alcance de interpretación",
        "Eventos de detección N",
        "Especies detectadas S",
        "Shannon H'",
        "Simpson 1-D",
        "Pielou J'",
        "RMS medio",
        "ACI medio",
        "ADI medio",
        "AEI medio",
        "BIO medio",
        "NDSI medio",
        "Entropía temporal Ht",
        "Entropía frecuencial Hf",
        "Entropía acústica H",
    ]
    worksheet = _create_table_sheet(
        workbook,
        "Índices ecológicos",
        "Índices descriptivos de detecciones y del paisaje sonoro",
        (
            "Shannon, Simpson y Pielou describen el reparto de eventos válidos, "
            "no la abundancia de individuos. Los descriptores acústicos son "
            "medias de las capturas de cada nodo y solo deben compararse con el "
            "mismo nodo, micrófono, configuración y esfuerzo de muestreo. Solo "
            "se agrega la serie corregida maad-v2; el histórico legacy no se mezcla."
        ),
        headers,
        rows,
        "TablaIndicesEcologicos",
        {
            1: 23,
            2: 25,
            3: 25,
            4: 24,
            5: 23,
            **{column: 14 for column in range(6, 18)},
        },
        {column: "0.000" for column in range(6, 18)},
    )

    return worksheet


def _small_table(
    worksheet,
    top: int,
    left: int,
    headers: list[str],
    rows: list[list[object]],
    formats: dict[int, str] | None = None,
) -> None:
    # Tabla auxiliar junto a la principal (bloque de indicadores o datos de un grafico).
    for offset, row in enumerate([headers, *rows]):
        for column, value in enumerate(row, start=left):
            worksheet.cell(
                top + offset, column, value=_safe_text(value) if isinstance(value, str) else value
            )
    _style_header_row(worksheet, top, len(headers), left)
    _style_body(worksheet, top + 1, top + len(rows), len(headers), formats, left)


def _build_diversity_sheet(
    workbook: Workbook,
    valid_detections: list[models.Detection],
) -> float | None:
    """Diversidad por semana, riqueza estimada (Chao1) y curva de acumulacion."""
    by_week: dict[date, list[models.Detection]] = defaultdict(list)
    by_day: dict[date, set[str]] = defaultdict(set)
    for detection in valid_detections:
        day = detection.timestamp.date()
        by_week[day - timedelta(days=day.weekday())].append(detection)
        by_day[day].add(_effective_species(detection))

    rows: list[list[object]] = []
    for week in sorted(by_week):
        events, species, shannon, simpson, pielou, _ = _biodiversity_indices(by_week[week])
        rows.append([
            week, events, species, shannon, simpson, pielou,
            "Sí" if events >= DETECCIONES_MINIMAS_SEMANA else "No: valor poco fiable",
        ])

    headers = ["Semana (lunes)", "Detecciones N", "Especies S", "Shannon H'", "Simpson 1-D", "Pielou J'", "Muestra suficiente"]
    worksheet = _create_table_sheet(
        workbook,
        "Diversidad",
        "Diversidad de aves: evolución semanal y riqueza estimada",
        (
            f"Índices por semana con detecciones válidas. Con menos de {DETECCIONES_MINIMAS_SEMANA} "
            "detecciones en una semana el índice es poco fiable. Chao1 estima cuántas especies hay "
            "en total a partir de las vistas una y dos veces; la curva de acumulación muestra si el "
            "muestreo se acerca a ese total. N son eventos de detección, no individuos."
        ),
        headers,
        rows,
        "TablaDiversidadSemanal",
        {1: 16, 2: 16, 3: 13, 4: 13, 5: 15, 6: 13, 7: 24},
        {1: FORMAT_DATE, 4: "0.000", 5: "0.000", 6: "0.000"},
    )
    if not rows:
        return None

    last_row = 4 + len(rows)

    counts = Counter(_effective_species(item) for item in valid_detections)
    observed = len(counts)
    singletons = sum(1 for count in counts.values() if count == 1)
    doubletons = sum(1 for count in counts.values() if count == 2)
    chao1 = observed + singletons * (singletons - 1) / (2 * (doubletons + 1))  # Chao1 corregido por sesgo

    _small_table(worksheet, 4, 9, ["Riqueza de especies", "Valor"], [
        ["Especies observadas", observed],
        ["Especies estimadas (Chao1)", round(chao1, 1)],
        ["Completitud del muestreo", observed / chao1],
        ["Especies vistas 1 vez (f1)", singletons],
        ["Especies vistas 2 veces (f2)", doubletons],
        ["Días con detecciones", len(by_day)],
    ])
    worksheet.cell(7, 10).number_format = FORMAT_PERCENT

    seen: set[str] = set()
    curve = []
    for number, day in enumerate(sorted(by_day), start=1):
        seen |= by_day[day]
        curve.append([number, day, len(seen), round(chao1, 1)])
    curve_top = 13
    _small_table(worksheet, curve_top, 9, ["Día de muestreo", "Fecha", "Especies acumuladas", "Chao1"], curve, {10: FORMAT_DATE, 12: "0.0"})
    worksheet.row_dimensions[curve_top].height = None  # comparte fila con la tabla semanal
    for column, width in zip("IJKL", (30, 14, 23, 11)):
        worksheet.column_dimensions[column].width = width

    shannon_chart = LineChart()
    shannon_chart.add_data(Reference(worksheet, min_col=4, min_row=4, max_row=last_row), titles_from_data=True)
    shannon_chart.set_categories(Reference(worksheet, min_col=1, min_row=5, max_row=last_row))
    _finish_chart(shannon_chart, "Shannon H' por semana", "Semana", "Shannon H'")
    shannon_chart.x_axis.number_format = "dd/mm"
    worksheet.add_chart(shannon_chart, "N4")

    curve_chart = LineChart()
    curve_chart.add_data(
        Reference(worksheet, min_col=11, max_col=12, min_row=curve_top, max_row=curve_top + len(curve)),
        titles_from_data=True,
    )
    curve_chart.set_categories(Reference(worksheet, min_col=9, min_row=curve_top + 1, max_row=curve_top + len(curve)))
    _finish_chart(curve_chart, "Curva de acumulación de especies", "Días de muestreo con detecciones", "Especies")
    curve_chart.legend = Legend()
    curve_chart.legend.position = "t"
    curve_chart.series[1].graphicalProperties.line.solidFill = COLOR_EARTH
    curve_chart.series[1].graphicalProperties.line.dashStyle = "dash"
    worksheet.add_chart(curve_chart, "N22")
    return round(chao1, 1)


def _precision_cells(items: list[models.Detection]) -> list[object]:
    decided = [item for item in items if _review_status(item) in ESTADOS_DECIDIDOS]
    correct = sum(_review_status(item) == "validated" for item in decided)
    low, high = _wilson(correct, len(decided))
    return [len(decided), correct, correct / len(decided) if decided else None, low, high]


def _build_reliability_sheet(
    workbook: Workbook,
    detections: list[models.Detection],
) -> float | None:
    """Precision de BirdNET segun las revisiones humanas (mismo calculo que la pestaña Fiabilidad)."""
    birds = [item for item in detections if not re.search(FILTRO_RUIDO, item.species or "", re.IGNORECASE)]
    reviewed_states = set(ESTADOS_DECIDIDOS) | {"doubtful"}

    def bin_row(label: str, items: list[models.Detection]) -> list[object]:
        reviewed = sum(_review_status(item) in reviewed_states for item in items)
        return [label, len(items), reviewed, *_precision_cells(items)]

    rows = []
    for label, low, high in zip(ETIQUETAS_CONFIANZA, LIMITES_CONFIANZA, LIMITES_CONFIANZA[1:]):
        rows.append(bin_row(label, [item for item in birds if low <= item.confidence < high]))
    if birds:
        rows.append(bin_row("Total", birds))
    else:
        rows = []

    headers = ["Confianza BirdNET", "Detecciones", "Revisadas", "Decididas", "Correctas", "Precisión", "IC 95 % inferior", "IC 95 % superior"]
    worksheet = _create_table_sheet(
        workbook,
        "Fiabilidad BirdNET",
        "Fiabilidad de BirdNET según la revisión humana",
        (
            "Precisión = validadas / (validadas + ruido + corregidas); las dudosas y las no revisadas "
            "no cuentan. El intervalo de confianza del 95 % (Wilson) es más ancho cuantas menos "
            "revisiones hay detrás."
        ),
        headers,
        rows,
        "TablaFiabilidadTramos",
        {1: 30, **{column: 16 for column in range(2, 9)}},
        {column: FORMAT_PERCENT for column in (6, 7, 8)},
    )
    if not rows:
        return None

    last_row = 4 + len(rows)
    for column in range(1, len(headers) + 1):
        worksheet.cell(last_row, column).font = _font(bold=True)
        worksheet.cell(last_row, column).fill = PatternFill("solid", fgColor=COLOR_GREEN_LIGHT)

    by_species: dict[str, list[models.Detection]] = defaultdict(list)
    for item in birds:
        by_species[_clean_species_name(item.species)].append(item)
    species_rows = [
        [name, *cells]
        for name, items in by_species.items()
        if (cells := _precision_cells(items))[0] >= MIN_REVISIONES_ESPECIES
    ]
    species_rows.sort(key=lambda row: (row[3], -row[1]))

    title_row = last_row + 3
    worksheet.cell(title_row, 1, value=f"Precisión por especie (mínimo {MIN_REVISIONES_ESPECIES} revisiones decididas), de peor a mejor")
    worksheet.cell(title_row, 1).font = _font(size=12, bold=True, color=COLOR_DARK)
    species_headers = ["Especie (según BirdNET)", "Decididas", "Correctas", "Precisión", "IC 95 % inferior", "IC 95 % superior"]
    _small_table(worksheet, title_row + 1, 1, species_headers, species_rows, {column: FORMAT_PERCENT for column in (4, 5, 6)})
    if not species_rows:
        worksheet.cell(title_row + 2, 1, value="Ninguna especie alcanza todavía el mínimo de revisiones.").font = _font(italic=True, color=COLOR_MUTED)

    note_row = title_row + 3 + max(len(species_rows), 1)
    worksheet.cell(note_row, 1, value=(
        "Limitaciones: el nodo descarta lo que BirdNET puntúa por debajo de 0,65, así que esto mide "
        "cuántos aciertos hay entre lo guardado, no cuántas aves se escapan. Las revisiones no son una "
        "muestra aleatoria (se revisa lo que llama la atención) y las hace una sola persona."
    ))
    worksheet.cell(note_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    worksheet.cell(note_row, 1).font = _font(color=COLOR_MUTED)
    worksheet.merge_cells(start_row=note_row, start_column=1, end_row=note_row + 3, end_column=8)

    chart = BarChart()
    chart.gapWidth = 60
    chart.add_data(Reference(worksheet, min_col=6, min_row=4, max_row=last_row - 1), titles_from_data=True)
    chart.set_categories(Reference(worksheet, min_col=1, min_row=5, max_row=last_row - 1))
    _finish_chart(chart, "Precisión por tramo de confianza", "Confianza BirdNET", "Precisión")
    chart.y_axis.scaling.min = 0
    chart.y_axis.scaling.max = 1
    chart.y_axis.number_format = "0%"
    worksheet.add_chart(chart, "J4")
    return rows[-1][5]


def _build_audio_quality_sheet(
    workbook: Workbook,
    audio_metrics: list[models.AudioMetric],
):
    headers = [
        "ID",
        "Fecha y hora",
        "Fecha",
        "Hora",
        "Nodo",
        "Ubicación",
        "Archivo WAV",
        "Muestreo (Hz)",
        "Duración (s)",
        "RMS",
        "Pico",
        "Clipping",
        "Offset DC",
        "Suelo de ruido RMS",
        "Estado",
        "Detalle",
        "Micrófono",
        "Modelo BirdNET",
        "Versión modelo",
        "Versión birdnetlib",
        "Versión métricas acústicas",
        "ACI",
        "ADI",
        "AEI",
        "BIO",
        "NDSI",
        "Ht",
        "Hf",
        "H",
    ]
    rows: list[list[object]] = []
    for metric in audio_metrics:
        timestamp = _excel_datetime(metric.timestamp)
        rows.append(
            [
                metric.id,
                timestamp,
                timestamp.date() if timestamp else None,
                timestamp.time() if timestamp else None,
                metric.device.name if metric.device else metric.device_id,
                _event_location(metric),
                metric.filename,
                metric.sample_rate,
                metric.duration,
                metric.rms,
                metric.peak,
                metric.clipping_ratio,
                metric.dc_offset,
                metric.noise_floor_rms,
                metric.quality_status or "unknown",
                metric.quality_detail,
                metric.mic_device,
                metric.birdnet_model,
                metric.birdnet_model_version,
                metric.birdnetlib_version,
                metric.acoustic_metrics_version or "legacy-v1",
                metric.aci,
                metric.adi,
                metric.aei,
                metric.bio,
                metric.ndsi,
                metric.ht,
                metric.hf,
                metric.h,
            ]
        )

    worksheet = _create_table_sheet(
        workbook,
        "Calidad del audio",
        "Telemetría de las capturas",
        (
            "Una fila representa un ciclo de grabación, incluso cuando BirdNET "
            "no genera ninguna detección."
        ),
        headers,
        rows,
        "TablaCalidadAudio",
        {
            1: 9,
            2: 20,
            3: 12,
            4: 11,
            5: 22,
            6: 22,
            7: 38,
            15: 20,
            16: 42,
            17: 28,
            18: 25,
            19: 18,
            20: 20,
            21: 24,
        },
        {
            2: FORMAT_DATETIME,
            3: FORMAT_DATE,
            4: "hh:mm:ss",
            8: FORMAT_INTEGER,
            9: "0.00",
            **{column: "0.0000" for column in (10, 11, 13, 14)},
            12: "0.000%",
            **{column: "0.000" for column in range(22, 30)},
        },
    )

    if rows:
        last_row = 4 + len(rows)
        for row_number in range(5, last_row + 1):
            status_cell = worksheet.cell(row_number, 15)
            status = str(status_cell.value or "").casefold()
            status_cell.fill = PatternFill(
                "solid",
                fgColor=(
                    COLOR_GREEN_LIGHT
                    if status == "ok"
                    else COLOR_GREY
                    if status == "unknown"
                    else COLOR_EARTH_LIGHT
                ),
            )
    return worksheet


def _build_reviews_sheet(
    workbook: Workbook,
    detections: list[models.Detection],
):
    reviewed = [
        detection
        for detection in detections
        if detection.review is not None
        and detection.review.status != "unreviewed"
    ]
    headers = [
        "ID detección",
        "Fecha y hora",
        "Nodo",
        "Ubicación",
        "Especie BirdNET",
        "Confianza BirdNET",
        "Resultado revisión",
        "Especie corregida",
        "Especie efectiva",
        "Revisor",
        "Nota",
        "Fecha de revisión",
        "Última actualización",
    ]
    rows: list[list[object]] = []
    for detection in reviewed:
        review = detection.review
        rows.append(
            [
                detection.id,
                _excel_datetime(detection.timestamp),
                detection.device.name if detection.device else detection.device_id,
                _event_location(detection),
                _clean_species_name(detection.species),
                detection.confidence,
                REVIEW_LABELS.get(review.status, review.status),
                (
                    _clean_species_name(review.corrected_species)
                    if review.corrected_species
                    else ""
                ),
                _effective_species(detection),
                review.reviewer,
                review.note,
                _excel_datetime(review.reviewed_at),
                _excel_datetime(review.updated_at),
            ]
        )

    worksheet = _create_table_sheet(
        workbook,
        "Revisiones humanas",
        "Trazabilidad de la revisión humana",
        (
            "BirdNET se conserva como dato original; la revisión añade una capa "
            "de validación o corrección auditable."
        ),
        headers,
        rows,
        "TablaRevisionesHumanas",
        {
            1: 14,
            2: 20,
            3: 22,
            4: 22,
            5: 28,
            6: 20,
            7: 20,
            8: 28,
            9: 28,
            10: 18,
            11: 42,
            12: 20,
            13: 20,
        },
        {2: FORMAT_DATETIME, 6: FORMAT_PERCENT, 12: FORMAT_DATETIME, 13: FORMAT_DATETIME},
    )

    if rows:
        last_row = 4 + len(rows)
        for row_number in range(5, last_row + 1):
            status_cell = worksheet.cell(row_number, 7)
            status_cell.fill = REVIEW_FILLS.get(
                status_cell.value,
                PatternFill("solid", fgColor=COLOR_GREY),
            )
    return worksheet


def _format_period(
    date_from: date | None,
    date_to: date | None,
    timestamps: list[datetime],
) -> str:
    if date_from or date_to:
        start = date_from.strftime("%d/%m/%Y") if date_from else "inicio"
        end = date_to.strftime("%d/%m/%Y") if date_to else "actualidad"
        return f"{start} – {end}"
    if not timestamps:
        return "Sin datos"
    return (
        f"{min(timestamps):%d/%m/%Y} – "
        f"{max(timestamps):%d/%m/%Y}"
    )


def _build_metadata_sheet(
    workbook: Workbook,
    devices: list[models.Device],
    detections: list[models.Detection],
    audio_metrics: list[models.AudioMetric],
    date_from: date | None,
    date_to: date | None,
    device_id: int | None,
    site: models.Site | None,
    deployment: models.Deployment | None,
):
    worksheet = workbook.create_sheet("Metadatos")
    for column, width in zip("ABCDEF", (29, 40, 64, 24, 24, 24)):
        worksheet.column_dimensions[column].width = width
    _style_title(
        worksheet,
        "Metadatos y metodología",
        "Información necesaria para interpretar y reproducir el informe.",
        6,
    )

    timestamps = [
        item.timestamp for item in [*detections, *audio_metrics] if item.timestamp
    ]
    model_names = sorted(
        {metric.birdnet_model for metric in audio_metrics if metric.birdnet_model}
    )
    model_versions = sorted(
        {
            metric.birdnet_model_version
            for metric in audio_metrics
            if metric.birdnet_model_version
        }
    )
    library_versions = sorted(
        {
            metric.birdnetlib_version
            for metric in audio_metrics
            if metric.birdnetlib_version
        }
    )
    selected_device = next(
        (device for device in devices if device.id == device_id),
        None,
    )

    metadata = [
        [
            "Versión del informe",
            REPORT_VERSION,
            "Versión de la estructura del libro Excel.",
        ],
        [
            "Generado en UTC",
            datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M:%S"),
            "Fecha y hora de generación del archivo.",
        ],
        [
            "Periodo incluido",
            _format_period(date_from, date_to, timestamps),
            "Rango inclusivo solicitado o rango real de los datos.",
        ],
        [
            "Filtro de nodo",
            (
                f"{selected_device.name} (ID {selected_device.id})"
                if selected_device
                else "Todos los nodos"
            ),
            "Nodo aplicado al informe.",
        ],
        [
            "Filtro de sitio",
            (
                f"{site.name} ({site.code}, ID {site.id})"
                if site
                else "Todos los sitios"
            ),
            "Ubicación geográfica aplicada en el servidor.",
        ],
        [
            "Filtro de despliegue",
            (
                f"{deployment.public_id} (ID {deployment.id})"
                if deployment
                else "Todos los despliegues del sitio"
                if site
                else "Todos los despliegues"
            ),
            "Campaña concreta aplicada al informe.",
        ],
        [
            "Detecciones exportadas",
            len(detections),
            "Incluye detecciones válidas, ruido y registros revisados.",
        ],
        [
            "Ciclos de audio exportados",
            len(audio_metrics),
            "Filas de telemetría acústica, haya o no detección.",
        ],
        [
            "Modelo BirdNET",
            ", ".join(model_names) or "No registrado",
            "Nombre enviado por el nodo con la telemetría.",
        ],
        [
            "Versión del modelo",
            ", ".join(model_versions) or "No registrada",
            "Versión de BirdNET usada durante el periodo.",
        ],
        [
            "Versión de birdnetlib",
            ", ".join(library_versions) or "No registrada",
            "Versión de la biblioteca de inferencia.",
        ],
        [
            "Regla de especie efectiva",
            "Corrección humana > clasificación BirdNET",
            "La corrección se usa para agregados sin borrar el resultado original.",
        ],
        [
            "Regla de detección válida",
            "Excluye ruido, dudosas y descartadas",
            "Se aplica a especies, actividad e índices ecológicos.",
        ],
        [
            "Unidad de confianza",
            "Proporción 0–1 mostrada como porcentaje",
            "Puntuación proporcionada por BirdNET.",
        ],
    ]

    for column, header in enumerate(
        ["Parámetro", "Valor", "Descripción"],
        start=1,
    ):
        worksheet.cell(row=4, column=column, value=header)
    _style_header_row(worksheet, 4, 3)
    for row in metadata:
        worksheet.append(
            [
                _safe_text(value) if isinstance(value, str) else value
                for value in row
            ]
        )

    metadata_end = 4 + len(metadata)
    _style_body(worksheet, 5, metadata_end, 3)
    _add_table(worksheet, "TablaMetadatos", 4, metadata_end, 3)
    for row_number in range(5, metadata_end + 1):
        worksheet.cell(row_number, 1).font = _font(bold=True)
        worksheet.cell(row_number, 2).alignment = Alignment(
            horizontal="left", vertical="center", wrap_text=True, indent=1
        )
    worksheet["B4"].alignment = Alignment(horizontal="left", vertical="center", indent=1)

    node_title_row = metadata_end + 3
    worksheet.merge_cells(
        start_row=node_title_row,
        start_column=1,
        end_row=node_title_row,
        end_column=6,
    )
    node_title = worksheet.cell(node_title_row, 1)
    node_title.value = "Nodos incluidos"
    node_title.font = _font(size=12, bold=True, color=COLOR_DARK)

    node_header_row = node_title_row + 1
    node_headers = [
        "ID",
        "Nodo",
        "Ubicación",
        "Coordenadas",
        "Origen ubicación",
        "Precisión declarada (m)",
    ]
    for column, header in enumerate(node_headers, start=1):
        worksheet.cell(node_header_row, column, value=header)
    _style_header_row(worksheet, node_header_row, len(node_headers))

    filtered_devices = (
        [device for device in devices if device.id == device_id]
        if device_id is not None
        else devices
    )
    for device in filtered_devices:
        location_name = site.name if site is not None else device.location
        location_lat = site.lat if site is not None else device.lat
        location_lon = site.lon if site is not None else device.lon
        location_source = (
            site.location_source if site is not None else device.location_source
        )
        location_accuracy = (
            site.location_accuracy_m
            if site is not None
            else device.location_accuracy_m
        )
        coordinates = (
            f"{location_lat:.6f}, {location_lon:.6f}"
            if location_lat is not None and location_lon is not None
            else "No registradas"
        )
        worksheet.append(
            [
                device.id,
                _safe_text(device.name),
                _safe_text(location_name),
                coordinates,
                location_source or "unknown",
                location_accuracy,
            ]
        )

    node_end = node_header_row + len(filtered_devices)
    if filtered_devices:
        _style_body(worksheet, node_header_row + 1, node_end, len(node_headers))
        _add_table(worksheet, "TablaNodosInforme", node_header_row, node_end, len(node_headers))

    index_title_row = max(node_end, node_header_row) + 3
    worksheet.merge_cells(
        start_row=index_title_row,
        start_column=1,
        end_row=index_title_row,
        end_column=4,
    )
    index_title = worksheet.cell(index_title_row, 1)
    index_title.value = "Definición resumida de indicadores"
    index_title.font = _font(size=12, bold=True, color=COLOR_DARK)

    index_header_row = index_title_row + 1
    index_headers = ["Indicador", "Significado", "Interpretación resumida"]
    for column, header in enumerate(index_headers, start=1):
        worksheet.cell(index_header_row, column, value=header)
    _style_header_row(worksheet, index_header_row, 3)

    definitions = [
        [
            "Shannon H'",
            "Diversidad de detecciones",
            "Combina especies detectadas y reparto de eventos; no mide población.",
        ],
        [
            "Simpson 1-D",
            "Diversidad de detecciones",
            "Describe la concentración de eventos entre especies detectadas.",
        ],
        [
            "Pielou J'",
            "Equidad de detecciones",
            "Uniformidad del reparto de eventos entre especies detectadas.",
        ],
        ["ACI", "Complejidad acústica", "Variación temporal de energía por frecuencia."],
        ["ADI", "Diversidad acústica", "Distribución de energía entre bandas."],
        ["AEI", "Evenness acústico", "Desigualdad de ocupación entre bandas."],
        ["BIO", "Índice bioacústico", "Energía asociada a la banda biológica."],
        [
            "NDSI",
            "Balance espectral",
            "Balance de energía entre 0–1 kHz y 1–10 kHz; no clasifica por sí solo el entorno.",
        ],
        ["Ht / Hf / H", "Entropía acústica", "Heterogeneidad temporal, frecuencial y total."],
    ]
    for definition in definitions:
        worksheet.append([_safe_text(value) for value in definition])

    definitions_end = index_header_row + len(definitions)
    _style_body(worksheet, index_header_row + 1, definitions_end, 3)
    _add_table(worksheet, "TablaDefinicionesIndices", index_header_row, definitions_end, 3)
    for row_number in range(index_header_row + 1, definitions_end + 1):
        worksheet.cell(row_number, 1).font = _font(bold=True)
        worksheet.cell(row_number, 3).alignment = Alignment(
            horizontal="left", vertical="center", wrap_text=True, indent=1
        )

    worksheet.freeze_panes = "A5"
    return worksheet


def _build_summary_sheet(
    workbook: Workbook,
    detections: list[models.Detection],
    valid_detections: list[models.Detection],
    audio_metrics: list[models.AudioMetric],
    devices: list[models.Device],
    period: str,
    species_sheet,
    species_rows: list[list[object]],
    activity_sheet,
    site_name: str,
    chao1: float | None = None,
    precision: float | None = None,
):
    worksheet = workbook.active
    worksheet.title = "Resumen"
    for column in range(1, 13):
        worksheet.column_dimensions[get_column_letter(column)].width = 12
    worksheet.column_dimensions["A"].width = 34
    worksheet.column_dimensions["B"].width = 17
    worksheet.column_dimensions["C"].width = 3
    _style_title(
        worksheet,
        "BirdMonitor · Informe de monitorización",
        f"{site_name}   |   Periodo: {period}   |   Generado: {datetime.now():%d/%m/%Y %H:%M}",
        12,
    )

    reviewed = sum(_review_status(item) != "unreviewed" for item in detections)
    confidence = (
        mean(item.confidence for item in valid_detections)
        if valid_detections
        else "Sin datos"
    )
    alerts = sum(
        str(metric.quality_status or "unknown").casefold()
        not in {"ok", "unknown"}
        for metric in audio_metrics
    )

    sections = [
        ("Detecciones", [
            ("Detecciones totales", len(detections), FORMAT_INTEGER),
            ("Detecciones válidas de aves", len(valid_detections), FORMAT_INTEGER),
            ("Confianza media", confidence, FORMAT_PERCENT),
        ]),
        ("Biodiversidad", [
            ("Especies identificadas", len(species_rows), FORMAT_INTEGER),
            ("Especies estimadas (Chao1)", chao1 if chao1 is not None else "Sin datos", "0.0"),
        ]),
        ("Revisión humana", [
            ("Revisiones completadas", reviewed, FORMAT_INTEGER),
            ("Pendientes de revisión", len(detections) - reviewed, FORMAT_INTEGER),
            ("Precisión de BirdNET revisada", precision if precision is not None else "Sin revisiones", FORMAT_PERCENT),
        ]),
        ("Captura de audio", [
            ("Ciclos de grabación", len(audio_metrics), FORMAT_INTEGER),
            ("Alertas de calidad", alerts, FORMAT_INTEGER),
            ("Nodos incluidos", len(devices), FORMAT_INTEGER),
        ]),
    ]
    row_number = 4
    for section, indicators in sections:
        worksheet.cell(row_number, 1, value=section)
        _style_header_row(worksheet, row_number, 2)
        worksheet.row_dimensions[row_number].height = 20
        for label, value, number_format in indicators:
            row_number += 1
            worksheet.row_dimensions[row_number].height = 20
            for column, content in enumerate((label, value), start=1):
                cell = worksheet.cell(row_number, column, value=content)
                cell.border = THIN_BORDER
                cell.font = _font() if column == 1 else _font(size=12, bold=True, color=COLOR_GREEN)
                cell.alignment = Alignment(
                    horizontal="left" if column == 1 else "right", vertical="center", indent=1
                )
            cell.number_format = number_format
        row_number += 1

    if species_rows:
        species_chart = _species_chart(species_sheet, len(species_rows))
        species_chart.width = 20
        worksheet.add_chart(species_chart, "D4")
    else:
        worksheet["D5"] = "No hay detecciones válidas para representar."
        worksheet["D5"].font = _font(italic=True, color=COLOR_MUTED)
    activity_chart = _activity_chart(activity_sheet)
    activity_chart.width = 20
    worksheet.add_chart(activity_chart, "D18")

    def section_title(row: int, text: str) -> None:
        worksheet.cell(row, 1, value=text).font = _font(size=12, bold=True, color=COLOR_DARK)
        worksheet.row_dimensions[row].height = 22

    section_title(20, "Cómo leer este informe")
    notes = [
        "N son eventos de detección, no individuos.",
        "Si hay corrección humana, se usa la especie corregida.",
        "Ruido, dudosas y descartadas siguen en Detecciones, pero no cuentan en los agregados.",
        "Compara resultados solo con el mismo nodo, micrófono, configuración y esfuerzo.",
    ]
    for row, note in enumerate(notes, start=21):
        worksheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
        worksheet.cell(row, 1, value=f"• {note}").font = _font(color=COLOR_MUTED)
        worksheet.cell(row, 1).alignment = Alignment(wrap_text=True, vertical="top")
        worksheet.row_dimensions[row].height = 3 + 13 * ceil(len(note) / 50)

    contents_row = 33
    section_title(contents_row, "Contenido del informe")
    contents = [
        ("Detecciones", "Todas las detecciones, con su revisión y enlace al audio."),
        ("Especies", "Detecciones y confianza media de cada especie."),
        ("Actividad horaria", "Reparto de las detecciones a lo largo del día."),
        ("Índices ecológicos", "Shannon, Simpson, Pielou y descriptores acústicos por nodo."),
        ("Diversidad", "Evolución semanal, riqueza estimada y curva de acumulación."),
        ("Fiabilidad BirdNET", "Cuánto acierta BirdNET según las revisiones humanas."),
        ("Calidad del audio", "Telemetría de cada ciclo de grabación."),
        ("Revisiones humanas", "Trazabilidad de cada validación o corrección."),
        ("Metadatos", "Filtros aplicados, versiones y definición de los indicadores."),
    ]
    for row, (sheet_name, description) in enumerate(contents, start=contents_row + 1):
        link = worksheet.cell(row, 1, value=sheet_name)
        link.hyperlink = Hyperlink(ref=link.coordinate, location=f"'{sheet_name}'!A1")
        link.font = _font(color="0563C1", underline="single")
        worksheet.cell(row, 2, value=description).font = _font()
        for column in range(1, 13):
            worksheet.cell(row, column).border = THIN_BORDER
        worksheet.row_dimensions[row].height = 18

    worksheet.freeze_panes = "A4"
    worksheet.print_area = f"A1:L{contents_row + len(contents)}"
    return worksheet


def build_monitoring_workbook(
    detections: list[models.Detection],
    audio_metrics: list[models.AudioMetric],
    devices: list[models.Device],
    base_url: str,
    date_from: date | None = None,
    date_to: date | None = None,
    device_id: int | None = None,
    site: models.Site | None = None,
    deployment: models.Deployment | None = None,
) -> BytesIO:
    workbook = Workbook()
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"
    workbook.properties.creator = "BirdMonitor"
    workbook.properties.title = "Informe de monitorización de aves"
    workbook.properties.subject = "Detecciones, diversidad, fiabilidad de BirdNET, calidad acústica e índices ecológicos"
    workbook.properties.description = (
        "Informe Excel generado por BirdMonitor con trazabilidad de BirdNET "
        "y revisión humana."
    )
    workbook.properties.created = datetime.now(timezone.utc).replace(tzinfo=None)

    valid_detections = [
        detection
        for detection in detections
        if _is_valid_bird_detection(detection)
    ]
    audio_by_event = {
        (metric.deployment_id, metric.filename): metric for metric in audio_metrics
    }

    _build_detection_sheet(
        workbook,
        detections,
        audio_by_event,
        base_url.rstrip("/"),
    )
    species_sheet, species_rows = _build_species_sheet(
        workbook,
        valid_detections,
    )
    activity_sheet, _ = _build_activity_sheet(workbook, valid_detections)
    _build_biodiversity_sheet(workbook, valid_detections, audio_metrics)
    chao1 = _build_diversity_sheet(workbook, valid_detections)
    precision = _build_reliability_sheet(workbook, detections)
    _build_audio_quality_sheet(workbook, audio_metrics)
    _build_reviews_sheet(workbook, detections)
    _build_metadata_sheet(
        workbook,
        devices,
        detections,
        audio_metrics,
        date_from,
        date_to,
        device_id,
        site,
        deployment,
    )

    period = _format_period(
        date_from,
        date_to,
        [
            item.timestamp
            for item in [*detections, *audio_metrics]
            if item.timestamp
        ],
    )
    _build_summary_sheet(
        workbook,
        detections,
        valid_detections,
        audio_metrics,
        devices,
        period,
        species_sheet,
        species_rows,
        activity_sheet,
        site.name if site else "Todos los sitios",
        chao1,
        precision,
    )

    workbook.active = workbook.sheetnames.index("Resumen")
    workbook["Resumen"].sheet_view.tabSelected = True
    for worksheet in workbook.worksheets:
        worksheet.sheet_properties.tabColor = (
            COLOR_GREEN if worksheet.title != "Metadatos" else COLOR_EARTH
        )
        worksheet.sheet_view.showGridLines = False
        worksheet.sheet_properties.pageSetUpPr.fitToPage = True
        worksheet.page_setup.orientation = "landscape"
        worksheet.page_setup.paperSize = worksheet.PAPERSIZE_A4
        worksheet.page_setup.fitToHeight = 1 if worksheet.title == "Resumen" else 0
        if worksheet.title != "Resumen":
            worksheet.print_title_rows = "1:4"
        worksheet.oddFooter.left.text = "BirdMonitor · &A"
        worksheet.oddFooter.right.text = "Página &P de &N"

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


@router.get("/report.xlsx")
def download_excel_report(
    request: Request,
    date_from: date | None = None,
    date_to: date | None = None,
    device_id: int | None = None,
    site_id: int | None = None,
    deployment_id: int | None = None,
    db: Session = Depends(database.get_db),
):
    start, end = _date_range(date_from, date_to)

    selected_site = (
        db.query(models.Site).filter(models.Site.id == site_id).first()
        if site_id is not None
        else None
    )
    if site_id is not None and selected_site is None:
        raise HTTPException(status_code=404, detail="Site not found")

    selected_deployment = (
        db.query(models.Deployment)
        .options(joinedload(models.Deployment.site))
        .filter(models.Deployment.id == deployment_id)
        .first()
        if deployment_id is not None
        else None
    )
    if deployment_id is not None and selected_deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    if (
        selected_deployment is not None
        and selected_site is not None
        and selected_deployment.site_id != selected_site.id
    ):
        raise HTTPException(
            status_code=422,
            detail="El despliegue no pertenece al sitio solicitado",
        )
    if selected_site is None and selected_deployment is not None:
        selected_site = selected_deployment.site

    detection_query = (
        db.query(models.Detection)
        .options(
            joinedload(models.Detection.device),
            joinedload(models.Detection.review),
            joinedload(models.Detection.deployment).joinedload(
                models.Deployment.site
            ),
        )
        .order_by(models.Detection.timestamp.asc())
    )
    detection_query = _apply_filters(
        detection_query,
        models.Detection,
        start,
        end,
        device_id,
        site_id,
        deployment_id,
    )
    detections = detection_query.all()

    metric_query = (
        db.query(models.AudioMetric)
        .options(
            joinedload(models.AudioMetric.device),
            joinedload(models.AudioMetric.deployment).joinedload(
                models.Deployment.site
            ),
        )
        .order_by(models.AudioMetric.timestamp.asc())
    )
    metric_query = _apply_filters(
        metric_query,
        models.AudioMetric,
        start,
        end,
        device_id,
        site_id,
        deployment_id,
    )
    audio_metrics = metric_query.all()

    devices_query = db.query(models.Device).order_by(models.Device.name.asc())
    if device_id is not None:
        devices_query = devices_query.filter(models.Device.id == device_id)
    if site_id is not None:
        devices_query = devices_query.filter(
            models.Device.deployments.any(
                models.Deployment.site_id == site_id
            )
        )
    if deployment_id is not None:
        devices_query = devices_query.filter(
            models.Device.deployments.any(
                models.Deployment.id == deployment_id
            )
        )
    devices = devices_query.all()

    output = build_monitoring_workbook(
        detections=detections,
        audio_metrics=audio_metrics,
        devices=devices,
        base_url=str(request.base_url),
        date_from=date_from,
        date_to=date_to,
        device_id=device_id,
        site=selected_site,
        deployment=selected_deployment,
    )

    scope_token = re.sub(
        r"[^a-z0-9-]+",
        "-",
        (selected_site.code if selected_site is not None else "todos-los-sitios")
        .casefold()
        .strip(),
    ).strip("-") or "sitio"
    filename = (
        f"birdmonitor_informe_{scope_token}_"
        f"{datetime.now().date().isoformat()}.xlsx"
    )
    return StreamingResponse(
        output,
        media_type=EXCEL_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )