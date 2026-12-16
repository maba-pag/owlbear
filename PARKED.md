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

## step-repair

The automatic diagnosis, proof and application of fixes for stuck Delivery steps.

Tag: `parked/step-repair`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/step-repair -- <paths>` with their full repository-relative paths. Read the tag for the old code
in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `agents/owlbear-repairer.agent.md`
- `change_contracts/repair_records.py`
- `change_contracts/repair_tools.py`
- `change_flow/repair_recovery.py`
- `change_flow/stuck.py`
- `workflow_steps/check_repair.py`
- `workflow_steps/defect_issue.py`
- `workflow_steps/preparation_repair.py`
- `workflow_steps/repair_copy.py`
- `workflow_steps/repair_messages.py`
- `workflow_steps/repair_recovery.py`
- `workflow_steps/repair_scope.py`
- `workflow_steps/repair_witness.py`
- `workflow_steps/step_repair.py`

Under `serve/delivery-next/tests/`: `test_step_repair.py`.

## decision-pick

The automatic decision pick before a brief challenge and reassessment at a later step boundary. Delivery gives the roles that shape, plan and judge a Change the complete list of decisions in force; the builder, the preparer, the visual reviewer and the design judge get none. Clarification and worker option admission remain; the explicit lookup's picker session is parked as `lookup-picker`.

Tag: `parked/decision-pick`, the last commit on `main` containing the subsystem before it was parked.

Removed paths:

- `serve/delivery-next/src/owlbear_delivery_next/change_flow/picks.py`
- `serve/delivery-next/tests/test_decision_pick.py`
- `serve/delivery-next/tests/test_decision_picked.py`

The automatic pick and its reassessment were also removed from `workflow_steps/pick.py` under the Delivery package, which stays with the helpers that clarification and worker option admission use. The explicit lookup's picker session is parked as `lookup-picker`. Read the tag for that code and for the old code in surviving callers and mixed test files.

## brief-loop

The former challenge loop of the brief: its counted rounds, the owner's question about one upheld finding, the
brief's reconsideration session, the approval of a version that was not read, the action for one more round, and
the message that woke the saving chat when a verdict was ready. A brief is now read before approval, and every
finding is settled in the shaping chat.

Tag: `parked/brief-loop`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/brief-loop -- <paths>` with their full repository-relative paths.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `change_contracts/shaper_records.py`
- `change_flow/shaper_wake.py`
- `project_host/brief_actions.py`
- `project_host/shaping_chat.py`

The loop itself was rewritten in surviving files: `change_flow/brief_rounds.py`, `workflow_steps/brief_round.py`,
`project_host/brief_routes.py` and `web/pages/changes/brief.mjs` under the Delivery package. Read the tag for the
old code there and in mixed test files rather than overwriting them.

## change-file-import

The file-to-SQLite importer for Delivery Changes, including late Change files and inbox messages from a file-based process.

Tag: `parked/change-file-import`, the last commit on `main` containing the subsystem before it was parked.

No whole files were removed. Read the tag for the removed code in surviving files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `state_store/database.py`
- `state_store/store.py`
- `state_store/identities.py`
- `change_contracts/models.py`
- `machine_host/project.py`
- `project_host/config_routes.py`

Under `serve/delivery-next/tests/`:

- `test_database.py`

## built-work-impact

The Decisions report of work built under a replaced or withdrawn rule, scheduling and ticking its fix checklists, and accepting existing code. The list of unfinished Changes that pinned a rule stayed then; it is parked as `decision-pin`.

