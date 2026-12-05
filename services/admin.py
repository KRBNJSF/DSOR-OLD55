"""Admin CMS domain operations and lifecycle; HTTP transport lives in admin_http."""

import argparse
import copy
from contextlib import closing
from dataclasses import asdict, replace
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import unquote
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from dso_server.paths import DEFAULT_ACCOUNT_DATABASE_PATH, DEFAULT_QUESTS_PATH
from dso_server.protocol.command_ids import active_table_path
from dso_server.persistence.account_registry import (
    AccountRegistry,
    AccountRegistryError,
    validate_password,
    validate_username,
)
from dso_server.persistence.account_state import CharacterProfile, _state_to_document
from dso_server.gameplay.quest_content import (
    NO_TIMESTAMP, QUEST_STATE_ACCEPTED, QUEST_STATE_CANCELLED,
    QUEST_STATE_CLOSED, QUEST_STATE_FINISHED, QuestProgress, load_quest_catalog,
)
from dso_server.gameplay.achievement_content import (
    AchievementProgress, complete_achievement, load_achievement_catalog,
)
from dso_server.gameplay.stickerbook_state import missing_sticker_entries
from dso_server.gameplay.monster_loot_settings import (
    DEFAULT_MONSTER_LOOT_CONFIG_PATH,
    _parse_boss_drops,
    _parse_rank_guaranteed_drops,
    cms_region_catalog,
    read_monster_loot_config,
    region_equipment,
    save_monster_loot_config,
)
from dso_server.persistence.admin_registry import AdminRepository
from dso_server.persistence.npc_shop_overrides import NpcShopOverrideStore
from dso_server.protocol.character_selection import (
    CLASS_NAMES,
    LOCAL_CHARACTER_ID_BASE,
    CharacterRecord,
)
from dso_server.protocol.inventory_codec import (
    INVENTORY_INFO_COMMAND, clone_inventory_info, clone_item_info,
    free_inventory_location, owned_inventory_items,
)
from dso_server.protocol.inventory_economy_protocol import InventoryMutationBuilder
from dso_server.protocol.membership_protocol import (
    DELUXE_MEMBERSHIP,
    NO_MEMBERSHIP,
    PREMIUM_MEMBERSHIP,
    membership_is_active,
    parse_membership_expiry,
)
from dso_server.protocol.player_init_protocol import (
    CHAPTER_PROGRESS_COMMAND, ITEM_INFO_COMMAND, CurrencyChanged, ServerCommand,
    TalentCategorySelection, encode_server_command_batch,
)
from dso_server.protocol.talent_protocol import ACTIVE_SKILL_TALENT_PRESELECTION
from dso_server.protocol.currency_protocol import (
    purge_unsupported_game_currency_balances,
)
from dso_server.runtime.admin_commands import call_admin_command
from dso_server.services.accounts import FailureThrottle
from dso_server.services.admin_bookings import BookingDelivery
from dso_server.services.admin_items import (
    item_catalog, item_metadata, item_search_match_normalized,
    item_slot_catalog, normalize_item_search,
)
from dso_server.services.admin_live import (
    LiveAdministration, map_catalog, ready, state_token,
)
from dso_server.services.admin_bonus_codes import BonusCodeAdministration
from dso_server.services.admin_item_editor import ItemEditor
from dso_server.services.admin_loot import LootRateAdministration, LootRateConflict
from dso_server.services.admin_elites import (
    DungeonEliteAdministration, EliteConfigConflict,
)
from dso_server.services.admin_mystic_cube import (
    MysticCubeAdministration, MysticCubeConfigConflict,
)
from dso_server.services.admin_starter_grants import (
    StarterGrantsAdministration, StarterConfigConflict,
)
from dso_server.services.admin_events import EventAdministration, EventScheduleConflict
from dso_server.services.player_persistence import PlayerPersistenceService
from dso_server.services.player_progression import player_level_range, player_level_xp
from dso_server.services.base import CharacterService


DEFAULT_ADMIN_PORT = 8081
ADMIN_SESSION_TTL_SECONDS = 4 * 60 * 60
ADMIN_REMEMBERED_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
ADMIN_SESSION_STORE_FILENAME = "admin_sessions.json"
# The NewPlayer administrator flags stored on a character profile.
GAME_PRIVILEGES = frozenset({"admin_privileges", "admin_name_color"})
IDENTITY_FIELDS = frozenset({"name", "level", "gender", "class_id"})
# CharacterGeneration rejects exactly these names, so a CMS rename must not
# produce one the client would refuse the next time the character is created.
CHARACTER_NAME_MAX_BYTES = 32


def _is_campaign_act_id(value):
    prefix, separator, number = str(value or "").casefold().partition("_")
    return prefix == "act" and bool(separator) and number.isdecimal()


def _linked_story_branches(catalog, quests, class_name, *, include_event=True):
    """One-time Local/Heroic/Event branches attached to the selected story.

    Authored world quests name side quests in their followup links, and later
    side quests list a story quest in ``required``. Traverse both edges so the
    CMS closes those branches too; repeatable quests stay untouched.
    """

    branch_types = ({"local", "heroic", "event"} if include_event
                    else {"local", "heroic"})
    by_key = {quest.key: quest for quest in catalog.quests.values()}
    requiring = {}
    for quest in catalog.quests.values():
        for requirement in quest.required:
            requiring.setdefault(requirement.casefold(), set()).add(quest.key)
    branches = {}
    frontier = {quest.key for quest in quests}
    while frontier:
        following = set()
        for key in frontier:
            quest = by_key.get(key)
            if quest is None:
                continue
            for name in (*quest.followups, *requiring.get(key, ())):
                candidate = by_key.get(str(name).casefold())
                if (candidate is None or candidate.key in branches
                        or candidate.quest_type.casefold() not in branch_types
                        or candidate.repeatable
                        or not candidate.accepts_class(class_name)):
                    continue
                branches[candidate.key] = candidate
                following.add(candidate.key)
        frontier = following
    return tuple(branches[key] for key in sorted(branches))


def _main_story_quests(catalog, class_name, *, chapter_acts=None):
    """World story quests for the CMS actions plus their linked branches.

    ``chapter_acts`` selects the Act-only scope; ``None`` is the all-main scope.
    """

    act_only = chapter_acts is not None
    main = [
        quest for quest in catalog.quests.values()
        if quest.quest_type.casefold() == "world"
        and quest.accepts_class(class_name)
        and (not act_only or (
            _is_campaign_act_id(chapter_acts.get(quest.chapter_id.casefold()))
            and not quest.event_id.strip()
        ))
    ]
    # The later-build Parallel Worlds introduction is absent from this catalog,
    # but keep it when a client ships it.
    parallel_world_intro = catalog.quest("pw000-introduction-01-n")
    if (not act_only and parallel_world_intro is not None
            and parallel_world_intro not in main):
        main.append(parallel_world_intro)
    branches = _linked_story_branches(
        catalog, main, class_name, include_event=not act_only,
    )
    return tuple(main), branches


