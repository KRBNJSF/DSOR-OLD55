from __future__ import annotations

from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from dso_server.paths import (
    DEFAULT_STATIC_DB_PATH,
)
from dso_server.services.character_server import CharacterServer
from dso_server.services.player_owned_resolution_dispatch import (
    PlayerOwnedResolutionDispatchService,
)
from dso_server.services.player_progression import (
    load_player_progression_catalog,
)
from dso_server.runtime.player_level import PLAYER_LEVEL_CAP
from dso_server.runtime.transport import Session


class _FakeSocket:
    def __init__(self) -> None:
        self.sent = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))


def _status(effect_id: int, *, stack_index: int = 0, values=()):
    return SimpleNamespace(
        effect_id=effect_id,
        field_18=stack_index,
        values=tuple(values),
    )


class PlayerProgressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_player_progression_catalog(
            DEFAULT_STATIC_DB_PATH
        )
        from dso_server.protocol.talent_protocol import TalentDatabase
        cls.talent_database = TalentDatabase(DEFAULT_STATIC_DB_PATH)

    def test_monster_reward_uses_level_rank_and_difficulty_tables(self):
        def expected(template_id, level, rank_id='', difficulty=0):
            source = self.catalog.monster_sources[template_id]
            level_factor = self.catalog._nearest_factor(
                self.catalog.monster_level_factors, level
            )
            rank_factor = self.catalog.rank_factors.get(
                rank_id or source.authored_rank_id, 1.0
            )
            difficulty_factor = self.catalog._nearest_factor(
                self.catalog.difficulty_factors, difficulty
            )
            return round(
                source.coefficient
                * level_factor
                * rank_factor
                * difficulty_factor
            )

        norsegnome = 'b1201_s_gen_norsegnome'
        normal_xp = self.catalog.monster_kill_xp(
            norsegnome, monster_level=31, rank_id='Rank_monster',
            map_difficulty=0,
        )
        self.assertEqual(normal_xp, expected(norsegnome, 31, 'Rank_monster'))
        self.assertEqual(
            self.catalog.monster_kill_xp(
                norsegnome, monster_level=31, rank_id='Rank_monster',
                map_difficulty=3,
            ),
            expected(norsegnome, 31, 'Rank_monster', 3),
        )
        herold = 'a0604_normal_g_Herold'
        authored_rank = self.catalog.monster_sources[herold].authored_rank_id
        self.assertEqual(
            self.catalog.monster_kill_xp(
                herold, monster_level=30, rank_id=authored_rank,
            ),
            expected(herold, 30, authored_rank),
        )

    def test_progression_crosses_levels_and_stops_at_authored_cap(self):
        levels = self.catalog.player_level_xp['mage']
        cap = min(PLAYER_LEVEL_CAP, max(levels))
        transition = self.catalog.advance_player(
            class_id=1,
            current_level=30,
            current_xp=levels[30],
            amount=levels[31] - levels[30] + 10,
        )
        self.assertIsNotNone(transition)
        self.assertEqual(transition.level, 31)
        self.assertEqual(transition.xp, levels[31] + 10)
        self.assertTrue(transition.level_up)

        capped = self.catalog.advance_player(
            class_id=1,
            current_level=cap - 1,
            current_xp=levels[cap - 1],
            amount=0xFFFFFFFF,
        )
        self.assertEqual(capped.level, cap)
        self.assertEqual(capped.xp, levels[cap])
        self.assertEqual(capped.next_level_base_xp, levels[cap] + 1)
        self.assertIsNone(self.catalog.advance_player(
            class_id=1,
            current_level=cap,
            current_xp=levels[cap],
            amount=1000,
        ))

    def test_runtime_award_applies_stacked_active_xp_gain(self):
        sock = _FakeSocket()
        session = Session(('127.0.0.1', 44000), sock)
        levels = self.catalog.player_level_xp['mage']
        session.connected = True
        session.gameplay_chase_generation = 7
        session.gameplay_character = SimpleNamespace(
            character_id=200_000_001,
            class_id=1,
            level=30,
            progression_u32=levels[30],
        )
        session.gameplay_talent_category_points = (
            levels[30], 0, 0, 0
        )
        # The current DB's 100% booster plus a 25% group boost give 2.25x.
        session.gameplay_runtime_status_effects = {
            1: (_status(
                self.talent_database.status_effect_wire_id(
                    'XPGainBuff_xp_booster_100'
                ),
                values=(1.0,),
            ), time.perf_counter() + 60.0),
            2: (_status(
                self.talent_database.status_effect_wire_id('group_boost'),
                values=(0.25,),
            ), time.perf_counter() + 60.0),
        }
        monster = SimpleNamespace(
            template_id='b1201_s_gen_norsegnome',
            level=31,
            rank_id='Rank_monster',
        )

        awarded = CharacterServer._award_monster_kill_xp(
            session,
            (monster,),
            database_path=DEFAULT_STATIC_DB_PATH,
        )

        base_award = self.catalog.monster_kill_xp(
            monster.template_id,
            monster_level=monster.level,
            rank_id=monster.rank_id,
            map_difficulty=0,
        )
        expected_award = int(base_award * 2.25 + 0.5)
        self.assertEqual(awarded, expected_award)
        self.assertEqual(
            session.gameplay_character.progression_u32,
            levels[30] + expected_award,
        )
        self.assertEqual(
            session.gameplay_talent_category_points[0],
            levels[30] + expected_award,
        )
        self.assertEqual(len(sock.sent), 1)

    def test_owned_lethal_results_delegate_to_shared_xp_award(self):
        order = []
        monster = SimpleNamespace(
            template_id='test_monster', level=30, rank_id='Rank_monster'
        )
        combat = SimpleNamespace(monsters={10: monster})
        owner = SimpleNamespace(
            gameplay_character=SimpleNamespace(class_id=1, level=30),
            gameplay_monster_encounter=SimpleNamespace(
                static_database_path=DEFAULT_STATIC_DB_PATH
            ),
            gameplay_world_loot_allocator=None,
            gameplay_presence_callback=lambda _session, event: order.append(
                event[0] if isinstance(event, tuple) else event
            ),
        )
        resolution = SimpleNamespace(
            source_actor_id=100,
            attacker_actor_id=100,
            target_actor_id=10,
            killed=True,
            position=(0.0, 0.0, 0.0),
        )
        with (
            patch.object(
                CharacterServer, '_apply_player_damage_healing',
                return_value=0,
            ),
            patch.object(
                CharacterServer, '_award_monster_kill_xp',
                side_effect=lambda *_args, **_kwargs: order.append('xp') or 1,
            ) as award,
        ):
            PlayerOwnedResolutionDispatchService._dispatch_player_owned_resolutions(
                combat, {100: owner}, (resolution,)
            )
        award.assert_called_once_with(
            owner,
            (monster,),
            database_path=DEFAULT_STATIC_DB_PATH,
        )
        # The map-event kill notification follows the XP award so signal
        # effects never run ahead of the kill's own resolution.
        self.assertEqual(
            order, ['player_combat_resolution', 'xp', 'monsters_killed']
        )


if __name__ == '__main__':
    unittest.main()
