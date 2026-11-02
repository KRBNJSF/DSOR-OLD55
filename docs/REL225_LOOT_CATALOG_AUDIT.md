# R225 loot catalog conversion

`tools/rebuild_release225_loot_catalogs.py` converts the four R261 catalog
files from `DRASA_SERVER/data/catalogs` against `old-dso/data/db/static.db4`.
It keeps only R225 template references, refreshes container metadata from the
R225 database, and writes unresolved server-owned list IDs into the catalogs.
The client database contains list names and item templates, but not the
retail server's probability/amount rows for those lists.

Current conversion inventory:

| Catalog | R225 coverage | Remaining source gap |
| --- | ---: | ---: |
| `prop_loot.json` | 3 authored lists, 45 referenced aliases | 300 referenced list IDs have no authored contents in the R261 source catalog |
| `event_loot.json` | 1 authored list | 19 event list IDs have no authored contents in the R261 source catalog |
| `chest_contents.json` | 1,390 R225 container records; 265 have known direct contents | 386 distinct server-side list IDs remain unresolved |
| `chest_contents_descriptions.json` | 86 R225 container descriptions | UI text has no reliable item/odds mapping for some records |

This conversion removes R261-only container and item references; it cannot
recover retail server loot rows that are absent from both the R225 static
database and the supplied R261 catalogs. The unresolved IDs are retained in
each JSON file so the gap is visible in catalog audits and the next data pass.