Tag: `parked/built-work-impact`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/built-work-impact -- <paths>` with their full repository-relative paths. Read the tag for the old code in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `state_store/decision_fixes.py`
- `state_store/decision_impact.py`
- `project_host/impact_routes.py`
- `web/pages/decisions/impact.mjs`

Under `serve/delivery-next/tests/`: `test_fix_ticks.py`.

Read the tag for its old route registration in `project_host/decision_routes.py` and `machine_host/app.py`, reply handling in `commands/chat_client.py`, and checklist updates in `workflow_steps/cleanup.py`. `test_decision_impact.py` keeps its replacement-mark case; its pinning cases are parked with `decision-pin`.

## plan-review-reconsideration

The owner's choice on one upheld PLAN or REVIEW finding, and the fresh session that reconsidered it with the owner's note.

Tag: `parked/plan-review-reconsideration`, the last commit on `main` containing the subsystem before it was parked.

To restore the removed file from the repository root, run
`git checkout parked/plan-review-reconsideration -- serve/delivery-next/src/owlbear_delivery_next/workflow_steps/reconsider.py`.
Read the tag for the old code in the surviving PLAN and REVIEW dispatch, prompts, records and mixed test files
rather than overwriting them. Rejection rechecks, findings left open and the PLAN stop that offers one more
challenge round remain. The shared reconsideration contract and its other callers remain.

## test-curation

The Maintenance test review, its parallel reviewers, the curator's follow-up build and reports, and the two roles' settings.

Tag: `parked/test-curation`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/test-curation -- <paths>` with their full repository-relative paths. Read the tag for the old code
in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `agents/owlbear-test-curator.agent.md`
- `agents/owlbear-test-reviewer.agent.md`
- `change_contracts/curation_records.py`
- `change_contracts/curation_tools.py`
- `change_flow/curation_flow.py`
- `project_host/curation_routes.py`
- `workflow_steps/curation.py`
- `workflow_steps/curation_build.py`
- `workflow_steps/curation_shares.py`

Under `serve/delivery-next/tests/`: `test_test_review.py` and `test_test_review_flow.py`.

Read the tag for the old wiring in the Change flow and runner, worker contracts, Maintenance and Settings.
Ordinary Change records with `tests: null` still open. A stored record of a test review no longer validates.
The two removed roles' settings are dropped when a settings layer is read. Memory curation, ordinary task checks
and ordinary Change reviews remain.

## metrics

The Metrics page with its API and chart library, the session-start context measurement, and the compaction report.

Tag: `parked/metrics`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/metrics -- <paths>` with their full repository-relative paths. Read the tag for the old code in
surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `machine_host/demo_metrics.py`
- `project_host/metrics_routes.py`
- `runtimes/compaction_logs.py`
- `runtimes/compaction_report.py`
- `runtimes/context_start.py`
- `state_store/context_metrics.py`
- `state_store/spend_metrics.py`
- `web/metrics.html`
- `web/pages/metrics/`
- `web/vendor/echarts/`

Under `serve/delivery-next/tests/`:

- `fixtures/context_attribution.json`
- `test_compaction_logs.py`
- `test_compaction_report.py`
- `test_context_start.py`
- `test_metrics_page.py`

Read the tag for the wiring in `machine_host/app.py`, `demo.py`, `selfcheck.py`, `serve.py` and `machine.py`;
`local_system/codebase.py`; `project_host/pages.py`; `runtimes/sdk_adapter.py`, `sdk_spend.py`, `retro_review.py`, `spotter_look.py` and
`spend_reconcile.py`; and `state_store/spend_ledger.py` and `tool_metrics.py`. For Settings and navigation, read
`web/config.html`, `web/pages/config/panels.mjs`, `web/pages/config/state.mjs` and `web/pages/menu/menu.mjs`.
Read the tag for `.pre-commit-config.yaml` and the mixed tests as well.

The `context` ledger line type stays readable. The spend reconciliation pass stays and now runs on the host's schedule.

## design-pack-pipelines

The separate Porsche Design System and Impeccable update jobs, including their pages, checks, workers, PDS deprecation audits, candidate publishing, and visual calibration and replay. The vendored design system, pinned Impeccable installer, Change design and visual checks, ordinary project audits, demo and OwlBear updates remain.

Tag: `parked/design-pack-pipelines`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/design-pack-pipelines -- <paths>` with their full repository-relative paths. Read the tag for the old code
in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `agents/owlbear-auditor.agent.md`
- `agents/owlbear-updater.agent.md`
- `change_contracts/audit_tools.py`
- `change_contracts/pack_tools.py`
- `commands/replay_client.py`
- `golden/bad.html`
- `golden/expected.json`
- `golden/good.html`
- `impeccable/calibration.py`
- `impeccable/pack_git.py`
- `impeccable/pack_update.py`
- `impeccable_runs/machine_lock.py`
- `impeccable_runs/pack_activation.py`
- `impeccable_runs/pack_admission.py`
- `impeccable_runs/pack_candidate.py`
- `impeccable_runs/pack_gates.py`
- `impeccable_runs/pack_job.py`
- `impeccable_runs/pack_live.py`
- `impeccable_runs/pack_progress.py`
- `impeccable_runs/pack_publish.py`
- `impeccable_runs/pack_repair.py`
- `impeccable_runs/pack_repair_content.py`
- `impeccable_runs/pack_repair_edits.py`
- `impeccable_runs/pack_replay.py`
- `impeccable_runs/pack_rounds.py`
- `impeccable_runs/pack_run.py`
- `impeccable_runs/pack_state.py`
- `impeccable_runs/pack_steps.py`
- `impeccable_runs/pack_updater.py`
- `impeccable_runs/scratch.py`
- `machine_host/update_job_routes.py`
- `machine_host/update_jobs.py`
- `pds_runs/__init__.py`
- `pds_runs/audit.py`
- `pds_runs/audit_markdown.py`
- `pds_runs/browser.py`
- `pds_runs/checks.py`
- `pds_runs/context.py`
- `pds_runs/diff.py`
- `pds_runs/hand_audit.py`
- `pds_runs/job.py`
- `pds_runs/pin.py`
- `pds_runs/publish.py`
- `pds_runs/repair.py`
- `pds_runs/run.py`
- `pds_runs/sessions.py`
- `pds_runs/tree.py`
- `project_host/pack_overview.py`
- `state_store/pack_run_record.py`
- `state_store/pds_run_record.py`
- `state_store/update_home.py`
- `state_store/update_source.py`
- `web/pages/updates/audit.mjs`
- `web/pages/updates/impeccable.mjs`
- `web/pages/updates/pack.mjs`
- `web/pages/updates/pds.mjs`
- `web/pages/updates/run.mjs`
- `web/updates-impeccable.html`
- `web/updates-pds.html`
- `workflow_steps/check_weakening.py`

