"""Helpers for restricting battleground identity to its actual map."""

from __future__ import annotations


NO_BATTLEGROUND_TEAM = 0xFFFFFFFF


def battleground_team_for_map(session, map_id: str) -> int:
    """Return a roster team only while the session is on that match's map.

    Matchmaking assigns a team before the accepted players finish travelling
    to the arena. The assignment must not tint their nameplates in hubs or
    ordinary PvE maps during that waiting period.
    """

    match = getattr(session, "gameplay_match", None)
    team = getattr(session, "gameplay_match_team", None)
    character = getattr(session, "gameplay_character", None)
    match_map = getattr(match, "map_id", None) if match is not None else None
    # Empty-name placeholder actors should retain the client default identity;
    # they are not real roster entries to color by battleground team.
    if not str(getattr(character, "name", "") or "").strip():
        return NO_BATTLEGROUND_TEAM
    if team is None or not match_map:
        return NO_BATTLEGROUND_TEAM
    if str(map_id or "").casefold() != str(match_map).casefold():
        return NO_BATTLEGROUND_TEAM
    return int(team) & 0xFFFFFFFF
