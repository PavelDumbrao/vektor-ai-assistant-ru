from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from pypdf import PdfReader


class OperationType(str, Enum):
    EXPENSE = "Расход"
    INCOME = "Доход"
    TRANSFER_OUT = "Перевод со счёта"
    TRANSFER_IN = "Перевод на счёт"
    ADJUSTMENT = "Корректировка"


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ROWS = 500
MAX_COLUMNS = 40
MAX_PDF_PAGES = 12
MAX_PDF_TEXT = 60_000
MAX_XLSX_UNCOMPRESSED = 50 * 1024 * 1024

_DATE_HEADERS = {
    "дата",
    "дата операции",
    "дата транзакции",
    "operation date",
    "transaction date",
    "date",
}
_AMOUNT_HEADERS = {
    "сумма",
    "сумма операции",
    "сумма транзакции",
    "operation amount",
    "transaction amount",
    "amount",
}
_DEBIT_HEADERS = {"расход", "списание", "debit", "withdrawal"}
_CREDIT_HEADERS = {"доход", "зачисление", "поступление", "credit", "deposit"}
_DESCRIPTION_HEADERS = {
    "описание",
    "назначение",
    "получатель",
    "контрагент",
    "магазин",
    "details",
    "description",
    "payee",
    "merchant",
}
_CURRENCY_HEADERS = {"валюта", "currency"}
_TYPE_HEADERS = {"тип операции", "вид операции", "operation type", "transaction type"}
_DATE_RE = re.compile(r"(?P<date>\d{2}[./-]\d{2}[./-]\d{2,4})")
_MONEY_RE = re.compile(
    r"(?<!\d)(?P<amount>[+-]?(?:\d{1,3}(?:[ \u00a0]\d{3})*|\d+)"
    r"(?:[.,]\d{1,2})?)(?!\d)"
)


@dataclass(slots=True)
class StatementRow:
    occurred_at: datetime
    type: OperationType
    amount: Decimal
    merchant: str | None = None
    note: str | None = None
    currency: str = "RUB"
    category: str = "Прочее"
    confidence: float = 1.0
    source_id: str | None = None


@dataclass(slots=True)
class StatementParseResult:
    rows: list[StatementRow] = field(default_factory=list)
    extracted_text: str = ""
    warnings: list[str] = field(default_factory=list)


class StatementImportError(ValueError):
    pass


def _normalize_header(value: Any) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise StatementImportError("Не удалось определить кодировку файла")


def _parse_money(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value)).quantize(Decimal("0.01"))
    raw = str(value).strip()
    negative_parentheses = raw.startswith("(") and raw.endswith(")")
    cleaned = re.sub(r"[^\d,.-]", "", raw.replace("\u00a0", "").replace(" ", ""))
    if cleaned.count(",") == 1 and cleaned.count(".") == 0:
        cleaned = cleaned.replace(",", ".")
    elif cleaned.count(",") and cleaned.count("."):
        cleaned = cleaned.replace(",", "")
    try:
        result = Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return -abs(result) if negative_parentheses else result


def _parse_date(value: Any, tz: ZoneInfo) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time(hour=12))
    else:
        raw = str(value or "").strip()
        if not raw:
            return None
        parsed = None
        for fmt in (
            "%d.%m.%Y %H:%M:%S",
            "%d.%m.%Y %H:%M",
            "%d.%m.%Y",
            "%d/%m/%Y",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%d-%m-%Y",
            "%d.%m.%y",
        ):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def _header_map(rows: list[list[Any]]) -> tuple[int, dict[str, int]]:
    all_known = (
        _DATE_HEADERS
        | _AMOUNT_HEADERS
        | _DEBIT_HEADERS
        | _CREDIT_HEADERS
        | _DESCRIPTION_HEADERS
        | _CURRENCY_HEADERS
        | _TYPE_HEADERS
    )
    for row_index, row in enumerate(rows[:10]):
        normalized = [_normalize_header(value) for value in row]
        matches = sum(value in all_known for value in normalized)
        has_date = any(value in _DATE_HEADERS for value in normalized)
        has_amount = any(
            value in _AMOUNT_HEADERS | _DEBIT_HEADERS | _CREDIT_HEADERS for value in normalized
        )
        if matches >= 2 and has_date and has_amount:
            return row_index, {value: index for index, value in enumerate(normalized) if value}
    raise StatementImportError(
        "Не нашёл в выписке колонки даты и суммы. Поддерживаются обычные CSV/XLSX выписки."
    )


def _first_index(headers: dict[str, int], candidates: set[str]) -> int | None:
    for name in candidates:
        if name in headers:
            return headers[name]
    return None


def _cell(row: list[Any], index: int | None) -> Any:
    return row[index] if index is not None and index < len(row) else None


