"""Per-player world-loot allocation in a shared map instance."""

from __future__ import annotations

from threading import Lock

from dso_server.runtime.context import *
from dso_server.gameplay.status_modifier_runtime import (
    apply_status_drop_amounts,
    snapshot_active_status_entries,
)
from dso_server.runtime.transport import Session
from dso_server.protocol.world_loot_protocol import (
    nearby_ground_loot_positions,
)
from dso_server.gameplay.event_system import _map_key, _tokens
from dso_server.gameplay.mortis_arena import (
    MAP_ID as MORTIS_MAP, UNBOUND as MORTIS_FINAL_FORM, FINAL_GEM_REWARDS,
)
from dso_server.gameplay.monster_loot_settings import (
    FULL_MOON_BLOOD_MAGE_TEMPLATE_PREFIX,
    FULL_MOON_VARGULF_TEMPLATE_IDS,
    configured_boss_drops,
    difficulty_loot_settings,
    read_monster_loot_config,
    region_equipment,
    roll_fullmoon_vargulf_wolf_slayer_drop,
)


_BOSS_INGREDIENT_REGION_CACHE: dict[
    tuple[str, tuple[int, int]], dict[str, frozenset[str]]
] = {}
_BOSS_INGREDIENT_REGION_CACHE_LOCK = Lock()


