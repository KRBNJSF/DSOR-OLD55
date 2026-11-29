"""Per-player world-loot allocation in a shared map instance."""

from __future__ import annotations

from dso_server.runtime.context import *
from dso_server.gameplay.status_modifier_runtime import (
    apply_status_drop_amounts,
    snapshot_active_status_entries,
)
from dso_server.runtime.transport import Session
from dso_server.gameplay.mortis_arena import (
    MAP_ID as MORTIS_MAP, UNBOUND as MORTIS_FINAL_FORM, FINAL_GEM_REWARDS,
)
from dso_server.gameplay.monster_loot_settings import (
    configured_boss_drops,
    difficulty_loot_settings,
    read_monster_loot_config,
)


class LootPresenceService:
    """Allocate collision-free, character-bound drops for map occupants."""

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
            event_map_aliases = (
                map_id,
                str(getattr(session, 'gameplay_map_access_id', None) or ""),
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
        monster_rank_val = getattr(monster, "rank_id", getattr(monster, "rank", None))
        is_boss_mob = bool(
            (
                profile is not None
                and str(getattr(profile, "rank_kind", "")).casefold().startswith(
                    ("boss", "worldboss")
                )
            )
            or str(monster_rank_val or "").removeprefix("Rank_").casefold().startswith(("boss", "worldboss"))
        )
        boss_drops = ()
        if is_boss_mob:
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
                    if boss_drops:
                        break
        generation = generate_monster_loot(
            encounter.static_database_path,
            monster.template_id,
            class_name=class_name,
            player_level=max(1, int(player_level)),
            monster_level=max(1, int(monster.level)),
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
            monster_rank=monster_rank_val,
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
            boss_drop_settings=full_loot_config.get("boss_drops"),
            mystic_cube_eligible=mystic_cube_eligible,
            rank_guaranteed_drops=full_loot_config.get(
                "rank_guaranteed_drops", {}
            ),
            map_id=str(
                getattr(encounter, "map_id", None)
                or getattr(session, "gameplay_map", None)
                or ""
            ),
            map_access_id=str(
                getattr(session, "gameplay_map_access_id", None) or ""
            ),
            item_find_bonus_percent=float(loot_settings["item_find_bonus_percent"]),
            currency_stack_multiplier=loot_settings["currency_stack_multiplier"],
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
