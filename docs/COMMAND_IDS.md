# R225_13 command IDs

The server supports the `release225_13` client protocol only. Network command
IDs are loaded from [`command_ids_rel225_13.json`](command_ids_rel225_13.json)
and cannot be changed with environment variables. A command that is absent from
this table resolves to `0xffff` and is not sent.

The serializers in `protocol/` are implemented for this table's packet layouts.
Changing command IDs alone cannot make a different client release compatible.
