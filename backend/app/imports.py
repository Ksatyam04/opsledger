"""Bounded, database-free validation of a staged inventory adjustment CSV."""

from collections.abc import Callable, Set
import csv
from dataclasses import dataclass, field
from hashlib import sha256
from io import StringIO
import re

from backend.app.canonical import canonical_sha256


MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SOURCE_ROWS = 1000
MAX_CLIENT_ROW_ID = 128
CSV_HEADER = ("sku", "delta", "reason", "client_row_id")
DELTA_TEXT = re.compile(r"[+-]?(?:0|[1-9][0-9]{0,4})")


class ImportFileError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AdjustmentLimits:
    maximum_absolute_delta: int = 10_000
    minimum_reason_length: int = 10

    def __post_init__(self):
        if type(self.maximum_absolute_delta) is not int or not 1 <= self.maximum_absolute_delta <= 10_000:
            raise ValueError("Invalid workflow delta limit.")
        if type(self.minimum_reason_length) is not int or not 10 <= self.minimum_reason_length <= 100:
            raise ValueError("Invalid workflow reason limit.")


@dataclass(frozen=True)
class AdjustmentPayload:
    sku: str
    delta: int
    reason: str = field(repr=False)


@dataclass(frozen=True)
class ImportRow:
    source_row: int
    row_sha256: str
    payload: AdjustmentPayload | None = field(default=None, repr=False)
    client_row_id: str | None = field(default=None, repr=False)
    error_code: str | None = None


@dataclass(frozen=True)
class ImportValidation:
    file_sha256: str
    rows: tuple[ImportRow, ...] = field(repr=False)

    @property
    def source_rows(self) -> int:
        return len(self.rows)

    @property
    def valid_rows(self) -> int:
        return sum(row.payload is not None for row in self.rows)


def _row_error(columns: list[str], limits: AdjustmentLimits) -> str | None:
    if len(columns) != len(CSV_HEADER):
        return "ROW_COLUMN_COUNT"
    sku, delta, reason, client_row_id = columns
    if not sku.strip() or len(sku) > 80 or "\x00" in sku:
        return "INVALID_SKU"
    if not DELTA_TEXT.fullmatch(delta) or not 0 < abs(int(delta)) <= limits.maximum_absolute_delta:
        return "INVALID_DELTA"
    if len(reason.strip()) < limits.minimum_reason_length or len(reason) > 1000 or "\x00" in reason:
        return "INVALID_REASON"
    if not client_row_id.strip() or len(client_row_id) > MAX_CLIENT_ROW_ID or "\x00" in client_row_id:
        return "INVALID_CLIENT_ROW_ID"
    return None


def validate_import_csv(
    source: bytes, *, known_skus: Set[str] | Callable[[set[str]], Set[str]],
    limits: AdjustmentLimits = AdjustmentLimits(),
) -> ImportValidation:
    """Validate bytes against a caller-supplied tenant SKU snapshot and workflow limits."""
    if len(source) > MAX_UPLOAD_BYTES:
        raise ImportFileError("FILE_TOO_LARGE")
    try:
        content = source.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportFileError("INVALID_ENCODING") from None

    reader = csv.reader(StringIO(content, newline=""), strict=True)
    rows = []
    try:
        if next(reader, None) != list(CSV_HEADER):
            raise ImportFileError("INVALID_HEADER")
        for source_row, columns in enumerate(reader, start=1):
            if source_row > MAX_SOURCE_ROWS:
                raise ImportFileError("TOO_MANY_ROWS")
            fingerprint = canonical_sha256(columns)
            error = _row_error(columns, limits)
            if error:
                rows.append(ImportRow(source_row, fingerprint, error_code=error))
            else:
                sku, delta, reason, client_row_id = columns
                rows.append(ImportRow(source_row, fingerprint, AdjustmentPayload(sku, int(delta), reason), client_row_id))
    except csv.Error:
        raise ImportFileError("MALFORMED_CSV") from None
    if callable(known_skus):
        known_skus = known_skus({row.payload.sku for row in rows if row.payload is not None})
    rows = [
        ImportRow(row.source_row, row.row_sha256, error_code="UNKNOWN_SKU")
        if row.payload is not None and row.payload.sku not in known_skus else row
        for row in rows
    ]
    return ImportValidation(sha256(source).hexdigest(), tuple(rows))