def character_name(value):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("character name must not be empty or padded")
    if any(ord(character) < 0x20 for character in value):
        raise ValueError("character name cannot contain control characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("character name contains characters the client cannot encode")
    if len(encoded) > CHARACTER_NAME_MAX_BYTES:
        raise ValueError(f"character name must be at most {CHARACTER_NAME_MAX_BYTES} bytes")
    return value


def convert_class_incompatible_items(
    info, *, static_database_path, class_name, source_class="",
):
    """Convert class-locked items to matching variants without losing gear."""
    class_name = str(class_name or "").casefold()
    source_class = str(source_class or "").casefold()
    if not class_name or class_name == source_class:
        return 0, ()

    items = tuple(owned_inventory_items(info))
    template_ids = tuple(dict.fromkeys(
        str(item.template_id) for item in items if item.template_id
    ))
    if not template_ids:
        return 0, ()

    rows_by_id = {}
    uri = Path(static_database_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        for offset in range(0, len(template_ids), 800):
            batch = template_ids[offset:offset + 800]
            marks = ",".join("?" for _ in batch)
            rows = database.execute(
                f'SELECT Id, CharClass, DefaultRarity, SlotType, ItemCategory, '
                f'TemplateCollection FROM "_Template_Item" WHERE Id IN ({marks})',
                batch,
            ).fetchall()
            rows_by_id.update({str(row[0]): row for row in rows})
        target_rows = database.execute(
            'SELECT Id, CharClass, DefaultRarity, SlotType, ItemCategory, '
            'TemplateCollection FROM "_Template_Item" WHERE lower(CharClass)=?',
            (class_name,),
        ).fetchall()

    # Include the retired class token so class-locked items can be converted
    # when an existing character is moved to one of the supported classes.
    class_tokens = {str(value).casefold() for value in CLASS_NAMES.values()} | {"niwalk"}

    def item_signature(template_id, slot):
        value = str(template_id).casefold()
        for token in class_tokens:
            value = re.sub(
                rf"(^|_){re.escape(token)}(?=_|$)",
                lambda match: match.group(1) + "class",
                value,
            )
        archetypes = (
            "shortbow", "longbow", "defensequiver", "offensequiver",
            "offenseshield", "defenseshield", "absorber", "staff",
            "sword", "shield", "quiver", "rifle", "pistol", "mace",
            "bow", "orb", "axe", "wrench",
        )
        replacement = "weapon" if slot == "RightHandSlot" else "offhand"
        for token in archetypes:
            value = re.sub(
                rf"(^|_){re.escape(token)}(?=_|$)",
                lambda match: match.group(1) + replacement,
                value,
            )
        return value

    def collection_signature(collection):
        value = str(collection or "").casefold()
        for token in class_tokens:
            value = re.sub(
                rf"(^|_){re.escape(token)}(?=_|$)",
                lambda match: match.group(1) + "class",
                value,
            )
        return value

    target_by_id = {str(row[0]): row for row in target_rows}
    target_by_family = {}
    for row in target_rows:
        key = (
            str(row[2] or "").casefold(), str(row[3] or ""),
            collection_signature(row[5]), item_signature(row[0], str(row[3] or "")),
        )
        target_by_family.setdefault(key, []).append(row)

    converted = 0
    missing = set()
    for item in items:
        item_id = int(item.item_id)
        source = rows_by_id.get(str(item.template_id))
        if source is None:
            continue
        allowed = {
            value.strip().casefold()
            for value in str(source[1] or "").replace(",", ";").split(";")
            if value.strip()
        }
        if not allowed or "all" in allowed or class_name in allowed:
            continue

        target = None
        source_tokens = [
            token for token in allowed
            if token in class_tokens and re.search(
                rf"(?i)(^|_){re.escape(token)}(?=_|$)", str(item.template_id),
            )
        ]
        if source_class in source_tokens:
            source_tokens.remove(source_class)
            source_tokens.insert(0, source_class)
        for token in source_tokens:
            candidate_id = re.sub(
                rf"(?i)(^|_){re.escape(token)}(?=_|$)",
                lambda match: match.group(1) + class_name,
                str(item.template_id),
            )
            candidate = target_by_id.get(candidate_id)
            if (candidate is not None
                    and str(candidate[3] or "") == str(source[3] or "")
                    and str(candidate[2] or "").casefold() == str(source[2] or "").casefold()):
                target = candidate
                break
        if target is None:
            family_key = (
                str(source[2] or "").casefold(), str(source[3] or ""),
                collection_signature(source[5]),
                item_signature(item.template_id, str(source[3] or "")),
            )
            equivalents = target_by_family.get(family_key, ())
            if equivalents:
                target = sorted(equivalents, key=lambda row: str(row[0]))[0]

        if target is not None:
            item.template_id = str(target[0])
            converted += 1
            continue

        missing.add(str(item.template_id))
        if item_id not in info.equipment_slots:
            continue
        info.equipment_slots.pop(item_id, None)
        for storage_name in ("storage_58", "storage_80", "storage_a8", "storage_d0"):
            getattr(info, storage_name).pop(item_id, None)
        location = free_inventory_location(info)
        if location is not None:
            storage_name, slot = location
            getattr(info, storage_name)[item_id] = slot
        elif item in info.items:
            info.items.remove(item)
            if item not in info.premium_inventory_overflow:
                info.premium_inventory_overflow.append(item)

    return converted, tuple(sorted(missing))


class AdminError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def reason_from(payload):
    reason = payload.get("reason", "")
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 500:
        raise ValueError("a reason of 3 to 500 characters is required")
    return reason.strip()


def page(rows, query):
    offset, limit = paging(query)
    return {"rows": rows[offset:offset + limit], "total": len(rows), "offset": offset, "limit": limit}


def paging(query):
    offset, limit = int(query.get("offset", "0")), int(query.get("limit", "50"))
    if not 0 <= offset <= 1_000_000 or not 1 <= limit <= 100:
        raise ValueError("invalid page bounds")
    return offset, limit


class AdminService:
    def __init__(self, *, registry, store, static_database_path, host="127.0.0.1",
                 port=DEFAULT_ADMIN_PORT, application=None, secure_cookie=False):
        self.registry, self.store = registry, store
        self.repository = AdminRepository(registry)
        self.npc_shop_overrides = NpcShopOverrideStore(static_database_path)
        self.delivery = BookingDelivery(self.repository, store, static_database_path)
        self.static_database_path = Path(static_database_path)
        self.host, self.port = host, int(port)
        self.application = application
        self.live = LiveAdministration(self)
        self.events = EventAdministration(self)
        self.loot_rates = LootRateAdministration(self)
        self.dungeon_elites = DungeonEliteAdministration(self)
        self.mystic_cube = MysticCubeAdministration(self)
        self.starter_grants = StarterGrantsAdministration(self)
        self.bonus_codes = BonusCodeAdministration(self)
        self.delivery.live_receipt = self.live.has_receipt
        self.secure_cookie = secure_cookie
        self.started_at = time.time()
        self.throttle = FailureThrottle(limit=8)
        self._lock = threading.RLock()
        # Remembered sessions outlive the process; the store sits beside the
        # account registry so it shares that database's directory and ignores
        # in-memory test registries.
        self._session_store_path = self._resolve_session_store_path()
        self._sessions = self._load_remembered_sessions()
        self._character_copy_lock = threading.Lock()
        self._httpd = self._thread = None

    @property
    def cookie_name(self):
        return f"dso_admin_{self.port}"

    def _resolve_session_store_path(self):
        database = getattr(self.registry, "path", None)
        if database is None:
            return None
        text = str(database)
        if text == ":memory:" or text.startswith("file:"):
            return None
        return Path(database).with_name(ADMIN_SESSION_STORE_FILENAME)

    def _load_remembered_sessions(self):
        path = self._session_store_path
        if path is None:
            return {}
        try:
            document = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            print(f"[AdminCMS] ignoring unreadable admin session store: {exc}",
                  flush=True)
            return {}
        records = document.get("sessions") if isinstance(document, dict) else None
        if not isinstance(records, dict):
            return {}
        now = time.time()
        sessions = {}
        for token, record in records.items():
            if not isinstance(token, str) or not token or len(token) > 256:
                continue
            if not isinstance(record, dict):
                continue
            try:
                session = {
                    "account_id": int(record["account_id"]),
                    "csrf": str(record["csrf"]),
                    "expires_at": float(record["expires_at"]),
                    "stamp": str(record.get("stamp") or ""),
                    "remembered": True,
                }
            except (KeyError, TypeError, ValueError):
                continue
            if session["expires_at"] > now:
                sessions[token] = session
        ordered = sorted(sessions.items(),
                         key=lambda item: item[1]["expires_at"], reverse=True)
        return dict(ordered[:2048])

    def _save_remembered_sessions(self):
        # The bearer tokens are as sensitive as the registry's password hashes;
        # write atomically and keep the file owner-only where the OS allows it.
        path = self._session_store_path
        if path is None:
            return
        now = time.time()
        remembered = {
            token: {key: value for key, value in session.items()
                    if key != "remembered"}
            for token, session in self._sessions.items()
            if session.get("remembered") and session["expires_at"] > now
        }
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "sessions": remembered}, handle)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            temporary = None
        except OSError as exc:
            print(f"[AdminCMS] could not persist admin sessions: {exc}", flush=True)
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    @property
    def url(self):
        host = self.host if self.host not in {"", "0.0.0.0", "::"} else "127.0.0.1"
        return f"http://{host}:{self.port}"

    def is_admin(self, account):
        if account.disabled:
            return False
        role = self.repository.role(account.account_id)
        if role is not None:
            return role
        return any(
            profile is not None and profile.admin_privileges
            for profile in (self.store.get_profile(cid) for cid in account.character_ids)
        )

    def account_document(self, account):
        return {**account.to_document(), "admin": self.is_admin(account)}

    def login(self, username, password, address, *, remember=False):
        # Serialize credential checks so concurrent guesses cannot bypass the limit.
        with self._lock:
            if self.throttle.blocked(address):
                raise AdminError(429, "too many login attempts; try again in five minutes")
            try:
                if not isinstance(username, str) or not isinstance(password, str) or len(password) > 256:
                    raise ValueError("invalid credentials")
                account = self.registry.verify_password(username, password)
                if not self.is_admin(account):
                    raise ValueError("not an administrator")
            except (AccountRegistryError, ValueError):
                self.throttle.record_failure(address)
                raise AdminError(401, "invalid credentials or administrator access required") from None
            self.throttle.clear(address)
            now = time.time()
            self._sessions = {key: value for key, value in self._sessions.items() if value["expires_at"] > now}
            if len(self._sessions) >= 2048:
                raise AdminError(503, "admin session capacity reached")
            token = secrets.token_urlsafe(32)
            session_ttl = (
                ADMIN_REMEMBERED_SESSION_TTL_SECONDS
                if remember is True
                else ADMIN_SESSION_TTL_SECONDS
            )
            session = {"account_id": account.account_id, "csrf": secrets.token_urlsafe(32),
                       "expires_at": now + session_ttl,
                       "stamp": self.repository.credential_stamp(account.account_id),
                       "remembered": remember is True}
            self._sessions[token] = session
            if session["remembered"]:
                self._save_remembered_sessions()
            self.repository.audit(account.username, "admin.login", account.account_id, {"address": address})
            return token, {
                "account": self.account_document(account),
                "csrf": session["csrf"],
            }

    def authenticate(self, token):
        with self._lock:
            session = self._sessions.get(token)
            if session is None or session["expires_at"] <= time.time():
                if self._sessions.pop(token, None) is not None:
                    self._save_remembered_sessions()
                raise AdminError(401, "sign in with an administrator account")
            try:
                account = self.registry.account_by_id(session["account_id"])
                allowed = self.is_admin(account) and hmac.compare_digest(
                    self.repository.credential_stamp(account.account_id) or "", session["stamp"])
            except AccountRegistryError:
                allowed = False
            if not allowed:
                self._sessions.pop(token, None)
                self._save_remembered_sessions()
                raise AdminError(401, "administrator session is no longer valid")
            return account, session

    def invalidate(self, account_id):
        with self._lock:
            self._sessions = {key: value for key, value in self._sessions.items()
                              if value["account_id"] != account_id}
            self._save_remembered_sessions()

    def _refresh_open_npc_shops(self, shop_id):
        """Refresh cached offers for players currently viewing this shop."""
        app = self.application
        if app is None:
            return 0
        refreshed = 0
        for server in (app.characters, app.login):
            for player_session in server.session_snapshot():
                with player_session.flow_lock:
                    open_shop_id = player_session.gameplay_open_shop_id
                if open_shop_id != shop_id:
                    continue
                try:
                    refreshed += bool(call_admin_command(server.admin_commands,
                        lambda server=server, player_session=player_session:
                            server._refresh_open_npc_shop(player_session, shop_id),
                        session=player_session,
                    ))
                except Exception as exc:
                    # The durable CMS write is already committed. A player who
                    # is disconnecting or whose game service is stopping can
                    # reopen the shop to receive the saved catalog.
                    print(f"[Admin] could not refresh NPC shop {shop_id!r}: {exc}")
        return refreshed

    def online_characters(self):
        result = {}
        app = self.application
        if app is not None:
            for server in (app.login, app.characters):
                for session in server.session_snapshot():
                    character = session.gameplay_character
                    if character is not None and session.connected and session.gameplay_mode:
                        if not session.gameplay_presence_departed:
                            result[int(character.character_id)] = session.gameplay_map
            instance_manager = getattr(app, "instance_manager", None)
            if instance_manager is not None:
                result.update(instance_manager.live_character_snapshot())
        return result

    def status(self):
        services = []
        app = self.application
        if app is not None:
            for service in app.services:
                threads = getattr(service, "_threads", ())
                services.append({"name": service.service_name, "port": service.port,
                                 "running": bool(threads) and all(t.is_alive() for t in threads),
                                 "connections": len(service.session_snapshot())})
            if app.accounts is not None:
                services.append({"name": "Account HTTP", "port": app.accounts.port,
                                 "running": bool(app.accounts._thread and app.accounts._thread.is_alive())})
        services.append({"name": "Admin HTTP", "port": self.port,
                         "running": bool(self._thread and self._thread.is_alive())})
        with self.repository.lock:
            booking_counts = dict(self.repository.db.execute(
                "SELECT status,COUNT(*) FROM admin_bookings GROUP BY status"))
        return {"uptime_seconds": int(time.time() - self.started_at),
                "client_build": active_table_path().stem.removeprefix('command_ids_') if active_table_path() else 'builtin',
                "accounts": self.registry.count_accounts(), "characters": len(self.store.profiles()),
                "online_characters": len(self.online_characters()),
                "game_sessions": self.registry.count_active_sessions(),
                "bookings": booking_counts, "services": services,
                "warnings": list(self.store.warnings),
                "watchdog": app.stall_watchdog.statistics() if app is not None else None}

    def character_summary(self, profile, *, owner=None, online=None):
        online = self.online_characters() if online is None else online
        state = self.store.get(profile.character_id)
        membership = None if state is None else {
            "type": int(state.membership_type),
            "active": membership_is_active(
                state.membership_type,
                state.membership_active,
                state.membership_expires_at,
            ),
            "expires_at": str(state.membership_expires_at),
            "premium_expires_at": str(
                state.membership_premium_expires_at
            ),
        }
        currencies = None
        additional_currencies = None
        if state is not None:
            currencies = {
                "andermant": int(state.currency.andermant),
                "gold": int(state.currency.gold),
                "badge_of_honor": int(state.currency.badge_of_honor),
                "legacy_progression": int(state.currency.legacy_progression),
                "draken": int(state.currency.draken),
                "glyph_of_power": int(state.currency.glyph_of_power),
            }
            wallet = purge_unsupported_game_currency_balances(
                state.game_currencies
            )
            additional_currencies = {
                name: int(wallet.get(wire_id, 0))
                for name, wire_id in self.delivery.available_game_currencies().items()
            }
        return {"character_id": profile.character_id, "name": profile.name,
                "class_id": profile.class_id, "level": profile.level,
                "map_id": online.get(profile.character_id, state.map_id if state else profile.map_id),
                "online": profile.character_id in online, "owner": owner,
                "saved_at": state.saved_at if state else None,
                "has_state": state is not None, "membership": membership,
                "currencies": currencies,
                "additional_currencies": additional_currencies}

    def copy_account_characters(self, source_account_id, payload, actor, reason):
        """Copy saved characters to an existing or newly created account."""
        source_account = self.registry.account_by_id(source_account_id)
        requested = payload.get("characters")
        if not isinstance(requested, list) or not requested:
            raise ValueError("select at least one character to copy")

        selected = []
        seen_ids = set()
        online = self.online_characters()
        source_ids = set(source_account.character_ids)
        for entry in requested:
            if not isinstance(entry, dict):
                raise ValueError("each copied character must include an ID and name")
            character_id = entry.get("character_id")
            if type(character_id) is not int or character_id <= 0:
                raise ValueError("character ID must be a positive integer")
            if character_id in seen_ids:
                raise ValueError("a character can only be selected once")
            seen_ids.add(character_id)
            if character_id not in source_ids:
                raise ValueError("selected character does not belong to the source account")
            if character_id in online:
                raise ValueError("selected characters must be offline before they can be copied")
            profile = self.store.get_profile(character_id)
            if profile is None:
                raise ValueError(f"character {character_id} has no saved profile")
            name = character_name(entry.get("name"))
            state = self.store.get(character_id)
            if state is not None:
                profile = replace(profile, map_id=state.map_id, gold=state.currency.gold)
            selected.append((character_id, name, profile, state))

        destination_id = payload.get("destination_account_id")
        create_destination = destination_id is None
        if create_destination:
            username = validate_username(payload.get("username", ""))
            password = validate_password(payload.get("password"))
            destination = None
        else:
            if type(destination_id) is not int or destination_id <= 0:
                raise ValueError("destination account ID must be a positive integer")
            if "username" in payload or "password" in payload:
                raise ValueError("choose an existing account or provide new account credentials")
            destination = self.registry.account_by_id(destination_id)
            username = destination.username
            password = None

        app = self.application
        service = getattr(app, "characters", None) if app is not None else None
        if service is None or not hasattr(service, "character_roster_lock"):
            raise ValueError("the character service is unavailable")
        selection = service.character_selection

        with self._character_copy_lock:
            created_account = False
            copied_ids = []
            added_roster_ids = []
            roster_changed = False
            try:
                if create_destination:
                    destination = self.registry.register(username, password)
                    created_account = True
                else:
                    destination = self.registry.account_by_id(destination_id)

                copied = []
                with service.character_roster_lock:
                    destination = self.registry.account_by_id(destination.account_id)
                    if len(destination.character_ids) + len(selected) > int(selection.character_slots):
                        raise ValueError("destination account has no free character slots")

                    roster = selection.characters
                    existing_names = {
                        str(character.name).casefold() for character in roster
                    }
                    existing_names.update(
                        profile.name.casefold() for profile in self.store.profiles()
                    )
                    requested_names = set()
                    for _source_id, name, _profile, _state in selected:
                        folded = name.casefold()
                        if folded in existing_names or folded in requested_names:
                            raise ValueError(f"character name {name!r} already exists")
                        requested_names.add(folded)

                    used_ids = {
                        int(character.character_id) for character in roster
                    }
                    used_ids.update(
                        int(profile.character_id) for profile in self.store.profiles()
                    )
                    next_id = max(
                        max(used_ids, default=LOCAL_CHARACTER_ID_BASE - 1),
                        LOCAL_CHARACTER_ID_BASE - 1,
                    ) + 1

                    def allocate_character_id():
                        nonlocal next_id
                        if next_id > 0xFFFFFFFF:
                            next_id = LOCAL_CHARACTER_ID_BASE
                        while next_id in used_ids:
                            next_id += 1
                        if next_id > 0xFFFFFFFF:
                            raise ValueError("no free character IDs remain")
                        character_id = next_id
                        used_ids.add(character_id)
                        next_id += 1
                        return character_id

                    for source_id, name, profile, state in selected:
                        new_id = allocate_character_id()
                        new_profile = replace(
                            profile,
                            character_id=new_id,
                            name=name,
                            admin_privileges=False,
                            admin_name_color=False,
                        )
                        new_state = (
                            replace(
                                state,
                                character_id=new_id,
                                admin_booking_ids=(),
                                membership_type=NO_MEMBERSHIP,
                                membership_expires_at=datetime.now(timezone.utc).isoformat(),
                                membership_active=False,
                                membership_premium_expires_at="",
                            )
                            if state is not None else None
                        )
                        record_values = asdict(new_profile)
                        record_values.pop("gold", None)
                        record = CharacterRecord(**record_values)
                        if new_state is not None:
                            record.map_id = new_state.map_id
                            record.premium_currency = new_state.currency.andermant

                        self.registry.claim_character(destination.username, new_id)
                        copied_ids.append(new_id)
                        if new_state is None:
                            self.store.put_profile(new_profile)
                        else:
                            self.store.put(new_state, profile=new_profile)
                        saved_profile = self.store.get_profile(new_id)
                        if saved_profile is not None:
                            record.premium_currency = saved_profile.premium_currency

                        roster.append(record)
                        added_roster_ids.append(new_id)
                        equipment = getattr(service, "character_equipment", {})
                        if source_id in equipment:
                            equipment[new_id] = copy.deepcopy(equipment[source_id])
                        service.character_roster_revision += 1
                        roster_changed = True
                        copied.append({
                            "source_character_id": source_id,
                            "character_id": new_id,
                            "name": name,
                        })

                    self.store.flush()

                service._reencode_character_selection()
                destination = self.registry.account_by_id(destination.account_id)
                self.repository.audit(actor.username, "account.characters.copy", destination.account_id, {
                    "source_account_id": source_account.account_id,
                    "characters": copied,
                    "reason": reason,
                })
                return {
                    "copied": len(copied),
                    "characters": copied,
                    "account": self.account_document(destination),
                }
            except Exception:
                if added_roster_ids:
                    with service.character_roster_lock:
                        selection.characters[:] = [
                            character for character in selection.characters
                            if int(character.character_id) not in set(added_roster_ids)
                        ]
                        equipment = getattr(service, "character_equipment", {})
                        for character_id in added_roster_ids:
                            equipment.pop(character_id, None)
                        service.character_roster_revision += 1
                        roster_changed = True
                for character_id in copied_ids:
                    self.store.delete(character_id)
                    if not created_account:
                        self.registry.release_character(character_id)
                if copied_ids:
                    self.store.flush()
                if created_account:
                    self.registry.delete_account(username)
                if roster_changed:
                    service._reencode_character_selection()
                raise

    def change_account_membership(self, account_id, payload, account, reason):
        target = self.registry.account_by_id(account_id)
        character_ids = tuple(int(value) for value in target.character_ids)
        if not character_ids:
            raise ValueError("account has no characters")
        if any(self.store.get_profile(cid) is None for cid in character_ids):
            raise ValueError("every account character must have a saved profile")
        online = self.online_characters()
        if any(cid in online for cid in character_ids):
            raise ValueError("all characters on the account must be offline")
        states = [(cid, self.store.get(cid)) for cid in character_ids]
        if any(state is None for _cid, state in states):
            raise ValueError(
                "every character must enter the game once before membership can be changed"
            )

        tier = payload.get("tier")
        if type(tier) is not int or tier not in {
            PREMIUM_MEMBERSHIP, DELUXE_MEMBERSHIP,
        }:
            raise ValueError("choose Premium or Deluxe")
        action = payload.get("action")
        if action not in {"grant", "remove"}:
            raise ValueError("choose whether to grant or remove a plan")
        days = payload.get("days")
        if action == "grant" and (
            type(days) is not int or not 1 <= days <= 3650
        ):
            raise ValueError("duration must be a whole number from 1 to 3650 days")

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        def remaining_expiry(value):
            if not value:
                return None
            try:
                expiry = parse_membership_expiry(value)
            except (TypeError, ValueError):
                return None
            return expiry if expiry > now else None

        updates = []
        matched = 0
        for cid, state in states:
            active = membership_is_active(
                state.membership_type,
                state.membership_active,
                state.membership_expires_at,
                now=now,
            )
            current_type = (
                int(state.membership_type) if active else NO_MEMBERSHIP
            )
            current_expiry = remaining_expiry(state.membership_expires_at)
            premium_expiry = remaining_expiry(
                state.membership_premium_expires_at
            )

            if action == "grant":
                duration = timedelta(days=days)
                if tier == PREMIUM_MEMBERSHIP and current_type == DELUXE_MEMBERSHIP:
                    # Keep Deluxe active and queue Premium to begin after it.
                    base = premium_expiry or now
                    updated = replace(
                        state,
                        membership_premium_expires_at=(base + duration).isoformat(),
                    )
                elif tier == PREMIUM_MEMBERSHIP:
                    base = current_expiry if current_type == PREMIUM_MEMBERSHIP else premium_expiry
                    updated = replace(
                        state,
                        membership_type=PREMIUM_MEMBERSHIP,
                        membership_expires_at=((base or now) + duration).isoformat(),
                        membership_active=True,
                        membership_premium_expires_at="",
                    )
                else:
                    if current_type == PREMIUM_MEMBERSHIP:
                        premium_expiry = current_expiry
                    base = current_expiry if current_type == DELUXE_MEMBERSHIP else now
                    updated = replace(
                        state,
                        membership_type=DELUXE_MEMBERSHIP,
                        membership_expires_at=(base + duration).isoformat(),
                        membership_active=True,
                        membership_premium_expires_at=(
                            premium_expiry.isoformat() if premium_expiry else ""
                        ),
                    )
                matched += 1
            elif tier == PREMIUM_MEMBERSHIP:
                if current_type == PREMIUM_MEMBERSHIP:
                    updated = replace(
                        state,
                        membership_type=NO_MEMBERSHIP,
                        membership_expires_at=now_iso,
                        membership_active=False,
                        membership_premium_expires_at="",
                    )
                    matched += 1
                elif (
                    int(state.membership_type) == DELUXE_MEMBERSHIP
                    and premium_expiry
                ):
                    updated = replace(
                        state, membership_premium_expires_at="",
                    )
                    matched += 1
                else:
                    updated = state
            elif int(state.membership_type) == DELUXE_MEMBERSHIP:
                if premium_expiry:
                    updated = replace(
                        state,
                        membership_type=PREMIUM_MEMBERSHIP,
                        membership_expires_at=premium_expiry.isoformat(),
                        membership_active=True,
                        membership_premium_expires_at="",
                    )
                else:
                    updated = replace(
                        state,
                        membership_type=NO_MEMBERSHIP,
                        membership_expires_at=now_iso,
                        membership_active=False,
                        membership_premium_expires_at="",
                    )
                matched += 1
            else:
                updated = state

            if updated != state:
                updates.append(updated)

        if action == "remove" and not matched:
            raise ValueError("none of the account characters has that plan")
        if updates:
            self.store.set_account_membership(account_id, updates[0])
            for updated in updates:
                self.store.put(updated)
            self.store.flush()
        self.repository.audit(account.username, "account.membership", account_id, {
            "action": action,
            "tier": tier,
            "days": days if action == "grant" else None,
            "characters_updated": len(updates),
            "reason": reason,
        })
        return {"ok": True, "characters_updated": len(updates)}

    def set_account_character_currencies(self, account_id, payload, actor, reason):
        """Write one offline character's saved currency balances from the CMS."""

        target = self.registry.account_by_id(account_id)
        cid = payload.get("character_id")
        if type(cid) is not int or cid <= 0:
            raise ValueError("character ID must be a positive integer")
        if cid not in target.character_ids:
            raise ValueError("character does not belong to this account")
        if self.store.get_profile(cid) is None:
            raise ValueError("character not found")
        if cid in self.online_characters():
            raise ValueError("character must be offline before currencies can be changed")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("character must enter the game once before currencies can be changed")
        changes = payload.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be an object")

        limits = {
            "andermant": 0xFFFFFFFF,
            "gold": 0xFFFFFFFFFFFFFFFF,
            "badge_of_honor": 0xFFFFFFFF,
            "legacy_progression": 0xFFFFFFFF,
            "draken": 0xFFFFFFFF,
            "glyph_of_power": 0xFFFFFFFFFFFFFFFF,
        }

        def parse_balance(key, raw, limit):
            if isinstance(raw, str) and raw.isdigit():
                value = int(raw)
            elif type(raw) is int:
                value = raw
            else:
                raise ValueError(f"{key} must be a whole number")
            if not 0 <= value <= limit:
                raise ValueError(
                    f"{key} must be a whole number from 0 to {limit:,}"
                )
            return value

        fixed = {}
        for key, limit in limits.items():
            if key in changes:
                fixed[key] = parse_balance(key, changes[key], limit)

        raw_additional = changes.get("additional_currencies", {})
        if not isinstance(raw_additional, dict):
            raise ValueError("additional_currencies must be an object")
        available = self.delivery.available_game_currencies()
        wallet = purge_unsupported_game_currency_balances(state.game_currencies)
        for name, raw in raw_additional.items():
            if name not in available:
                raise ValueError(
                    f"unknown or unavailable for the selected client content: {name}"
                )
            wallet[available[name]] = parse_balance(
                name, raw, 0xFFFFFFFFFFFFFFFF
            )

        currency = replace(
            state.currency,
            currency_type=fixed.get("andermant", state.currency.andermant),
            amount=fixed.get("gold", state.currency.gold),
            values=(
                fixed.get("badge_of_honor", state.currency.badge_of_honor),
                fixed.get(
                    "legacy_progression", state.currency.legacy_progression
                ),
                fixed.get("draken", state.currency.draken),
            ),
            delta=fixed.get("glyph_of_power", state.currency.glyph_of_power),
        )
        updated = replace(state, currency=currency, game_currencies=wallet)
        self.store.put(updated, flush=True)
        self.repository.audit(actor.username, "character.currencies.update", cid, {
            "fixed": fixed,
            "additional_currencies": dict(raw_additional),
            "reason": reason,
        })
        return {"ok": True, "character_id": cid}

    def set_privileges(self, cid, changes, account, reason):
        """Grant or revoke the NewPlayer administrator flags for one character.

        The roster record is what every account save rebuilds the profile from,
        so writing only the profile would be undone by the next autosave.
        """
        if not isinstance(changes, dict) or not changes:
            raise ValueError("choose at least one privilege to change")
        if set(changes) - GAME_PRIVILEGES:
            raise ValueError("choose admin_privileges or admin_name_color")
        for key, value in changes.items():
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        owner = self.registry.character_owner(cid)
        if (changes.get("admin_privileges") is False and owner is not None
                and owner.account_id == account.account_id
                and self.repository.role(account.account_id) is None):
            raise ValueError("your CMS access comes from this character's game administrator "
                             "privileges; grant an explicit CMS role first")
        application, chat_sessions, gameplay_sessions = self.application, 0, 0
        roster = False
        if application is not None:
            service = application.characters
            with service.character_roster_lock:
                for character in service.character_selection.characters:
                    if int(character.character_id) == cid:
                        roster = True
                        for key, value in changes.items():
                            setattr(character, key, value)
        profile = replace(self.store.get_profile(cid), **changes)
        self.store.put_profile(profile, flush=True)
        if application is not None:
            chat = getattr(application, "chat", None)
            if chat is not None:
                chat_sessions = chat.refresh_identity(cid)
            for server in (application.login, application.characters):
                for session in server.session_snapshot():
                    character = session.gameplay_character
                    if character is None or int(character.character_id) != cid:
                        continue
                    gameplay_sessions += bool(self._update_session_character(
                        server, session, cid, changes,
                    ))
        details = {**changes, "reason": reason, "roster": roster,
                   "chat_sessions": chat_sessions, "gameplay_sessions": gameplay_sessions}
        self.repository.audit(account.username, "character.privileges", cid, details)
        return {"ok": True, "chat_sessions": chat_sessions, "gameplay_sessions": gameplay_sessions}

    def level_range(self, class_id):
        """The levels this class can hold, or None when it has no authored XP table."""
        try:
            return player_level_range(self.static_database_path, CLASS_NAMES.get(class_id, ""))
        except ValueError:
            return None

    def wisdom_level_range(self):
        with closing(sqlite3.connect(
                self.static_database_path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            row = database.execute(
                "SELECT MIN(Level), MAX(Level) FROM _Template_TalentXPLevel "
                "WHERE TalentCategory='Knowledge'").fetchone()
        if row is None or row[0] is None or row[1] is None:
            raise ValueError("Wisdom progression is not available in the static database")
        return int(row[0]), int(row[1])

    def wisdom_xp_for_level(self, level):
        with closing(sqlite3.connect(
                self.static_database_path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            row = database.execute(
                "SELECT XP FROM _Template_TalentXPLevel "
                "WHERE TalentCategory='Knowledge' AND Level=?", (level,)).fetchone()
        if row is None:
            raise ValueError(f"Wisdom level {level} is not defined")
        return int(row[0])

    def wisdom_progression_level(self, experience):
        with closing(sqlite3.connect(
                self.static_database_path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            row = database.execute(
                "SELECT MAX(Level) FROM _Template_TalentXPLevel "
                "WHERE TalentCategory='Knowledge' AND XP<=?", (max(0, int(experience)),)).fetchone()
        return max(0, int(row[0] or 0))

    def set_wisdom_level(self, cid, level, account, reason):
        if type(level) is not int:
            raise ValueError("Wisdom level must be a whole number")
        lowest, highest = self.wisdom_level_range()
        if not lowest <= level <= highest:
            raise ValueError(f"Wisdom level must be between {lowest} and {highest}")
        experience = self.wisdom_xp_for_level(level)
        state = self.store.get(cid)
        if state is None:
            raise ValueError("This character must enter the game once before Wisdom can be changed")
        points = tuple(state.talent_category_points)
        if len(points) != 4:
            raise ValueError("This character has no saved talent progression")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            raise ValueError("Character is changing maps or initializing; try again shortly")
        current_xp = points[1]
        if target is not None:
            with target[1].flow_lock:
                live_points = tuple(target[1].gameplay_talent_category_points)
            if len(live_points) != 4:
                raise ValueError("Character has no active talent progression")
            current_xp = live_points[1]
        current_level = self.wisdom_progression_level(current_xp)
        if level == current_level:
            raise ValueError("Character already has that Wisdom Level")
        if target is not None:
            result = self.live.set_wisdom_level(cid, experience)
            if not result:
                raise ValueError("Character session changed; refresh and try again")
            self.store.flush()
        else:
            updated = (int(points[0]), experience, int(points[2]), int(points[3]))
            self.store.put(replace(state, talent_category_points=updated), flush=True)
        details = {"from_level": current_level, "to_level": level,
                   "experience": experience, "reason": reason,
                   "online": target is not None}
        self.repository.audit(account.username, "character.wisdom", cid, details)
        return {"ok": True, "wisdom_level": level, "gameplay_sessions": int(target is not None)}

    def change_honor_points(self, cid, mode, amount, account, reason):
        """Set or increase a character's career PvP honor total."""
        if mode not in {"set", "increase"}:
            raise ValueError("choose whether to set or increase honor points")
        if type(amount) is not int or amount < 0:
            raise ValueError("honor points must be a non-negative whole number")
        if amount > 0xFFFFFFFF:
            raise ValueError("honor points cannot exceed 4,294,967,295")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("This character must enter the game once before honor can be changed")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            raise ValueError("Character is changing maps or initializing; try again shortly")
        current = max(0, int(state.honor_points))
        if target is not None:
            with target[1].flow_lock:
                current = max(0, int(target[1].gameplay_honor_points))
        updated = amount if mode == "set" else current + amount
        if updated > 0xFFFFFFFF:
            raise ValueError("resulting honor points cannot exceed 4,294,967,295")
        if updated == current:
            raise ValueError("honor points already have that value")
        if target is not None:
            if not self.live.set_honor_points(cid, updated):
                raise ValueError("Character session changed; refresh and try again")
            self.store.flush()
        else:
            self.store.put(replace(state, honor_points=updated), flush=True)
        self.repository.audit(account.username, "character.honor_points", cid, {
            "mode": mode, "from": current, "to": updated,
            "amount": amount, "reason": reason, "online": target is not None,
        })
        return {"ok": True, "honor_points": updated,
                "gameplay_sessions": int(target is not None)}

    def set_identity(self, cid, changes, account, reason):
        """Update identity fields and safely apply offline class changes.

        The roster record is what every account save rebuilds the profile from,
        and an online session holds its own copy whose level is carried back
        onto that record on the next autosave, so the profile, the roster and
        the live copies all have to change together.
        """
        if not isinstance(changes, dict) or not changes or set(changes) - IDENTITY_FIELDS:
            raise ValueError("choose a new name, level, gender, or class")
        profile = self.store.get_profile(cid)
        owner = self.registry.character_owner(cid)
        if profile is None or owner is None:
            raise ValueError("character must exist and belong to an account")
        class_id = profile.class_id
        class_name = CLASS_NAMES.get(profile.class_id, "")
        values = {}
        class_change = False
        if "name" in changes:
            values["name"] = character_name(changes["name"])
        if "class_id" in changes:
            target_class_id = changes["class_id"]
            if type(target_class_id) is not int:
                raise ValueError("class must be a playable character class")
            class_change = target_class_id != profile.class_id
            if class_change and target_class_id not in CLASS_NAMES:
                raise ValueError("choose a playable character class")
            if class_change:
                if cid in self.online_characters():
                    raise ValueError("class can only be changed while the character is offline")
                target_class_name = CLASS_NAMES[target_class_id]
                bounds = self.level_range(target_class_id)
                if bounds is None or not bounds[0] <= profile.level <= bounds[1]:
                    raise ValueError(
                        f"current level {profile.level} is not available for {target_class_name}; "
                        "change the level first"
                    )
                class_id = target_class_id
                class_name = target_class_name
                values["class_id"] = target_class_id
        if "level" in changes:
            bounds = self.level_range(class_id)
            if type(changes["level"]) is not int:
                raise ValueError("level must be a whole number")
            if bounds is None:
                raise ValueError("this class has no authored levels to choose from")
            lowest, highest = bounds
            if not lowest <= changes["level"] <= highest:
                raise ValueError(f"level must be between {lowest} and {highest} for this class")
            values["level"] = changes["level"]
        if "gender" in changes:
            if type(changes["gender"]) is not int or changes["gender"] not in (0, 1):
                raise ValueError("gender must be 0 or 1")
            values["gender"] = changes["gender"]
        saved = dict(values)
        if "level" in values or class_change:
            target_level = values.get("level", profile.level)
            saved["progression_u32"] = player_level_xp(self.static_database_path,
                                                       class_name, target_level)[0]
        state = self.store.get(cid) if class_change else None
        converted_items = 0
        unconverted_items = ()
        if state is not None:
            inventory = clone_inventory_info(state.inventory)
            converted_items, unconverted_items = convert_class_incompatible_items(
                inventory,
                static_database_path=self.static_database_path,
                class_name=class_name,
                source_class=CLASS_NAMES.get(profile.class_id, ""),
            )
            # The saved QuickSlotsInfo embeds skill IDs from the old class.
            # Drop it so the next login builds a bar for the new class.
            saved_state = replace(
                state,
                inventory=inventory,
                quick_slots=None,
                talent_categories=(
                    TalentCategorySelection(
                        ACTIVE_SKILL_TALENT_PRESELECTION, (), ()
                    ),
                    TalentCategorySelection(0, (), ()),
                    TalentCategorySelection(0, (), ()),
                    TalentCategorySelection(0, (), ()),
                ),
                skill_talent_presets={},
                category_talent_presets={},
            )
        else:
            saved_state = None
        if class_change:
            saved["quickbar_skill_slots"] = None
        application = self.application
        class_template_row = class_selection_equipment = None
        if class_change and application is not None:
            service = application.characters
            static_database = getattr(service, "static_database", None)
            if static_database is not None:
                try:
                    class_template_row = static_database.player_template_row_index(class_id)
                    class_selection_equipment = static_database.character_generation_equipment(
                        class_id
                    )
                except (OSError, ValueError) as exc:
                    raise ValueError("target class assets are unavailable") from exc
        roster, chat_sessions, gameplay_sessions = False, 0, 0
        if "name" in values and any(other.character_id != cid
                                    and other.name.casefold() == values["name"].casefold()
                                    for other in self.store.profiles()):
            raise ValueError("another character already uses that name")
        if application is not None:
            service = application.characters
            with service.character_roster_lock:
                if "name" in values and any(
                        character.name.casefold() == values["name"].casefold()
                        and int(character.character_id) != cid
                        for character in service.character_selection.characters):
                    raise ValueError("another character already uses that name")
                for character in service.character_selection.characters:
                    if int(character.character_id) != cid:
                        continue
                    roster = True
                    for key, value in values.items():
                        setattr(character, key, value)
                    if class_change:
                        character.quickbar_skill_slots = None
                    if "level" in values or class_change:
                        character.progression_u32 = saved["progression_u32"]
                    service.character_roster_revision += 1
            if class_change and not roster:
                raise ValueError("character is not in the loaded roster; refresh the CMS and try again")
            if class_change:
                if class_template_row is not None:
                    service.player_template_rows[class_id] = class_template_row
                if state is None:
                    if class_selection_equipment is None:
                        service.character_equipment.pop(cid, None)
                    else:
                        service.character_equipment[cid] = class_selection_equipment
            if roster:
                service._reencode_character_selection()
        updated_profile = replace(profile, **saved)
        if saved_state is not None:
            self.store.put(saved_state, profile=updated_profile, flush=True)
        else:
            self.store.put_profile(updated_profile, flush=True)
        if application is not None:
            chat = getattr(application, "chat", None)
            if chat is not None:
                chat_sessions = chat.refresh_identity(cid)
            for server in (application.login, application.characters):
                for session in server.session_snapshot():
                    character = session.gameplay_character
                    if character is None or int(character.character_id) != cid:
                        continue
                    gameplay_sessions += bool(self._update_session_character(
                        server, session, cid, values,
                        progression_xp=saved.get("progression_u32"),
                    ))
            if "level" in values and values["level"] != profile.level:
                self.live.refresh_progress(cid, previous_level=profile.level)
        details = {**values, "reason": reason, "experience": saved.get("progression_u32"),
                   "roster": roster, "chat_sessions": chat_sessions,
                   "gameplay_sessions": gameplay_sessions,
                   "items_converted": converted_items,
                   "item_templates_without_class_variant": list(unconverted_items)}
        self.repository.audit(account.username, "character.identity", cid, details)
        return {"ok": True, "chat_sessions": chat_sessions,
                "gameplay_sessions": gameplay_sessions,
                "class_id": class_id if class_change else profile.class_id,
                "items_converted": converted_items,
                "item_templates_without_class_variant": list(unconverted_items)}

    @staticmethod
    def _update_session_character(server, session, cid, changes, *, progression_xp=None):
        """Serialize live identity/privilege publication with gameplay commands."""
        def commit():
            if not server.is_session_current(session):
                return False
            with session.flow_lock:
                character = session.gameplay_character
                if character is None or int(character.character_id) != cid:
                    return False
                for key, value in changes.items():
                    setattr(character, key, value)
                if progression_xp is not None:
                    character.progression_u32 = progression_xp
                    points = tuple(session.gameplay_talent_category_points)
                    if len(points) == 4:
                        # XP grants compare both totals; update them together so
                        # a lowered level cannot inherit the previous XP floor.
                        session.gameplay_talent_category_points = (
                            progression_xp, points[1], points[2], points[3],
                        )
            return True

        return call_admin_command(server.admin_commands, commit, session=session)

    def copy_character_inventory(self, source_cid, target_cid, actor, reason):
        """Append copies of every owned item to a fully loaded live character."""

        if type(target_cid) is not int or target_cid <= 0:
            raise ValueError("target character ID must be a positive integer")
        if int(source_cid) == target_cid:
            raise ValueError("source and target characters must be different")
        source_profile = self.store.get_profile(source_cid)
        target_profile = self.store.get_profile(target_cid)
        if (source_profile is None or target_profile is None
                or self.registry.character_owner(source_cid) is None
                or self.registry.character_owner(target_cid) is None):
            raise ValueError("source and target must be owned characters")
        source_live = self.live.find(source_cid)
        if source_cid in self.online_characters() and source_live is None:
            raise ValueError("source character is online but not fully loaded into a map")
        if source_live is not None:
            with source_live[1].flow_lock:
                if getattr(source_live[1], "gameplay_inventory_rewards_in_progress", 0):
                    raise ValueError("source inventory is being updated; try again shortly")
            source = PlayerPersistenceService._capture_account_state(
                source_live[0], source_live[1]
            )
        else:
            source = self.store.get(source_cid)
        if source is None:
            raise ValueError("source character must have saved gameplay state")

        target_live = self.live.find(target_cid)
        if target_live is None:
            raise ValueError("target character must be online and fully loaded into a map")
        target_server, target_session = target_live
        with target_session.flow_lock:
            if getattr(target_session, "gameplay_inventory_rewards_in_progress", 0):
                raise ValueError("target inventory is being updated; try again shortly")
            target_token = state_token(target_session)
        target = PlayerPersistenceService._capture_account_state(
            target_server, target_session
        )
        if target is None:
            raise ValueError("target character state is not ready")
        with target_session.flow_lock:
            if target_token != state_token(target_session):
                raise ValueError("target inventory changed; try the copy again")

        source_inventory = source.inventory
        inventory = clone_inventory_info(target.inventory)
        existing_ids = {
            int(item.item_id) for item in owned_inventory_items(inventory)
        }
        next_item_id = max(
            int(target.next_item_id), max(existing_ids, default=0) + 1
        )
        source_banks = {}
        for name in ("storage_a8", "storage_d0"):
            for item_id, slot in getattr(source_inventory, name).items():
                source_banks[int(item_id)] = (name, int(slot))
        source_ingredients = set(map(int, source_inventory.field_180))

        def bank_slot(name, item_id):
            capacity = (inventory.bank_storage_size if name == "storage_a8"
                        else inventory.extra_bank_storage_size)
            slots = getattr(inventory, name)
            used = set(map(int, slots.values()))
            for slot in range(max(0, int(capacity))):
                if slot not in used:
                    slots[item_id] = slot
                    return True
            return False

        def bag_slot(item_id):
            location = free_inventory_location(inventory)
            if location is None:
                return False
            name, slot = location
            getattr(inventory, name)[item_id] = slot
            return True

        def place_in_bank(item_id):
            return bank_slot("storage_a8", item_id) or bank_slot(
                "storage_d0", item_id
            )

        copied = 0
        copied_ids = set()
        for original in owned_inventory_items(source_inventory):
            if next_item_id > 0xFFFFFFFF:
                raise ValueError("target has no available item IDs")
            duplicate = clone_item_info(original)
            old_id = int(original.item_id)
            duplicate.item_id = next_item_id
            next_item_id += 1
            new_id = duplicate.item_id
            copied_ids.add(new_id)
            inventory.items.append(duplicate)

            old_bank = source_banks.get(old_id)
            placed = (
                bank_slot(old_bank[0], new_id) if old_bank else False
            )
            if not placed:
                placed = bag_slot(new_id) or place_in_bank(new_id)
            if not placed:
                raise ValueError(
                    "target has no free inventory or bank slots for all copied items"
                )
            copied += 1

        if not copied:
            raise ValueError("source character has no items to copy")
        inventory.changed_item_ids = []
        inventory.field_1e0 = False
        delta = clone_inventory_info(inventory)
        delta.items = [item for item in delta.items if item.item_id in copied_ids]
        delta.changed_item_ids = []
        delta.field_1e0 = True
        final = clone_inventory_info(inventory)
        final.items = []
        final.changed_item_ids = []
        final.field_158 = {}
        final.field_1e0 = False
        packet, packet_bits = encode_server_command_batch((
            ServerCommand(INVENTORY_INFO_COMMAND, delta, 1),
            ServerCommand(INVENTORY_INFO_COMMAND, final, 1),
        ), include_terminator=True)

        def commit():
            if not target_server.is_session_current(target_session):
                raise ValueError("target session changed; refresh and retry")
            with target_session.flow_lock:
                if not ready(target_session, target_cid):
                    raise ValueError("target must remain fully loaded in a map")
                if getattr(target_session, "gameplay_inventory_rewards_in_progress", 0):
                    raise ValueError("target inventory is being updated; try again shortly")
                if target_token != state_token(target_session):
                    return False
                target_session.gameplay_inventory = inventory
                target_session.gameplay_next_item_id = next_item_id
            PlayerPersistenceService._persist_gameplay_session(
                target_server, target_session, reason="CMS inventory copy"
            )
            target_session.send_reliable_ordered_split(
                packet, total_bit_length=packet_bits,
                label_prefix="admin-inventory-copy",
            )
            return True

        if not call_admin_command(target_server.admin_commands, commit, session=target_session):
            raise ValueError("target inventory changed; try the copy again")
        self.store.flush()
        self.repository.audit(actor.username, "character.inventory.copy", target_cid, {
            "source_character_id": source_cid,
            "source_name": source_profile.name,
            "target_name": target_profile.name,
            "items_copied": copied,
            "reason": reason,
        })
        return {"ok": True, "items_copied": copied,
                "source_name": source_profile.name,
                "target_name": target_profile.name}

    def complete_character_main_quests(self, cid, actor, reason, *, act_only=False):
        profile = self.store.get_profile(cid)
        owner = self.registry.character_owner(cid)
        if profile is None or owner is None:
            raise ValueError("character must exist and belong to an account")
        catalog = load_quest_catalog(DEFAULT_QUESTS_PATH)
        class_name = CLASS_NAMES.get(int(profile.class_id), "")
        chapter_acts = None
        if act_only:
            with closing(sqlite3.connect(
                f"file:{self.static_database_path.as_posix()}?mode=ro", uri=True,
            )) as database:
                chapter_acts = {
                    str(chapter_id).casefold(): str(act_id or "").casefold()
                    for chapter_id, act_id in database.execute(
                        "SELECT Id, ActId FROM _Template_Chapter"
                    )
                }
        main_quests, branches = _main_story_quests(
            catalog, class_name, chapter_acts=chapter_acts,
        )
        quests = (*main_quests, *branches)
        if not quests:
            raise ValueError("no main story quests are available for this character")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None

        completed = 0
        if online and target is None:
            instance_manager = getattr(self.application, "instance_manager", None)
            if instance_manager is None:
                raise ValueError("character is changing maps or initializing; try again shortly")
            remote_result = instance_manager.admin_quest_action(
                cid, "complete_main_quests", {
                    "quest_ids": [quest.quest_id for quest in quests],
                    "stamp": stamp,
                },
            )
            if remote_result is None:
                raise ValueError("character session changed; refresh and retry")
            completed = int(remote_result.get("newly_completed", 0))
        elif target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before quests can be changed")
            quest_log = dict(state.quest_log or {})
            for quest in quests:
                previous = quest_log.get(quest.quest_id, {})
                if int(previous.get("state", -1)) != QUEST_STATE_CLOSED:
                    completed += 1
                finished_mask = sum(1 << task.index for task in quest.tasks)
                quest_log[quest.quest_id] = QuestProgress(
                    quest.quest_id, state=QUEST_STATE_CLOSED,
                    finished_mask=finished_mask, completed_at=stamp,
                ).to_document()
            from dso_server.gameplay.map_unlocks import quest_map_unlocks
            unlocked_maps = quest_map_unlocks(
                str(self.static_database_path), (quest.quest_id for quest in quests),
            )
            self.store.put(replace(
                state, quest_log=quest_log,
                unlocked_maps=tuple(sorted({*state.unlocked_maps, *unlocked_maps})),
            ), flush=True)
        else:
            server, session = target

            def commit():
                from dso_server.services.admin_quest_actions import (
                    complete_main_quests_locked,
                )
                return complete_main_quests_locked(
                    server, session, cid,
                    [quest.quest_id for quest in quests], stamp,
                )

            live_result = call_admin_command(
                server.admin_commands, commit, session=session,
            )
            if not live_result:
                raise ValueError("character session changed; refresh and retry")
            completed = int(live_result.get("newly_completed", 0))
        action = ("character.quests.complete_act_main" if act_only
                  else "character.quests.complete_main")
        self.repository.audit(actor.username, action, cid, {
            "quest_count": len(quests), "main_quest_count": len(main_quests),
            "branch_count": len(branches), "newly_completed": completed,
            "online": online, "reason": reason,
            "scope": "act_main" if act_only else "all_main",
        })
        return {"ok": True, "quest_count": len(quests),
                "newly_completed": completed, "online": online,
                "branch_count": len(branches)}

    def undo_character_main_quests(self, cid, actor, reason):
        """Remove closed main-story records so the story can be replayed."""
        profile = self.store.get_profile(cid)
        if profile is None or self.registry.character_owner(cid) is None:
            raise ValueError("character must exist and belong to an account")
        catalog = load_quest_catalog(DEFAULT_QUESTS_PATH)
        class_name = CLASS_NAMES.get(int(profile.class_id), "")
        main_quests, branches = _main_story_quests(catalog, class_name)
        quests = {quest.key: quest for quest in (*main_quests, *branches)}
        quest_ids = [quest.quest_id for quest in quests.values()]
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        undone = []
        if online and target is None:
            instance_manager = getattr(self.application, "instance_manager", None)
            if instance_manager is None:
                raise ValueError("character is changing maps or initializing; try again shortly")
            result = instance_manager.admin_quest_action(
                cid, "undo_main_quests", {"quest_ids": quest_ids},
            )
            if result is None:
                raise ValueError("character session changed; refresh and retry")
            undone = [None] * int(result.get("undone", 0))
        elif target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before quests can be changed")
            quest_log = dict(state.quest_log or {})
            for quest_id, progress in tuple(quest_log.items()):
                quest = quests.get(str(quest_id).casefold())
                if quest is None or not isinstance(progress, dict):
                    continue
                if int(progress.get("state", -1)) != QUEST_STATE_CLOSED:
                    continue
                del quest_log[quest_id]
                undone.append(quest.quest_id)
            if not undone:
                raise ValueError("character has no completed main quests to undo")
            self.store.put(replace(state, quest_log=quest_log), flush=True)
        else:
            server, session = target

            def commit():
                from dso_server.services.admin_quest_actions import (
                    undo_main_quests_locked,
                )
                return undo_main_quests_locked(
                    server, session, cid, quest_ids,
                )

            live_result = call_admin_command(
                server.admin_commands, commit, session=session,
            )
            if not live_result:
                raise ValueError("character session changed; refresh and retry")
            undone = [None] * int(live_result.get("undone", 0))
        self.repository.audit(actor.username, "character.quests.undo_main", cid, {
            "undone": len(undone), "online": online, "reason": reason,
        })
        return {"ok": True, "undone": len(undone), "online": online}

    def replay_character_quest(self, cid, quest_id, actor, reason):
        """Reset one closed quest record so the character can play it again."""
        profile = self.store.get_profile(cid)
        if profile is None or self.registry.character_owner(cid) is None:
            raise ValueError("character must exist and belong to an account")
        if not isinstance(quest_id, str) or not quest_id.strip():
            raise ValueError("select a completed quest")
        quest = load_quest_catalog(DEFAULT_QUESTS_PATH).quest(quest_id.strip())
        if quest is None:
            raise ValueError("selected quest is not in the quest catalog")

        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            instance_manager = getattr(self.application, "instance_manager", None)
            if instance_manager is None:
                raise ValueError("character is changing maps or initializing; try again shortly")
            result = instance_manager.admin_quest_action(
                cid, "replay_quest", {"quest_id": quest.quest_id},
            )
            if result is None:
                raise ValueError("character is changing maps or initializing; try again shortly")
        elif target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before quests can be changed")
            quest_log = dict(state.quest_log or {})
            stored_id = next(
                (key for key in quest_log if str(key).casefold() == quest.key), None,
            )
            progress = quest_log.get(stored_id) if stored_id is not None else None
            if not isinstance(progress, dict):
                raise ValueError("selected quest is no longer completed")
            if int(progress.get("state", -1)) != QUEST_STATE_CLOSED:
                raise ValueError("selected quest is no longer completed")
            del quest_log[stored_id]
            self.store.put(replace(state, quest_log=quest_log), flush=True)
            result = {"ok": True, "quest_id": quest.quest_id, "online": False}
        else:
            server, session = target

            def commit():
                from dso_server.services.admin_quest_actions import (
                    replay_completed_quest_locked,
                )
                return replay_completed_quest_locked(
                    server, session, cid, quest.quest_id,
                )

            result = call_admin_command(
                server.admin_commands, commit, session=session,
            )
            if not result:
                raise ValueError("character session changed; refresh and retry")

        self.repository.audit(actor.username, "character.quests.replay_one", cid, {
            "quest_id": quest.quest_id, "online": online, "reason": reason,
        })
        return result

    def unlock_character_all_recipes(self, cid, actor, reason):
        if self.registry.character_owner(cid) is None or self.store.get_profile(cid) is None:
            raise ValueError("owned character not found")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("character must enter the game once before recipes can be changed")
        if cid in self.online_characters():
            raise ValueError("character must be offline; recipes will appear at next login")
        # The normal gameplay catalogue deliberately contains live recipes
        # only. CMS "all" must also include the legacy jewel crafting
        # schematic, which is retained in the recipe table with IsLive=0.
        with closing(sqlite3.connect(
            f"file:{self.static_database_path.as_posix()}?mode=ro", uri=True,
        )) as database:
            cols = {
                r[1] for r in database.execute("PRAGMA table_info(_Template_CraftingRecipes)").fetchall()
            }
            all_resources = {
                str(row[0]) for row in database.execute(
                    "SELECT DISTINCT RecipeItemReference "
                    "FROM _Template_CraftingRecipes "
                    "WHERE RecipeItemReference IS NOT NULL "
                    "AND RecipeItemReference<>''"
                )
            } if "RecipeItemReference" in cols else set()
            recipe_achievement_ids = {
                str(row[0]).casefold() for row in database.execute(
                    "SELECT DISTINCT AchievementReference "
                    "FROM _Template_CraftingRecipes "
                    "WHERE AchievementReference IS NOT NULL "
                    "AND AchievementReference<>''"
                )
            } if "AchievementReference" in cols else set()
        previous = set(state.recipe_book_resources)
        resources = tuple(sorted(previous | all_resources))
        achievements = {
            str(key).casefold(): AchievementProgress.from_document(value)
            for key, value in state.achievements.items()
            if isinstance(value, dict)
        }
        achievement_catalog = load_achievement_catalog(self.static_database_path)
        completed_achievements = 0
        for achievement_id in recipe_achievement_ids:
            definition = achievement_catalog.achievement(achievement_id)
            if definition is None:
                continue
            if complete_achievement(achievements, definition):
                completed_achievements += 1
        achievement_documents = {
            key: value.to_document() for key, value in achievements.items()
        }
        self.store.put(replace(
            state,
            recipe_book_resources=resources,
            achievements=achievement_documents,
        ), flush=True)
        newly_unlocked = len(set(resources) - previous)
        self.repository.audit(actor.username, "character.recipes.unlock_all", cid, {
            "newly_unlocked": newly_unlocked,
            "total_unlocked": len(resources),
            "achievements_completed": completed_achievements,
            "reason": reason,
        })
        return {"ok": True, "newly_unlocked": newly_unlocked,
                "total_unlocked": len(resources),
                "achievements_completed": completed_achievements}

    def obtain_character_all_achievements(self, cid, actor, reason):
        """Mark every evaluable live achievement complete for an offline character.

        Reward items are not delivered: completions recorded here use the
        ``legacy`` receipt status the achievement service already treats as
        historical, so a later login replays the record without granting
        items that were never earned through play.
        """
        if self.store.get_profile(cid) is None or self.registry.character_owner(cid) is None:
            raise ValueError("owned character not found")
        if cid in self.online_characters():
            raise ValueError("character must be offline; achievements appear at next login")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("character must enter the game once before achievements can be changed")
        catalog = load_achievement_catalog(self.static_database_path)
        achievements = {
            str(key).casefold(): AchievementProgress.from_document(value)
            for key, value in state.achievements.items()
            if isinstance(value, dict)
        }
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        eligible = [definition for definition in catalog.achievements.values()
                    if definition.event_kind is not None]
        newly_completed = 0
        for definition in eligible:
            progress = achievements.setdefault(definition.key, AchievementProgress())
            if progress.completed:
                continue
            progress.progress = definition.target
            progress.completed_at = stamp
            progress.reward_status = "legacy"
            newly_completed += 1
        total_completed = sum(
            1 for definition in eligible
            if (progress := achievements.get(definition.key)) is not None
            and progress.completed
        )
        documents = {key: value.to_document() for key, value in achievements.items()}
        self.store.put(
            replace(state, achievements=documents), flush=True,
            achievement_catalog=catalog,
        )
        self.repository.audit(actor.username, "character.achievements.obtain_all", cid, {
            "newly_completed": newly_completed,
            "total_completed": total_completed,
            "total_available": len(eligible),
            "reward_items_granted": False,
            "reason": reason,
        })
        return {"ok": True, "newly_completed": newly_completed,
                "total_completed": total_completed,
                "total_available": len(eligible),
                "account_wide": True}

    def complete_character_ammon_parallel_world_quests(self, cid, actor, reason):
        from dso_server.gameplay.map_unlocks import (
            map_unlock_catalog, quest_map_unlocks,
        )

        profile = self.store.get_profile(cid)
        owner = self.registry.character_owner(cid)
        if profile is None or owner is None:
            raise ValueError("character must exist and belong to an account")
        catalog = load_quest_catalog(DEFAULT_QUESTS_PATH)
        class_name = CLASS_NAMES.get(int(profile.class_id), "")
        quest_ids = {
            quest.quest_id.casefold()
            for quest in catalog.quests.values()
            if quest.quest_id.casefold().startswith("pw")
            and not quest.repeatable
            and "ammon" in f"{quest.giver} {quest.goal}".casefold()
        }
        # Ammon's hub doors and PW boss routes are gated by follow-up unlock
        # quests whose giver/goal is the regional quest NPC, not Ammon. Include
        # every non-repeatable quest explicitly named by a PW map access row.
        _travel_maps, map_accesses = map_unlock_catalog(
            str(self.static_database_path)
        )
        quest_ids.update(
            quest_id.casefold()
            for access_id, access_group, quest_id in map_accesses
            if quest_id
            and (access_id.casefold().startswith("pw")
                 or access_group.casefold().startswith("pw"))
        )
        quests = tuple(
            quest for quest in catalog.quests.values()
            if quest.quest_id.casefold() in quest_ids
            and not quest.repeatable
            and quest.accepts_class(class_name)
        )
        if not quests:
            raise ValueError("no Ammon Parallel Worlds quests are available")
        # Keep the unlock quest IDs for audit/UI reporting. The hub's entry
        # events use the persistent map grants to keep completed gates open.
        gate_quest_ids = {
            quest_id.casefold()
            for access_id, access_group, quest_id in map_accesses
            if quest_id
            and (access_id.casefold().startswith("pw")
                 or access_group.casefold().startswith("pw"))
        }
        gate_quest_ids.intersection_update(quest.quest_id.casefold() for quest in quests)
        unlocked_maps = quest_map_unlocks(
            str(self.static_database_path),
            (quest.quest_id for quest in quests),
        )
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None

        completed = 0
        if online and target is None:
            instance_manager = getattr(self.application, "instance_manager", None)
            if instance_manager is None:
                raise ValueError("character is changing maps or initializing; try again shortly")
            remote_result = instance_manager.admin_quest_action(
                cid, "complete_ammon_pw", {
                    "quest_ids": [quest.quest_id for quest in quests],
                    "stamp": stamp,
                },
            )
            if remote_result is None:
                raise ValueError("character session changed; refresh and retry")
            completed = int(remote_result.get("newly_completed", 0))
        elif target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before quests can be changed")
            quest_log = dict(state.quest_log or {})
            for quest in quests:
                previous = quest_log.get(quest.quest_id, {})
                if int(previous.get("state", -1)) != QUEST_STATE_CLOSED:
                    completed += 1
                finished_mask = sum(1 << task.index for task in quest.tasks)
                quest_log[quest.quest_id] = QuestProgress(
                    quest.quest_id, state=QUEST_STATE_CLOSED,
                    finished_mask=finished_mask, completed_at=stamp,
                ).to_document()
            self.store.put(replace(
                state,
                quest_log=quest_log,
                unlocked_maps=tuple(sorted(
                    {*(state.unlocked_maps or ()), *unlocked_maps}
                )),
            ), flush=True)
        else:
            server, session = target
            def commit():
                from dso_server.services.admin_quest_actions import (
                    complete_ammon_parallel_world_quests_locked,
                )
                return complete_ammon_parallel_world_quests_locked(
                    server, session, cid,
                    [quest.quest_id for quest in quests], stamp,
                )
            live_result = call_admin_command(server.admin_commands, commit, session=session)
            if not live_result:
                raise ValueError("character session changed; refresh and retry")
            completed = int(live_result["newly_completed"])
        self.repository.audit(actor.username, "character.quests.complete_ammon_parallel_worlds", cid, {
            "quest_count": len(quests), "newly_completed": completed,
            "gate_quest_count": len(gate_quest_ids),
            "online": online, "reason": reason,
        })
        return {"ok": True, "quest_count": len(quests),
                "newly_completed": completed,
                "gate_quest_count": len(gate_quest_ids),
                "online": online}

    def complete_character_active_quests(self, cid, actor, reason):
        """Hand in every open quest through the regular turn-in path.

        _quest_turn_in grants the quest rewards and removes quest items, so
        this needs the live session; an offline save has no reward pipeline.
        """
        if self.store.get_profile(cid) is None or self.registry.character_owner(cid) is None:
            raise ValueError("character must exist and belong to an account")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            instance_manager = getattr(self.application, "instance_manager", None)
            if instance_manager is None:
                raise ValueError("character must be online and fully loaded into a map")
            result = instance_manager.admin_quest_action(
                cid, "complete_active", {},
            )
            if result is None:
                raise ValueError("character must be online and fully loaded into a map")
            self.repository.audit(actor.username, "character.quests.complete_active", cid, {
                "completed": result.get("completed", 0),
                "failed": result.get("failed", []), "reason": reason,
            })
            return result
        if target is None:
            raise ValueError("character must be online and fully loaded into a map")
        server, session = target
        def commit():
            from dso_server.services.admin_quest_actions import (
                complete_active_quests_locked,
            )
            return complete_active_quests_locked(server, session, cid)

        result = call_admin_command(server.admin_commands, commit, session=session)
        if not result:
            raise ValueError("character session changed; refresh and retry")
        self.repository.audit(actor.username, "character.quests.complete_active", cid, {
            "completed": result.get("completed", 0),
            "failed": result.get("failed", []), "reason": reason,
        })
        return result

    def delete_character_item(self, cid, item_id, actor, reason):
        if type(item_id) is not int or item_id <= 0:
            raise ValueError("item ID must be a positive integer")
        profile = self.store.get_profile(cid)
        owner = self.registry.character_owner(cid)
        if profile is None or owner is None:
            raise ValueError("character must exist and belong to an account")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            raise ValueError("character is changing maps or initializing; try again shortly")

        if target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before inventory can be changed")
            inventory = clone_inventory_info(state.inventory)
        else:
            server, session = target
            with session.flow_lock:
                if not ready(session, cid):
                    raise ValueError("character must be fully loaded into a map")
                if getattr(session, "gameplay_inventory_rewards_in_progress", 0):
                    raise ValueError("character inventory is being updated; try again shortly")
                inventory_token = id(session.gameplay_inventory)
            state = PlayerPersistenceService._capture_account_state(server, session)
            if state is None:
                raise ValueError("character inventory is not ready")
            inventory = clone_inventory_info(state.inventory)

        item = next((entry for entry in owned_inventory_items(inventory)
                     if int(entry.item_id) == item_id), None)
        if item is None:
            raise ValueError("selected item is no longer in this character's inventory")
        inventory.items = [entry for entry in inventory.items if int(entry.item_id) != item_id]
        inventory.premium_inventory_overflow = [
            entry for entry in inventory.premium_inventory_overflow if int(entry.item_id) != item_id
        ]
        inventory.premium_storage_overflow = [
            entry for entry in inventory.premium_storage_overflow if int(entry.item_id) != item_id
        ]
        for name in ("equipment_slots", "storage_58", "storage_80", "storage_a8", "storage_d0", "field_158"):
            getattr(inventory, name).pop(item_id, None)
        for name in ("field_f8", "field_118", "field_180"):
            values = getattr(inventory, name)
            setattr(inventory, name, [value for value in values if int(value) != item_id])
        inventory.changed_item_ids = []
        inventory.field_1e0 = False

        if target is None:
            from dataclasses import replace as replace_state
            self.store.put(replace_state(state, inventory=inventory), flush=True)
        else:
            delta = clone_inventory_info(inventory)
            delta.changed_item_ids = [item_id]
            delta.field_1e0 = True
            final = clone_inventory_info(inventory)
            final.items = []
            final.changed_item_ids = []
            final.field_158 = {}
            packet, packet_bits = encode_server_command_batch((
                ServerCommand(INVENTORY_INFO_COMMAND, delta, inventory.actor_id),
                ServerCommand(INVENTORY_INFO_COMMAND, final, inventory.actor_id),
            ), include_terminator=True)
            def commit():
                if not server.is_session_current(session):
                    raise ValueError("character session changed; refresh and retry")
                with session.flow_lock:
                    if not ready(session, cid):
                        raise ValueError("character must remain fully loaded in a map")
                    if getattr(session, "gameplay_inventory_rewards_in_progress", 0):
                        raise ValueError("character inventory is being updated; try again shortly")
                    if id(session.gameplay_inventory) != inventory_token:
                        return False
                    session.gameplay_inventory = inventory
                PlayerPersistenceService._persist_gameplay_session(
                    server, session, reason="CMS inventory item deleted", flush=True
                )
                session.send_reliable_ordered_split(
                    packet, total_bit_length=packet_bits,
                    label_prefix="admin-inventory-item-delete",
                )
                return True
            if not call_admin_command(server.admin_commands, commit, session=session):
                raise ValueError("character inventory changed; refresh and try again")
        self.repository.audit(actor.username, "character.inventory.item.delete", cid, {
            "item_id": item_id, "template_id": item.template_id,
            "amount": item.amount, "online": target is not None, "reason": reason,
        })
        return {"ok": True, "item_id": item_id, "template_id": item.template_id,
                "amount": item.amount, "online": target is not None}

    def unlock_character_all_stickers(self, cid, account, reason):
        if (self.registry.character_owner(cid) is None
                or self.store.get_profile(cid) is None):
            raise ValueError("owned character not found")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("character must enter the game once before the sticker book can be changed")
        if cid in self.online_characters():
            raise ValueError("character must be offline; stickers will appear at next login")
        added = missing_sticker_entries(
            self.static_database_path,
            {entry.resource_id for entry in state.stickerbook_entries},
        )
        entries = tuple(sorted(
            (*state.stickerbook_entries, *added),
            key=lambda entry: entry.resource_id,
        ))
        self.store.put(replace(state, stickerbook_entries=entries), flush=True)
        self.repository.audit(account.username, "character.stickerbook.unlock_all", cid, {
            "newly_unlocked": len(added),
            "total_unlocked": len(entries),
            "reason": reason,
        })
        return {"ok": True, "newly_unlocked": len(added), "total_unlocked": len(entries)}

    def clear_character_stickerbook(self, cid, account, reason):
        if (self.registry.character_owner(cid) is None
                or self.store.get_profile(cid) is None):
            raise ValueError("owned character not found")
        state = self.store.get(cid)
        if state is None:
            raise ValueError("character must enter the game once before the sticker book can be changed")
        if cid in self.online_characters():
            raise ValueError("character must be offline; sticker changes appear at next login")
        removed = len(state.stickerbook_entries)
        self.store.put(
            replace(state, stickerbook_entries=()), flush=True,
        )
        self.repository.audit(account.username, "character.stickerbook.clear_all", cid, {
            "removed": removed,
            "reason": reason,
        })
        return {"ok": True, "removed": removed, "total_unlocked": 0}

    def _item_for_edit(self, cid, item_id):
        """The item and its inventory, from the live session when online."""
        if type(item_id) is not int or item_id <= 0:
            raise ValueError("item ID must be a positive integer")
        profile = self.store.get_profile(cid)
        if profile is None or self.registry.character_owner(cid) is None:
            raise ValueError("character must exist and belong to an account")
        online = cid in self.online_characters()
        target = self.live.find(cid) if online else None
        if online and target is None:
            raise ValueError("character is changing maps or initializing; try again shortly")
        state = token = None
        if target is None:
            state = self.store.get(cid)
            if state is None:
                raise ValueError("character must enter the game once before inventory can be changed")
            inventory = state.inventory
        else:
            server, session = target
            with session.flow_lock:
                if not ready(session, cid):
                    raise ValueError("character must be fully loaded into a map")
                inventory = session.gameplay_inventory
            token = id(inventory)
        item = next((entry for entry in owned_inventory_items(inventory)
                     if int(entry.item_id) == item_id), None)
        if item is None:
            raise ValueError("selected item is no longer in this character's inventory")
        editor = ItemEditor(self.static_database_path, item, CLASS_NAMES.get(profile.class_id, "mage"))
        return editor, target, state, inventory, token

    def item_editor(self, cid, item_id, draft=None):
        editor, target, _, inventory, _ = self._item_for_edit(cid, item_id)
        item = editor.item if draft is None else editor.apply(draft)
        return {**editor.document(item), "online": target is not None,
                "equipped": item_id in inventory.equipment_slots}

    def edit_character_item(self, cid, item_id, changes, actor, reason):
        """Save enchantment, enchantment-tier and base-roll changes on one item."""
        editor, target, state, inventory, token = self._item_for_edit(cid, item_id)
        before = editor.item
        if isinstance(changes, dict) and changes.get("base_target") is not None:
            raise ValueError("preview a base roll target first, then save the seed it picked")
        item = editor.finish(editor.apply(changes))
        summary = lambda value: {
            "base_enchantment_tier": value.field_38, "base_seed": value.field_18,
            "enchantments": [{"template_id": e.template_id, "value": e.value, "tier": e.field_08,
                              "kind": e.kind, "origin_item_level": e.field_0c}
                             for e in value.enchantments]}
        if summary(item) == summary(before):
            raise ValueError("no changes to save")
        inventory = clone_inventory_info(inventory)
        for name in ("items", "premium_inventory_overflow", "premium_storage_overflow"):
            setattr(inventory, name, [clone_item_info(item) if int(entry.item_id) == item_id else entry
                                      for entry in getattr(inventory, name)])
        inventory.changed_item_ids = []
        inventory.field_158 = {}
        inventory.field_1e0 = False
        equipped = item_id in inventory.equipment_slots
        if target is None:
            from dataclasses import replace as replace_state
            self.store.put(replace_state(state, inventory=inventory), flush=True)
            saved_item_id = item_id
        else:
            server, session = target
            edited_item = next(
                (entry for entry in inventory.items
                 if int(entry.item_id) == item_id),
                None,
            )
            packet = packet_bits = None
            mutation = None
            saved_item_id = item_id
            if edited_item is not None:
                next_item_id = max(
                    int(session.gameplay_next_item_id),
                    max(
                        (int(entry.item_id) for entry in owned_inventory_items(inventory)),
                        default=0,
                    ) + 1,
                )
                builder = InventoryMutationBuilder(inventory, next_item_id)
                replacement = builder.rekey_item(item_id, preserve_seed=True)
                saved_item_id = int(replacement.item_id)
                mutation = builder.finish()
                inventory = mutation.inventory
                packet, packet_bits = encode_server_command_batch((
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.delta, inventory.actor_id),
                    ServerCommand(ITEM_INFO_COMMAND, replacement, inventory.actor_id),
                    ServerCommand(INVENTORY_INFO_COMMAND, mutation.final, inventory.actor_id),
                ), include_terminator=True)

            def commit():
                if not server.is_session_current(session):
                    raise ValueError("character session changed; refresh and retry")
                with session.flow_lock:
                    if not ready(session, cid):
                        raise ValueError("character must remain fully loaded in a map")
                    if getattr(session, "gameplay_inventory_rewards_in_progress", 0):
                        raise ValueError("character inventory is being updated; try again shortly")
                    if id(session.gameplay_inventory) != token:
                        return False
                    session.gameplay_inventory = inventory
                    if mutation is not None:
                        session.gameplay_next_item_id = mutation.next_item_id
                if equipped:
                    CharacterService._refresh_player_combat_vitals(session)
                PlayerPersistenceService._persist_gameplay_session(
                    server, session, reason="CMS inventory item edited", flush=True
                )
                if packet is not None:
                    session.send_reliable_ordered_split(
                        packet, total_bit_length=packet_bits,
                        label_prefix="admin-inventory-item-edit",
                    )
                return True
            if not call_admin_command(server.admin_commands, commit, session=session):
                raise ValueError("character inventory changed; refresh and try again")
        self.repository.audit(actor.username, "character.inventory.item.edit", cid, {
            "item_id": item_id, "template_id": item.template_id, "before": summary(before),
            "saved_item_id": saved_item_id, "after": summary(item),
            "online": target is not None, "reason": reason,
        })
        return {"ok": True, "item_id": saved_item_id, "template_id": item.template_id,
                "online": target is not None, "equipped": equipped}

    def get(self, path, query, account, session):
        search = str(query.get("q", ""))[:100].casefold()
        if path == "/api/me":
            return {
                "account": self.account_document(account),
                "csrf": session["csrf"],
            }
        if path == "/api/status":
            return self.status()
        if path == "/api/server-control":
            app = self.application
            available = bool(app is not None and getattr(app, "_started", False))
            maintenance = getattr(app, "maintenance", None)
            return {
                "available": available,
                "can_start": False,
                "can_restart": False,
                "maintenance": {
                    "remaining_seconds": (
                        maintenance.remaining_seconds()
                        if maintenance is not None else None
                    ),
                },
                "services": self.status()["services"],
                "warning": "" if available else (
                    "This CMS is not attached to a running game server process."
                ),
            }
        if path == "/api/loot-rates":
            overview = self.loot_rates.overview(
                query=query.get("q", ""), access_id=query.get("access_id", ""),
            )
            rank_drops = read_monster_loot_config(
                DEFAULT_MONSTER_LOOT_CONFIG_PATH
            ).get("rank_guaranteed_drops", {})
            configured_ids = {
                str(entry.get("template_id", ""))
                for entries in rank_drops.values()
                for entry in entries
            }
            catalog = {
                row["template_id"]: row for row in item_catalog(self.static_database_path)
                if row["template_id"] in configured_ids
            } if configured_ids else {}
            overview["rank_guaranteed_drops"] = {
                rank: [
                    {
                        **entry,
                        "name": catalog.get(entry["template_id"], {}).get(
                            "name", entry["template_id"]
                        ),
                        "category": catalog.get(entry["template_id"], {}).get(
                            "category", ""
                        ),
                        "max_stack_size": catalog.get(entry["template_id"], {}).get(
                            "max_stack_size", 1
                        ),
                    }
                    for entry in entries
                ]
                for rank, entries in rank_drops.items()
            }
            return overview
        if path == "/api/dungeon-elites":
            return self.dungeon_elites.overview(
                query=query.get("q", ""), map_id=query.get("map_id", ""),
            )
        if path == "/api/mystic-cube":
            return self.mystic_cube.overview()
        if path == "/api/starter-grants":
            return self.starter_grants.overview()
        if path == "/api/bonus-codes":
            offset, limit = paging(query)
            return self.bonus_codes.listing(offset=offset, limit=limit, query=search)
        if path.startswith("/api/bonus-codes/"):
            offset, limit = paging(query)
            return self.bonus_codes.detail(
                int(path.rsplit("/", 1)[1]), offset=offset, limit=limit
            )
        if path.startswith("/api/characters/") and path.endswith("/editor"):
            parts = path.strip("/").split("/")
            if len(parts) != 6 or parts[3] != "inventory":
                raise AdminError(404, "item editor not found")
            cid, item_id = int(parts[2]), int(parts[4])
            if self.store.get_profile(cid) is None:
                raise AdminError(404, "character not found")
            draft = query.get("draft")
            if draft is not None:
                if len(draft) > 8000:
                    raise ValueError("item draft is too large")
                draft = json.loads(draft)
            return self.item_editor(cid, item_id, draft)
        if path == "/api/accounts":
            return page([self.account_document(a) for a in self.registry.accounts()
                         if search in a.username.casefold() or search in str(a.account_id)], query)
        if path.startswith("/api/accounts/"):
            target = self.registry.account_by_id(int(path.rsplit("/", 1)[1]))
            online = self.online_characters()
            characters = [self.character_summary(p, owner=target.username, online=online)
                          for cid in target.character_ids if (p := self.store.get_profile(cid)) is not None]
            return {"account": self.account_document(target), "characters": characters,
                    "missing_character_ids": [cid for cid in target.character_ids
                                              if self.store.get_profile(cid) is None]}
        if path == "/api/characters":
            owners, online = self.registry.claimed_characters(), self.online_characters()
            owner_filter = None
            if query.get("account_id"):
                owner_filter = set(self.registry.account_by_id(int(query["account_id"])).character_ids)
            matches = [p for p in self.store.profiles()
                       if (owner_filter is None or p.character_id in owner_filter)
                       and (search in p.name.casefold() or search in str(p.character_id)
                            or search in str(owners.get(p.character_id, "")).casefold())]
            result = page(matches, query)
            result["rows"] = [self.character_summary(p, owner=owners.get(p.character_id), online=online)
                              for p in result["rows"]]
            return result
        if path == "/api/maps":
            return page([m for m in map_catalog(self.static_database_path)
                         if search in m["map_id"].casefold() or search in m["type"].casefold()], query)
        if path == "/api/monster-drops":
            config = read_monster_loot_config(DEFAULT_MONSTER_LOOT_CONFIG_PATH)
            regions = cms_region_catalog(self.static_database_path)
            selected_region = str(query.get("region", ""))
            region_data = next((row for row in regions if row["region"] == selected_region), None)
            if region_data is not None:
                configured = config["region_drops"].get(selected_region)
                by_id = {entry["template_id"]: entry for entry in configured or ()}
                items = []
                default_chance = float(config.get("boss_drops", {}).get("default_chance_percent", 15.0))
                for item in region_data["items"]:
                    rule = by_id.get(item["Id"])
                    items.append({
                        "template_id": item["Id"], "name": item["Name"],
                        "rarity": item["DefaultRarity"], "class": item["CharClass"],
                        "min_level": item["MinDropLevel"], "max_level": item["MaxDropLevel"],
                        "chance_percent": float(rule.get("chance_percent", default_chance)) if rule else default_chance,
                        "enabled": bool(rule.get("enabled", True)) if rule else True,
                    })
            else:
                items = []
            return {
                "config": config,
                "regions": [{"id": row["region"], "name": row.get("display_name", row["region"])} for row in regions],
                "selected_region": selected_region,
                "items": items,
            }
        if path == "/api/npc-shops":
            return page(self.npc_shop_overrides.list_shops(search), query)
        if path.startswith("/api/npc-shops/"):
            shop_id = unquote(path[len("/api/npc-shops/"):])
            offset, limit = paging(query)
            return self.npc_shop_overrides.detail(
                shop_id, search=search, offset=offset, limit=limit
            )
        if path.startswith("/api/characters/") and path.endswith("/live"):
            cid = int(path.split("/")[-2])
            if self.store.get_profile(cid) is None:
                raise AdminError(404, "character not found")
            return self.live.inspect(cid)
        if path.startswith("/api/characters/"):
            cid = int(path.rsplit("/", 1)[1])
            profile = self.store.get_profile(cid)
            if profile is None:
                raise AdminError(404, "character not found")
            state = self.store.get(cid)
            owner = self.registry.character_owner(cid)
            points = tuple(state.talent_category_points) if state is not None else ()
            wisdom_xp = int(points[1]) if len(points) == 4 else 0
            wisdom_range = self.wisdom_level_range()
            return {"profile": asdict(profile), "owner": owner.username if owner else None,
                    "account": self.account_document(owner) if owner else None,
                    "level_range": self.level_range(profile.class_id),
                    "wisdom": {"level": self.wisdom_progression_level(wisdom_xp),
                               "experience": wisdom_xp, "range": wisdom_range},
                    "online": cid in self.online_characters(),
                    "state": _state_to_document(state) if state is not None else None}
        if path.startswith("/api/bookings/"):
            result = self.repository.booking(int(path.rsplit("/", 1)[1]))
            result["account"] = self.account_document(self.registry.account_by_id(result["account_id"]))
            profile = self.store.get_profile(result["character_id"])
            result["character"] = asdict(profile) if profile else None
            return result
        if path.startswith("/api/audit/"):
            with self.repository.lock:
                row = self.repository.db.execute("SELECT * FROM admin_audit WHERE id=?",
                                                  (int(path.rsplit("/", 1)[1]),)).fetchone()
                if row is None:
                    raise AdminError(404, "audit entry not found")
                return {**dict(row), "details": json.loads(row["details"])}
        if path in {"/api/bookings", "/api/audit"}:
            offset, limit = paging(query)
            return self.repository.history("admin_" + path.rsplit("/", 1)[1],
                                           offset=offset, limit=limit, query=search,
                                           account_id=query.get("account_id"), character_id=query.get("character_id"))
        if path == "/api/event-templates":
            rows = [row for row in self.events.templates()
                    if search in row["template_id"].casefold()
                    or search in str(row["name"] or "").casefold()
                    or search in str(row.get("template_name") or "").casefold()
                    or any(search in str(name).casefold() for name in row.get("search_names", ()))]
            return page([{key: value for key, value in row.items()
                          if key not in {"template_name", "search_names"}} for row in rows], query)
        if path == "/api/events":
            listing = self.events.listing()
            state = query.get("state", "")
            if state not in {"", "active", "upcoming", "expired"}:
                raise ValueError("invalid event state filter")
            rows = [row for row in listing["rows"] if (not state or row["state"] == state)
                    and (search in row["template_id"].casefold() or search in row["name"].casefold()
                         or search in str(row["event_id"]))]
            return {**page(rows, query), "revision": listing["revision"], "counts": listing["counts"]}
        if path.startswith("/api/events/"):
            return self.events.detail(int(path.rsplit("/", 1)[1]))
        if path == "/api/currencies":
            return {"currencies": list(self.delivery.available_currencies())}
        if path == "/api/item-slots":
            return {"slots": list(item_slot_catalog(self.static_database_path))}
        if path.startswith("/api/items/"):
            return item_metadata(self.static_database_path, unquote(path[len("/api/items/"):]))
        if path == "/api/items":
            sort = query.get("sort", "template")
            orders = {
                "template": (lambda row: row["template_id"], False),
                "name": (lambda row: (row["name"].casefold(), row["template_id"]), False),
                "category": (lambda row: (row["category"].casefold(), row["template_id"]), False),
                "category_desc": (lambda row: row["category"].casefold(), True),
            }
            if sort not in orders:
                raise ValueError("invalid item catalog sort order")
            rows = []
            normalized_search = normalize_item_search(search)
            for row in item_catalog(self.static_database_path):
                row_slots = {value.strip().casefold() for value in
                             str(row["slot_types"] or "").replace(";", ",").split(",") if value.strip()}
                if query.get("slot") and query["slot"].casefold() not in row_slots:
                    continue
                localized_matches = [
                    (locale, name, normalized_name) for locale, name, normalized_name
                    in row["normalized_localized_names"]
                    if normalized_search and item_search_match_normalized(
                        normalized_search, normalized_name
                    )
                ]
                if normalized_search and not any(
                    item_search_match_normalized(normalized_search, name)
                    for name in row["normalized_search_values"]
                ):
                    continue
                if localized_matches:
                    _, matched_name, _ = min(localized_matches, key=lambda item: (
                        item[2] != normalized_search,
                        item[0].casefold() != "en",
                        not item[2].startswith(normalized_search),
                        item[0].casefold(),
                    ))
                    row = {**row, "name": matched_name}
                rows.append(row)
            rows.sort(key=lambda row: row["template_id"])
            key, reverse = orders[sort]
            rows.sort(key=key, reverse=reverse)
            return page([{key: value for key, value in row.items()
                          if key not in {"search_names", "localized_names",
                                         "normalized_search_values", "normalized_localized_names"}}
                         for row in rows], query)
        if path == "/api/sessions":
            # Do not expose game bearer tokens in the CMS.
            return page([{"account_id": s.account_id, "username": s.username,
                          "issued_at": s.issued_at, "expires_at": s.expires_at,
                          "client_ip": s.client_ip} for s in self.registry.active_sessions()
                         if (not query.get("account_id") or s.account_id == int(query["account_id"]))
                         and (search in s.username.casefold() or search in str(s.account_id))], query)
        raise AdminError(404, "page not found")

    def post(self, path, payload, account, token):
        if path == "/api/logout":
            with self._lock:
                session = self._sessions.pop(token, None)
                if session is not None and session.get("remembered"):
                    self._save_remembered_sessions()
            return {"ok": True}
        if path.startswith("/api/server-control/"):
            action = path.rsplit("/", 1)[-1]
            if action not in {"maintenance", "stop", "shutdown"}:
                raise AdminError(404, "action not found")
            reason = reason_from(payload)
            app = self.application
            if app is None or not getattr(app, "_started", False):
                raise AdminError(409, "the game server is not running in this CMS process")

            if action == "maintenance":
                minutes = payload.get("minutes")
                if type(minutes) is not int or not 1 <= minutes <= 24 * 60:
                    raise ValueError("maintenance minutes must be an integer from 1 to 1440")
                details = {"minutes": minutes}
            elif action == "stop":
                details = {"minutes": 0}
            else:
                details = {"immediate": True}

            self.repository.audit(
                account.username, f"server.{action}", 0,
                {**details, "reason": reason},
            )
            if action == "maintenance":
                app.maintenance.schedule(minutes)
            elif action == "stop":
                app.maintenance.schedule(0)
            else:
                app._stop_event.set()
            return {"ok": True, "action": action}
        if path == "/api/monster-drops":
            reason = reason_from(payload)
            config = read_monster_loot_config(DEFAULT_MONSTER_LOOT_CONFIG_PATH)
            changed = []
            if "boss_drops" in payload:
                config["boss_drops"] = _parse_boss_drops(payload["boss_drops"])
                changed.append("boss_drops")
            if "rank_guaranteed_drops" in payload:
                rank_drops = _parse_rank_guaranteed_drops(
                    payload["rank_guaranteed_drops"]
                )
                item_rows = {
                    row["template_id"]: row
                    for row in item_catalog(self.static_database_path)
                }
                for rank, entries in rank_drops.items():
                    for entry in entries:
                        item = item_rows.get(entry["template_id"])
                        if item is None:
                            raise ValueError(
                                f"unknown guaranteed loot item {entry['template_id']!r}"
                            )
                        max_stack = max(1, int(item.get("max_stack_size") or 1))
                        if entry["amount"] > max_stack:
                            raise ValueError(
                                f"{entry['template_id']} stack amount cannot exceed {max_stack}"
                            )
                config["rank_guaranteed_drops"] = rank_drops
                changed.append("rank_guaranteed_drops")
            if "difficulty" in payload or "elite_population" in payload:
                config["difficulty"] = payload.get("difficulty", config["difficulty"])
                config["elite_population"] = payload.get(
                    "elite_population", config["elite_population"]
                )
                changed.extend(("difficulty", "elite_population"))
            if "region" in payload:
                region = str(payload.get("region", ""))
                entries = payload.get("items")
                catalog_map = {row["region"]: {item["Id"] for item in row["items"]} for row in cms_region_catalog(self.static_database_path)}
                if region not in catalog_map:
                    raise ValueError("unknown map region")
                if not isinstance(entries, list):
                    raise ValueError("region items must be a list")
                eligible = catalog_map[region]
                clean = []
                for item in entries:
                    if not isinstance(item, dict) or item.get("template_id") not in eligible:
                        raise ValueError("drop item is not a unique or set item for this region")
                    clean.append({
                        "template_id": item["template_id"],
                        "chance_percent": max(0.0, min(100.0, float(item.get("chance_percent", 15.0)))),
                        "enabled": bool(item.get("enabled", True)),
                    })
                config["region_drops"][region] = clean
                changed.append(f"region:{region}")
            if not changed:
                raise ValueError("no monster drop settings were provided")
            saved = save_monster_loot_config(config, DEFAULT_MONSTER_LOOT_CONFIG_PATH)
            audit_details = {"changed": changed, "reason": reason}
            if "rank_guaranteed_drops" in changed:
                audit_details["rank_guaranteed_drops"] = saved[
                    "rank_guaranteed_drops"
                ]
            self.repository.audit(
                account.username, "monster_drops.update", 0, audit_details
            )
            return {"ok": True, "config": saved, "changed": changed}
        reason = reason_from(payload)
        if path == "/api/loot-rates":
            try:
                return self.loot_rates.update(account.username, reason, payload)
            except LootRateConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path == "/api/dungeon-elites":
            try:
                return self.dungeon_elites.update(account.username, reason, payload)
            except EliteConfigConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path == "/api/mystic-cube":
            try:
                return self.mystic_cube.update(account.username, reason, payload)
            except MysticCubeConfigConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path == "/api/starter-grants":
            try:
                return self.starter_grants.update(account.username, reason, payload)
            except StarterConfigConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path == "/api/starter-grants/reset":
            try:
                return self.starter_grants.reset(
                    account.username, reason, str(payload.get("revision", ""))
                )
            except StarterConfigConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path == "/api/bonus-codes":
            return self.bonus_codes.create(payload, account, reason)
        if path.startswith("/api/bonus-codes/"):
            return self.bonus_codes.update(
                int(path.rsplit("/", 1)[1]), payload.get("changes"), account, reason
            )
        if path.startswith("/api/characters/") and path.endswith("/edit"):
            parts = path.strip("/").split("/")
            if len(parts) == 6 and parts[3] == "inventory" and parts[5] == "edit":
                cid, item_id = int(parts[2]), int(parts[4])
                if (self.store.get_profile(cid) is None
                        or self.registry.character_owner(cid) is None):
                    raise AdminError(404, "owned character not found")
                return self.edit_character_item(
                    cid, item_id, payload.get("changes"), account, reason
                )
        if path.startswith("/api/npc-shops/"):
            parts = path.strip("/").split("/")
            if len(parts) < 3 or parts[0:2] != ["api", "npc-shops"]:
                raise AdminError(404, "NPC shop action not found")
            shop_id = unquote(parts[2])
            from dso_server.protocol.shop_protocol import OFFER_CATEGORY_IDS
            if len(parts) == 4 and parts[3] == "categories":
                category_name = payload.get("category_name")
                if not isinstance(category_name, str) or category_name not in OFFER_CATEGORY_IDS:
                    raise ValueError("choose a category supported by the game client")
                self.npc_shop_overrides.create_category(
                    shop_id, OFFER_CATEGORY_IDS[category_name], category_name,
                    account.username, reason,
                )
                self.repository.audit(account.username, "npc_shop.category.create", shop_id, {
                    "category": category_name, "reason": reason,
                })
                return {"ok": True, "live_refreshed": self._refresh_open_npc_shops(shop_id)}
            if len(parts) == 4 and parts[3] == "offers":
                category_name = payload.get("category_name")
                item_id = payload.get("item_id")
                if not isinstance(category_name, str) or category_name not in OFFER_CATEGORY_IDS:
                    raise ValueError("choose a category supported by the game client")
                if not isinstance(item_id, str) or not 1 <= len(item_id) <= 200:
                    raise ValueError("item template ID is required")
                if type(payload.get("amount")) is not int:
                    raise ValueError("amount must be an integer")
                offer_id = self.npc_shop_overrides.add_offer(
                    shop_id, OFFER_CATEGORY_IDS[category_name], category_name,
                    item_id, payload["amount"], payload.get("prices"),
                    account.username, reason,
                )
                self.repository.audit(account.username, "npc_shop.offer.create", offer_id, {
                    "shop_id": shop_id, "item_id": item_id,
                    "category": category_name, "amount": payload["amount"],
                    "prices": payload.get("prices"), "reason": reason,
                })
                return {"ok": True, "offer_id": offer_id,
                        "live_refreshed": self._refresh_open_npc_shops(shop_id)}
            if len(parts) == 6 and parts[3] == "offers" and parts[5] == "delete":
                offer_id = unquote(parts[4])
                deleted = self.npc_shop_overrides.delete_offer(shop_id, offer_id)
                self.repository.audit(account.username, "npc_shop.offer.delete", offer_id, {
                    "shop_id": shop_id, **deleted, "reason": reason,
                })
                return {"ok": True, "live_refreshed": self._refresh_open_npc_shops(shop_id)}
            if len(parts) == 6 and parts[3] == "offers" and parts[5] == "price":
                offer_id = unquote(parts[4])
                self.npc_shop_overrides.update_prices(
                    shop_id, offer_id, payload.get("prices"),
                    account.username, reason,
                )
                self.repository.audit(account.username, "npc_shop.offer.price", offer_id, {
                    "shop_id": shop_id, "prices": payload.get("prices"),
                    "reason": reason,
                })
                return {"ok": True, "live_refreshed": self._refresh_open_npc_shops(shop_id)}
            raise AdminError(404, "NPC shop action not found")
        if path == "/api/events" or path.startswith("/api/events/"):
            try:
                if path == "/api/events":
                    return self.events.change(account.username, reason, payload)
                parts = path.strip("/").split("/")
                if len(parts) != 4 or parts[3] not in {"activate", "deactivate", "schedule"}:
                    raise AdminError(404, "event action not found")
                return self.events.change(account.username, reason, payload,
                    event_id=int(parts[2]), enabled=parts[3] != "deactivate", reschedule=parts[3] == "schedule")
            except EventScheduleConflict as exc:
                raise AdminError(409, str(exc)) from exc
        if path.startswith("/api/accounts/"):
            parts = path.strip("/").split("/")
            if len(parts) not in {3, 4}:
                raise AdminError(404, "action not found")
            account_id = int(parts[2])
            if len(parts) == 4 and parts[3] == "copy-characters":
                return self.copy_account_characters(
                    account_id, payload, account, reason_from(payload),
                )
            if len(parts) == 4 and parts[3] == "membership":
                return self.change_account_membership(
                    account_id,
                    payload,
                    account,
                    reason,
                )
            if len(parts) == 4 and parts[3] == "currencies":
                return self.set_account_character_currencies(
                    account_id, payload, account, reason,
                )
            if len(parts) == 4 and parts[3] == "revoke":
                self.repository.revoke_sessions(account.username, account_id, reason)
            elif len(parts) == 3:
                changes = payload.get("changes")
                if not isinstance(changes, dict):
                    raise ValueError("changes must be an object")
                if account_id == account.account_id and (changes.get("disabled") is True or changes.get("admin") is False):
                    raise ValueError("you cannot disable or demote your own account")
                self.repository.update_account(account.username, account_id, changes, reason)
            else:
                raise AdminError(404, "action not found")
            self.invalidate(account_id)
            return {"ok": True}
        if path.startswith("/api/characters/"):
            parts = path.strip("/").split("/")
            if len(parts) == 6 and parts[3] == "inventory" and parts[5] == "delete":
                cid, item_id = int(parts[2]), int(parts[4])
                if self.store.get_profile(cid) is None or self.registry.character_owner(cid) is None:
                    raise AdminError(404, "owned character not found")
                return self.delete_character_item(cid, item_id, account, reason)
            if len(parts) != 4:
                raise AdminError(404, "action not found")
            cid = int(parts[2])
            if self.store.get_profile(cid) is None or self.registry.character_owner(cid) is None:
                raise AdminError(404, "owned character not found")
            if parts[3] == "privileges":
                return self.set_privileges(cid, payload.get("changes"), account, reason)
            if parts[3] == "identity":
                return self.set_identity(cid, payload.get("changes"), account, reason)
            if parts[3] == "wisdom":
                return self.set_wisdom_level(cid, payload.get("level"), account, reason)
            if parts[3] == "honor-points":
                return self.change_honor_points(
                    cid, payload.get("mode"), payload.get("amount"), account, reason
                )
            if parts[3] == "copy-inventory":
                return self.copy_character_inventory(
                    cid, payload.get("target_character_id"), account, reason
                )
            if parts[3] == "complete-main-quests":
                return self.complete_character_main_quests(cid, account, reason)
            if parts[3] == "complete-act-main-quests":
                return self.complete_character_main_quests(
                    cid, account, reason, act_only=True,
                )
            if parts[3] == "undo-main-quests":
                return self.undo_character_main_quests(cid, account, reason)
            if parts[3] == "replay-quest":
                return self.replay_character_quest(
                    cid, payload.get("quest_id"), account, reason,
                )
            if parts[3] == "complete-ammon-pw-quests":
                return self.complete_character_ammon_parallel_world_quests(cid, account, reason)
            if parts[3] == "complete-active-quests":
                return self.complete_character_active_quests(cid, account, reason)
            if parts[3] == "unlock-all-recipes":
                return self.unlock_character_all_recipes(cid, account, reason)
            if parts[3] == "obtain-all-achievements":
                return self.obtain_character_all_achievements(cid, account, reason)
            if parts[3] == "unlock-all-stickers":
                return self.unlock_character_all_stickers(cid, account, reason)
            if parts[3] == "clear-stickerbook":
                return self.clear_character_stickerbook(cid, account, reason)
            return self.live.action(cid, parts[3], payload, account.username, reason)
        if path == "/api/bookings":
            cid = payload.get("character_id")
            if type(cid) is not int or cid <= 0:
                raise ValueError("character ID must be a positive integer")
            owner = self.registry.character_owner(cid)
            if owner is None or self.store.get_profile(cid) is None:
                raise ValueError("character must exist and belong to an account")
            if self.store.get(cid) is None:
                raise ValueError("character must enter the game once before receiving bookings")
            kind, resource, amount = payload.get("kind"), payload.get("resource"), payload.get("amount")
            if not isinstance(resource, str) or len(resource) > 200:
                raise ValueError("invalid resource")
            if payload.get("account_id") is not None and payload["account_id"] != owner.account_id:
                raise ValueError("the character does not belong to the selected account")
            options = self.delivery.validate(kind, resource, amount, payload.get("options"),
                                             level=self.store.get_profile(cid).level, class_id=self.store.get_profile(cid).class_id)
            request_id = payload.get("request_id", "")
            if not isinstance(request_id, str) or not 16 <= len(request_id) <= 100:
                raise ValueError("a request ID of 16 to 100 characters is required")
            booking = self.repository.create_booking(account.username, owner.account_id, cid,
                                                     kind, resource, amount, reason, request_id, options)
            return self.live.deliver(booking["id"])
        if path == "/api/bookings/batch":
            # Batch booking: multiple items/currencies in one delivery.
            cid = payload.get("character_id")
            if type(cid) is not int or cid <= 0:
                raise ValueError("character ID must be a positive integer")
            owner = self.registry.character_owner(cid)
            if owner is None or self.store.get_profile(cid) is None:
                raise ValueError("character must exist and belong to an account")
            if self.store.get(cid) is None:
                raise ValueError("character must enter the game once before receiving bookings")
            if payload.get("account_id") is not None and payload["account_id"] != owner.account_id:
                raise ValueError("the character does not belong to the selected account")
            items = payload.get("items")
            if not isinstance(items, list) or not items:
                raise ValueError("batch must contain at least one item")
            import json
            batch_resource = json.dumps(items)
            profile = self.store.get_profile(cid)
            options = self.delivery.validate("batch", batch_resource, 1, level=profile.level, class_id=profile.class_id)
            import secrets
            request_id = payload.get("request_id") or "batch-" + secrets.token_hex(12)
            if not isinstance(request_id, str) or not 16 <= len(request_id) <= 100:
                raise ValueError("a request ID of 16 to 100 characters is required")
            booking = self.repository.create_booking(account.username, owner.account_id, cid,
                                                     "batch", batch_resource, 1, reason, request_id, options)
            return self.live.deliver(booking["id"])
        if path.startswith("/api/bookings/") and path.endswith("/deliver"):
            booking_id = int(path.split("/")[-2])
            self.repository.audit(account.username, "booking.retry", booking_id, {"reason": reason})
            return self.live.deliver(booking_id)
        if path.startswith("/api/bookings/") and path.endswith("/cancel"):
            booking_id = int(path.split("/")[-2])
            self.delivery.cancel(account.username, booking_id, reason)
            return {"ok": True}
        raise AdminError(404, "action not found")

    def start(self):
        if self._httpd is not None:
            return
        from dso_server.services.admin_http import AdminHTTPServer, AdminRequestHandler
        httpd = AdminHTTPServer((self.host, self.port), AdminRequestHandler)
        httpd.service = self
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self.started_at = time.time()
        self._thread = threading.Thread(target=httpd.serve_forever,
                                        kwargs={"poll_interval": 0.2}, name="admin-cms", daemon=True)
        self.live.start()
        self.events.start()
        self.bonus_codes.start()
        self._thread.start()

    def stop(self):
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self.bonus_codes.stop()
        self.events.stop()
        self.live.stop()
        with self._lock:
            self._sessions.clear()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Grant/revoke CMS access for an existing game account.")
    parser.add_argument("--registry", default=os.getenv("DSO_ACCOUNT_REGISTRY", str(DEFAULT_ACCOUNT_DATABASE_PATH)))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--grant-admin", metavar="USERNAME")
    group.add_argument("--revoke-admin", metavar="USERNAME")
    args = parser.parse_args(argv)
    registry = AccountRegistry(args.registry)
    try:
        account = registry.account(args.grant_admin or args.revoke_admin)
        AdminRepository(registry).update_account("local operator", account.account_id,
            {"admin": bool(args.grant_admin)}, "local operator role assignment")
        print(f"CMS access {'granted' if args.grant_admin else 'revoked'} for {account.username}.")
    finally:
        registry.close()


if __name__ == "__main__":
    main()
