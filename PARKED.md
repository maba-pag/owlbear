# Parked code

Each section records a subsystem removed from the working tree and the Git tag that preserves it.

## store-move

The offline commands that copied an old clone store into the home folder, with their reboot and digest checks.

Tag: `parked/store-move`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below, relative to their indicated directories. To restore files from the repository root,
run `git checkout parked/store-move -- <paths>` with their full repository-relative paths. The test glob is a Git
pathspec; pass it quoted. Read the tag for the old code in surviving callers rather than overwriting those files.

Under `serve/delivery-next/src/owlbear_delivery_next/state_store/`:

- `legacy_family.py`
- `legacy_family_tables.py`
- `offline_proof.py`
- `offline_protocol.py`
- `project_move.py`
- `project_switch.py`
- `switched_authority.py`

Under `serve/delivery-next/tests/`:

- `test_legacy_family.py`
- `test_offline_*.py`
- `test_pack_settle.py`
- `test_project_home_completed_backup.py`
- `test_project_home_move.py`
- `test_project_home_post_switch.py`
- `test_project_home_retire.py`
- `test_project_move_durability.py`
- `test_switched_bad_receipt_public.py`

Under `tests/`: `publication_offline.py`.
