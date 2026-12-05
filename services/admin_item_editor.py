"""CMS equipment editor: enchantments, their tiers and the base-stat roll.

An item's stats come from three saved inputs. Each concrete enchantment
carries its template, a 0..1 roll (``value``), an enchantment tier and the
rarity it rolled at (``kind``); the tier and rarity pick the power-factor
range the roll moves through. Base stats are not saved at all: the client
and the server both derive them from ``ItemInfo.field_18`` (seedIdx), whose
dSFMT stream gives one roll per ranged base modifier, and from
``base_enchantment_tier``, which bounds those rolls. Previews reuse the
player-stat instruction builders, so the values shown are the ones combat
applies.
"""

from contextlib import closing
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
import math
import sqlite3
import threading

from dso_server.gameplay.item_random import (
    base_enchantment_seed, deterministic_base_enchantment_rolls, leading_item_rolls,
)
from dso_server.gameplay.player_combat_stats import (
    _base_enchantment_rolls_value, _item_template_damage_scale, _resolved_range,
    _scaled_base_enchantment_instruction, _scaled_concrete_enchantment_instruction,
    prime_player_combat_database,
)
from dso_server.protocol.inventory_codec import ItemEnchantmentInfo, clone_item_info
from dso_server.protocol.inventory_economy_protocol import refresh_item_economy_values
from dso_server.protocol.world_loot_protocol import (
    EQUIPMENT_RARITIES, LootItemDefinition, _is_equipment_row,
    _random_enchantments_for_equipment, _resource_ids, _tokens,
    prime_world_loot_cache,
)


# Retail rolls at most four random enchantments; fixed compositions run longer.
MAX_ENCHANTMENTS = 8
# World loot draws seedIdx from 1..0x7FFF and the client halves it, so these
# 16,384 base seeds are every roll an item can get; seedIdx 2s+1 selects s.
BASE_SEEDS = 0x4000
MAX_SEED_INDEX = 0x7FFF
# No template has more than three ranged base modifiers.
TABLE_ROLLS = 8
_FLAG_TOKENS = ("levelmodifier", "useclasshitpoints")
_TOOLTIP_TINTS = {"EmperorGold": "gold", "RarityUnique": "unique"}

_roll_table = None
_roll_table_lock = threading.Lock()


def base_roll_table():
    """The first rolls of every base seed, built once (about two seconds)."""
    global _roll_table
    with _roll_table_lock:
        if _roll_table is None:
            _roll_table = tuple(leading_item_rolls(seed, TABLE_ROLLS) for seed in range(BASE_SEEDS))
        return _roll_table


def warm_base_roll_table():
    if _roll_table is None:
        threading.Thread(target=base_roll_table, name="admin-base-roll-table", daemon=True).start()


@lru_cache(maxsize=4)
def _labels(path, revision):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        names = {str(row[0]): str(row[1] or "") for row in db.execute("SELECT Id,Name FROM _Template_Enchantment")}
        difficulties = {}
        try:
            difficulties = {int(row[0]): str(row[1] or "")
                            for row in db.execute("SELECT Id,Name FROM _Template_MapDifficulty")}
        except sqlite3.Error:
            pass
    for prefix in ("Item Enchantment ", "Base Enchantment "):
        names = {key: value[len(prefix):] if value.startswith(prefix) else value for key, value in names.items()}
    return names, difficulties


