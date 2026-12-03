"""Server-owned contents of map chest loot lists.

Map StateObjects name a ``LootListId`` such as ``CHEST_amphora_normal_MAIN``;
the retail server owned the rows and the client data only names them, so
their contents are authored in ``data/catalogs/prop_loot.json``.

Retail reference (2026-10-28 capture, ``chest_amphora_normal`` on
``e_dra_03_dun_01`` while the Dragan event ran): the click spent one
``e_sar_chest_key`` and spawned seven NewItems at the clicking player's
position on a 0.66 m grid -- 10 Draken, three gold stacks (276/234/208), the
event's current progress item twice (x3 and x50) and one
``e_dra_03_hardmode_bosskey`` -- then PropUpdate state 3. Draken and the
progress key were auto-picked; the boss key (AutoPickUp Privileged) was not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path
import random
from types import MappingProxyType

from dso_server.paths import DEFAULT_PROP_LOOT_PATH
from dso_server.runtime import resident_content


@dataclass(frozen=True)
class PropLootChoice:
    """One reward inside an alternative result bundle."""

    item_id: str
    item_options: tuple[str, ...]
    item_options_by_class: Mapping[str, tuple[str, ...]]
    amount: tuple[int, int]
    stacks: int
    minimum_player_level: int
    maximum_player_level: int


@dataclass(frozen=True)
class PropLootEntry:
    """One roll of a chest loot list.

    ``item_id`` is empty for an ``event_progress`` entry, which drops the
    current page collectible of every event whose progress applies on the
    map. ``event_id`` limits an item entry to maps where that event's
    progress applies. ``per_level`` sizes each stack as the player level
    times a uniform factor (gold); otherwise ``amount`` is a [min, max]
    range. ``stacks`` is the number of separate ground objects.
    ``map_difficulty_multiplier`` scales the rolled amount by difficulty + 1.
    ``active_event_id`` gates an entry on an event schedule, independently
    of the player's event-progress page. ``map_difficulty_tier`` applies the
    normal equipment tier roll when the entry drops gear.
    """

    item_id: str
    event_progress: bool
    event_id: str
    chance: float
    amount: tuple[int, int]
    per_level: tuple[float, float] | None
    stacks: int
    amount_by_difficulty: tuple[int, ...] = ()
    map_difficulty_multiplier: bool = False
    map_id: str = ""
    item_options_by_class: Mapping[str, tuple[str, ...]] = MappingProxyType({})
    item_options: tuple[str, ...] = ()
    active_event_id: str = ""
    map_difficulty_tier: bool = False
    choice_options: tuple[tuple[PropLootChoice, ...], ...] = ()
    choice_weights: tuple[float, ...] = ()


@dataclass(frozen=True)
class PropLootCatalog:
    lists: Mapping[str, tuple[PropLootEntry, ...]]
    aliases: Mapping[str, str]

    def entries(self, list_id: str) -> tuple[PropLootEntry, ...] | None:
        key = str(list_id or "").strip().casefold()
        return self.lists.get(self.aliases.get(key, key))

    def has(self, list_id: str) -> bool:
        return self.entries(list_id) is not None


def _range(value: object, name: str, *, minimum: float) -> tuple[float, float]:
    low, high = (
        (float(value[0]), float(value[-1])) if isinstance(value, list)
        else (float(value), float(value))
    )
    if not minimum <= low <= high:
        raise ValueError(f"prop loot {name} must satisfy {minimum} <= min <= max")
    return low, high


def _parse_entry(list_id: str, entry: Mapping[str, object]) -> PropLootEntry:
    event_progress = bool(entry.get("event_progress"))
    item_id = str(entry.get("item") or "").strip()
    raw_class_options = dict(entry.get("item_options_by_class") or {})
    item_options = tuple(
        str(value).strip()
        for value in entry.get("item_options", ())
        if str(value).strip()
    )
    class_options = {}
    for class_name, values in raw_class_options.items():
        options = tuple(str(value) for value in values if str(value))
        if not options:
            raise ValueError(
                f"prop loot class options for {class_name!r} cannot be empty"
            )
        class_options[str(class_name).casefold()] = options
    raw_choices = entry.get("one_of", ())
    choice_options = []
    for outcome in raw_choices:
        if not isinstance(outcome, list) or not outcome:
            raise ValueError(
                f"prop loot one_of result in {list_id!r} must be a non-empty list"
            )
        rewards = []
        for raw_reward in outcome:
            if not isinstance(raw_reward, Mapping):
                raise ValueError(
                    f"prop loot one_of rewards in {list_id!r} must be objects"
                )
            reward_item = str(raw_reward.get("item") or "").strip()
            reward_options = tuple(
                str(value).strip()
                for value in raw_reward.get("item_options", ())
                if str(value).strip()
            )
            reward_class_options = {
                str(name).casefold(): tuple(
                    str(value).strip() for value in values if str(value).strip()
                )
                for name, values in dict(
                    raw_reward.get("item_options_by_class") or {}
                ).items()
            }
            if sum(bool(value) for value in (
                reward_item, reward_options, reward_class_options,
            )) != 1:
                raise ValueError(
                    f"prop loot one_of reward in {list_id!r} needs exactly one "
                    "of item, item_options, or item_options_by_class"
                )
            reward_low, reward_high = _range(
                raw_reward.get("amount", 1), "one_of amount", minimum=1,
            )
            minimum_player_level = max(
                1, int(raw_reward.get("minimum_player_level", 1)),
            )
            maximum_player_level = max(
                0, int(raw_reward.get("maximum_player_level", 60)),
            )
            if maximum_player_level and minimum_player_level > maximum_player_level:
                raise ValueError(
                    f"prop loot one_of level range in {list_id!r} is invalid"
                )
            rewards.append(PropLootChoice(
                item_id=reward_item,
                item_options=reward_options,
                item_options_by_class=MappingProxyType(reward_class_options),
                amount=(int(reward_low), int(reward_high)),
                stacks=max(1, int(raw_reward.get("stacks", 1))),
                minimum_player_level=minimum_player_level,
                maximum_player_level=maximum_player_level,
            ))
        choice_options.append(tuple(rewards))
    raw_choice_weights = entry.get("one_of_weights")
    if raw_choice_weights is None:
        choice_weights = (1.0,) * len(choice_options)
    else:
        choice_weights = tuple(float(value) for value in raw_choice_weights)
        if len(choice_weights) != len(choice_options) or any(
            not math.isfinite(value) or value <= 0.0
            for value in choice_weights
        ):
            raise ValueError(
                f"prop loot one_of_weights in {list_id!r} must contain one "
                "positive finite weight per outcome"
            )
    if not item_id and class_options:
        item_id = next(iter(class_options.values()))[0]
    if not item_id and item_options:
        item_id = item_options[0]
    has_item_source = bool(item_id or class_options or item_options)
    if sum((event_progress, has_item_source, bool(choice_options))) != 1:
        raise ValueError(
            f"prop loot list {list_id!r}: an entry needs exactly one of "
            "'item', 'event_progress', or 'one_of'"
        )
    per_level = None
    if "per_level" in entry:
        per_level = _range(entry["per_level"], "per_level", minimum=0.0)
    low, high = _range(entry.get("amount", 1), "amount", minimum=1)
    amount_by_difficulty = tuple(
        max(1, int(value))
        for value in entry.get("amount_by_difficulty", ())
    )
    return PropLootEntry(
        item_id=item_id,
        event_progress=event_progress,
        event_id=str(entry.get("event") or "").strip().casefold(),
        chance=max(0.0, min(1.0, float(entry.get("chance", 1.0)))),
        amount=(int(low), int(high)),
        per_level=per_level,
        stacks=max(1, int(entry.get("stacks", 1))),
        amount_by_difficulty=amount_by_difficulty,
        map_difficulty_multiplier=bool(
            entry.get("map_difficulty_multiplier", False)
        ),
        map_id=str(entry.get("map") or "").strip().casefold(),
        item_options_by_class=MappingProxyType(class_options),
        item_options=item_options,
        active_event_id=str(entry.get("active_event") or "").strip().casefold(),
        map_difficulty_tier=bool(entry.get("map_difficulty_tier", False)),
        choice_options=tuple(choice_options),
        choice_weights=choice_weights,
    )


@lru_cache(maxsize=4)
def _load_catalog(path: str) -> PropLootCatalog:
    document = json.loads(resident_content.read_text(path))
    lists = document.get("loot_lists") if isinstance(document, dict) else None
    if not isinstance(lists, dict):
        raise ValueError("prop loot must contain a loot_lists object")
    parsed = {}
    for list_id, value in lists.items():
        entries = value.get("entries") if isinstance(value, dict) else value
        if not isinstance(entries, list):
            raise ValueError(f"prop loot list {list_id!r} needs an entries array")
        parsed[str(list_id).casefold()] = tuple(
            _parse_entry(list_id, entry) for entry in entries
        )
    aliases = {}
    for alias, target in dict(document.get("aliases") or {}).items():
        target_key = str(target).casefold()
        if target_key not in parsed:
            raise ValueError(f"prop loot alias {alias!r} names unknown list {target!r}")
        aliases[str(alias).casefold()] = target_key
    return PropLootCatalog(MappingProxyType(parsed), MappingProxyType(aliases))


def load_prop_loot_catalog(path: str | Path | None = None) -> PropLootCatalog:
    return _load_catalog(str(path or DEFAULT_PROP_LOOT_PATH))


def has_prop_loot(list_id: str) -> bool:
    """Whether the server can fill this chest; a missing catalog means no."""

    if not list_id:
        return False
    try:
        return load_prop_loot_catalog().has(list_id)
    except (OSError, ValueError):
        return False


def roll_prop_loot(
    entries: Iterable[PropLootEntry],
    *,
    player_level: int,
    rng: random.Random,
    event_collectibles: Mapping[str, tuple[str, ...]],
    map_difficulty: int = 0,
    class_name: str = "",
    map_id: str = "",
    map_aliases: Iterable[str] = (),
    active_events: Iterable[str] = (),
) -> tuple[tuple[str, int], ...]:
    """Roll one chest for one player.

    ``event_collectibles`` maps each event whose progress applies on this map
    (casefolded template id) to the collectibles this player is collecting
    there, from ``EventCatalog.map_event_collectibles``.
    """

    level = max(1, int(player_level))
    difficulty_multiplier = max(1, int(map_difficulty) + 1)
    current_maps = frozenset(
        str(value).strip().casefold()
        for value in (map_id, *map_aliases)
        if str(value).strip()
    )
    active_event_ids = frozenset(
        str(value).strip().casefold()
        for value in active_events
        if str(value).strip()
    )
    result = []
    for entry in entries:
        if entry.map_id and entry.map_id not in current_maps:
            continue
        if entry.active_event_id and entry.active_event_id not in active_event_ids:
            continue
        if entry.event_id and entry.event_id not in event_collectibles:
            continue
        if entry.chance < 1.0 and rng.random() >= entry.chance:
            continue
        if entry.event_progress:
            if entry.event_id:
                items = tuple(event_collectibles.get(entry.event_id, ()))
            else:
                items = tuple(
                    item_id
                    for collectibles in event_collectibles.values()
                    for item_id in collectibles
                )
        elif entry.choice_options:
            eligible = [
                (outcome, weight)
                for outcome, weight in zip(
                    entry.choice_options, entry.choice_weights,
                )
                if all(
                    choice.minimum_player_level <= level
                    and (
                        not choice.maximum_player_level
                        or level <= choice.maximum_player_level
                    )
                    and (
                        not choice.item_options_by_class
                        or str(class_name).casefold()
                        in choice.item_options_by_class
                    )
                    for choice in outcome
                )
            ]
            if not eligible:
                continue
            outcomes, weights = zip(*eligible)
            outcome = rng.choices(outcomes, weights=weights, k=1)[0]
            for choice in outcome:
                if choice.item_options:
                    item_id = rng.choice(choice.item_options)
                elif choice.item_options_by_class:
                    options = choice.item_options_by_class.get(
                        str(class_name).casefold(), (),
                    )
                    if not options:
                        continue
                    item_id = rng.choice(options)
                else:
                    item_id = choice.item_id
                for _stack in range(choice.stacks):
                    result.append((item_id, rng.randint(*choice.amount)))
            continue
        else:
            if entry.item_options:
                item_id = rng.choice(entry.item_options)
                if "{difficulty" in item_id:
                    item_id = item_id.format(
                        difficulty=max(0, min(10, int(map_difficulty)))
                    )
                items = (item_id,)
            elif entry.item_options_by_class:
                class_options = entry.item_options_by_class
                options = class_options.get(str(class_name).casefold(), ())
                if not options:
                    continue
                items = (rng.choice(options),)
            else:
                items = (entry.item_id,)
        for item_id in items:
            for _stack in range(entry.stacks):
                if entry.amount_by_difficulty:
                    difficulty_index = max(
                        0,
                        min(
                            len(entry.amount_by_difficulty) - 1,
                            int(map_difficulty),
                        ),
                    )
                    amount = entry.amount_by_difficulty[difficulty_index]
                elif entry.per_level is not None:
                    amount = max(1, round(level * rng.uniform(*entry.per_level)))
                else:
                    amount = rng.randint(*entry.amount)
                if entry.map_difficulty_multiplier:
                    amount *= difficulty_multiplier
                result.append((item_id, amount))
    return tuple(result)


# Retail placed the seven amphora drops in this order around the clicking
# player, in 0.66 m cells (2026-10-28 capture); further drops fill the
# remaining cells outward.
CHEST_DROP_SPACING = 0.66
_RETAIL_DROP_CELLS = ((0, 0), (1, -1), (-1, 1), (1, 1), (-1, -1), (-2, 0), (0, -2))


def _drop_cells():
    yield from _RETAIL_DROP_CELLS
    seen = set(_RETAIL_DROP_CELLS)
    radius = 1
    while True:
        ring = sorted(
            (
                (dx, dz)
                for dx in range(-radius, radius + 1)
                for dz in range(-radius, radius + 1)
                if (dx, dz) not in seen
            ),
            key=lambda cell: (math.hypot(*cell), cell),
        )
        for cell in ring:
            seen.add(cell)
            yield cell
        radius += 1


def chest_drop_positions(
    origin: tuple[float, float, float], count: int,
) -> tuple[tuple[float, float, float], ...]:
    cells = _drop_cells()
    return tuple(
        (
            float(origin[0]) + dx * CHEST_DROP_SPACING,
            float(origin[1]),
            float(origin[2]) + dz * CHEST_DROP_SPACING,
        )
        for dx, dz in (next(cells) for _ in range(max(0, int(count))))
    )


__all__ = [
    "CHEST_DROP_SPACING",
    "PropLootCatalog",
    "PropLootEntry",
    "chest_drop_positions",
    "has_prop_loot",
    "load_prop_loot_catalog",
    "roll_prop_loot",
]
