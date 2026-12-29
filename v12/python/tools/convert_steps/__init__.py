"""THE CONVERTER STEP REGISTRY (Job 0DY S3; DESIGN DEP-3 2026-12-26 rulings, DEP-3a *Converter*).

Version knowledge has exactly one home: these steps. Every release registers exactly ONE step, from its
predecessor's acceptance table to its own (the identity when the two are equal), appended below the earlier ones,
and never edits an earlier step: each entry freezes the sha256 of its step module's source, and
`tools.instance_convert.check_registry` refuses an edited step, a missing one and a broken chain, at build (the
release tool runs `python -m tools.instance_convert registry` in the built commit) and before any conversion.

A step module declares `ID` (the release it belongs to is the release that ends at this step), `COMES_FROM` (the id
of the previous step: the release it comes from; None for the first), `ACCEPTS` and `PRODUCES` (frozen literal
acceptance tables, never computed from a later build's constants), `STORES` ({part name pattern: function(sqlite3
connection, version)}, run on the part restored into a scratch database; the store's `meta` stamp afterwards is the
part's new version), `DOCUMENTS` ({part name pattern: function(bytes, version) -> (bytes, version)}) and `ACCEPTS_DDL`
({store version: `instance_convert.ddl_digest` of the DDL the release it comes from serves it with}; Job 0GB: a build
whose store is still at such a version with another DDL is refused, `instance_convert.check_released_ddl`). Each
function maps every version its input table accepts for those parts and is a pure function of its input. A step
that declares `WITH_IDENTITY = True` (Job 0EI slice 6) is given one more argument, the dump's declared identity
(its manifest `identity`: the destination it was exported from), so its functions are pure functions of that too.
"""

from tools.convert_steps import control_21, identity_1417

# (step module, sha256 of its source when it was registered), in registration order.
REGISTRY = (
    (control_21, "1d7ed4235c4ee833a9881c619f01829a3f5fdd4a35850e57cb3e7afaf54ddca3"),
    (identity_1417, "66fb261926d317e2f449076e288ac9f0a2f933c33c5b49cd4dfd5467d4762597"),
)