Under `serve/delivery-next/tests/`:

- `test_impeccable_replay_route.py`
- `test_maintenance_ghost_holds.py`
- `test_maintenance_legacy_generation.py`
- `test_pack_admission.py`
- `test_pack_git_origin.py`
- `test_pack_job.py`
- `test_pack_overview.py`
- `test_pack_page.py`
- `test_pack_record_reader.py`
- `test_pack_replay_tick.py`
- `test_pack_update.py`
- `test_pds_audit.py`
- `test_pds_pin.py`
- `test_pds_route.py`
- `test_pds_run.py`

Read the tag for the former wiring in `machine_host/app.py`, `machine_host/machine.py`, `machine_host/update_checks.py`, `project_host/session_slots.py`, `project_host/pack_routes.py`, `commands/cli.py`, `commands/project_commands.py`, Settings, SDK result dispatch, and visual settlement and judges. Recover the old schema and route code from the tag before deciding what old records to resume; parking did not delete them or change them into a new state.

## audits

The documentation, code and agent audits and suppression review: their Maintenance actions, reports,
publication and replay, the chat start tool, and the two audit workers and their settings. Ordinary Change
and chat exception judgment, the Backlog and its already filed issues, memory curation and OwlBear's update remain.

Tag: `parked/audits`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/audits -- <paths>` with their full repository-relative paths. Read the tag for the old code
in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `agents/owlbear-audit-verifier.agent.md`
- `agents/owlbear-project-auditor.agent.md`
- `audit_runs/__init__.py`
- `audit_runs/context.py`
- `audit_runs/job.py`
- `audit_runs/publish.py`
- `audit_runs/record.py`
- `audit_runs/replay.py`
- `audit_runs/replay_transport.py`
- `audit_runs/report_publish.py`
- `audit_runs/sessions.py`
- `audit_runs/suppression_items.py`
- `audit_runs/suppression_publish.py`
- `audit_runs/suppression_review.py`
- `audit_runs/suppression_verdicts.py`
- `audit_runs/workspace.py`
- `change_contracts/project_audit_tools.py`
- `project_host/audit_routes.py`
- `skills/owlbear-agent-audit/SKILL.md`
- `skills/owlbear-code-audit/SKILL.md`
- `skills/owlbear-doc-audit/SKILL.md`
- `web/pages/maintenance/audits.mjs`
- `web/pages/maintenance/suppressions.mjs`

Under `serve/delivery-next/tests/`:

- `test_audit_contracts.py`
- `test_audit_report_publish.py`
- `test_audit_runs.py`
- `test_suppression_review.py`
- `test_suppression_review_page.py`

Read the tag for the old Maintenance, Backlog, worker, Settings, chat and CLI wiring, and for the old version
16 chat fixture. Do not overwrite the current chat contract; a restored chat tool needs its own new contract.
Audit reports stay on disk without a reader. Audit role settings are dropped on read; historical audit leases
and suppression verdicts stay in their shared ledgers. Existing Backlog issues keep their provenance and use the
same Backlog groups, including the folded Suppression reviews section.

## test-task-mode

The test runner's task mode, Delivery's task check adapter and CI dependency recording.

Tag: `parked/test-task-mode`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/test-task-mode -- <paths>` with their full repository-relative paths. Read the tag for the
old wiring in the runner, Delivery check handling, CI workflows and mixed tests rather than overwriting them.
The everyday test commands, generic Delivery checks and CI test results remain.

