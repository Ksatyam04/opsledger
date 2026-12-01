"""Synthetic golden vectors for the OpsLedger JSON byte contract."""

from decimal import Decimal
import unittest

from backend.app.canonical import canonical_json, canonical_sha256


class CanonicalTests(unittest.TestCase):
    def test_adjustment_golden_bytes_and_digest(self):
        payload = {"sku": "SYNTH-A12", "reason": "Café 📦", "delta": -3}
        expected = b'{"delta":-3,"reason":"Caf\\u00e9 \\ud83d\\udce6","sku":"SYNTH-A12"}'
        self.assertEqual(canonical_json(payload), expected)
        self.assertEqual(canonical_sha256(payload), "399e13caa5e104bc08ac065688d752f63f2ab8b8f501cbc63c13523c57ad2fdc")
        self.assertEqual(canonical_sha256(dict(reversed(list(payload.items())))), canonical_sha256(payload))
        self.assertNotEqual(canonical_sha256({**payload, "delta": -2}), canonical_sha256(payload))
        self.assertNotEqual(canonical_sha256({**payload, "reason": "Cafe\u0301 📦"}), canonical_sha256(payload))

    def test_membership_receipt_stays_compatible(self):
        payload = {"user_id": "00000000-0000-0000-0000-000000000020", "role": "editor", "active": True}
        self.assertEqual(canonical_sha256(payload), "ed364e545eba11593232345fa2b53e7a254fc5661e99ca102752af64257f902e")

    def test_nested_sorting_uses_code_points_and_preserves_array_order(self):
        value = {"z": [{"📦": 2, "\ue000": 1}, None, -9007199254740991, True], "a": []}
        self.assertEqual(
            canonical_json(value),
            b'{"a":[],"z":[{"\\ue000":1,"\\ud83d\\udce6":2},null,-9007199254740991,true]}',
        )
        self.assertNotEqual(canonical_sha256([1, 2]), canonical_sha256([2, 1]))
        self.assertEqual(canonical_json(9007199254740991), b"9007199254740991")

    def test_rejects_ambiguous_or_non_json_inputs(self):
        cyclic = []
        cyclic.append(cyclic)
        for value in (1.0, float("nan"), Decimal("1.00"), 9007199254740992, {1: "value"}, (1,), "\ud800", cyclic):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_json(value)