@lru_cache(maxsize=4)
def _enchantment_quality_ranges(path, revision):
    """Client quality bounds keyed by equipment slot, modifier and rarity."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute(
                "SELECT SlotType, Modifier, Rarity, MinValue, MaxValue "
                "FROM _Template_EnchantmentQualityLookup"
            )
        except sqlite3.Error:
            return {}
        result = {}
        for row in rows:
            slots = frozenset(slot.casefold() for slot in _tokens(row["SlotType"]))
            operation, *scopes = (token.casefold() for token in _tokens(row["Modifier"]))
            result[(slots, operation, frozenset(scopes), str(row["Rarity"]).casefold())] = (
                float(row["MinValue"] or 0.0),
                float(row["MaxValue"] or 0.0),
            )
    return result


def _loot_definition(row):
    return LootItemDefinition(
        template_id=str(row["Id"]), item_category=str(row.get("ItemCategory") or ""),
        auto_pick_up=str(row.get("AutoPickUp") or "None"),
        min_socket_count=str(row.get("MinSocketCount") or "0"),
        max_socket_count=str(row.get("MaxSocketCount") or "0"),
        appearance_collection=str(row.get("AppearanceCollection") or ""),
        slot_types=_tokens(row.get("SlotType")), char_classes=_tokens(row.get("CharClass")),
        base_enchantments=_resource_ids(row.get("BaseEnchantments")),
        enchantment_specification=str(row.get("Enchantments") or ""),
    )


class ItemEditor:
    """Validated stat edits of one equipment item for one character class."""

    def __init__(self, static_database_path, item, class_name):
        self.path = Path(static_database_path)
        self.item = clone_item_info(item)
        self.combat = prime_player_combat_database(self.path)
        loot = prime_world_loot_cache(self.path)
        self.row = loot.items_by_id.get(str(item.template_id))
        self.editable = _is_equipment_row(self.row)
        self.names, self.difficulties = _labels(str(self.path), self.combat.database_revision)
        self.quality_ranges = _enchantment_quality_ranges(
            str(self.path), self.combat.database_revision,
        )
        if not self.editable:
            return
        self.definition = self.combat.items.get(str(item.template_id))
        classes = [value.casefold() for value in _tokens(self.row.get("CharClass"))]
        if classes and str(class_name).casefold() not in classes:
            class_name = classes[0]
        loot_definition = _loot_definition(self.row)
        self.slots = frozenset(slot.casefold() for slot in loot_definition.slot_types)
        candidates = _random_enchantments_for_equipment(
            loot, loot_definition, class_name=str(class_name),
        )
        fixed = [entry.split("|")[0].strip() for entry in _resource_ids(loot_definition.enchantment_specification)]
        self.fixed = frozenset(fixed)
        self.candidates = {entry.template_id: entry for entry in candidates}
        self.saved_origins = {
            (entry.template_id, entry.kind, entry.field_0c)
            for entry in item.enchantments
        }
        current = [entry.template_id for entry in item.enchantments]
        self.choices = [template_id for template_id in dict.fromkeys(
            [*fixed, *sorted(self.candidates, key=lambda value: (self.names.get(value, value), value)), *current])
            if template_id in self.combat.enchantments]
        # Trinket runes and similar equipment have neither base rolls nor
        # enchantments the game would place on them.
        self.editable = bool(self.choices or self._base_plan(self.item))

    # -- stat lines --------------------------------------------------------

    def _line(self, enchantment, modifier, *, item_level=None, multiplier=1.0, roll=None,
              low=None, high=None, base_item=None):
        level = max(1, int(self.item.item_level if item_level is None else item_level))
        def value(amount_multiplier, roll_fraction):
            if base_item is None:
                instruction = _scaled_concrete_enchantment_instruction(
                    self.combat, enchantment, modifier, item_level=level,
                    amount_multiplier=amount_multiplier, roll_fraction=roll_fraction)
            else:
                instruction = _scaled_base_enchantment_instruction(
                    self.combat, base_item, enchantment, modifier,
                    amount_multiplier=amount_multiplier, roll_fraction=roll_fraction)
            resolved = _resolved_range(instruction, {})
            return None if resolved is None else resolved[1]
        arguments = modifier.arguments
        relative = len(arguments) > 1 and arguments[1].casefold() == "relative"
        if modifier.kind.casefold() == "critical" and "damage" in {
            token.casefold() for token in arguments[2:]
        }:
            relative = True
        scopes = [token for token in (value.strip() for value in arguments[2:]) if token
                  and not token.casefold().endswith(("factorabsolute", "factorrelative"))
                  and token.casefold() not in _FLAG_TOKENS]
        kind = modifier.kind[4:] if modifier.kind.startswith("Item") and len(modifier.kind) > 4 else modifier.kind
        label = "".join(f" {c.lower()}" if c.isupper() and index else c for index, c in enumerate(kind))
        line = {"stat": modifier.kind, "label": label + (f" ({', '.join(scopes)})" if scopes else ""),
                "relative": relative, "value": value(multiplier, roll)}
        if low is not None:
            line["minimum"], line["maximum"] = value(*low), value(*high)
        line["text"] = self.format(line["value"], relative)
        if low is not None:
            line["range"] = f"{self.format(line['minimum'], relative, sign=False)} – {self.format(line['maximum'], relative, sign=False)}"
        return line

    @staticmethod
    def format(value, relative, sign=True):
        if value is None or not math.isfinite(value):
            return "—"
        prefix = "+" if sign and value >= 0 else ""
        if relative:
            return f"{prefix}{value * 100:,.1f}%"
        return f"{prefix}{value:,.0f}" if abs(value) >= 100 else f"{prefix}{value:,.2f}"

    def enchantment_lines(self, record):
        enchantment = self.combat.enchantments.get(str(record.template_id))
        if enchantment is None:
            return []
        origin_level = max(1, int(record.field_0c or self.item.item_level))
        factor = lambda roll: self.combat.enchantment_power_factor(int(record.field_08), int(record.kind), roll)
        lines = []
        for modifier in enchantment.modifiers:
            if enchantment.use_tier_factor:
                line = self._line(enchantment, modifier, item_level=origin_level, multiplier=factor(record.value),
                                  low=(factor(0.0), None), high=(factor(1.0), None))
            else:
                line = self._line(enchantment, modifier, item_level=origin_level, roll=float(record.value),
                                  low=(1.0, 0.0), high=(1.0, 1.0))
            line["quality"] = self._enchantment_quality(
                enchantment, modifier, origin_level, line["value"],
            )
            line["tooltip_tint"] = next(
                (_TOOLTIP_TINTS[flag] for flag in modifier.flags if flag in _TOOLTIP_TINTS),
                None,
            )
            lines.append(line)
        return lines

    def _enchantment_quality(self, enchantment, modifier, origin_level, actual_value):
        """Normalize against the R225 tooltip's equipment quality range.

        The tooltip lookup at 0x140514e61 uses the receiving item's slots and
        rarity. Origin tier, rarity and level determine the stat being graded.
        """
        if actual_value is None or not modifier.arguments:
            return None
        scopes = frozenset(token.casefold() for token in modifier.arguments[2:])
        quality_modifier = modifier.kind.casefold()
        rarity = EQUIPMENT_RARITIES[max(0, min(len(EQUIPMENT_RARITIES) - 1, int(self.item.field_08)))].casefold()
        bounds = self.quality_ranges.get((self.slots, quality_modifier, scopes, rarity))
        if bounds is None:
            bounds = self.quality_ranges.get((self.slots, quality_modifier, frozenset(), rarity))
        if bounds is None or bounds[1] <= bounds[0]:
            return None

        def scaled_bound(amount):
            quality_modifier_program = replace(
                modifier,
                arguments=(format(float(amount), ".17g"), *modifier.arguments[1:]),
            )
            instruction = _scaled_concrete_enchantment_instruction(
                self.combat, enchantment, quality_modifier_program,
                item_level=origin_level,
            )
            resolved = _resolved_range(instruction, {})
            return None if resolved is None else resolved[1]

        low, high = (scaled_bound(value) for value in bounds)
        if low is None or high is None or high <= low:
            return None
        return max(0.0, min(1.0, (float(actual_value) - low) / (high - low)))

    def _allowed_origins(self, template_id):
        """List the rarity and level ranges this item can source a line from."""
        definition = self.candidates.get(template_id)
        ranges = {}
        if definition is not None:
            low = max(1, definition.min_item_level)
            high = min(definition.max_item_level, definition.max_origin_item_level)
            if low <= high:
                for rarity in range(definition.min_rarity, definition.max_rarity + 1):
                    ranges[rarity] = (low, high)
        if template_id in self.fixed:
            rarity = int(self.item.field_08)
            level = max(1, int(self.item.item_level))
            ranges.setdefault(rarity, (level, level))
        for saved_id, rarity, level in self.saved_origins:
            if saved_id == template_id and rarity not in ranges:
                ranges[rarity] = (level, level)
        return ranges

    def _best_quality_roll(self, record, *, preserve_enchantment_tier=False):
        """Prefer a better compatible roll of the same effects."""
        definition = self.combat.enchantments.get(record.template_id)
        if definition is None:
            return record

        def effects(enchantment):
            return tuple((modifier.kind, modifier.arguments[1:])
                         for modifier in enchantment.modifiers)

        best = replace(record, value=1.0)
        best_lines = self.enchantment_lines(best)
        if not best_lines or any(line["quality"] is None for line in best_lines):
            return best
        best_qualities = tuple(line["quality"] for line in best_lines)
        if min(best_qualities) >= 1.0:
            return best
        origin_level = record.field_0c or self.item.item_level
        wanted_effects = effects(definition)
        maximum_tier = max(self.combat.enchantment_power_factors)
        for template_id in self.choices:
            candidate_definition = self.combat.enchantments[template_id]
            if effects(candidate_definition) != wanted_effects:
                continue
            for rarity, (low, high) in self._allowed_origins(template_id).items():
                if not low <= origin_level <= high:
                    continue
                if preserve_enchantment_tier or not candidate_definition.use_tier_factor:
                    tier = int(record.field_08)
                else:
                    tier = maximum_tier
                candidate = replace(
                    best, template_id=template_id, kind=rarity, field_08=tier,
                    field_0c=origin_level,
                )
                lines = self.enchantment_lines(candidate)
                qualities = tuple(line["quality"] for line in lines)
                if any(quality is None for quality in qualities):
                    continue
                if any(after["value"] < before["value"] for before, after in zip(best_lines, lines)):
                    continue
                improves_quality = qualities != best_qualities and all(
                    after >= before for before, after in zip(best_qualities, qualities)
                )
                if improves_quality:
                    best, best_lines, best_qualities = candidate, lines, qualities
        return best

    def _game_quality(self, record):
        """Return the weakest native tooltip quality among an enchantment's lines."""
        lines = self.enchantment_lines(record)
        qualities = [line["quality"] for line in lines]
        if not qualities or any(value is None for value in qualities):
            return None
        return min(float(value) for value in qualities)

    def _quality_candidates(self, record, *, preserve_enchantment_tier=False):
        """Enumerate same-effect templates and source rarities for this item."""
        definition = self.combat.enchantments.get(record.template_id)
        if definition is None:
            return (replace(record, value=0.0),)

        def effects(enchantment):
            return tuple(
                (modifier.kind, modifier.arguments[1:])
                for modifier in enchantment.modifiers
            )

        wanted = effects(definition)
        origin_level = int(record.field_0c or self.item.item_level)
        maximum_tier = max(self.combat.enchantment_power_factors, default=0)
        candidates = []
        seen = set()

        def add(candidate):
            key = (
                str(candidate.template_id), int(candidate.kind),
                int(candidate.field_08), int(candidate.field_0c),
            )
            if key not in seen:
                seen.add(key)
                candidates.append(replace(candidate, value=0.0))

        add(record)
        add(self._best_quality_roll(
            record, preserve_enchantment_tier=preserve_enchantment_tier,
        ))
        for template_id in self.choices:
            candidate_definition = self.combat.enchantments[template_id]
            if effects(candidate_definition) != wanted:
                continue
            for rarity, (low, high) in self._allowed_origins(template_id).items():
                if not low <= origin_level <= high:
                    continue
                if preserve_enchantment_tier or not candidate_definition.use_tier_factor:
                    tier = int(record.field_08)
                else:
                    tier = maximum_tier
                add(replace(
                    record, template_id=template_id, kind=rarity,
                    field_08=tier, field_0c=origin_level,
                ))
        return tuple(candidates)

    def _roll_for_game_quality(
        self, record, target, *, preserve_enchantment_tier=False,
    ):
        """Map a CMS game-quality percentage to an R225 template and roll.

        The slider spans the receiving slot's full native tooltip range. Some
        enchantment templates cover only part of that range, so the item must
        move to a stronger same-effect template when the requested quality is
        above the selected template's maximum.
        """
        target = float(target)
        candidates = []
        original_key = (
            str(record.template_id), int(record.kind), int(record.field_08),
            int(record.field_0c),
        )
        for candidate in self._quality_candidates(
            record, preserve_enchantment_tier=preserve_enchantment_tier,
        ):
            low_quality = self._game_quality(replace(candidate, value=0.0))
            high_quality = self._game_quality(replace(candidate, value=1.0))
            if low_quality is None or high_quality is None:
                continue
            if high_quality + 1e-9 < low_quality:
                continue
            candidate_key = (
                str(candidate.template_id), int(candidate.kind),
                int(candidate.field_08), int(candidate.field_0c),
            )
            if low_quality - 1e-9 <= target <= high_quality + 1e-9:
                candidates.append((
                    candidate_key != original_key,
                    high_quality - low_quality,
                    -low_quality,
                    candidate,
                    low_quality,
                    high_quality,
                ))

        if not candidates:
            endpoints = []
            for candidate in self._quality_candidates(
                record, preserve_enchantment_tier=preserve_enchantment_tier,
            ):
                low_quality = self._game_quality(replace(candidate, value=0.0))
                high_quality = self._game_quality(replace(candidate, value=1.0))
                if low_quality is None or high_quality is None:
                    continue
                endpoints.append((low_quality, high_quality, candidate))
            if not endpoints:
                raise ValueError(
                    "no compatible enchantment template has a game-quality range"
                )
            if target > max(entry[1] for entry in endpoints):
                _, _, candidate = max(endpoints, key=lambda entry: entry[1])
                return replace(candidate, value=1.0)
            if target < min(entry[0] for entry in endpoints):
                _, _, candidate = min(endpoints, key=lambda entry: entry[0])
                return replace(candidate, value=0.0)
            raise ValueError(
                "no compatible enchantment template covers that game quality"
            )

        # Keep the chosen template whenever it can reach the requested value.
        # Otherwise prefer the narrowest range beginning closest below it.
        candidates.sort(key=lambda entry: entry[:3])
        _, _, _, selected, low_quality, high_quality = candidates[0]
        if target <= low_quality + 1e-9:
            return replace(selected, value=0.0)
        if target >= high_quality - 1e-9:
            return replace(selected, value=1.0)

        low_roll, high_roll = 0.0, 1.0
        for _ in range(36):
            middle = (low_roll + high_roll) * 0.5
            quality = self._game_quality(replace(selected, value=middle))
            if quality is None or quality < target:
                low_roll = middle
            else:
                high_roll = middle
        # The CMS control stores 0.1% steps. Round upward so the saved result
        # never falls below the quality the operator selected.
        raw_roll = min(1.0, math.ceil(high_roll * 1000.0 - 1e-10) / 1000.0)
        return replace(selected, value=raw_roll)

    def _base_plan(self, item):
        """Each base modifier with whether it takes a roll, in roll order."""
        plan = []
        for enchantment_id in (self.definition.base_enchantment_ids if self.definition else ()):
            enchantment = self.combat.enchantments.get(enchantment_id)
            if enchantment is None:
                continue
            for modifier in enchantment.modifiers:
                rolls = _base_enchantment_rolls_value(self.combat, item, enchantment, modifier)
                plan.append((enchantment_id, enchantment, modifier, rolls))
        return plan

    def _base_power_factor(self, item, roll):
        return self.combat.base_enchantment_power_factor(int(item.field_38), int(item.field_08), roll)

    def base_lines(self, item):
        rolls = deterministic_base_enchantment_rolls(int(item.field_18))
        lines = []
        for enchantment_id, enchantment, modifier, ranged in self._base_plan(item):
            roll = next(rolls) if ranged else None
            if enchantment.use_tier_factor:
                factor = self._base_power_factor(item, 1.0 if roll is None else roll)
                low = (self._base_power_factor(item, 0.0), 0.0) if ranged else None
                high = (self._base_power_factor(item, 1.0), 0.0) if ranged else None
                line = self._line(enchantment, modifier, multiplier=factor,
                                  roll=0.0, low=low, high=high, base_item=item)
            elif ranged:
                line = self._line(enchantment, modifier, roll=roll,
                                  low=(1.0, 0.0), high=(1.0, 1.0), base_item=item)
            else:
                line = self._line(enchantment, modifier, base_item=item)
            if (
                self.definition and modifier.kind.casefold() == "itemdamage"
                and not line["relative"] and line["value"] is not None
                and {"min", "max"} <= {token.casefold() for token in modifier.arguments[2:]}
            ):
                scale = _item_template_damage_scale(self.combat, item, self.definition)
                low_damage = scale * self.definition.minimum_damage
                high_damage = scale * self.definition.maximum_damage
                line["damage_bounds"] = [line["value"] + low_damage, line["value"] + high_damage]
                line["text"] = " – ".join(f"{value:,.3f}" for value in line["damage_bounds"])
                if ranged:
                    line["range"] = (
                        f"Min {line['minimum'] + low_damage:,.3f}–{line['maximum'] + low_damage:,.3f}"
                        f" / Max {line['minimum'] + high_damage:,.3f}–{line['maximum'] + high_damage:,.3f}"
                    )
            line.update(roll=roll, quality=roll)
            line.update(enchantment_id=enchantment_id, name=self.names.get(enchantment_id, enchantment_id),
                        tier_factor=enchantment.use_tier_factor)
            lines.append(line)
        return lines

    def best_seed(self, item, target):
        """The seedIdx whose base qualities lie closest to ``target``.

        Ties keep the item's own seed so an already-matching target does not
        change the item for nothing.
        """
        ranged = [enchantment for _, enchantment, _, is_ranged in self._base_plan(item) if is_ranged]
        if not ranged:
            return int(item.field_18)
        ranged = ranged[:TABLE_ROLLS]

        def score(rolls):
            gaps = [abs(roll - target) for roll in rolls[:len(ranged)]]
            return max(gaps), sum(gaps)

        best_seed = int(item.field_18)
        best = score(leading_item_rolls(base_enchantment_seed(best_seed), len(ranged)))
        for seed, rolls in enumerate(base_roll_table()):
            candidate = score(rolls)
            if candidate < best:
                best, best_seed = candidate, 2 * seed + 1
        return best_seed

    # -- edits -------------------------------------------------------------

    def apply(self, changes):
        """Return a copy of the item with ``changes`` applied, or raise ValueError."""
        if not self.editable:
            raise ValueError("only equipment items have editable enchantments")
        if not isinstance(changes, dict):
            raise ValueError("changes must be an object")
        unknown = changes.keys() - {"enchantments", "base_enchantment_tier", "base_seed", "base_target"}
        if unknown:
            raise ValueError("unknown item change: " + ", ".join(sorted(unknown)))
        item = clone_item_info(self.item)
        if "base_enchantment_tier" in changes:
            tier = changes["base_enchantment_tier"]
            if type(tier) is not int or tier not in self.combat.base_enchantment_power_factors:
                raise ValueError("unknown base enchantment tier")
            item.field_38 = tier
        if "base_seed" in changes:
            seed = changes["base_seed"]
            if type(seed) is not int or not (seed == int(self.item.field_18) or 1 <= seed <= MAX_SEED_INDEX):
                raise ValueError(f"base roll seed must be a whole number from 1 to {MAX_SEED_INDEX}")
            item.field_18 = seed
        if changes.get("base_target") is not None:
            target = changes["base_target"]
            if type(target) not in (int, float) or not 0 <= target <= 1:
                raise ValueError("base roll target must be from 0 to 1")
            item.field_18 = self.best_seed(item, float(target))
        if "enchantments" in changes:
            item.enchantments = self._enchantments(changes["enchantments"])
        return item

    def _enchantments(self, values):
        if not isinstance(values, list) or len(values) > MAX_ENCHANTMENTS:
            raise ValueError(f"an item can carry at most {MAX_ENCHANTMENTS} enchantments")
        result = []
        for position, entry in enumerate(values, 1):
            if not isinstance(entry, dict) or entry.keys() - {
                "template_id", "value", "game_quality", "tier", "kind",
                "origin_item_level",
            }:
                raise ValueError(f"enchantment {position} is malformed")
            game_quality = entry.get("game_quality")
            template_id = entry.get("template_id")
            value = entry.get("value", 0.0 if game_quality is not None else None)
            tier = entry.get("tier", 0)
            kind = entry.get("kind", int(self.item.field_08))
            origin = entry.get("origin_item_level", max(1, int(self.item.item_level)))
            if template_id not in self.choices:
                raise ValueError(f"enchantment {position} cannot be placed on this item")
            if type(value) not in (int, float) or isinstance(value, bool) or not 0 <= value <= 1:
                raise ValueError(f"enchantment {position} roll must be from 0 to 1")
            if game_quality is not None and (
                type(game_quality) not in (int, float)
                or isinstance(game_quality, bool)
                or not 0 <= game_quality <= 1
            ):
                raise ValueError(
                    f"enchantment {position} game quality must be from 0 to 1"
                )
            if type(tier) is not int or tier not in self.combat.enchantment_power_factors:
                raise ValueError(f"enchantment {position} has an unknown tier")
            if type(kind) is not int or not 0 <= kind < len(EQUIPMENT_RARITIES):
                raise ValueError(f"enchantment {position} has an unknown origin rarity")
            if type(origin) is not int or not 0 <= origin <= 10_000:
                raise ValueError(f"enchantment {position} has an invalid origin level")
            if (template_id, kind, origin) not in self.saved_origins:
                bounds = self._allowed_origins(template_id).get(kind)
                if origin == 0 or bounds is None or not bounds[0] <= origin <= bounds[1]:
                    raise ValueError(f"enchantment {position} cannot roll at that origin rarity and level")
            record = ItemEnchantmentInfo(
                value=float(value), kind=kind, field_08=tier,
                field_0c=origin, template_id=template_id,
            )
            result.append(
                self._roll_for_game_quality(record, game_quality)
                if game_quality is not None else record
            )
        return result

    def finish(self, item):
        """Recompute the melt value the enchantments feed into.

        ``field_34`` carries the client-visible Glyphs of Power value.
        """
        return refresh_item_economy_values(
            self.path, clone_item_info(item), force_melt_value=True,
        )

    # -- document ----------------------------------------------------------

    def document(self, item=None):
        item = self.item if item is None else item
        result = {"editable": self.editable, "item": {
            "item_id": item.item_id, "template_id": item.template_id, "rarity": item.field_08,
            "rarity_name": EQUIPMENT_RARITIES[max(0, min(7, int(item.field_08)))],
            "item_level": item.item_level, "base_enchantment_tier": item.field_38,
            "base_seed": item.field_18, "glyph_value": item.field_34,
        }}
        if not self.editable:
            return result
        result["item"].update(category=str(self.row.get("ItemCategory") or ""),
                              slot_types=list(_tokens(self.row.get("SlotType"))))
        base = self.base_lines(item)
        if any(line["roll"] is not None for line in base):
            warm_base_roll_table()
        result["base"] = {"tier": item.field_38, "seed": item.field_18, "stats": base}
        def editable_record(entry):
            return dict(template_id=entry.template_id, value=entry.value, tier=entry.field_08,
                        kind=entry.kind, origin_item_level=entry.field_0c)

        result["enchantments"] = [{
            **editable_record(entry),
            "game_quality": self._game_quality(entry),
            "lines": self.enchantment_lines(entry),
            "best_quality_roll": editable_record(self._best_quality_roll(entry)),
        } for entry in item.enchantments]
        rarity = max(0, min(7, int(item.field_08)))
        maximum_enchantment_tier = max(self.combat.enchantment_power_factors, default=0)
        tier_name = lambda tier: self.difficulties.get(tier, "")
        enchantment_options = []
        for template_id in self.choices:
            origins = self._allowed_origins(template_id)
            if not origins:
                continue
            origin_rarity = rarity if rarity in origins else min(origins)
            low, high = origins[origin_rarity]
            level = min(high, max(low, item.item_level))
            choice_lines = self.enchantment_lines(ItemEnchantmentInfo(
                value=1.0, kind=origin_rarity, field_08=maximum_enchantment_tier,
                field_0c=level,
                template_id=template_id,
            ))
            qualities = [line["quality"] for line in choice_lines if line["quality"] is not None]
            enchantment_options.append({
                "template_id": template_id,
                "name": self.names.get(template_id, template_id),
                "origins": origins,
                "default_origin_rarity": origin_rarity,
                "tier_factor": bool(self.combat.enchantments[template_id].use_tier_factor),
                "summary": ", ".join(f"{line['text']} {line['label']}" for line in choice_lines),
                "max_game_quality": qualities[0] if len(qualities) == 1 else None,
            })
        result["options"] = {
            "max_enchantments": MAX_ENCHANTMENTS, "max_seed": MAX_SEED_INDEX,
            "rolled_count": rarity if rarity < 5 else None,
            "rarities": list(EQUIPMENT_RARITIES),
            "enchantments": enchantment_options,
            "tiers": [{"tier": tier, "name": tier_name(tier), "factors": [list(pair) for pair in factors]}
                      for tier, factors in sorted(self.combat.enchantment_power_factors.items())],
            "base_tiers": [{"tier": tier, "name": tier_name(tier), "factors": [list(pair) for pair in factors],
                            "range": list(factors[min(rarity, len(factors) - 1)])}
                           for tier, factors in sorted(self.combat.base_enchantment_power_factors.items())],
        }
        return result