def _rows_from_table(rows: list[list[Any]], tz: ZoneInfo) -> list[StatementRow]:
    header_row, headers = _header_map(rows)
    date_index = _first_index(headers, _DATE_HEADERS)
    amount_index = _first_index(headers, _AMOUNT_HEADERS)
    debit_index = _first_index(headers, _DEBIT_HEADERS)
    credit_index = _first_index(headers, _CREDIT_HEADERS)
    description_index = _first_index(headers, _DESCRIPTION_HEADERS)
    currency_index = _first_index(headers, _CURRENCY_HEADERS)
    type_index = _first_index(headers, _TYPE_HEADERS)
    result: list[StatementRow] = []
    for row in rows[header_row + 1 : header_row + 1 + MAX_ROWS]:
        occurred_at = _parse_date(_cell(row, date_index), tz)
        if occurred_at is None:
            continue
        amount = _parse_money(_cell(row, amount_index))
        operation_type = OperationType.EXPENSE
        confidence = 1.0
        type_label = _normalize_header(_cell(row, type_index))
        if amount is None:
            debit = _parse_money(_cell(row, debit_index))
            credit = _parse_money(_cell(row, credit_index))
            if debit not in {None, Decimal("0.00")}:
                amount = -abs(debit)
            elif credit not in {None, Decimal("0.00")}:
                amount = abs(credit)
        if amount is None or amount == 0:
            continue
        income_words = ("доход", "зачис", "поступ", "пополн", "credit", "deposit")
        expense_words = ("расход", "спис", "покуп", "debit", "withdraw")
        if any(word in type_label for word in income_words) or (
            credit_index is not None
            and _parse_money(_cell(row, credit_index)) not in {None, Decimal("0.00")}
        ):
            operation_type = OperationType.INCOME
        elif any(word in type_label for word in expense_words) or amount < 0:
            operation_type = OperationType.EXPENSE
        elif amount > 0 and amount_index is not None:
            operation_type = OperationType.EXPENSE
            confidence = 0.6
        description = " ".join(str(_cell(row, description_index) or "").split())[:500]
        currency = str(_cell(row, currency_index) or "RUB").strip().upper()[:8]
        if currency in {"₽", "РУБ", "RUR"}:
            currency = "RUB"
        result.append(
            StatementRow(
                occurred_at=occurred_at,
                type=operation_type,
                amount=abs(amount),
                merchant=description or None,
                currency=currency or "RUB",
                confidence=confidence,
            )
        )
    if not result:
        raise StatementImportError("Не нашёл в выписке строк с датой и суммой")
    return result


def _parse_csv(data: bytes, tz: ZoneInfo) -> StatementParseResult:
    text = _decode_text(data)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
    except csv.Error:
        dialect = None
    reader = (
        csv.reader(io.StringIO(text), dialect)
        if dialect is not None
        else csv.reader(io.StringIO(text), delimiter=";")
    )
    rows = [list(row[:MAX_COLUMNS]) for _, row in zip(range(MAX_ROWS + 20), reader, strict=False)]
    return StatementParseResult(rows=_rows_from_table(rows, tz))


def _validate_xlsx_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > 2000:
                raise StatementImportError("В XLSX слишком много внутренних файлов")
            if sum(item.file_size for item in infos) > MAX_XLSX_UNCOMPRESSED:
                raise StatementImportError("Распакованный XLSX слишком большой")
    except zipfile.BadZipFile as exc:
        raise StatementImportError("XLSX повреждён или имеет неверный формат") from exc


def _parse_xlsx(data: bytes, tz: ZoneInfo) -> StatementParseResult:
    _validate_xlsx_archive(data)
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows = [
            list(row[:MAX_COLUMNS])
            for _, row in zip(
                range(MAX_ROWS + 20),
                sheet.iter_rows(values_only=True),
                strict=False,
            )
        ]
    finally:
        workbook.close()
    return StatementParseResult(rows=_rows_from_table(rows, tz))


def _parse_pdf(data: bytes, tz: ZoneInfo) -> StatementParseResult:
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
    except Exception as exc:
        raise StatementImportError("PDF повреждён или защищён") from exc
    if reader.is_encrypted:
        raise StatementImportError("Сначала снимите пароль с PDF-выписки")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise StatementImportError(f"В PDF больше {MAX_PDF_PAGES} страниц")
    chunks: list[str] = []
    for page in reader.pages:
        chunks.append((page.extract_text() or "")[:10_000])
    text = "\n".join(chunks)[:MAX_PDF_TEXT]
    if not text.strip():
        raise StatementImportError(
            "В PDF нет текстового слоя. Пришлите CSV/XLSX или скриншоты страниц."
        )
    rows: list[StatementRow] = []
    for line in text.splitlines()[:2000]:
        date_match = _DATE_RE.search(line)
        if not date_match:
            continue
        occurred_at = _parse_date(date_match.group("date").replace("/", "."), tz)
        if occurred_at is None:
            continue
        money_matches = list(_MONEY_RE.finditer(line[date_match.end() :]))
        if not money_matches:
            continue
        amount = _parse_money(money_matches[-1].group("amount"))
        if amount is None or amount == 0:
            continue
        lowered = line.casefold()
        operation_type = (
            OperationType.INCOME
            if amount > 0 and any(word in lowered for word in ("зачис", "поступ", "credit"))
            else OperationType.EXPENSE
        )
        description = _DATE_RE.sub("", line, count=1)
        description = _MONEY_RE.sub("", description)
        description = " ".join(description.split())[:500]
        rows.append(
            StatementRow(
                occurred_at=occurred_at,
                type=operation_type,
                amount=abs(amount),
                merchant=description or None,
                confidence=0.9 if operation_type == OperationType.INCOME else 0.7,
            )
        )
        if len(rows) >= MAX_ROWS:
            break
    warnings = [] if rows else ["PDF потребует распознавания текста Финном"]
    return StatementParseResult(rows=rows, extracted_text=text, warnings=warnings)


def parse_statement_file(data: bytes, filename: str, tz: ZoneInfo) -> StatementParseResult:
    if not data:
        raise StatementImportError("Файл пустой")
    if len(data) > MAX_FILE_BYTES:
        raise StatementImportError("Файл больше 8 МБ")
    suffix = Path(filename).suffix.casefold()
    if suffix in {".csv", ".tsv", ".txt"}:
        return _parse_csv(data, tz)
    if suffix == ".xlsx":
        return _parse_xlsx(data, tz)
    if suffix == ".pdf":
        return _parse_pdf(data, tz)
    raise StatementImportError("Поддерживаются CSV, TSV, XLSX и PDF")
