"""Socket item stats are resolved against the bundled Release 225 catalog."""

import pytest

from dso_server.gameplay.player_combat_stats import (
    CombatModifier, _calculate_player_combat_stats, prime_player_combat_database,
)
from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.protocol.inventory_codec import InventoryInfo, ItemInfo
from dso_server.protocol.socket_effect_protocol import SocketEffectDatabase


@pytest.fixture(scope="module")
def database():
    return prime_player_combat_database(DEFAULT_STATIC_DB_PATH)


def inventory(*socket_groups):
    return InventoryInfo(
        items=[ItemInfo(
            item_id=i + 1,
            item_level=100,
            template_id="all_basic_amulet_01",
            socketed_templates=list(group),
        ) for i, group in enumerate(socket_groups)],
        equipment_slots={i + 1: (7 + i,) for i in range(len(socket_groups))},
    )


def stats(database, inv, sources=()):
    return _calculate_player_combat_stats(
        database, class_name="mage", level=100, inventory=inv,
        modifier_sources=tuple(sources),
    )


def test_sapphire_gem_adds_skill_speed(database):
    empty = stats(database, inventory(()))
    socketed = stats(database, inventory(("gem_sapphire_i",)))
    assert socketed.attack_speed - empty.attack_speed == pytest.approx(0.14)


def test_combined_jewel_adds_damage_critical_and_armor(database):
    plain = stats(database, inventory(()))
    combined = stats(database, inventory(("jewel_armor_critRating_damage_epic",)))
    assert combined.minimum_damage - plain.minimum_damage == pytest.approx(90)
    assert combined.critical_rating > plain.critical_rating
    assert combined.armor_rating - plain.armor_rating == pytest.approx(375)


def test_movement_rune_uses_movement_channel(database):
    empty = stats(database, inventory(()))
    socketed = stats(database, inventory(("unique_gem_faster_run_03",)))
    assert socketed.movement_speed - empty.movement_speed == pytest.approx(0.2)
    assert socketed.attack_speed == empty.attack_speed


def test_unworn_container_socket_does_not_change_stats(database):
    inv = inventory(("gem_ruby_i",))
    inv.equipment_slots = {}
    plain = stats(database, inventory(()))
    assert stats(database, inv).minimum_damage == plain.minimum_damage


def test_combined_ice_rune_contributes_health_and_resistance(database):
    sources = (CombatModifier("Resistance", ("100", "absolute", "Ice")),)
    plain = stats(database, inventory(()), sources)
    combined = stats(database, inventory(("e_chr_unique_gem_complete_03",)), sources)
    assert combined.maximum_health == round(plain.maximum_health * 1.07)
    assert dict(combined.resistance_ratings)["ice"] == pytest.approx(107)


def test_jewel_damage_and_rune_currency_drop_programs(database):
    plain = stats(database, inventory(()))
    ruby = stats(database, inventory(("gem_ruby_i",)))
    assert ruby.minimum_damage == pytest.approx(plain.minimum_damage + 60)

    inv = inventory(("unique_gem_wisdom_find_03",))
    sockets = SocketEffectDatabase(DEFAULT_STATIC_DB_PATH).evaluate_inventory(inv)
    assert sockets.drop_amount_bonus("money_gc") == pytest.approx((5, 0))