Under `serve/tools/src/owlbear_tools/`:

- `task_scope.py`
- `task_testing.py`
- `test_consumers.py`
- `test_dependencies.py`
- `test_evidence.py`
- `test_impact.py`
- `test_symbols.py`

## improvement

Retro, the Spotter, the watch feed and reports, enrolled chat observation and session copies, cases,
proposals, the Improvement page and the steered-versus-silent test.

Tag: `parked/improvement`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/improvement -- <paths>` with their full repository-relative paths. Read the tag for
the old SDK, host, Settings, Changes page, CLI and test wiring rather than overwriting it.
The tag also contains the old version 17 chat fixture; restoring a chat reply key needs a new contract.

Delivery still registers its sessions in `~/.owlbear/retro/manifest.jsonl`. Spend still reads existing
session logs and falls back to existing copies when the originals are missing. Memory and its curation
remain. The release does not clean the parked stores or change the project database format.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `change_contracts/watch_policy.py`
- `commands/cases_cli.py`
- `commands/improvement_commands.py`
- `improvement/__init__.py`
- `improvement/acts.py`
- `improvement/assumptions.py`
- `improvement/card.py`
- `improvement/case_check_prompt.md`
- `improvement/case_edits.py`
- `improvement/case_intake.py`
- `improvement/case_publish_prompt.md`
- `improvement/case_replay.py`
- `improvement/case_review.py`
- `improvement/cases.py`
- `improvement/chatlog_contracts.py`
- `improvement/chatlogs.py`
- `improvement/credit_meter.py`
- `improvement/events.py`
- `improvement/followup_prompt.md`
- `improvement/followups.py`
- `improvement/improvement_view.py`
- `improvement/pilot_seed.py`
- `improvement/proposal_apply.py`
- `improvement/proposal_targets.py`
- `improvement/retro_bars.py`
- `improvement/retro_calls.py`
- `improvement/retro_confirm_prompt.md`
- `improvement/retro_evidence.py`
- `improvement/retro_grade_history.py`
- `improvement/retro_judge.py`
- `improvement/retro_judge_prompt.md`
- `improvement/retro_proposals.py`
- `improvement/retro_records.py`
- `improvement/retro_redraft.py`
- `improvement/retro_redraft_prompt.md`
- `improvement/retro_regrade.py`
- `improvement/retro_review_prompt.md`
- `improvement/retro_segments.py`
- `improvement/retro_sessions.py`
- `improvement/retro_store.py`
- `improvement/retro_units.py`
- `improvement/spotter.py`
- `improvement/spotter_prompt.md`
- `improvement/spotter_store.py`
- `improvement/spotter_test_run.py`
- `improvement/synthetic_cases.json`
- `machine_host/cases_job.py`
- `machine_host/chat_acts.py`
- `machine_host/chat_lock.py`
- `machine_host/chat_looks.py`
- `machine_host/chat_offsets.py`
- `machine_host/chat_settings.py`
- `machine_host/chats.py`
- `machine_host/improvement_routes.py`
- `machine_host/retro_block.py`
- `machine_host/retro_inputs.py`
- `machine_host/retro_job.py`
- `machine_host/retro_more.py`
- `machine_host/retro_restore.py`
- `runtimes/chat_moments.py`
- `runtimes/credit_limit.py`
- `runtimes/retro_review.py`
- `runtimes/spotter_act.py`
- `runtimes/spotter_look.py`
- `runtimes/watch_feed.py`
- `settings/improvement.py`
- `state_store/spotter_arms.py`
- `state_store/spotter_test.py`
- `state_store/watch_reports.py`
- `web/improvement.html`
- `web/pages/changes/improvement.mjs`
- `web/pages/changes/reports.mjs`
- `web/pages/changes/watcher.mjs`
- `web/pages/improvement/cases.mjs`
- `web/pages/improvement/followup.mjs`
- `web/pages/improvement/looks.mjs`
- `web/pages/improvement/main.mjs`
- `web/pages/improvement/proposals.mjs`
- `web/pages/improvement/record.mjs`
- `web/pages/improvement/retro.mjs`
- `web/pages/improvement/spotter.mjs`
- `web/pages/improvement/state.mjs`
- `web/pages/improvement/view.mjs`
- `web/pages/improvement/widgets.mjs`
- `workflow_steps/watched.py`

Under `serve/delivery-next/tests/`:

- `test_chat_acts.py`
- `test_credit_limits.py`
- `test_improvement_page.py`
- `test_improvement_routes.py`
- `test_proposal_apply.py`
- `test_proposal_targets.py`
- `test_retro_job.py`
- `test_retro_judge.py`
- `test_retro_more.py`
- `test_retro_proposals.py`
- `test_retro_segments.py`
- `test_retro_store.py`
- `test_retro_synthetic.py`
- `test_retro_units.py`
- `test_spotter.py`
- `test_spotter_act.py`
- `test_spotter_acts.py`
- `test_spotter_cases.py`
- `test_spotter_cases_flow.py`
- `test_spotter_chats.py`
- `test_spotter_test.py`
- `test_unset_block_retro.py`
- `test_watch_policy.py`
- `test_watch_reports.py`
- `test_watcher_page.py`

Under `tests/`:

- `retro_fixture.json`
- `retro_fixture.py`

## shell-guard

The reading of a step's shell commands: the refusal of writes in read-only steps, the refusal or warning of
hook, signing and force-push bypasses by the guard level, the warning hook, the setting `guard_level` with
its Settings panel, and the check finder's admission of a proposed check command. A step's shell request is
now allowed. Delivery still resets a Change's read-only worktree before each session and voids a run that
moved a ref or changed shared Git settings; it does not see a write outside that worktree. A `guard_level`
value in a settings file is ignored, and a save of that layer drops it; if the guard comes back, the level
is set again.

Tag: `parked/shell-guard`, the last commit on `main` containing the subsystem before it was parked.

Read the tag for the old `change_contracts/permissions.py` and `tests/test_permissions.py` and the old wiring in the
SDK, run results, check finder, Settings, and Activity.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `change_contracts/git_reading.py`
- `change_contracts/guard_readers.py`
- `change_contracts/shell_walk.py`
- `local_system/shell_parse.py`
- `local_system/shell_programs.py`
- `local_system/shell_words.py`
- `runtimes/guard_hook.py`

Under `serve/delivery-next/tests/`:

- `test_guard_hook.py`
- `test_guard_level.py`

## brief-decision-files

What Delivery wrote into the decision record by itself: at a brief's approval its decisions of scope `project`
as rules in force, and at cleanup every decision of the finished Change as a file of the Change. A Change's
decisions now stay in the Change's record; a lasting rule is recorded with `record_decision`. The files written
before stay in the data repository.

Tag: `parked/brief-decision-files`, the last commit on `main` containing the subsystem before it was parked.

Read the tag for the old wiring in `workflow_steps/cleanup.py`, `project_host/brief_routes.py`,
`project_host/brief_timer.py`, `commands/runner.py`, `change_contracts/models.py`, `project_host/change_view.py`,
and `change_flow/brief_tools.py`.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `state_store/change_record.py`
- `state_store/decision_archive.py`
- `workflow_steps/decision_publication.py`

Under `serve/delivery-next/tests/`:

- `test_decision_archive.py`
- `test_decision_publication.py`

## read-back-queue

The read-back queue: decisions that waited for the owner's confirmation with a reason and an urgency, queued
by a chat (`queue_read_back`) or on the Decisions page, listed there with "Still right" and "Ignore for now"
and on a brief's approval panel. Nothing was ever queued. Confirming a decision as it reads stays, on the page
and with `read_back_decision`.

Tag: `parked/read-back-queue`, the last commit on `main` containing the subsystem before it was parked.

Read the tag for the old wiring in `owlbear_decisions/{__init__,models}.py`, `commands/mcp_server.py`,
`project_host/{api,brief_view,change_view,decision_history,decision_routes}.py`,
`state_store/{decision_actions,decision_completion,decision_origin,decision_transaction}.py`,
`local_system/decision_authority.py`, `workflow_steps/decisions_gate.py`, `web/decisions.html`,
`web/pages/changes/{brief,details}.mjs` and `web/pages/decisions/{actions,entry,list,overview,state}.mjs`.

Under `serve/decisions/src/owlbear_decisions/`:

- `readbacks.py`

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `state_store/read_backs.py`
- `web/pages/decisions/queue.mjs`

Under `serve/delivery-next/tests/fixtures/`:

- `chat_contract_19.json`

## decision-save-journal

What stood around a decision save: the journal of each save with the owner's Finish and Abandon on a
recovery page, the refusal of every read while a save ran or was cut short, the proofs of the save's commit
and of its push to a pinned branch, the conflict flag written into two rules that replace the same decision,
and the hold that kept a completion from being pushed past a competing rule. A save now catches up, checks,
writes, commits and pushes like every other save of the data clone; what a killed save left is put aside in a
Git stash of the clone; two rules that replace the same decision are found when the decisions are read.

Tag: `parked/decision-save-journal`, the last commit on `main` containing the subsystem before it was parked.

Read the tag for the old wiring in `owlbear_decisions/storage.py`, `commands/chat_client.py`,
`local_system/{data_repo,publication_hold}.py`, `machine_host/serve.py`,
`project_host/{decision_history,decision_routes}.py`, `state_store/{decision_cache,decision_errors,decision_store}.py`
and `web/pages/decisions/{list,state}.mjs`.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `local_system/batch_journal.py`
- `local_system/decision_authority.py`
- `project_host/decision_recovery_routes.py`
- `state_store/decision_batch.py`
- `state_store/decision_competitors.py`
- `state_store/decision_recovery.py`
- `state_store/decision_sync.py`
- `state_store/decision_target.py`
- `state_store/decision_transaction.py`
- `web/pages/decisions/recovery.mjs`

## decision-pin

Brief approval copied the decisions in force into the Change's record. Before each step, the gate compared the copy with the current decisions and logged `decisions-adopted` when they differed. The Decisions page listed unfinished Changes that pinned a decision, and a failed catch-up stopped publish and merge. The Change's record is now format 12.

Tag: `parked/decision-pin`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/decision-pin -- <paths>` with their full repository-relative paths. Read the tag for the old code in surviving callers and mixed test files rather than overwriting them.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `change_flow/decision_baseline.py`

