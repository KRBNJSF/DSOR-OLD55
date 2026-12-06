# Project guide for future work

This is a working map of the repository, not a replacement for the detailed
design and feature documents linked below. It records the stable entry points
and the tracing rules that make changes here easier to place.

## What this project is

- An independent Drakensang Online game server and Windows launcher.
- The server targets only the `release225_13` (R225) client/content profile;
  command IDs and serialized layouts must match that profile.
- Python 3.12+, 64-bit. The server uses the standard library. The Windows
  launcher sources are under `launcher/native/` (Rust) and `launcher/ui/`.
- Client database, map, navigation, and language assets are supplied locally
  under `data/` and are not repository-owned distributable content. Do not
  inspect, expose, or commit secrets from `.env` or private client assets.

## Start and composition

- Local entry: `run.py` loads `.env`, loads this directory as package
  `dso_server`, reports the selected protocol table, then runs the package.
- Module entry: `python -m dso_server`; `__main__.py` checks for 64-bit Python,
  installs timestamped logging, and calls `app.main`.
- `app.py:ServerApplication` owns shared stores and service lifecycle. Core
  RakNet services: auth gateway UDP/80, login/handoff UDP/2190, character and
  gameplay UDP/2192, and chat UDP/2191. Optional HTTP account and admin
  services default to 8080 and 8081. `DSO_PUBLIC_HOST` controls addresses
  advertised to clients when bind address is not routable.
- Optional `DSO_MULTIPROCESS_INSTANCES=1` keeps public UDP/2192 and routes map
  traffic to worker processes; the in-process character service is fallback.
- `paths.py` anchors content and state paths to the project root. `.env.example`
  documents settings; never copy live `.env` values into notes or diagnostics.

## Source map

| Area | Role | Start here |
| --- | --- | --- |
| `runtime/` | RakNet/session transport, dispatch, scheduling, concurrency, diagnostics | `transport.py`, `gameplay_scheduler.py`, `context.py` |
| `services/` | Application/domain orchestration; the gameplay server is composed of service mixins | `character_server.py`, `dispatch.py`, then owning service |
| `gameplay/` | Domain rules and in-memory simulation/state | module named for the feature |
| `protocol/` | Command IDs, typed packet encode/decode, client revision adapters | `command_ids.py`, relevant `*_protocol.py` |
| `persistence/` | Account, player, social, roster, and static content storage | `account_state.py`, `player_database.py`, `character_roster.py`, `static_game_database.py` |
| `data/` | Local client content, editable catalogs, persistent state, logs, diagnostics | use its README files; assets may be ignored/local-only |
| `docs/` | Architecture, operations, protocol and feature behavior | see suggested docs below |
| `tests/` | Regression tests and explicit test fixtures | `tests/conftest.py`; fixtures are not runtime seed data |
| `tools/` | Content preparation, inspection and maintenance scripts | read each script's help/docstring before using |

Some historical top-level modules duplicate or re-export code now under
`services/` or `gameplay/`. Follow imports from the live service and tests
before deciding which copy owns behavior.

## Main runtime paths

1. `ServerApplication` constructs stores and services, wires their callbacks,
   starts network services, workers, autosave, diagnostics, and then shuts
   them down in reverse order while draining persistence.
2. `runtime/transport.py` implements RakNet framing, reliability, ordering,
   acknowledgements, sessions and receive loops. It ACKs accepted datagrams
   before application callbacks; do not run gameplay callbacks while holding
   transport/inbound locks.
3. Login/map handoff is armed in a per-address queue (`runtime/gameplay_routes.py`)
   and claimed once the reconnect hello identifies the account/character.
   This handles multiple clients behind one IP.
4. `services/dispatch.py` maps decoded command IDs to domain service handlers.
   For a gameplay bug, follow command ID -> dispatch -> owning handler -> state
   mutation -> encoded/sent result -> persistence/progression side effect.
5. Player map entry is orchestrated by `services/player_initialization.py`,
   `player_init_state.py`, and `player_init_world.py`. State/session commit is
   before map load and packet construction. Initialization runs on its own
   bounded worker so it cannot stall the UDP receive loop.
6. Map monsters advance on fixed 25 Hz workers. Per-session input is FIFO and
   serialized with a mutation gate; deadline work uses bounded scheduler
   workers. Progression (quest/achievement/XP/event credit) is queued away from
   real-time combat. Player snapshots are detached and persisted by a single
   asynchronous SQLite WAL writer.

## Invariants worth preserving

- Codecs serialize/deserialize only; domain rules belong in `gameplay/`,
  orchestration in `services/`, and sockets in `runtime/`.
- `CharacterServer` is a composed mixin facade. Prefer adding behavior to the
  responsible service module, not growing the composition root or creating
  circular service imports. `CharacterService.bind(CharacterServer)` supports
  cross-domain calls.
- The long-term map ownership target is a single-writer `MapRuntime`; current
  shared mutable map state is protected by explicit session/map locks. Never
  perform network or database I/O or arbitrary callbacks while holding domain
  locks. See `docs/CONCURRENCY.md` before changing lock order or worker flow.
- Reliable RakNet channels are independently ordered. Channel 0 is structural
  world state/actors, 1 combat/vitals, 2 inventory/currency/loot transactions,
  3 progression/UI. Keep dependent packet batches on the same channel and
  preserve their order.
- State that must survive logout/restart must be included in detached player
  snapshots and restored in initialization. Runtime data is not seeded from
  test fixtures.
- R225 wire IDs/layouts and client static content must stay revision-matched.
  Never replace typed protocol output with captured opaque payload bytes.

## Useful docs and tests

- `docs/ARCHITECTURE.md`: service composition, initialization, runtime flows.
- `docs/SEQUENCES.md`: client-side sequence presentation versus server state.
- `docs/CONCURRENCY.md`: lock/worker contract and actor migration direction.
- `docs/OPERATIONS.md` and `README.md`: local assets, configuration, startup.
- `docs/COMMAND_IDS.md`, `docs/CLIENT_REL225_13.md`: command/client protocol.
- Feature docs such as `docs/QUESTS.md`, `docs/PVP_MATCHMAKING.md`,
  `docs/PLAYER_RESPAWN.md`, and `docs/PERFORMANCE.md` describe domain-specific
  constraints. Search `docs/` before changing a documented feature.
- There are 252 `test_*.py` modules. Tests use pytest (optional dependency),
  but do not assume production client assets exist. When changing a behavior,
  identify the narrow regression test and follow repository/test instructions
  for whether and how to run it.

## Working method

First identify the live handler and feature doc, then inspect its tests and
adjacent protocol/state/persistence code. Keep wire changes in codecs and
command routing explicit. For reported gameplay symptoms, logs showing that a
command was accepted prove only dispatch, not that state changed or the client
received the result. Check the mutation, send path, and any queued follow-up.
