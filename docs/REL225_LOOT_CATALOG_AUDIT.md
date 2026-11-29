# R225 loot catalog conversion

These R225 catalog snapshots were converted from four R261 source catalogs in
`DRASA_SERVER/data/catalogs` against `old-dso/data/db/static.db4`. The one-off
conversion script has been removed. The conversion kept only R225 template
references, refreshed container metadata from the R225 database, and recorded
unresolved server-owned list IDs in the catalogs.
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
