"""Database-free CSV tests with synthetic SKUs, rows and boundary inputs."""

import csv
from hashlib import sha256
from io import StringIO
import unittest

from backend.app.imports import AdjustmentLimits, AdjustmentPayload, ImportFileError, validate_import_csv


FIXTURE_ROWS = (
    ('SYNTH-A12', '+3', 'Synthetic count increase', 'synthetic-01'),
    ('SYNTH-A12', '-1', 'Synthetic count decrease', 'synthetic-02'),
    ('SYNTH-B24', '8', 'Synthetic audit, shelf count', 'synthetic-03'),
    ('SYNTH-B24', '-2', 'Synthetic balance decrease', 'synthetic-04'),
    ('SYNTH-A12', '12', 'Synthetic counting correction', 'synthetic-05'),
    ('SYNTH-B24', '-7', 'Synthetic packing adjustment', 'synthetic-06'),
    ('SYNTH-A12', '4', 'Synthetic receipt adjustment', 'synthetic-07'),
    ('SYNTH-B24', '15', 'Synthetic cycle count update', 'synthetic-08'),
    ('SYNTH-A12', '-6', 'Synthetic test removal', 'synthetic-09'),
    ('SYNTH-B24', '1', 'Synthetic final adjustment', 'synthetic-10'),
    ('SYNTH-MISSING', '3', 'Synthetic unknown item check', 'synthetic-11'),
    ('SYNTH-A12', '0', 'Synthetic zero delta check', 'synthetic-12'),
    ('SYNTH-B24', '2', 'Short', 'synthetic-13'),
)
HEADER = ("sku", "delta", "reason", "client_row_id")
SYNTHETIC_SKUS = frozenset({"SYNTH-A12", "SYNTH-B24"})
ROW = ("SYNTH-A12", "+1", "Synthetic reason", "synthetic-id")


def csv_bytes(*rows):
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(HEADER)
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