Read the tag for the old code in `workflow_steps/decisions_gate.py`, `change_contracts/{decision_records,inbox,models}.py`, `change_flow/{amend_apply,loop}.py`, `state_store/store.py`, `settings/migrations.py`, `project_host/{brief_routes,decision_routes}.py`, `machine_host/app.py`, `web/pages/decisions/{actions,entry}.mjs` and the surviving test files.

## lookup-picker

The picker session selected the decisions governing a caller's question, using its prompt, its submitted pick
and its correction log `picker-log.md`. A slot admitted one chat lookup at a time and refused a second when
busy. The host kept the answers of started lookups for `await_lookup`, and a lookup recorded its spend.
`lookup_decisions` now returns every decision in force, and the chat contract is 21.

Tag: `parked/lookup-picker`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/lookup-picker -- <paths>` with their full repository-relative paths.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `project_host/lookup_routes.py`

Under `serve/delivery-next/tests/fixtures/`:

- `chat_contract_20.json`

Read the tag for the old code in `workflow_steps/{lookup,pick,exception_chats,exception_workers,exceptions}.py`,
`change_contracts/{chat_contract,pick_tools,tools}.py`, `commands/{chat_client,mcp_server}.py`,
`project_host/{chat_routes,decision_routes,exception_routes}.py`, `change_flow/step_stages.py`, `settings/roles.py`,
and for the old instructions, agent files, release analysis skill and surviving tests.

## memory-ranked-recall

A step's first message held the bodies of the highest-ranked lessons up to the cap, and `recall_memory` returned
ranked lesson bodies with explore and challenge slots and a default limit. An unremarkable rating lowered the
score and a lesson went stale once its unused ratings passed a factor. The five settings for the penalty, stale
factor, default limit and two kinds of slots were parked. At that cut, lesson lists and reading by ID replaced
body selection, and ranking stopped using the old penalty and stale rule.

Tag: `parked/memory-ranked-recall`, the last commit on `main` containing the subsystem before it was parked.

No whole files were removed. To restore files from the repository root, run
`git checkout parked/memory-ranked-recall -- <paths>` with their full repository-relative paths. Read the tag
for the old code in surviving callers and mixed test files rather than overwriting them.

Read the tag for the old code in Memory's `engine.py`, `selection.py` and `__init__.py`, the Memory server's
`tools.py` and `server.py`, and Delivery's `runtimes/lessons.py`, `settings/{config,recommendations}.py`,
`machine_host/demo_home.py`, `web/pages/config/{layers,names,panels,state}.mjs` and `web/memory.html`, and for
the old instructions, agent files, documentation and tests.

## settings-imports

The one-time imports of merge and cleanup preferences and role overrides, the automatic settings write
guards with their publication hold and pending record, the carry of built-in settings and the move of
machine settings into Global, the converters for older settings and profile formats, the backlog's move
to GitHub issues, and support for old machine file names and formats. Nothing took their place.

Tag: `parked/settings-imports`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/settings-imports -- <paths>` with their full repository-relative paths.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `local_system/publication_hold.py`
- `settings/prefs_import.py`
- `state_store/backlog_migrate.py`
- `state_store/config_save.py`
- `state_store/pending_intents.py`
- `state_store/prefs_import.py`

