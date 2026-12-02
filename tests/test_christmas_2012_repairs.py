"""Christmas rewards and Summit population from the shipped R225 content."""

import json
import random
from collections import Counter

from dso_server.gameplay.event_system import load_event_catalog
from dso_server.gameplay.holdground import holdground_actor_ids
from dso_server.gameplay.local_monster_state import load_local_monster_encounter
from dso_server.gameplay.local_map_state import load_local_map_exits
from dso_server.gameplay.map_event_state import load_map_event_content
from dso_server.gameplay.monster_loot_settings import configured_boss_drops
from dso_server.gameplay.moon_attire import WINTER_ATTIRE
from dso_server.gameplay.quest_content import load_quest_catalog
from dso_server.paths import DEFAULT_QUESTS_PATH, DEFAULT_STATIC_DB_PATH
from dso_server.protocol.chest_loot_protocol import roll_chest_contents
from dso_server.protocol.reward_protocol import LOCAL_OCP_OFFERS, resolve_ocp_booking_reward
from dso_server.protocol.gameplay_protocol import NewMonsterServerCommand
from dso_server.services.quest_holdgrounds import resolve_holdground
from dso_server.services.quests import QuestService
from types import SimpleNamespace


SUMMIT = "e_b1205_dun_chr_2012_02"


def test_winter_present_equipment_inherits_its_difficulty_tier():
    for difficulty in (2, 3, 4):
        equipment = [
            roll_chest_contents(
                DEFAULT_STATIC_DB_PATH,
                f"e_chr_progress_box_rare_Diff_{difficulty:02d}",
                player_level=55, class_name="mage", rng=random.Random(seed),
            ).rewards[0]
            for seed in range(12)
        ]
        equipment = [reward for reward in equipment if reward.appearance]
        assert equipment
        assert all(reward.item_tier is not None for reward in equipment)
        assert all(reward.item_tier > 0 for reward in equipment)


def test_big_paws_exclusive_rewards_are_optional_and_class_specific(tmp_path):
    schedule = tmp_path / "events.json"
    schedule.write_text(json.dumps({"events": []}), encoding="utf-8")
    catalog = load_event_catalog(DEFAULT_STATIC_DB_PATH, schedule)

    def drops(monster, rank, seed):
        return catalog.map_loot_drops(
            map_id=SUMMIT, monster_template_id=monster,
            monster_rank=rank, monster_level=55,
            class_name="mage", rng=random.Random(seed),
        )

    assert not any(drops("e_chr_b1205_normal_norsegnome_01", "monster_event", seed)
                   for seed in range(100))
    counts = Counter(
        reward.item_id
        for seed in range(1000)
        for reward in drops("e_chr_boss_big_paws", "worldboss_event_specialLoot", seed)
    )
    assert set(counts) == {
        "mage_unique_backitem_christmas_bag",
        "mage_unique_2h_staff_christmas_bear_set",
        "mage_unique_backitem_christmas_bear_set",
    }
    assert all(60 <= count <= 140 for count in counts.values())
    assert not drops("e_chr_boss_big_paws", "worldboss_event_specialLoot", 0)
    generic_pool = configured_boss_drops(
        DEFAULT_STATIC_DB_PATH, SUMMIT, class_name="mage", item_level=55,
    )
    assert not {item for item, _chance in generic_pool} & set(counts)


def test_winter_attire_ocp_offer_resolves_for_every_class():
    offer, = (offer for offer in LOCAL_OCP_OFFERS
              if offer.product_key == WINTER_ATTIRE.product_key)
    assert offer.price == 1.0
    for class_id, class_name in enumerate(("warrior", "mage", "ranger", "dwarf")):
        reward = resolve_ocp_booking_reward(
            WINTER_ATTIRE.product_key, "external", class_id=class_id,
        )
        assert reward.item_id == f"costume_event_pass_xmas_{class_name}"


def test_kingshill_sewer_and_silver_mine_gates_wait_for_live_event():
    def destinations(flags):
        return {exit.destination_map_id for exit in load_local_map_exits(
            DEFAULT_STATIC_DB_PATH, "a0200_kingscity",
            active_event_flags=frozenset(flags),
        )}

    seasonal = {"e_khs_01_dun_01", "e_ks_01_sewers_01_diff_00"}
    assert not destinations(()) & seasonal
    assert not destinations(("kingshill_sewers_01",)) & seasonal
    assert seasonal <= destinations(("event_kingshill_sewers_01",))


def test_stale_character_flags_cannot_reopen_sewer_event_gates():
    fake = SimpleNamespace(
        _event_catalog=lambda: SimpleNamespace(active_template_ids=lambda: frozenset()),
        _quest_filter_newmoon_portal_flags=lambda _s, flags, **_kw: flags,
        _quest_filter_fullmoon_bloodmoon_portal_flags=lambda _s, flags, **_kw: flags,
    )
    session = SimpleNamespace(gameplay_map="a0200_kingscity")
    flags = QuestService._quest_filter_character_portal_flags(
        fake, session,
        {"event_kingshill_sewers_01", "kingshill_sewers_01", "christmas_2012"},
    )
    assert flags == {"christmas_2012"}


def test_summit_event_trigger_and_props_are_loaded():
    content = load_map_event_content(DEFAULT_STATIC_DB_PATH, SUMMIT)
    assert {volume.trigger_id for volume in content.trigger_volumes} == {
        "BOSS_start_trigger",
    }
    assert len(content.props) == 46


def test_summit_density_does_not_copy_champion_templates():
    encounter = load_local_monster_encounter(
        DEFAULT_STATIC_DB_PATH, SUMMIT, monster_level=55,
        active_event_flags=frozenset({"christmas_2012"}),
    )
    monsters = [command.value for command in encounter.spawn_batch.commands
                if isinstance(command, NewMonsterServerCommand)]
    assert encounter.spawn_area_monster_count > 0
    assert sum(monster.template_id.startswith("e_chr_b1205_normal_")
               for monster in monsters) > 50
    assert sum("_champion_" in monster.template_id for monster in monsters) < 10
    assert sum(monster.rank == "champion" for monster in monsters) == 4
    assert sum(monster.template_id == "e_chr_boss_big_paws"
               for monster in monsters) == 1


def test_christmas_defense_has_a_complete_nine_wave_plan():
    quest = load_quest_catalog(DEFAULT_QUESTS_PATH).quest(
        "e-b2105-YellowSnowIsNoGo-01-n"
    )
    binding = next(task.holdgrounds[0] for task in quest.tasks if task.holdgrounds)
    actor_ids = holdground_actor_ids(
        DEFAULT_STATIC_DB_PATH, "e_b1205_dun_chr_2012_01", binding.actor,
    )
    assert len(actor_ids) == 1
    plan = resolve_holdground(
        SimpleNamespace(static_database_path=DEFAULT_STATIC_DB_PATH),
        SimpleNamespace(
            gameplay_map="e_b1205_dun_chr_2012_01",
            gameplay_map_event_runtime=SimpleNamespace(scaling_difficulty=0),
        ),
        binding, npc_actor_id=actor_ids[0],
    )
    assert len(plan.waves) == 9
    assert all(len(wave.spawns) == 6 for wave in plan.waves)
