"""Playable character-level limit for the release225 server."""

from __future__ import annotations

import os


MAX_PLAYER_LEVEL = 55

# The R225 client asserts that a custom effect's causer level does not exceed
# its internal player-level ceiling. Keep effect sources below the visible
# level-55 cap so the top progression level cannot trip that assertion.
MAX_STATUS_EFFECT_CAUSER_LEVEL = MAX_PLAYER_LEVEL - 1

# Operators may lower the cap for a test realm, but later release data must
# never raise this server above the game's level-55 ceiling.
_configured_level_cap = int(os.getenv("DSO_PLAYER_LEVEL_CAP", "55") or 55)
PLAYER_LEVEL_CAP = max(1, min(MAX_PLAYER_LEVEL, _configured_level_cap))
STATUS_EFFECT_CAUSER_LEVEL_CAP = max(
    1, min(MAX_STATUS_EFFECT_CAUSER_LEVEL, PLAYER_LEVEL_CAP)
)