class LootPresenceService:
    """Allocate collision-free, character-bound drops for map occupants."""

    @staticmethod
    def _guaranteed_worldboss_ingredient(
        loot_cache,
        event_catalog,
        *,
        monster_template_id: str,
        map_ids: tuple[str, ...],
        map_difficulty: int,
    ) -> tuple[str, int] | None:
        """Find the difficulty-specific ingredient owned by this worldboss."""

        monster_regions = set(event_catalog.monster_regions.get(
            str(monster_template_id).casefold(), frozenset()
        ))
        map_regions = set()
        for map_id in map_ids:
            key = _map_key(map_id)
            if key:
                map_regions.update(event_catalog.map_regions.get(key, ()))
        scopes = monster_regions | map_regions
        if not scopes:
            return None

        cache_key = (
            str(loot_cache.database_path),
            tuple(loot_cache.database_revision),
        )
        with _BOSS_INGREDIENT_REGION_CACHE_LOCK:
            ingredient_families = _BOSS_INGREDIENT_REGION_CACHE.get(cache_key)
            if ingredient_families is None:
                suffix = "_rarity_01"
                ingredient_families = {}
                for item_id, row in loot_cache.items_by_id.items():
                    item_id = str(item_id)
                    if (
                        not item_id.startswith("boss_ingredient_")
                        or not item_id.endswith(suffix)
                    ):
                        continue
                    family = item_id[len("boss_ingredient_"):-len(suffix)]
                    regions = frozenset(
                        token.casefold()
                        for token in _tokens(row.get("Region"))
                        if token.casefold() != "none"
                    )
                    if regions:
                        ingredient_families[family] = regions
                _BOSS_INGREDIENT_REGION_CACHE[cache_key] = ingredient_families

        ingredient_families = {
            family: regions
            for family, regions in ingredient_families.items()
            if regions & scopes
        }
        direct_matches = {
            family for family, regions in ingredient_families.items()
            if regions & monster_regions
        }
        matches = direct_matches or set(ingredient_families)
        if len(matches) != 1:
            return None

        family = next(iter(matches))
        rarity_tier = min(5, max(0, int(map_difficulty)) // 2 + 1)
        item_id = f"boss_ingredient_{family}_rarity_{rarity_tier:02d}"
        if item_id not in loot_cache.items_by_id:
            return None
        return item_id, 1

    def _generate_world_loot_for_session(
            self,
            session: Session,
            *,
            encounter,
            monster,
            class_name: str,
            player_level: int,
            position: tuple[float, float, float],
            position_projector):
        """Allocate one map-global, client-safe runtime item-id range.

        Inventory item managers index objects by the low runtime item bits.
        A counter owned by each connection lets simultaneous kills by two
        players generate the same ids before either presence callback updates
        its peer. The shared map lock serializes allocation across every
        session and advances the map high-water mark before it is released.
        """

        if bool(getattr(monster, "no_loot", False)):
            return None

        encounter_map = str(getattr(encounter, "map_id", "")).casefold()
        monster_template = str(getattr(monster, "template_id", "")).casefold()
        if (
            encounter_map == "e_hal_01_castle_dun"
            and monster_template in {
                "e_hal_01_boss_gwenfara_phase_01",
                "e_hal_01_boss_gwenfara_phase_02",
            }
        ):
            # Those two forms transition the Creepy Castle encounter; only
            # phase 03 is a reward source.
            return None
        if (
            encounter_map.startswith("e_bos_02_")
            and monster_template in {
                "e_bos_02_gwenfara_phase_01",
                "e_bos_02_gwenfara_phase_03",
            }
        ):
            # DTU arena order is 01 -> 03 -> 02, so phase 02 owns the drops.
            return None

        with session.flow_lock:
            map_id = str(session.gameplay_map or "")
            session_next_item_id = int(session.gameplay_next_item_id)
            event_map_id = str(
                getattr(
                    session,
                    'gameplay_map_access_group_id',
                    None,
                )
                or getattr(session, 'gameplay_map_access_id', None)
                or map_id
            )
            map_access_id = str(
                getattr(session, "gameplay_map_access_id", None) or ""
            )
            event_map_aliases = (
                map_id,
                map_access_id,
            )
            world_instance_key = (
                CharacterService._gameplay_instance_key(session)
            )
            points = tuple(session.gameplay_talent_category_points)
            wisdom_eligible = (
                len(points) == 4
                and int(points[1]) < int(session.gameplay_wisdom_maximum_xp)
            )
            map_difficulty = max(
                int(session.gameplay_map_difficulty),
                int(getattr(session, 'gameplay_scaling_difficulty', 0)),
            )
            socket_evaluation = session.gameplay_socket_effect_evaluation
            event_participation = dict(
                session.gameplay_event_participation
            )
            # Copy-on-write (see player_persistence): the reference is a
            # stable snapshot. Fixed-page bars drop by the player's page.
            event_progress = dict(
                getattr(session, 'gameplay_event_progress', None) or {}
            )
            status_effects = snapshot_active_status_entries(
                session.gameplay_persistent_status_effects,
                session.gameplay_timed_status_effect_expiries,
                session.gameplay_runtime_status_effects,
                session.gameplay_item_set_effects,
                session.gameplay_socket_effects,
            )
            event_catalog = session.gameplay_event_catalog
            # Membership is read here so the premium/deluxe Mystic Cube roll
            # below uses the same snapshot as the rest of the kill loot.
            membership_active = bool(session.gameplay_membership_active)
            membership_type = int(
                getattr(session, "gameplay_membership_type", 0) or 0
            )
            mystic_cube_eligible = (
                membership_active and membership_type in (1, 2)
            )

        # Event rolls share the generation RNG so one kill is deterministic
        # under tests and requires no static-database work on the hot path.
        generator = random.Random()
        if event_catalog is None and hasattr(self, "static_database_path"):
            event_catalog = CharacterService._event_catalog(self)
        loot_cache = (
            getattr(self, "world_loot_cache", None)
            or prime_world_loot_cache(encounter.static_database_path)
        )
        profile = loot_cache.monster_profiles.get(monster.template_id)
        if event_catalog is not None:
            event_drops = event_catalog.collectible_drops(
                map_id=event_map_id,
                player_level=max(1, int(player_level)),
                monster_rank=(
                    profile.rank_kind
                    if profile is not None else "normal"
                ),
                participation=event_participation,
                status_effects=status_effects,
                rng=generator,
                map_aliases=event_map_aliases,
                monster_template_id=str(monster.template_id),
                progress=event_progress,
                map_difficulty=map_difficulty,
            )
            event_loot = event_catalog.event_loot_drops(
                map_id=event_map_id,
                map_aliases=event_map_aliases,
                player_level=max(1, int(player_level)),
                monster_template_id=str(monster.template_id),
                monster_rank=(
                    profile.rank_kind
                    if profile is not None else "normal"
                ),
                monster_level=max(1, int(monster.level)),
                participation=event_participation,
                rng=generator,
                map_difficulty=map_difficulty,
            )
            difficulty_drop_factors = getattr(
                loot_cache, "difficulty_drop_factors", {},
            ).get(int(map_difficulty), (1.0, 1.0))
            map_loot = event_catalog.map_loot_drops(
                map_id=event_map_id,
                map_aliases=event_map_aliases,
                class_name=class_name,
                monster_template_id=str(monster.template_id),
                monster_rank=(
                    profile.rank_kind if profile is not None else "normal"
                ),
                monster_level=max(1, int(monster.level)),
                rng=generator,
                map_difficulty=map_difficulty,
                privileged_difficulty_multiplier=float(
                    difficulty_drop_factors[1]
                ),
            )
            if profile is not None and profile.rank_kind.casefold() == "worldboss":
                ingredient = self._guaranteed_worldboss_ingredient(
                    loot_cache,
                    event_catalog,
                    monster_template_id=str(monster.template_id),
                    map_ids=(map_id, event_map_id, map_access_id, *event_map_aliases),
                    map_difficulty=map_difficulty,
                )
                if ingredient is not None:
                    map_loot = tuple(
                        drop for drop in map_loot
                        if drop.item_id.casefold() != ingredient[0].casefold()
                    )
                    event_loot = (*event_loot, ingredient)
            # Items this map's authored table owns for this kill. They are the
            # authoritative source for those items (the New Moon dungeons
            # author the progress item at 100%), so the event roll must not
            # produce them as well -- and the CMS "collectible drop chance"
            # run setting is applied to them below, because a chance of 35%
            # has to mean 35% even where the authored table says 100%.
            map_owned_item_ids = event_catalog.map_loot_item_ids(
                map_id=event_map_id,
                map_aliases=event_map_aliases,
                class_name=class_name,
                monster_template_id=str(monster.template_id),
                monster_rank=(
                    profile.rank_kind if profile is not None else "normal"
                ),
                monster_level=max(1, int(monster.level)),
                map_difficulty=map_difficulty,
            )
            if map_owned_item_ids:
                event_drops = tuple(
                    (item_id, amount) for item_id, amount in event_drops
                    if str(item_id).casefold() not in map_owned_item_ids
                )
            progress_chances = event_catalog.collectible_drop_chances(
                player_level=max(1, int(player_level)),
                monster_rank=(
                    profile.rank_kind if profile is not None else "normal"
                ),
                participation=event_participation,
                item_ids=map_owned_item_ids,
            )
            if progress_chances:
                map_loot = tuple(
                    drop for drop in map_loot
                    if (
                        progress_chances.get(drop.item_id.casefold()) is None
                        or generator.random()
                        < progress_chances[drop.item_id.casefold()]
                    )
                )
            event_loot = (
                *event_loot,
                *((drop.item_id, drop.amount) for drop in map_loot),
            )
        else:
            # Lightweight protocol tests and deliberately minimal embedded
            # hosts have no event catalog; preserve the allocation hot path.
            event_drops = ()
            event_loot = ()

        # Premium (1) and Deluxe (2) members have a CMS-configurable chance
        # (default 3%) for an extra Mystic Cube whose tier tracks the map
        # difficulty: mystic_cube_diff_00 on a normal map and _10 at the highest
        # tier. The chance comes from data/mystic_cube.json so the CMS can tune
        # it per difficulty without a restart.
        if mystic_cube_eligible:
            from dso_server.gameplay.mystic_cube_config import cube_drop_chance
            if generator.random() < cube_drop_chance(map_difficulty):
                cube_index = min(max(int(map_difficulty), 0), 10)
                event_loot = (
                    *event_loot,
                    (f"mystic_cube_diff_{cube_index:02d}", 1),
                )

        # Database/cache work is pure and can take milliseconds. Generate with
        # provisional IDs, then reserve one exact map-global range in a tiny
        # world-lock transaction.
        loot_settings = difficulty_loot_settings(map_difficulty)
        raw_weights = loot_settings.get("rarity_weights")
        rarity_weights = (
            tuple(float(raw_weights[k]) for k in ("common", "uncommon", "magic", "rare", "epic"))
            if isinstance(raw_weights, dict)
            else (tuple(float(v) for v in raw_weights) if isinstance(raw_weights, (list, tuple)) and len(raw_weights) == 5 else None)
        )
        full_loot_config = read_monster_loot_config()
        gem_cfg = full_loot_config.get("gem_drops", {})
        gem_drop_chance = gem_cfg.get("normal_mob_chance", 0.01)
        max_gem_rank = gem_cfg.get("max_gem_rank", "e")
        elite_min_gems = gem_cfg.get("elite_min_count", 1)
        elite_max_gems = gem_cfg.get("elite_max_count", 4)
        monster_rank_val = (
            getattr(monster, "rank_id", None)
            or getattr(monster, "rank", None)
        )
        is_vargulf = (
            str(monster.template_id).casefold()
            in FULL_MOON_VARGULF_TEMPLATE_IDS
        )
        monster_template_key = str(monster.template_id).casefold()
        is_fullmoon_blood_mage = (
            monster_template_key.startswith(
                FULL_MOON_BLOOD_MAGE_TEMPLATE_PREFIX
            )
            and "_leader_mage_" in monster_template_key
        )
        is_boss_mob = bool(
            is_vargulf
            or (
                profile is not None
                and str(getattr(profile, "rank_kind", "")).casefold().startswith(
                    ("boss", "worldboss")
                )
            )
            or str(monster_rank_val or "").removeprefix("Rank_").casefold().startswith(("boss", "worldboss"))
        )
        boss_drops = ()
        if is_boss_mob:
            excluded_set_ids = set()
            if not is_vargulf:
                excluded_set_ids.update(
                    str(item["Id"]).casefold()
                    for item in region_equipment(
                        encounter.static_database_path, "fullmoonVargulf",
                    )
                )
            if not is_fullmoon_blood_mage:
                excluded_set_ids.update(
                    str(item["Id"]).casefold()
                    for item in region_equipment(
                        encounter.static_database_path, "FullmoonBloodmage",
                    )
                )
            for candidate_map in (
                str(getattr(session, "gameplay_map_access_id", None) or ""),
                str(getattr(session, "gameplay_map", None) or ""),
                str(map_id or ""),
            ):
                if candidate_map:
                    boss_drops = configured_boss_drops(
                        encounter.static_database_path,
                        candidate_map,
                        class_name=class_name,
                        item_level=max(1, int(monster.level)),
                    )
                    if excluded_set_ids:
                        # The broad ``fullmoon`` reward region aggregates
                        # encounter-specific sets from separate maps. Keep
                        # each set restricted to its authored boss; Vargulf's
                        # Wolf Slayer bonus is rolled separately below.
                        boss_drops = tuple(
                            entry for entry in boss_drops
                            if entry[0].casefold()
                            not in excluded_set_ids
                        )
                    if boss_drops:
                        break
        vargulf_bonus_loot = ()
        boss_drop_settings = full_loot_config.get("boss_drops")
        if is_vargulf:
            wolf_slayer_item = roll_fullmoon_vargulf_wolf_slayer_drop(
                encounter.static_database_path,
                class_name=class_name,
                item_level=max(1, int(monster.level)),
                rng=generator,
            )
            vargulf_bonus_loot = (
                (wolf_slayer_item,)
                if wolf_slayer_item is not None else ()
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] Vargulf Wolf Slayer roll: "
                f"{wolf_slayer_item or 'no set item'} "
                f"(class={class_name}, chance=10%)"
            )
        # Loot already lying around this corpse must not be landed on again.
        # Snapshotted before the roll so the layout can steer around it.
        with session.flow_lock:
            ground_loot = tuple(
                getattr(session, "gameplay_world_loot", {}).values()
            )
        occupied_positions = nearby_ground_loot_positions(ground_loot, position)
        generation = generate_monster_loot(
            encounter.static_database_path,
            monster.template_id,
            class_name=class_name,
            player_level=max(1, int(player_level)),
            monster_level=max(1, int(monster.level)),
            monster_actor_id=int(monster.actor_id),
            position=position,
            next_item_id=0,
            rng=generator,
            force_drops=FORCE_LOOT_DROPS_FOR_TESTING,
            wisdom_eligible=wisdom_eligible,
            map_difficulty=map_difficulty,
            extra_boss_gems=int(
                getattr(socket_evaluation, "boss_bonus_gems", 0)
            ),
            rarity_weights=rarity_weights,
            monster_rank=("boss" if is_vargulf else monster_rank_val),
            gem_drop_chance=gem_drop_chance,
            max_gem_rank=max_gem_rank,
            elite_min_gems=elite_min_gems,
            elite_max_gems=elite_max_gems,
            guaranteed_gem_templates=(
                FINAL_GEM_REWARDS
                if str(encounter.map_id).casefold() == MORTIS_MAP
                and str(monster.template_id).casefold() == MORTIS_FINAL_FORM
                else ()
            ),
            additional_instant_consumables=event_drops,
            position_projector=position_projector,
            additional_event_loot=event_loot,
            additional_boss_loot=boss_drops,
            additional_boss_bonus_loot=vargulf_bonus_loot,
            boss_drop_settings=boss_drop_settings,
            mystic_cube_eligible=mystic_cube_eligible,
            rank_guaranteed_drops=full_loot_config.get(
                "rank_guaranteed_drops", {}
            ),
            template_guaranteed_drops=full_loot_config.get(
                "template_guaranteed_drops", {}
            ),
            template_chance_drops=full_loot_config.get(
                "template_chance_drops", {}
            ),
            map_id=str(
                getattr(encounter, "map_id", None)
                or getattr(session, "gameplay_map", None)
                or ""
            ),
            map_access_id=str(
                map_access_id
            ),
            item_find_bonus_percent=float(loot_settings["item_find_bonus_percent"]),
            currency_stack_multiplier=loot_settings["currency_stack_multiplier"],
            occupied_positions=occupied_positions,
        )
        if is_vargulf:
            claw_count = sum(
                max(0, int(drop.item.amount))
                for drop in generation.drops
                if str(drop.item.template_id).casefold()
                == "e_ful_02_vargulf_claw_01"
            )
            print(
                f"[{GAMEPLAY_SERVICE_NAME}] Vargulf guaranteed Claw: "
                f"template={monster.template_id!r}, amount={claw_count}, "
                f"ground_drop={claw_count == 1}"
            )
        generation = apply_socket_drop_amounts(
            socket_evaluation,
            generation,
        )
        generation = apply_status_drop_amounts(
            encounter.static_database_path,
            status_effects,
            generation,
            # EventCatalog has already resolved these exact item modifiers,
            # including stack limits and parameter substitution. Excluding
            # them here prevents a progress buff being applied twice while
            # generic money/item bonuses still affect the rest of the kill.
            excluded_template_ids=(
                template_id for template_id, _amount in event_drops
            ),
        )
        reservation_size = max(
            len(generation.drops),
            int(generation.next_item_id),
        )
        with self.gameplay_world_lock:
            first_item_id = max(
                session_next_item_id,
                int(self.gameplay_world_next_item_ids.get(
                    world_instance_key, RUNTIME_ITEM_ID_BASE
                )),
            )
            next_item_id = first_item_id + reservation_size
            self.gameplay_world_next_item_ids[
                world_instance_key
            ] = next_item_id
            # Retain a physical-map aggregate for diagnostics and legacy
            # introspection. Allocations read only the exact tuple key above.
            self.gameplay_world_next_item_ids[map_id] = max(
                int(self.gameplay_world_next_item_ids.get(
                    map_id,
                    RUNTIME_ITEM_ID_BASE,
                )),
                next_item_id,
            )
        for offset, drop in enumerate(generation.drops):
            drop.item.item_id = first_item_id + offset
        try:
            generation = replace(generation, next_item_id=next_item_id)
        except TypeError:
            # Lightweight protocol tests use SimpleNamespace generations.
            generation.next_item_id = next_item_id
        with session.flow_lock:
            session.gameplay_next_item_id = max(
                int(session.gameplay_next_item_id),
                next_item_id,
            )
        return generation
