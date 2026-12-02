"""CurrencyConversionCommand (0x0056): Andermant -> Glyphs of Power."""

import threading
import unittest
from unittest.mock import Mock

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.currency_protocol import (
    CurrencyConversion,
    decode_currency_conversion,
    encode_currency_conversion,
)
from dso_server.protocol.player_init_protocol import CurrencyChanged
from dso_server.runtime.transport import Session
from dso_server.services.character_server import CharacterServer  # noqa: F401
from dso_server.services.commerce import (
    CommerceService,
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
        # 75,242,608 glyphs at 1.9 per Andermant; the client truncates the
        # fractional Andermant instead of rounding the quote up.
        self.assertEqual(_andermant_cost_for_glyphs(75_242_608, 1.9), 39_601_372)

    def test_workbench_quote_matches_the_price_the_panel_showed(self):
        # Live rejection (Blood Rune Amulet 55 -> 56): the workbench quoted
        # 2,726,351 glyphs at Smith PriceFactor 10 and displayed 272,635
        # Andermant. The wallet held exactly 272,635, but the server asked for
        # 272,636 and refused the conversion.
        self.assertEqual(_andermant_cost_for_glyphs(2_726_351, 10.0), 272_635)
        # Same figure for the whole-number and sub-Andermant edges.
        self.assertEqual(_andermant_cost_for_glyphs(2_726_350, 10.0), 272_635)
        self.assertEqual(_andermant_cost_for_glyphs(2_726_359, 10.0), 272_635)

    def test_commerce_and_protocol_agree_on_the_quote(self):
        from dso_server.protocol.item_upgrade_protocol import (
            _andermant_cost_for_glyphs as protocol_quote,
        )

        for glyphs in (1, 9, 19, 2_726_351, 75_242_608):
            for factor in (1.0, 1.9, 3.2, 10.0):
                self.assertEqual(
                    _andermant_cost_for_glyphs(glyphs, factor),
                    protocol_quote(glyphs, factor),
                    msg=f"{glyphs} glyphs at {factor}",
                )


    def test_static_database_exposes_a_positive_rate(self):
        factor = _andermant_glyph_conversion_factor(DEFAULT_STATIC_DB_PATH)
        self.assertGreater(factor, 0)


class WorkbenchBuyNowTests(unittest.TestCase):
    """The panel's Buy Now must settle at the price the panel displayed."""

    def _session(self, andermant: int, glyphs: int) -> Session:
        session = Session(("127.0.0.1", 47619), Mock())
        session.flow_lock = threading.RLock()
        session.gameplay_currency_state = CurrencyChanged(
            andermant, 1000, (0, 0, 0), glyphs, False
        )
        session.gameplay_character = Mock(character_id=7)
        session.gameplay_remote_actor_id = 1
        session.gameplay_inventory = None
        session.gameplay_pending_item_upgrade_conversion = None
        session.gameplay_pending_item_upgrade_glyph_quote = None
        session.gameplay_client_command_state = {}
        session.gameplay_interaction_npc_shop_id = "smith"
        return session

    def _convert(self, session: Session, glyphs: int) -> None:
        service = CommerceService()
        service.static_database_path = DEFAULT_STATIC_DB_PATH
        service._handle_currency_conversion(
            session, encode_currency_conversion(CurrencyConversion(glyphs))[0]
        )

    def test_wallet_holding_the_displayed_price_buys_the_glyphs(self):
        # Blood Rune Amulet 55 -> 56: 2,726,351 glyphs, panel price 272,635.
        session = self._session(andermant=272_635, glyphs=0)
        self._convert(session, 2_726_351)

        currency = session.gameplay_currency_state
        self.assertEqual(currency.currency_type, 0)
        self.assertEqual(currency.delta, 2_726_351)

    def test_one_andermant_short_of_the_displayed_price_is_still_refused(self):
        session = self._session(andermant=272_634, glyphs=0)
        self._convert(session, 2_726_351)

        currency = session.gameplay_currency_state
        self.assertEqual(currency.currency_type, 272_634)
        self.assertEqual(currency.delta, 0)


if __name__ == "__main__":
    unittest.main()
