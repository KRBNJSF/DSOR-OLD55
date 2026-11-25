"""CurrencyConversionCommand (0x0056): Andermant -> Glyphs of Power."""

import unittest

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.currency_protocol import (
    CurrencyConversion,
    decode_currency_conversion,
    encode_currency_conversion,
)
from dso_server.services.commerce import (
    _andermant_cost_for_glyphs,
    _andermant_glyph_conversion_factor,
)


class CurrencyConversionTests(unittest.TestCase):
    def test_captured_payload_round_trips(self):
        captured = bytes.fromhex("8b5600701c7c04")
        request = decode_currency_conversion(captured)
        self.assertEqual(request, CurrencyConversion(75_242_608))
        self.assertEqual(
            encode_currency_conversion(request)[0], captured
        )

    def test_cost_uses_the_glyph_rate(self):
        self.assertEqual(_andermant_cost_for_glyphs(1, 1.9), 1)
        self.assertEqual(_andermant_cost_for_glyphs(19, 1.9), 10)
        # 75,242,608 glyphs at 1.9 per Andermant.
        self.assertEqual(_andermant_cost_for_glyphs(75_242_608, 1.9), 39_601_373)

    def test_static_database_exposes_a_positive_rate(self):
        factor = _andermant_glyph_conversion_factor(DEFAULT_STATIC_DB_PATH)
        self.assertGreater(factor, 0)


if __name__ == "__main__":
    unittest.main()