class ImportTests(unittest.TestCase):
    def validate(self, source, **options):
        return validate_import_csv(source, **({"known_skus": SYNTHETIC_SKUS} | options))

    def test_synthetic_fixture_bytes_and_exact_row_reconciliation(self):
        source = csv_bytes(*FIXTURE_ROWS).replace(b"\r\n", b"\n")
        self.assertEqual(
            sha256(source.replace(b"\r\n", b"\n")).hexdigest(),
            "42453b0f765fcf1e392a0f3ca2ccef30ab963c47a81cb716609023263b96429f",
        )
        result = self.validate(source)
        self.assertEqual(result.file_sha256, sha256(source).hexdigest())
        self.assertEqual(result, self.validate(source))
        self.assertEqual((result.source_rows, result.valid_rows), (13, 10))
        self.assertEqual([row.source_row for row in result.rows], list(range(1, 14)))
        self.assertEqual([row.payload.delta for row in result.rows[:10]], [3, -1, 8, -2, 12, -7, 4, 15, -6, 1])
        self.assertEqual(result.rows[0].row_sha256, "a987bb6eb8db4ba876a313916038da71c226d417c626b5b1aa0403829bb4218b")
        self.assertEqual(result.rows[2].payload.reason, "Synthetic audit, shelf count")
        self.assertEqual([row.error_code for row in result.rows[10:]], ["UNKNOWN_SKU", "INVALID_DELTA", "INVALID_REASON"])
        self.assertTrue(all(row.payload is None for row in result.rows[10:]))

    def test_exact_file_byte_bound_and_invalid_encoding(self):
        ceiling = 5 * 1024 * 1024
        invalid_encoding = b"\xff" * ceiling
        with self.assertRaisesRegex(ImportFileError, "^INVALID_ENCODING$"):
            self.validate(invalid_encoding)
        with self.assertRaisesRegex(ImportFileError, "^FILE_TOO_LARGE$"):
            self.validate(invalid_encoding + b"\xff")

    def test_exact_row_limit_counts_invalid_rows(self):
        rows = ((),) + (ROW,) * 999
        result = self.validate(csv_bytes(*rows))
        self.assertEqual((result.source_rows, result.valid_rows), (1000, 999))
        self.assertEqual(result.rows[0].error_code, "ROW_COLUMN_COUNT")
        with self.assertRaisesRegex(ImportFileError, "^TOO_MANY_ROWS$"):
            self.validate(csv_bytes(*rows, ()))

    def test_file_errors_hide_content_and_do_not_return_partial_rows(self):
        for source, expected in (
            (b"", "INVALID_HEADER"),
            (b"delta,sku,reason,client_row_id\r\n", "INVALID_HEADER"),
            (b"sku,delta,reason,reason\n", "INVALID_HEADER"),
            (csv_bytes(ROW) + b'SYNTH-A12,2,"Synthetic unterminated field', "MALFORMED_CSV"),
            (csv_bytes(ROW) + b'SYNTH-A12,2,"Synthetic reason"suffix,row\r\n', "MALFORMED_CSV"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ImportFileError, f"^{expected}$"):
                self.validate(source)
        empty = self.validate(csv_bytes())
        self.assertEqual((empty.source_rows, empty.valid_rows), (0, 0))

    def test_bom_quotes_multiline_and_duplicate_values_preserve_record_identity(self):
        reason = 'Synthetic "audit", café\r\nsecond line '
        row = ("SYNTH-A12", "-2", reason, "synthetic-repeat")
        source = csv_bytes(row, row)
        plain = self.validate(source)
        with_bom = self.validate(b"\xef\xbb\xbf" + source)
        self.assertNotEqual(plain.file_sha256, with_bom.file_sha256)
        self.assertEqual(plain.rows, with_bom.rows)
        first, second = plain.rows
        self.assertEqual((first.source_row, second.source_row), (1, 2))
        self.assertEqual(first.row_sha256, second.row_sha256)
        self.assertEqual(first.client_row_id, "synthetic-repeat")
        self.assertEqual(first.payload, AdjustmentPayload("SYNTH-A12", -2, reason))
        self.assertNotIn("Synthetic", repr(first))
        self.assertNotIn("synthetic-repeat", repr(first))

    def test_enforces_row_shape_field_lengths_and_workflow_policy(self):
        limits = AdjustmentLimits(maximum_absolute_delta=5, minimum_reason_length=15)
        sku = "S" * 80
        malformed = [
            (("", *ROW[1:]), "INVALID_SKU"),
            ((f"{sku}S", *ROW[1:]), "INVALID_SKU"),
            (("synth-a12", *ROW[1:]), "UNKNOWN_SKU"),
            (("SYNTH-A12\x00", *ROW[1:]), "INVALID_SKU"),
            ((ROW[0], "-6", *ROW[2:]), "INVALID_DELTA"),
            ((ROW[0], ROW[1], "  short         ", ROW[3]), "INVALID_REASON"),
            ((ROW[0], ROW[1], "x" * 1001, ROW[3]), "INVALID_REASON"),
            ((ROW[0], ROW[1], "synthetic\x00 reason", ROW[3]), "INVALID_REASON"),
            ((*ROW[:3], "x" * 129), "INVALID_CLIENT_ROW_ID"),
            ((*ROW[:3], " "), "INVALID_CLIENT_ROW_ID"),
            ((*ROW[:3], "x\x00y"), "INVALID_CLIENT_ROW_ID"),
            (ROW[:3], "ROW_COLUMN_COUNT"),
            ((*ROW, "extra"), "ROW_COLUMN_COUNT"),
        ]
        boundary = (sku, "-5", "x" * 1000, "r" * 128)
        result = self.validate(
            csv_bytes(boundary, *(row for row, _ in malformed)), known_skus=SYNTHETIC_SKUS | {sku}, limits=limits,
        )
        self.assertEqual(result.valid_rows, 1)
        self.assertEqual(result.rows[0].payload, AdjustmentPayload(sku, -5, "x" * 1000))
        self.assertEqual([row.error_code for row in result.rows[1:]], [code for _, code in malformed])

    def test_accepts_only_bounded_signed_decimal_integers(self):
        accepted = ("10000", "-10000", "+10000")
        rejected = ("10001", "-10001", "0", "-0", "+0", " 1", "1 ", "1.0", "1e2", "1_0", "١", "01", "9" * 5000)
        rows = tuple((ROW[0], delta, *ROW[2:]) for delta in (*accepted, *rejected))
        result = self.validate(csv_bytes(*rows))
        self.assertEqual([row.payload.delta for row in result.rows[:3]], [10000, -10000, 10000])
        self.assertEqual([row.error_code for row in result.rows[3:]], ["INVALID_DELTA"] * len(rejected))
        for limits in ((0, 10), (10001, 10), (1, 9), (1, 101), (True, 10)):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                AdjustmentLimits(*limits)
