"""EventUpdate flags: active and scheduled are exclusive.

Client evidence: the EventUpdate handler passes flag 0 to
``EventSystem::SetGameEventActive`` (event+0x11) and flag 3 to
``SetGameEventScheduled`` (event+0x358). ``EventProgressWidget::UpdateTabs``
(``0x1403b5ad8``) appends one tab per active entry, then continues the same
strip with time-sorted tabs for scheduled entries, so an event carrying both
flags rendered twice in the events window.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dso_server.gameplay.event_system import load_event_catalog
from dso_server.paths import DEFAULT_STATIC_DB_PATH


class EventUpdateFlagTests(unittest.TestCase):
    def build_catalog(self, now, entries):
        directory = tempfile.TemporaryDirectory(prefix="dso-event-flags-")
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "events.json"
        path.write_text(json.dumps({"events": entries}), encoding="utf-8")
        return load_event_catalog(DEFAULT_STATIC_DB_PATH, path)

    def test_active_event_is_not_also_scheduled(self):
        now = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
        catalog = self.build_catalog(now, [
            {
                "event_id": 70001,
                "template_id": "dragan_event_03",
                "state": "scheduled",
                "starts_at": (now - timedelta(hours=1)).isoformat(),
                "ends_at": (now + timedelta(days=6)).isoformat(),
            },
            {
                "event_id": 70002,
                "template_id": "dragan_event_03",
                "state": "scheduled",
                "starts_at": (now + timedelta(days=7)).isoformat(),
                "ends_at": (now + timedelta(days=14)).isoformat(),
            },
        ])
        entries = {entry.event_id: entry for entry in catalog.event_update(now).events}
        active, upcoming = entries[70001], entries[70002]
        self.assertEqual(active.flags, (True, False, False, False))
        self.assertEqual(upcoming.flags, (False, False, False, True))
        for entry in entries.values():
            self.assertFalse(
                entry.flags[0] and entry.flags[3],
                "active+scheduled renders a duplicate events-window tab",
            )


if __name__ == "__main__":
    unittest.main()