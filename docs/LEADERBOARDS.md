# Leaderboards

The R225 server supports Honor, Parallel World, and overall PvE leaderboard
requests. Wire IDs come from `command_ids_rel225_13.json` through
`protocol/command_ids.py`.

| Board request | R225 request -> response | Handler |
| --- | --- | --- |
| Honor detail list | `0x00ea` -> `0x00eb` | `services/ranking.py` |
| Honor overall list | `0x00ef` -> `0x00f0` | `services/ranking.py` |
| Honor detail local row | `0x00f1` -> `0x00f2` | `services/ranking.py` |
| Honor overall local row | `0x00f3` -> `0x00f4` | `services/ranking.py` |
| Parallel World list | `0x00f5` -> `0x00f6` | `services/ranking.py` |
| Parallel World local row | `0x00f7` -> `0x00f8` | `services/ranking.py` |
| Overall PvE list | `0x00fb` -> `0x00fc` | `services/ranking.py` |
| Overall PvE local row | `0x00fd` -> `0x00fe` | `services/ranking.py` |

High-score / Fractured Planes ranking requests are not part of this R225
profile. The server does not register or answer them.

## Query behavior

Lists include existing character profiles, including offline characters;
live sessions overlay pending saves. Equal scores are ordered by character
ID. Friend filtering uses the requester's buddy list, guild filtering uses
current membership, and combined filters return a deduplicated union. Pages
contain at most ten rows. List ranks are zero-based; local-player ranks are
one-based; `0xffffffff` means unranked.

Client ranking-update commands are routed to the ranking handler only to be
rejected. Clients cannot write honor or Parallel World scores through these
messages.

## Score sources and periods

Honor points and PvP match totals are stored in the player document. PvP
match results are recorded when `BattlegroundService` settles a match.
Parallel World runs are tracked across map transfers and recorded as maps
complete; the best result is retained per character, board, and period.
Overall PvE points come from the authored leaderboard reward templates.

Persistent ranking state is stored in `ranking.sqlite3` beside the player
database (`persistence/ranking_state.py`). It contains scores, honor
baselines, periods, frozen history, and settlement receipts.

| Period family | Bounds / source | Settlement |
| --- | --- | --- |
| `honor.daily` | UTC day | History snapshot |
| `honor.weekly` | ISO week | History snapshot |
| `pvp.season` | Scheduled `pvp_seasons_event` instance | `_Template_OverallPVPRankingRewards` by season-honor place |
| `pve.season` | Scheduled `pve_season_event` instance | `_Template_OverallRankingRewards` by PvE overall place |

The background settlement tick opens current periods, closes periods after
their time or event ends, freezes board history, and retries pending rewards.
Duplicate settlement is guarded by a receipt. Full inventories keep rewards
pending for a later tick or login.

## Position/frame telemetry

Command `0x00e9` is
`Commands::ClientCurrentPositionFrameInfoTrackingCommand`, not a ranking
request. The server validates and retains this diagnostic record without
applying it to authoritative movement or leaderboard scores.
