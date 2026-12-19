"""Paginated, escaped evidence tables for the PDF exports."""

from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from aequitas.api.models.sections import FieldState, NullField, PartialField, RangeField


def field_text(field: FieldState) -> str:
    def scalar(value: str | float | int | bool | None) -> str:
        if isinstance(value, bool):
            return "Yes" if value else "No"
        return "" if value is None else str(value)

    if isinstance(field, NullField):
        return f"Unavailable · {field.reason}"
    if isinstance(field, RangeField):
        return f"{scalar(field.low)}–{scalar(field.high)}"
    if isinstance(field, PartialField):
        if field.low is not None and field.high is not None:
            value = f"{scalar(field.low)}–{scalar(field.high)}"
        elif field.value is not None:
            value = scalar(field.value)
        elif field.low is not None:
            value = f"Lower bound {scalar(field.low)}"
        elif field.high is not None:
            value = f"Upper bound {scalar(field.high)}"
        else:
            value = ""
        return f"{value + ' · ' if value else ''}Partial · {field.reason}"
    return scalar(field.value)


def evidence_pdf(
    title: str,
    scope: str,
    caveat: str,
    sections: list[tuple[str, list[tuple[str, str]], str]],
) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=title,
    )
    styles = getSampleStyleSheet()

    def paragraph(value: str, style: str = "Normal") -> Paragraph:
        return Paragraph(escape(value), styles[style])

    story = [paragraph(title, "Heading1"), paragraph(scope), paragraph(caveat, "Italic")]
    if not sections:
        story.append(paragraph("Unavailable · No section evidence was returned for this scope."))
    for heading, rows, narrative in sections:
        story.extend([Spacer(1, 0.3 * cm), paragraph(heading, "Heading2")])
        if rows:
            cells = [[paragraph(label), paragraph(value)] for label, value in rows]
            table = LongTable(
                [["Item", "Value"], *cells],
                colWidths=[6 * cm, 10.5 * cm],
                repeatRows=1,
                splitInRow=1,
            )
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#333366")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                    ]
                )
            )
            story.append(table)
        if narrative:
            story.extend([Spacer(1, 0.2 * cm), paragraph(narrative)])
    doc.build(story)
    return buf.getvalue()