Under `serve/delivery-next/tests/`:

- `test_owner_pending_authority.py`
- `test_prefs_claim_two_clones.py`
- `test_publication_hold.py`
- `test_startup_prefs_import.py`

Read the tag for the old code in `state_store/{profile_share,roles_move,settings_carry,registry}.py`,
`settings/migrations.py`, `local_system/data_repo.py` and `project_host/config_routes.py`;
`profile_repair` still writes `roles-moved`, which no runtime code reads.

## settings-unset

The refusal to start work while a setting had no value, the stop when a step needed it, the warnings,
list and filter of unset settings, and Use recommended. A setting that no layer sets now takes its
recommended value from the code. A final review still follows the builder where it has no override.

Tag: `parked/settings-unset`, the last commit on `main` containing the subsystem before it was parked.

Removed paths are listed below. To restore files from the repository root, run
`git checkout parked/settings-unset -- <paths>` with their full repository-relative paths.

Under `serve/delivery-next/src/owlbear_delivery_next/`:

- `settings/recommendations.py`
- `web/pages/config/unset.mjs`
- `workflow_steps/unset_settings.py`

Read the tag for the old code in `settings/config.py`, `state_store/{work_block,machine_settings}.py`,
`commands/runner.py`, `project_host/{config_routes,stop_routes}.py`, `machine_host/curation_block.py`,
`workflow_steps/queue.py`, `web/pages/`, the Memory server and the tests. The table moved to
`settings/config.py`; the old readers and callers go together.

