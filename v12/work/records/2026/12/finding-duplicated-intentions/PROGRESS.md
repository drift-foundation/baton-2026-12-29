# PROGRESS: duplicated intentions (Job 07O)

## 2026-12-20, baton.claude (host fixer), round 1

- Read-only audit of `v12/python/src` and `tools` at released 12.14.2
  (e6b5dc430).
- Ran the existing scans read-only for their remaining sites: Git REMAINING
  (57 sites in 13 modules) and the status DECIDERS (4).
- Swept 12 further intentions by grep and read the code at each site.
  `SITES.md` was generated with `sites.py` (from `v12/python`:
  `python3 -I <dossier>/sites.py > SITES.md`).
- Wrote FINDING.md (observations, facilities, scan feasibility) and PLAN.md
  (14 follow-up Jobs ordered by risk, and 3 owner decisions).
- No product code or tests were changed. The dossier under `v12/work/` is
  excluded from the maintained-docs scan (`test_cli_help` skips `work/`).

## 2026-12-21, baton.claude (host fixer), round 2

- Answered Codex review r1 (`reviews/07O/review-2026-12-21T02-56-36Z-r1.md`),
  every NORMAL-PATH finding:
  - `sites.py` now works on the AST. It counts multiline exits,
    `Path.replace`, conditional openers and directory-fsync helpers, and it
    classifies D1, D3, D4, D6, D8 and D10 by kind. SITES.md was regenerated.
  - FINDING: corrected counts (Git 59, D2 99, D3 8 read-only of 29). Fixed
    misclassifications (`mode=rw`; `custody.py:821` finds by name; `.000Z`
    matches the grammar; `release.py:166` already uses `file_digest`). Added
    D13 (refusal assembly). Each item is logged under "Round 2 corrections".
  - PLAN: every Job is sliced to <= 20 files with its callers named. F7
    (process runner) is split from F8a (`host_git.verify_commit`). F11 uses
    the source-layer `command_line` renderer. Added F13 (refusal helpers).
    Renumbered: file digest is F14 and the VERSION scan is F15.
- Review EDGE items:
  - The `account_command` short write is recorded for later (PLAN; F1 closes
    it).
  - The F13/F14/F15 VERSION pointer is fixed.
  - The `integration_worker` recovery find is preserved in F6.
  - The bytecode remark goes in the report.
- Still no product code or test changes.

## 2026-12-21, baton.claude (host fixer), round 3

- Answered Codex review r2 (`reviews/07O/review-2026-12-21T03-28-09Z-r2.md`),
  every NORMAL-PATH finding (FINDING "Round 3 corrections" lists each one).
- Change of tactic: counts and slices are generated into SITES.md by
  `sites.py`. FINDING and PLAN copy no count, so they cannot drift from it
  again.
- Slices are budgeted on all touched files: callers, the scan test file, and
  in the first slice the facility.
- D4 is classified per site by reading each consumer (`D4_CLASSES`). An
  unlisted site prints as UNCLASSIFIED; there are none now.
- EDGE items done in scope: the `instance_name.py:333,443` joins (D10) and
  `job_finish._say`'s extra behaviour (D13), which is classified apart and
  preserved.
- Still no product code or test changes.

## 2026-12-26, baton.claude (host fixer), Job 08R: F14 slice 1 (D9)

- Re-located on the 12.14.10 base: the 15 D9 sites in 8 files from SITES.md
  are all still present (bootstrap lines moved to 3293/4128). Two more copies
  of the intention, not counted by `sites.py`: direct `hashlib.file_digest`
  wrappers (`release._sha256`, `instance_maintenance._digest`) and ten
  whole-file digests `sha256(<x>.read()/.read_bytes())` in 9 files.
- Facility: `tools.source_identity.digest_file(source)` wraps
  `hashlib.file_digest`; `source` is a path or an open descriptor (read from
  its offset, left open).
- Routed: `authoring_baseline`, `next_run_bindings`, `job_store_conversion`
  (and its `_sha256` callers `authority_conversion`, `admission_conversion`),
  `dossier_command` (`_digest`/`_digest_fd` folded into one prefixing
  `_digest`), `dogfood_operator` (snapshot by descriptor, `_view_digest`),
  `bootstrap._digest_of_file`, `release`, `instance_maintenance`.
- Scan: `tests.manager.test_source_boundary.FileDigestLivesOnce`, with an exact
  REMAINING map. Kept with a reason: `verifier_diagnostics` (bounded excerpt,
  src cannot import tools), `bootstrap` copy loop (digest of the streamed
  bytes), `environment.py` (image-side), `next_run_entry` (checks inventory
  before any import).
- F14b (next slice, 6 files + the scan): whole-file digests in
  `authoring_enforcement`, `build_stamp`, `clean_install_gate`, `instance`,
  `stack_command`, `worker_image_context`.
- Tests changed: the bounded-read check moved from `test_dogfood_operator` to
  `test_source_identity.DigestFileIsTheOneFileDigest` (the facility owns it);
  `test_dogfood_operator` now holds that the snapshot asks the facility by
  descriptor. `test_dossier_recovery`, `test_instance_maintenance`,
  `test_job_store_conversion`, `test_release` follow the removed helpers.

## 2026-12-26, baton.claude (host fixer), Job 08R round 2

- Review `reviews/08R/review-2026-12-26T13-59-59Z-r1.md` (REJECT):
  - 1 (blocking): `FileDigestLivesOnce.scan` now reads the shared
    `_python_sources` walk instead of a copy of it.
  - Whole-file rule widened to any `sha256`/`*digest*` function given
    `.read()`/`.read_bytes()`: adds `installed_worker` (1),
    `private_verifier_source` (2), `owner_phase_start` (1) to F14b, and
    `checkpoint_profiles` (2, src: cannot import tools) kept with a reason.
    F14b is now 9 caller files plus the scan.
  - All five `scans` modules run (boundary_inventory, dependencies,
    contracts_inventory, text_sweep, source_boundary).
- Open owner question: the src-side copies (`checkpoint_profiles`,
  `verifier_diagnostics`) can fold only if the facility moves into
  `baton_v12` (with `source_identity.digest_file` delegating to it).
