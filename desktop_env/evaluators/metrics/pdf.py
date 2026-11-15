import operator
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

import fitz  # PyMuPDF
from pypdf import PdfReader


logger = logging.getLogger("desktopenv.metric.pdf")

_PDF_FORM_MARKS = {"√", "✓", "✔", "Ã", "Ã·", "·"}
_PDF_FORM_RATING_COLUMNS = [
    "UNSATISFACTORY",
    "SATISFACTORY",
    "GOOD",
    "EXCELLENT",
]
_PDF_FORM_CHARACTERISTICS = [
    "Works to Full Potential",
    "Quality of Work",
    "Work Consistency",
    "Communication",
    "Independent Work",
    "Takes Initiative",
    "Group Work",
    "Productivity",
    "Creativity",
    "Honesty",
    "Integrity",
    "Coworker Relations",
    "Client Relations",
    "Technical Skills",
    "Dependability",
    "Punctuality",
    "Attendance",
]
_PDF_FORM_INFO_WIDGETS = {
    "employee_name": "EMPLOYEE NAMERow1",
    "employee_id": "EMPLOYEE IDRow1",
    "date_of_current_review": "DATE OF CURRENT REVIEWRow1",
    "position_held": "POSITION HELDRow1",
    "department": "DEPARTMENTRow1",
    "date_of_last_review": "DATE OF LAST REVIEWRow1",
    "reviewer_name": "REVIEWER NAMERow1",
    "reviewer_title": "REVIEWER TITLERow1",
    "date_submitted": "DATE SUBMITTEDRow1",
}
_PDF_FORM_DATE_KEYS = {
    "date_of_current_review",
    "date_of_last_review",
    "date_submitted",
}
_PDF_FORM_DATE_FORMATS = [
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%B %d, %Y",
    "%B %d %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%m-%d-%Y",
]


def check_pdf_pages(pdf_file: str, rules: Dict[str, Any]):
    """Returns 1.0 if page count satisfies relation; (0.0, details) on failure."""
    if pdf_file is None:
        return (0.0, "No PDF file path provided.")
    reader = PdfReader(pdf_file)
    nb_pages: int = len(reader.pages)
    relation = rules["relation"]
    ref_value = rules["ref_value"]
    ok = getattr(operator, relation)(nb_pages, ref_value)
    if ok:
        return 1.0
    return (0.0, f"Page count {nb_pages} did not satisfy {relation} {ref_value}.")


def extract_answers_from_pdf(pdf_file):
    doc = fitz.open(pdf_file)
    answers = []

    for page in doc:
        text = page.get_text()
        lines = text.split("\n")
        for line in lines:
            if line.strip():
                parts = line.split("=")
                if len(parts) > 1:
                    answer = parts[-1].strip()
                    answers.append(answer)

    return answers