## settings-machine

The local preference layer between a project and Global, and the seven machine overrides in the
registry. Projects now inherit Global directly; machine settings belong to Global alone. The code
supplies the recommendations.

Tag: `parked/settings-machine`, the last commit on `main` containing the subsystem before it was parked.

No whole files were removed. To restore files from the repository root, run
`git checkout parked/settings-machine -- <paths>` with their full repository-relative paths. Read the
tag for the old code in surviving callers and mixed test files rather than overwriting them.

Read the tag for Delivery's `settings/config.py`, `state_store/{layers,store,registry,machine_settings,work_block}.py`,
`project_host/{config_routes,host}.py`, `runtimes/settings_read.py`, `workflow_steps/lookup.py`,
`machine_host/`, `web/pages/config/`, Updates, the guides and tests.

## settings-read

The pass at the machine host's start and every hour, and the same pass on opening Settings or choosing
Read again. It brought the shared checkout current, checked settings and the machine registry, listed models,
recorded failures and raised notices for Global changes made elsewhere. Settings and Changes showed the
notices until dismissal. The inert `~/.owlbear/settings-read.json` can still contain old values.

Tag: `parked/settings-read`, the last commit on `main` containing the subsystem before it was parked.

To restore the removed files from the repository root, run `git checkout parked/settings-read -- <paths>`
with these repository-relative paths:

- `serve/delivery-next/src/owlbear_delivery_next/runtimes/settings_read.py`
- `serve/delivery-next/src/owlbear_delivery_next/runtimes/settings_seen.py`
- `serve/delivery-next/src/owlbear_delivery_next/web/pages/config/reads.mjs`
- `serve/delivery-next/src/owlbear_delivery_next/web/pages/changes/elsewhere.mjs`
- `serve/delivery-next/tests/test_settings_read.py`

Compare mixed files with the tag rather than replacing them. Under the Delivery package, compare
`machine_host/{app,demo,machine,project,serve}.py`, `project_host/{api,config_routes}.py`,
`state_store/{layers,store}.py`, `runtimes/model_choices.py`,
`web/pages/config/{groups,layers,main,names,sections,state}.mjs` and `web/pages/changes/list.mjs`.
Under `serve/delivery-next/tests/`, compare `test_config_api.py`, `test_data_repo.py`, `test_demo.py`,
`test_owlbear_command.py`, `test_settings_page.py` and `test_shared_pages.py`. The model failure and
same-file publication cases moved from `test_settings_read.py` to `test_config_api.py` and `test_data_repo.py`.

