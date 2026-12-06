import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from dso_server.paths import DEFAULT_STATIC_DB_PATH
from dso_server.gameplay.boss_encounter_policy import (
    _is_concrete_boss,
    is_boss_rank,
    resolve_boss_template_id,
)
from dso_server.gameplay.local_combat_state import LocalCombatState
from dso_server.gameplay.local_monster_state import (
    _RUNTIME_SKILL_ALIASES,
    _load_monster,
    _load_runtime_template,
    load_local_monster_encounter,
    load_monster_permanent_status_effects,
)
from dso_server.protocol.combat_protocol import (
    SHIFTED_SKILL_COMMAND,
    SKILL_COMMAND,
    TARGET_POINT_BULLET_SKILL_COMMAND,
)
from dso_server.gameplay.local_combat_state import MonsterAttack
from dso_server.protocol.gameplay_protocol import (
    StatusEffect,
    StatusEffectServerCommand,
)


def _map_boss_templates(static_path):
    """Collect every boss named by any authored map spawn phase or tier."""

    result = set()
    for map_path in sorted((Path(static_path).parent.parent / "maps").glob("*.db4")):
        try:
            with sqlite3.connect(
                f"file:{map_path.as_posix()}?mode=ro", uri=True,
            ) as database:
                rows = database.execute(
                    "SELECT rowid, Transform, NpcId, "
                    "COALESCE(EventSetRow, -1) "
                    "FROM _Instance_SpawnPoint "
                    "WHERE TRIM(COALESCE(NpcId, ''))<>'' "
                    "AND COALESCE(AlliedToPlayer, 0)=0"
                ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            template_id = str(row[2])
            boss_id = resolve_boss_template_id(static_path, template_id)
            if boss_id and _is_concrete_boss(static_path, boss_id):
                result.add(boss_id)
    return tuple(sorted(result))


def _status_minion_targets(database, encoded_effects):
    targets = set()
    for encoded in str(encoded_effects or "").split(";"):
        effect_id = encoded.partition(",")[0].strip()
        if not effect_id:
            continue
        row = database.execute(
            "SELECT COALESCE(StartModifiers, '') "
            "FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
            (effect_id,),
        ).fetchone()
        for modifier in str(row[0] if row else "").split(";"):
            kind, separator, arguments = modifier.partition(":")
            if not separator or kind.strip().casefold() != "minion":
                continue
            target = arguments.partition(",")[0].strip()
            if target:
                targets.add(target)
    return targets


def _status_effect_ids(encoded_effects):
    return {
        item.partition(",")[0].strip()
        for item in str(encoded_effects or "").split(";")
        if item.partition(",")[0].strip()
    }


class BossEncounterRuntimeTests(unittest.TestCase):
    def setUp(self):
        encounter = load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH,
            "b1201_pve",
            include_spawn_areas=False,
        )
        self.assertIsNotNone(encounter)
        self.encounter = encounter
        self.state = LocalCombatState(
            encounter,
            player_actor_id=1,
            player_health=1000,
        )
        self.actor_id = encounter.actor_ids[0]

    def _use_template(self, template_id, rank="worldboss"):
        monster = self.state.monsters[self.actor_id]
        self.state.monsters[self.actor_id] = replace(
            monster, template_id=template_id, rank_id=rank,
        )
        self.state.monster_status_effects[self.actor_id] = {}
        self.state.monster_incident_fired_effects.pop(self.actor_id, None)
        return self.state.monsters[self.actor_id]

    def test_boss_rank_spellings_match_static_and_wire_values(self):
        for value in (
            "boss",
            "worldboss",
            "worldboss_parallelWorld",
            "Rank_boss",
            "Rank_worldboss_scalingDungeon",
        ):
            with self.subTest(value=value):
                self.assertTrue(is_boss_rank(value))
        self.assertFalse(is_boss_rank("sentinel"))

    def test_boss_room_spawn_policy_keeps_one_heredur(self):
        encounter = load_local_monster_encounter(
            DEFAULT_STATIC_DB_PATH,
            "a0204_boss",
            include_spawn_areas=False,
            active_event_flags=frozenset({"BOSS_spawn"}),
        )
        self.assertIsNotNone(encounter)
        self.assertEqual(len(encounter.actor_ids), 1)
        template_id = encounter.spawn_batch.commands[0].value.template_id
        self.assertNotIn("spawner", template_id.casefold())

    def test_heredur_break_gate_opens_in_phase_two_and_closes_in_phase_three(self):
        monster = self._use_template("boss_heredur", "worldboss_parallelWorld")
        permanent = load_monster_permanent_status_effects(
            DEFAULT_STATIC_DB_PATH, "boss_heredur", self.actor_id,
        )
        self.state._seed_monster_permanent_status_effects((
            StatusEffectServerCommand(
                StatusEffect(True, permanent), self.actor_id,
            ),
        ), actor_ids=(self.actor_id,))
        with sqlite3.connect(
            f"file:{Path(DEFAULT_STATIC_DB_PATH).as_posix()}?mode=ro", uri=True
        ) as database:
            armor_break = LocalCombatState._load_victim_status_effects(
                database, "debuff_armor_relative",
            )[0]
            resistance_break = LocalCombatState._load_victim_status_effects(
                database, "debuff_resist_fire_relative",
            )[0]

        self.assertIn("boss_phase_01", self.state.monster_status_effects[self.actor_id])
        self.assertTrue(self.state.monster_status_effect_blocked(
            self.actor_id, armor_break.resource_id, now=100.0,
        ))
        self.assertTrue(self.state.monster_status_effect_blocked(
            self.actor_id, resistance_break.resource_id, now=100.0,
        ))
        self.assertEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Physical", now=100.0,
            ),
            1.0,
        )
        self.assertFalse(self.state._monster_hidden_skill_unlocked(
            self.actor_id, "pw_heredur_base_frostexplosion", now=99.0,
        ))

        self.state._apply_monster_incident_events(
            self.actor_id, ("damaged",),
            previous_health=monster.maximum_health,
            current_health=monster.maximum_health - 1,
            damage=1, now=100.0, cast_id=1, source_actor_id=1,
        )
        active = self.state.monster_status_effects[self.actor_id]
        self.assertNotIn("boss_phase_01", active)
        self.assertIn("boss_phase_02", active)
        self.assertFalse(self.state.monster_status_effect_blocked(
            self.actor_id, armor_break.resource_id, now=100.0,
        ))
        self.assertFalse(self.state.monster_status_effect_blocked(
            self.actor_id, resistance_break.resource_id, now=100.0,
        ))
        self.assertAlmostEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Physical", now=100.0,
            ),
            0.7,
        )
        self.assertTrue(self.state._monster_hidden_skill_unlocked(
            self.actor_id, "pw_heredur_base_frostexplosion", now=100.0,
        ))

        threshold = max(1, round(monster.maximum_health / 3.0))
        self.state._apply_monster_incident_events(
            self.actor_id, ("lowhealth",),
            previous_health=threshold + 1,
            current_health=threshold,
            damage=1, now=101.0, cast_id=2, source_actor_id=1,
        )
        self.assertIn(
            "boss_phase_03", self.state.monster_status_effects[self.actor_id],
        )
        self.assertAlmostEqual(
            self.state._monster_outgoing_damage_multiplier(
                self.actor_id, now=101.0,
            ),
            1.15,
        )
        self.assertTrue(self.state.monster_status_effect_blocked(
            self.actor_id, armor_break.resource_id, now=101.0,
        ))
        self.assertTrue(self.state.monster_status_effect_blocked(
            self.actor_id, resistance_break.resource_id, now=101.0,
        ))

    def test_player_armor_and_resistance_breaks_amplify_shared_mob_damage(self):
        """A debuff applied by one player affects every hit on that mob."""
        with sqlite3.connect(
            f"file:{Path(DEFAULT_STATIC_DB_PATH).as_posix()}?mode=ro", uri=True
        ) as database:
            armor_break, = LocalCombatState._load_victim_status_effects(
                database,
                "warrior_lacerating_strike_debuff_armor,C:1.0,D:5.0,$0:-0.85",
            )
            resistance_break, = LocalCombatState._load_victim_status_effects(
                database,
                "warrior_lacerating_strike_debuff_resistance,C:1.0,D:5.0,$0:-0.85",
            )

        self.assertEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Physical", now=100.0,
            ),
            1.0,
        )
        # The combat state is shared by party members. Applying these effects
        # with player 2 as their source still changes the next player's hit.
        self.state._record_monster_status_effects(
            self.actor_id,
            (armor_break, resistance_break),
            now=100.0,
            source_actor_id=2002,
        )
        self.assertAlmostEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Physical", now=104.9,
            ),
            1.85,
        )
        self.assertAlmostEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Fire", now=104.9,
            ),
            1.85,
        )
        self.assertAlmostEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Ice", now=104.9,
            ),
            1.85,
        )
        self.assertEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "DarkMagic", now=104.9,
            ),
            1.0,
        )
        self.assertEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Physical", now=105.1,
            ),
            1.0,
        )
        self.assertEqual(
            self.state.monster_incoming_damage_multiplier(
                self.actor_id, "Fire", now=105.1,
            ),
            1.0,
        )

    def test_incident_death_advances_gwenfara_and_minion_counts_are_honored(self):
        monster = self._use_template("e_bos_02_gwenfara_phase_01")
        self.state._apply_monster_incident_events(
            self.actor_id, ("die",),
            previous_health=1, current_health=0, damage=1,
            now=100.0, cast_id=10, source_actor_id=1,
        )
        death_requests = [
            request for _deadline, request in self.state._delayed_monster_summons
        ]
        self.assertEqual(
            [(request.template_id, request.amount) for request in death_requests],
            [("e_bos_02_gwenfara_phase_03", 1)],
        )
        self.assertTrue(death_requests[0].survives_caster_death)
        self.state.invalidate_monster_summons(self.actor_id)
        self.assertEqual(
            len(self.state._delayed_monster_summons), 1,
            "a death-phase summon must survive caster cleanup",
        )

        self._use_template("e_chr_2015_boss_krampus_challenge_01")
        skills = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH),
            "e_chr_2015_boss_krampus_challenge_01",
        )[0]
        summon = next(
            skill for skill in skills
            if skill.resource_id == "e_chr_2015_Boss_Summon"
        )
        self.assertTrue(summon.status_summon)
        self.assertTrue(summon.support)
        effects = self.state._load_monster_user_effects(summon)
        self.state._delayed_monster_summons.clear()
        self.state._queue_status_minion_effects(
            self.actor_id, effects, self.state.monster_positions[self.actor_id],
            0.0, 200.0,
        )
        requests = [
            request for _deadline, request in self.state._delayed_monster_summons
        ]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].template_id, "e_chr_2015_normal_andermight_minion_krampus_add")
        self.assertEqual(requests[0].amount, 6)

    def test_boss_runtime_loads_hidden_shifted_charge_and_damage_summon_skills(self):
        heredur = _load_runtime_template(Path(DEFAULT_STATIC_DB_PATH), "boss_heredur")[0]
        frost = next(
            skill for skill in heredur
            if skill.resource_id == "pw_heredur_base_frostexplosion"
        )
        self.assertTrue(frost.hidden)
        self.assertEqual(frost.command_id, SHIFTED_SKILL_COMMAND)

        bearach = _load_runtime_template(Path(DEFAULT_STATIC_DB_PATH), "boss_bearach")[0]
        tornado = next(
            skill for skill in bearach
            if skill.resource_id == "pw_bearach_base_tornado"
        )
        self.assertTrue(tornado.movement_skill)
        self.assertEqual(tornado.command_id, TARGET_POINT_BULLET_SKILL_COMMAND)

        gwenfara = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_hal_01_boss_gwenfara_phase_01",
        )[0]
        jump = next(
            skill for skill in gwenfara
            if skill.resource_id == "e_hal_01_castle_boss_attack_cast_aura"
        )
        self.assertTrue(jump.movement_skill)
        self.assertEqual(jump.command_id, SHIFTED_SKILL_COMMAND)

        big_paws = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_chr_boss_big_paws",
        )[0]
        charge = next(
            skill for skill in big_paws
            if skill.resource_id == "e_chr_2013_Miniboss03BearTornado"
        )
        self.assertTrue(charge.movement_skill)
        self.assertEqual(charge.command_id, TARGET_POINT_BULLET_SKILL_COMMAND)

        arachna = _load_runtime_template(Path(DEFAULT_STATIC_DB_PATH), "boss_arachna")[0]
        spider = next(
            skill for skill in arachna
            if skill.resource_id == "pw_arachna_base_summonmeteor"
        )
        self.assertTrue(spider.summon_template)
        self.assertGreater(spider.damage_modifier, 0.0)

    def test_khalys_teleport_variants_move_and_keep_the_authored_illusion_summons(self):
        static_path = Path(DEFAULT_STATIC_DB_PATH)
        skills = _load_runtime_template(static_path, "boss_khalys")[0]
        teleport_ids = {
            "boss_khalys_base_teleport",
            "boss_khalys_base_teleport_moreIllusions",
            "boss_khalys_base_teleport_moreIllusions2",
        }
        by_id = {skill.resource_id: skill for skill in skills}
        self.assertTrue(teleport_ids <= by_id.keys())

        with sqlite3.connect(static_path) as database:
            for skill_id in teleport_ids:
                skill = by_id[skill_id]
                self.assertTrue(skill.hidden)
                self.assertTrue(skill.movement_skill)
                self.assertEqual(skill.targeting_type, "Radius")
                self.assertEqual(skill.command_id, TARGET_POINT_BULLET_SKILL_COMMAND)
                effects = _status_effect_ids(skill.user_status_effects)
                self.assertIn("boss_khalys_teleport_cooldown", effects)
                self.assertIn("boss_khalys_illusion_left", effects)
                self.assertIn("boss_khalys_illusion_right", effects)
                self.assertEqual(
                    _status_minion_targets(database, skill.user_status_effects),
                    {"boss_khalys_illusion_stationary"},
                )

    def test_hidden_skill_without_an_unlock_resource_is_available(self):
        skills = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH),
            "a0404_normal_boss_cultistleader",
        )[0]
        hidden = next(
            skill for skill in skills
            if skill.resource_id == "Boss01Skill01"
        )
        self.assertTrue(hidden.hidden)
        self._use_template("a0404_normal_boss_cultistleader")
        self.assertTrue(self.state._monster_hidden_skill_unlocked(
            self.actor_id, hidden.resource_id, now=100.0,
        ))

    def test_khalys_rotates_close_melee_between_orb_casts(self):
        skills = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH),
            "a0404_normal_boss_cultistleader",
        )[0]
        self._use_template(
            "a0404_normal_boss_cultistleader",
            "worldboss_scalingDungeon",
        )
        monster = self.state.monsters[self.actor_id]
        self.state.monsters[self.actor_id] = replace(
            monster, attack=skills[0], attacks=skills,
        )
        self.state._monster_skill_ready_at[self.actor_id] = {}
        close_attacks = tuple(
            skill for skill in skills
            if skill.resource_id in {
                "Boss01Skill01",
                "Boss01Skill02_nonhoming",
                "Boss01Skill02",
            }
        )

        with patch(
            "dso_server.gameplay.local_combat_state.BOSS_BASIC_ATTACK_ROTATION",
            False,
        ):
            melee = self.state._monster_skill_choice(
                self.actor_id, skills, close_attacks, 0, 100.0,
            )
            orb = self.state._monster_skill_choice(
                self.actor_id, skills, close_attacks, 2, 100.0,
            )

        self.assertEqual(melee.resource_id, "Boss01Skill01")
        self.assertEqual(orb.resource_id, "Boss01Skill02")

    def test_sigrismarr_returns_to_basic_melee_after_a_ready_special(self):
        template = 'boss_sigrismarr'
        self._use_template(template, 'worldboss_parallelWorld')
        skills = _load_runtime_template(Path(DEFAULT_STATIC_DB_PATH), template)[0]
        melee = next(skill for skill in skills if skill.resource_id == 'pw_sigrismarr_base_melee')
        orb = next(skill for skill in skills if skill.resource_id == 'pw_sigrismarr_base_frostorb')
        self.state._monster_skill_ready_at[self.actor_id] = {}

        with patch('dso_server.gameplay.local_combat_state.BOSS_BASIC_ATTACK_ROTATION', True):
            choices = [
                self.state._monster_skill_choice(self.actor_id, skills, (orb, melee), cursor, 100.0)
                for cursor in range(4)
            ]
        self.assertEqual(choices, [melee, melee, orb, melee])

    def test_classic_boss_low_health_opens_shared_enrage_skills(self):
        template_id = "e_bos_02_miniboss_heredur_normal"
        skills = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), template_id,
        )[0]
        enrage = next(
            skill for skill in skills
            if skill.resource_id == "heredur_bonus_enrage"
        )
        self.assertTrue(enrage.hidden)
        monster = self._use_template(template_id)
        self.assertFalse(self.state._monster_hidden_skill_unlocked(
            self.actor_id, enrage.resource_id, now=100.0,
        ))

        threshold = max(1, round(monster.maximum_health / 3.0))
        self.state._apply_monster_incident_events(
            self.actor_id, ("lowhealth",),
            previous_health=threshold + 1,
            current_health=threshold,
            damage=1, now=101.0, cast_id=4, source_actor_id=1,
        )
        self.assertIn(
            "boss_bonus_lowhealth",
            self.state.monster_status_effects[self.actor_id],
        )
        self.assertTrue(self.state._monster_hidden_skill_unlocked(
            self.actor_id, enrage.resource_id, now=101.0,
        ))

    def test_bosses_with_retired_skill_ids_use_matching_static_definitions(self):
        worm = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_ks_worm_challenge_01",
        )
        self.assertIsNotNone(worm)
        vomit = next(
            skill for skill in worm[0]
            if skill.resource_id == "Boss_Worm_Vomit_Challenge"
        )
        self.assertFalse(vomit.support)
        self.assertEqual(vomit.summon_template, "e_ks_boss_spawn_maggots")
        self.assertGreater(vomit.damage_modifier, 0.0)

        horseman = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_zah_01_boss_horseman_01",
        )
        self.assertIsNotNone(horseman)
        self.assertEqual(
            {skill.resource_id for skill in horseman[0]},
            {
                "h0005_boss_horseman_strike_01",
                "h0005_boss_horseman_stomp_01",
                "h0005_boss_horseman_summon_01",
                "h0005_boss_horseman_rotate_01",
            },
        )

        tower_heredur = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_tow_02_unique_heredur",
        )
        self.assertIsNotNone(tower_heredur)
        self.assertTrue({
            "e_dra_03_HeredurStrike",
            "e_dra_03_HeredurStrikeSlow",
            "e_dra_03_HeredurShot",
        } <= {skill.resource_id for skill in tower_heredur[0]})

        worm = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_ks_boss_worm",
        )
        self.assertIsNotNone(worm)
        vomit = next(
            skill for skill in worm[0]
            if skill.resource_id == "Boss_Worm_Vomit"
        )
        self.assertEqual(vomit.summon_template, "e_ks_boss_spawn_maggots")
        self.assertEqual(vomit.summon_amount, 2)

        arachna_t3 = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "pw006_03_boss_arachnae_heroic",
        )
        self.assertIsNotNone(arachna_t3)
        arachna_summons = {
            skill.resource_id: (skill.summon_template, skill.summon_amount)
            for skill in arachna_t3[0]
            if skill.summon_template
        }
        self.assertEqual(
            arachna_summons,
            {
                "pw_arachna_base_summon": (
                    "boss_arachna_normal_add_minispider_02", 4,
                ),
                "pw_arachna_base_summonmeteor_plus": (
                    "boss_arachna_normal_add_minispider_01", 3,
                ),
            },
        )

    def test_zero_damage_grimmag_cast_applies_its_victim_effects(self):
        skills = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "boss_grimmag",
        )[0]
        dominate = next(
            skill for skill in skills
            if skill.resource_id == "pw_grimmag_random_dominate"
        )
        self.assertEqual(dominate.command_id, SKILL_COMMAND)
        self.assertTrue(dominate.effect_only)
        self.assertFalse(dominate.support)

        monster = self._use_template("boss_grimmag", "worldboss_parallelWorld")
        self.state.monsters[self.actor_id] = replace(
            monster, attack=dominate, attacks=(dominate,),
        )
        world = self.state.monster_positions[self.actor_id]
        wire = self.encounter.coordinate_frame.world_to_wire(world)
        self.state.pending_monster_attacks[self.actor_id] = MonsterAttack(
            attacker_actor_id=self.actor_id,
            target_actor_id=1,
            skill_level=dominate.skill_level,
            skill_index=dominate.skill_manager_index,
            command_id=dominate.command_id,
            aim_angle=0.0,
            server_tick=120,
            cast_id=1,
            impact_tick=120,
            hit_frame=dominate.hit_frame,
            motion_unblock_frame=dominate.motion_unblock_frame,
            skill_unblock_frame=dominate.skill_unblock_frame,
            position=wire,
            target_position=world,
            direction=(0.0, 0.0, -1.0, 0.0),
            projectile_radius=0.0,
            variant=1,
            due_at=100.0,
            definition=dominate,
        )

        before = self.state.player_health[1][0]
        (resolution,) = self.state.resolve_due_monster_attacks(
            wire, now=100.0,
        )
        self.assertEqual(resolution.damage, 0)
        self.assertEqual(resolution.current_health, before)
        self.assertFalse(resolution.killed)
        self.assertEqual(
            {effect.resource_id for effect in resolution.victim_status_effects},
            {"boss_grimmag_effect_mindcontrol", "all_reduce_damage"},
        )

    def test_summon_effect_only_skills_keep_self_and_victim_effects(self):
        runestone = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH),
            "c2303_miniboss_medusa_05_runestone",
        )
        self.assertIsNotNone(runestone)
        petrify = next(
            skill for skill in runestone[0]
            if skill.resource_id == "MedusaRunestonePetrify"
        )
        self.assertTrue(petrify.effect_only)
        self.assertFalse(petrify.self_buff)
        self.assertIn("miniboss_05_medusa_runestone_suicide", petrify.user_status_effects)
        self.assertIn("miniboss_05_medusa_runestone_Petrify", petrify.victim_status_effects)

        spider = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH),
            "e_dra_03_miniboss_spider_minispider_01",
        )
        self.assertIsNotNone(spider)
        self.assertIn("MinispiderBite", {
            skill.resource_id for skill in spider[0]
        })

        egg = _load_runtime_template(
            Path(DEFAULT_STATIC_DB_PATH), "e_dra_03_miniboss_spider_egg_01",
        )
        self.assertIsNotNone(egg)
        summon = next(
            skill for skill in egg[0]
            if skill.resource_id == "e_dra_03_miniboss_spider_summon"
        )
        self.assertTrue(summon.support)
        self.assertEqual(
            (summon.summon_template, summon.summon_amount),
            ("e_dra_03_miniboss_spider_minispider_01", 2),
        )

    def test_boss_summons_with_human_readable_rank_labels_load(self):
        for template_id in (
            "b1203_g_gen_ice_minion_01",
            "c2310_g_gen_jellyfish",
            "c2310_g_gen_minispider_sucide",
        ):
            with self.subTest(template_id=template_id):
                monster = _load_monster(
                    Path(DEFAULT_STATIC_DB_PATH), template_id, 2,
                    (0.0, 0.0, 0.0), monster_level=40,
                )
                self.assertEqual(monster.template_id, template_id)

    def test_all_map_bosses_and_their_summon_targets_load(self):
        static_path = Path(DEFAULT_STATIC_DB_PATH)
        boss_templates = _map_boss_templates(static_path)
        self.assertEqual(len(boss_templates), 95)
        direct_summon_targets = set()
        reachable_summon_targets = set()
        phase_statuses = set()
        noncombat_summon_templates = set()
        with sqlite3.connect(static_path) as database:
            pending_templates = list(boss_templates)
            visited_templates = set(boss_templates)
            while pending_templates:
                template_id = pending_templates.pop()
                loaded = _load_runtime_template(static_path, template_id)
                if template_id in boss_templates:
                    self.assertIsNotNone(loaded, template_id)
                elif loaded is None:
                    noncombat_summon_templates.add(template_id)
                row = database.execute(
                    "SELECT COALESCE(Skills, ''), "
                    "COALESCE(IncidentActorStatusEffects, ''), "
                    "COALESCE(PermanentStatusEffect, ''), "
                    "COALESCE(SummonMonsterId, '') "
                    "FROM _Template_Monster WHERE Id=? LIMIT 1",
                    (template_id,),
                ).fetchone()
                self.assertIsNotNone(row, template_id)
                if template_id in boss_templates:
                    self.assertTrue(loaded[0], template_id)
                targets = set()
                if row[3].strip():
                    targets.add(row[3].strip())
                for attack in (loaded[0] if loaded is not None else ()):
                    if attack.summon_template:
                        targets.add(attack.summon_template)
                    targets.update(
                        _status_minion_targets(
                            database, attack.user_status_effects,
                        )
                    )
                for encoded in (row[1], row[2]):
                    targets.update(
                        _status_minion_targets(database, encoded)
                    )
                    phase_statuses.update(
                        effect_id for effect_id in _status_effect_ids(encoded)
                        if effect_id.casefold().startswith("boss_phase_")
                    )

                for spec in str(row[0] or "").replace(";", ",").split(","):
                    skill_id = spec.strip().partition(":")[0]
                    if not skill_id:
                        continue
                    skill_row = database.execute(
                        "SELECT COALESCE(UserStatusEffects, ''), "
                        "COALESCE(VictimStatusEffects, '') "
                        "FROM _Template_Skill WHERE Id=? LIMIT 1",
                        (skill_id,),
                    ).fetchone()
                    for encoded in skill_row or ():
                        targets.update(
                            _status_minion_targets(database, encoded)
                        )

                for target in targets:
                    if template_id in boss_templates:
                        direct_summon_targets.add(target)
                    reachable_summon_targets.add(target)
                    with self.subTest(summon_target=target):
                        monster = _load_monster(
                            static_path, target, 2, (0.0, 0.0, 0.0),
                            monster_level=40,
                        )
                        self.assertEqual(monster.template_id, target)
                    if target not in visited_templates:
                        visited_templates.add(target)
                        pending_templates.append(target)

            self.assertTrue({
                "boss_phase_01", "boss_phase_02", "boss_phase_03",
            } <= phase_statuses)
        self.assertEqual(len(direct_summon_targets), 74)
        self.assertEqual(len(reachable_summon_targets), 96)
        self.assertEqual(noncombat_summon_templates, {
            "e_ks_boss_eye_music_intensifier_starter",
            "e_miniboss_sargon_ice_minion_heal_01",
            "e_sar_dun_hard_ice_minion_heal_bossfight_01",
            "e_sar_dun_ice_minion_heal_bossfight_01",
        })
        for target in (
            "boss_arachna_normal_add_spideregg",
            "boss_arachna_normal_add_minispider_blain",
        ):
            with self.subTest(unlinked_summon_template=target):
                monster = _load_monster(
                    static_path, target, 2, (0.0, 0.0, 0.0),
                    monster_level=40,
                )
                self.assertEqual(monster.template_id, target)

    def test_boss_skill_refs_have_no_untracked_runtime_gaps(self):
        static_path = Path(DEFAULT_STATIC_DB_PATH)
        unresolved = set()
        with sqlite3.connect(static_path) as database:
            for template_id in _map_boss_templates(static_path):
                row = database.execute(
                    "SELECT COALESCE(Skills, '') "
                    "FROM _Template_Monster WHERE Id=? LIMIT 1",
                    (template_id,),
                ).fetchone()
                loaded = _load_runtime_template(static_path, template_id)
                self.assertIsNotNone(loaded, template_id)
                loaded_ids = {
                    attack.resource_id.casefold() for attack in loaded[0]
                }
                for spec in str(row[0] or "").replace(";", ",").split(","):
                    skill_id = spec.strip().partition(":")[0]
                    if not skill_id:
                        continue
                    runtime_id = _RUNTIME_SKILL_ALIASES.get(
                        skill_id.casefold(), skill_id,
                    )
                    if runtime_id.casefold() not in loaded_ids:
                        unresolved.add(skill_id)

        self.assertEqual(unresolved, {
            "Boss01Skill04",
            "BossDraganNodeActivation",
            "e_ful_02_varholm_bloodmoon_leader_mage_teleport",
            "e_new_02_MiniBossBlackWitchTeleport",
            "e_nightmare_Miniboss03BearSummon",
            "pw_arachna_base_summon_bigegg",
            "pw_bearach_random_defender",
            "pw_heredur_random_teleport",
        })

    def test_boss_status_references_have_no_untracked_gaps(self):
        static_path = Path(DEFAULT_STATIC_DB_PATH)
        referenced = set()
        with sqlite3.connect(static_path) as database:
            for template_id in _map_boss_templates(static_path):
                row = database.execute(
                    "SELECT COALESCE(IncidentActorStatusEffects, ''), "
                    "COALESCE(PermanentStatusEffect, '') "
                    "FROM _Template_Monster WHERE Id=? LIMIT 1",
                    (template_id,),
                ).fetchone()
                referenced.update(_status_effect_ids(row[0]))
                referenced.update(_status_effect_ids(row[1]))
                loaded = _load_runtime_template(static_path, template_id)
                for attack in loaded[0]:
                    referenced.update(_status_effect_ids(attack.user_status_effects))
                    referenced.update(_status_effect_ids(attack.victim_status_effects))
            missing = {
                effect_id for effect_id in referenced
                if database.execute(
                    "SELECT 1 FROM _Template_StatusEffect WHERE Id=? LIMIT 1",
                    (effect_id,),
                ).fetchone() is None
            }

        self.assertEqual(missing, {"boss_khalys_cooldown"})


if __name__ == "__main__":
    unittest.main()