def _normalize_pdf_form_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _parse_pdf_form_date(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    for date_format in _PDF_FORM_DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _is_pdf_form_mark(value: Any) -> bool:
    return str(value or "").strip() in _PDF_FORM_MARKS


def _pdf_form_date_in_text(expected_iso: str, text: str) -> bool:
    month = (
        r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
        r"Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|"
        r"Nov(?:ember)?|Dec(?:ember)?)"
    )
    patterns = [
        r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b",
        r"\b\d{1,2}[./-]\d{1,2}[./-]\d{4}\b",
        rf"\b{month}\s+\d{{1,2}},?\s+\d{{4}}\b",
        rf"\b\d{{1,2}}\s+{month}\s+\d{{4}}\b",
    ]
    for pattern in patterns:
        for token in re.findall(pattern, text, flags=re.IGNORECASE):
            if isinstance(token, tuple):
                token = " ".join(token)
            if _parse_pdf_form_date(token) == expected_iso:
                return True
    return False


def _pdf_form_value_in_text(expected: str, text: str) -> bool:
    normalized_expected = _normalize_pdf_form_text(expected)
    normalized_text = _normalize_pdf_form_text(text)
    if not normalized_expected:
        return False
    return bool(
        re.search(
            r"(?<!\w)" + re.escape(normalized_expected) + r"(?!\w)",
            normalized_text,
        )
    )


def _score_pdf_form(path: Optional[str], employee: Dict[str, Any]) -> float:
    fields = employee.get("fields")
    ratings = employee.get("ratings")
    if (
        not path
        or not isinstance(fields, dict)
        or not isinstance(ratings, dict)
        or any(key not in fields for key in _PDF_FORM_INFO_WIDGETS)
        or any(key not in ratings for key in _PDF_FORM_CHARACTERISTICS)
        or any(
            str(ratings[key]).strip().upper() not in _PDF_FORM_RATING_COLUMNS
            for key in _PDF_FORM_CHARACTERISTICS
        )
    ):
        return 0.0

    try:
        document = fitz.open(path)
    except Exception as exc:
        logger.info("compare_pdf_form_fields: cannot open %s: %s", path, exc)
        return 0.0

    try:
        if document.page_count == 0:
            return 0.0

        page = max(
            document,
            key=lambda candidate: sum(
                bool(candidate.search_for(characteristic))
                for characteristic in _PDF_FORM_CHARACTERISTICS
            ),
        )
        widget_items = list(page.widgets() or [])
        widgets = {
            str(widget.field_name): str(widget.field_value or "")
            for widget in widget_items
            if widget.field_name
        }
        has_form_widgets = bool(widgets)
        full_text = "".join(candidate.get_text() for candidate in document)

        score = 0.10

        per_info_field = 0.55 / len(_PDF_FORM_INFO_WIDGETS)
        for key, widget_name in _PDF_FORM_INFO_WIDGETS.items():
            expected_value = str(fields[key]).strip()
            matched = False
            if widget_name in widgets:
                widget_value = widgets[widget_name].strip()
                if key in _PDF_FORM_DATE_KEYS:
                    expected_iso = _parse_pdf_form_date(expected_value)
                    matched = bool(
                        expected_iso
                        and _parse_pdf_form_date(widget_value) == expected_iso
                    )
                else:
                    matched = _normalize_pdf_form_text(
                        widget_value
                    ) == _normalize_pdf_form_text(expected_value)
            elif not has_form_widgets:
                if key in _PDF_FORM_DATE_KEYS:
                    expected_iso = _parse_pdf_form_date(expected_value)
                    matched = bool(
                        expected_iso and _pdf_form_date_in_text(expected_iso, full_text)
                    )
                else:
                    matched = _pdf_form_value_in_text(expected_value, full_text)
            if matched:
                score += per_info_field

        rating_widget_names = [
            column + characteristic
            for column in _PDF_FORM_RATING_COLUMNS
            for characteristic in _PDF_FORM_CHARACTERISTICS
        ]
        present_rating_widgets = sum(name in widgets for name in rating_widget_names)
        use_rating_widgets = present_rating_widgets >= len(
            rating_widget_names
        ) // 2 and any(
            _is_pdf_form_mark(widgets.get(name, "")) for name in rating_widget_names
        )

        words = page.get_text("words")
        column_rects = {}
        for column in _PDF_FORM_RATING_COLUMNS:
            matches = [
                word for word in words if word[4].casefold() == column.casefold()
            ]
            if matches:
                column_rects[column] = min(matches, key=lambda word: word[1])
        column_centers = [
            (column_rects[column][0] + column_rects[column][2]) / 2
            for column in _PDF_FORM_RATING_COLUMNS
            if column in column_rects
        ]
        columns_valid = len(column_centers) == 4 and all(
            column_centers[index + 1] - column_centers[index] > 20 for index in range(3)
        )

        row_rects = {}
        for characteristic in _PDF_FORM_CHARACTERISTICS:
            candidates = [
                rect
                for rect in page.search_for(characteristic)
                if rect.x0
                < (column_centers[0] - 20 if column_centers else float("inf"))
            ]
            if candidates:
                row_rects[characteristic] = min(candidates, key=lambda rect: rect.y0)
        rows_valid = len(row_rects) >= 15

        per_rating = 0.25 / len(_PDF_FORM_CHARACTERISTICS)
        if use_rating_widgets:
            for characteristic in _PDF_FORM_CHARACTERISTICS:
                wanted = str(ratings[characteristic]).strip().upper()
                values = {
                    column: widgets.get(column + characteristic, "").strip()
                    for column in _PDF_FORM_RATING_COLUMNS
                }
                if _is_pdf_form_mark(values[wanted]) and all(
                    not value for column, value in values.items() if column != wanted
                ):
                    score += per_rating
        elif columns_valid and rows_valid:
            bounds = (
                [column_centers[0] - (column_centers[1] - column_centers[0]) / 2]
                + [
                    (column_centers[index] + column_centers[index + 1]) / 2
                    for index in range(3)
                ]
                + [column_centers[3] + (column_centers[3] - column_centers[2]) / 2]
            )
            marks = [word for word in words if _is_pdf_form_mark(word[4])]
            for characteristic in _PDF_FORM_CHARACTERISTICS:
                rect = row_rects.get(characteristic)
                if rect is None:
                    continue
                wanted = str(ratings[characteristic]).strip().upper()
                row_center = (rect.y0 + rect.y1) / 2
                row_height = max(rect.y1 - rect.y0, 8)
                columns_hit = set()
                for mark in marks:
                    if abs((mark[1] + mark[3]) / 2 - row_center) > row_height * 0.9:
                        continue
                    mark_center = (mark[0] + mark[2]) / 2
                    for index, column in enumerate(_PDF_FORM_RATING_COLUMNS):
                        if bounds[index] <= mark_center < bounds[index + 1]:
                            columns_hit.add(column)
                if columns_hit == {wanted}:
                    score += per_rating

        info_labels_valid = (
            sum(
                bool(page.search_for(label))
                for label in [
                    "EMPLOYEE NAME",
                    "POSITION HELD",
                    "REVIEWER NAME",
                    "DEPARTMENT",
                ]
            )
            >= 3
        )
        if columns_valid and rows_valid and info_labels_valid:
            score += 0.10

        return round(min(score, 1.0), 4)
    finally:
        document.close()


def compare_pdf_form_fields(
    result_paths: Union[str, List[Optional[str]]], rules: Dict[str, Any]
) -> float:
    """Score employee-review PDFs by named form fields and rating marks."""
    employees = rules.get("employees") if isinstance(rules, dict) else None
    if not isinstance(employees, list) or not employees:
        return 0.0

    paths = (
        list(result_paths)
        if isinstance(result_paths, (list, tuple))
        else [result_paths]
    )
    if len(paths) != len(employees):
        return 0.0

    expected_by_name = {}
    for employee in employees:
        if not isinstance(employee, dict) or not employee.get("file"):
            return 0.0
        basename = os.path.basename(str(employee["file"])).casefold()
        if not basename or basename in expected_by_name:
            return 0.0
        expected_by_name[basename] = employee

    result_by_name = {}
    for path in paths:
        if path is None:
            continue
        basename = os.path.basename(str(path)).casefold()
        if basename not in expected_by_name or basename in result_by_name:
            return 0.0
        result_by_name[basename] = str(path)

    total = sum(
        _score_pdf_form(result_by_name.get(basename), employee)
        for basename, employee in expected_by_name.items()
    )
    return round(total / len(employees), 4)