## settings-folder-rename

The Settings action that moved a project's folder in the shared repository, held steps and curation
while it moved, and changed the origins of Global lessons. Settings now shows the name chosen at setup.
A host still finds its folder again at each scheduler tick.

Tag: `parked/settings-folder-rename`, the last commit on `main` containing the subsystem before it was parked.

No whole files were removed. To restore files from the repository root, run
`git checkout parked/settings-folder-rename -- <paths>` with their full repository-relative paths.
Compare the mixed files with the tag rather than replacing them.

Under `serve/delivery-next/src/owlbear_delivery_next/`, compare `commands/setup.py`,
`local_system/data_repo.py`, `machine_host/{curation,curation_snapshots,demo,machine}.py`,
`project_host/{config_routes,host,memory_routes}.py`,
`web/config.html` and
`web/pages/config/{groups,layers,sections,state}.mjs`. Under `serve/delivery-next/tests/`, compare
`test_config_api.py`, `test_data_repo.py`,
`test_machine_host.py`, `test_memory_curation_runs.py` and `test_tool_metrics.py`.

## data-place

The `owlbear data PATH` selector, `owlbear data --move`, move repair and writer exclusion, the old-source
warning, completed location records and the checks that protected data in alternate locations.
An old `repository` and `moved_from` can remain in `data.json` but select nothing.
The fixed checkout, URL clone, unfinished request in `data.json`, `data.lock`, staging sweep, host retry
and local inventory remain.

Tag: `parked/data-place`, the last commit on `main` containing the subsystem before it was parked.

To restore the removed files from the repository root, run `git checkout parked/data-place -- <paths>`
with these repository-relative paths:

- `serve/delivery-next/src/owlbear_delivery_next/machine_host/data_move.py`
- `serve/delivery-next/tests/test_data_move.py`

Compare mixed files with the tag rather than replacing them:

- `serve/delivery-next/src/owlbear_delivery_next/commands/cli.py`
- `serve/delivery-next/src/owlbear_delivery_next/commands/project_commands.py`
- `serve/delivery-next/src/owlbear_delivery_next/commands/setup.py`
- `serve/delivery-next/src/owlbear_delivery_next/local_system/data_place.py`
- `serve/delivery-next/src/owlbear_delivery_next/local_system/data_repo.py`
- `serve/delivery-next/src/owlbear_delivery_next/local_system/local_home.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/alias.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/app.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/command.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/install.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/selfcheck.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/serve.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/update.py`
- `serve/delivery-next/src/owlbear_delivery_next/machine_host/versions.py`
- `serve/delivery-next/src/owlbear_delivery_next/project_host/config_routes.py`
- `serve/delivery-next/src/owlbear_delivery_next/project_host/decision_routes.py`
- `serve/delivery-next/src/owlbear_delivery_next/project_host/memory_routes.py`
- `serve/delivery-next/src/owlbear_delivery_next/state_store/backlog.py`
- `serve/delivery-next/src/owlbear_delivery_next/state_store/decision_errors.py`
- `serve/delivery-next/src/owlbear_delivery_next/state_store/machine_settings.py`
- `serve/delivery-next/src/owlbear_delivery_next/web/memory.html`
- `serve/delivery-next/src/owlbear_delivery_next/web/pages/config/sections.mjs`
- `serve/delivery-next/src/owlbear_delivery_next/web/pages/updates/owlbear.mjs`
- `serve/delivery-next/tests/conftest.py`
- `serve/delivery-next/tests/test_backlog.py`
- `serve/delivery-next/tests/test_data_place.py`
- `serve/delivery-next/tests/test_data_repo.py`
- `serve/delivery-next/tests/test_local_home.py`
- `serve/delivery-next/tests/test_machine_host.py`
- `serve/delivery-next/tests/test_machine_pages.py`
- `serve/delivery-next/tests/test_memory_routes.py`
- `serve/delivery-next/tests/test_owlbear_command.py`
- `serve/delivery-next/tests/test_settings_page.py`
- `serve/delivery-next/tests/test_update.py`
- `serve/memory-mcp/README.md`
- `serve/memory-mcp/src/owlbear_memory_mcp/store.py`
- `serve/memory-mcp/tests/conftest.py`
- `serve/memory-mcp/tests/test_store.py`
- `setup/operating-owlbear.md`
- `setup/setup-guide.md`
- `setup/sharing-guide.md`
