"""Eligibility for the two four-day Moon event costumes."""

from dataclasses import dataclass
from datetime import datetime, timezone


MOON_ATTIRE_LIFETIME_SECONDS = 4 * 24 * 60 * 60
MOON_ATTIRE_CLASSES = frozenset({"warrior", "mage", "ranger", "dwarf"})


@dataclass(frozen=True)
class MoonAttire:
    moon: str

    @property
    def product_key(self) -> str:
        return f"8_event_pass_{self.moon}_1.0000_0_NONE"

    @property
    def event_id(self) -> str:
        if self.moon == "xmas":
            return "christmas_2012"
        return f"{self.moon}_event_02"

    @property
    def effect_resource(self) -> str:
        return f"costume_event_pass_{self.moon}"

    def item_for_class(self, class_name: str) -> str | None:
        if class_name not in MOON_ATTIRE_CLASSES:
            return None
        return f"{self.effect_resource}_{class_name}"


FULL_MOON_ATTIRE = MoonAttire("fullmoon")
NEW_MOON_ATTIRE = MoonAttire("newmoon")
WINTER_ATTIRE = MoonAttire("xmas")
MOON_ATTIRE_BY_PRODUCT = {
    attire.product_key: attire for attire in (
        FULL_MOON_ATTIRE, NEW_MOON_ATTIRE, WINTER_ATTIRE,
    )
}
MOON_ATTIRE_BY_ITEM = {
    attire.item_for_class(class_name): (attire, class_name)
    for attire in MOON_ATTIRE_BY_PRODUCT.values()
    for class_name in MOON_ATTIRE_CLASSES
}
MOON_ATTIRE_EFFECTS = frozenset(
    resource
    for attire in MOON_ATTIRE_BY_PRODUCT.values()
    for resource in (attire.effect_resource, f"{attire.effect_resource}_dwarf")
)


def moon_attire_deadline(
    inventory, template_id: str, class_name: str, event_catalog,
    *, now: datetime | None = None,
) -> float | None:
    """Return the earlier of the owned item's expiry and the event's end."""

    entry = MOON_ATTIRE_BY_ITEM.get(template_id)
    if entry is None or entry[1] != class_name or event_catalog is None:
        return None
    now = now or datetime.now(timezone.utc)
    active = tuple(
        event for event in event_catalog.active_events(now)
        if event.template.resource_id.casefold() == entry[0].event_id
    )
    if not active:
        return None
    item_expiry = 0.0
    for item in getattr(inventory, "items", ()):
        if item.template_id != template_id or item.amount <= 0:
            continue
        try:
            created = datetime(*item.created_at, tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if created <= now:
            item_expiry = max(
                item_expiry, created.timestamp() + MOON_ATTIRE_LIFETIME_SECONDS,
            )
    event_expiry = max(
        event.ends_at.timestamp()
        if event.ends_at is not None and event.forced_state != "active"
        else float("inf")
        for event in active
    )
    deadline = min(item_expiry, event_expiry)
    return deadline if deadline > now.timestamp() else None
