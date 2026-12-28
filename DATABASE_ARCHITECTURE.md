# Database Architecture — LifeOS Telegram Self-Bot

> **Canonical specification:** This document defines the final PostgreSQL/Supabase contract for the current application. Historical notes below are retained only where needed to explain compatibility; the canonical SQL block and final table contracts are authoritative.


> **Canonical database specification.**
> This document is the single source of truth for every table, column,
> index, constraint, and RLS policy in the Supabase database. Future
> migrations MUST be generated from this document — no schema change is
> valid unless it is reflected here first.
>
> Every column listed here is read or written by a Python module in the
> repository. Columns that exist in migrations but are never touched by
> code are listed in a dedicated "Dead Columns" subsection and marked for
> removal in a future migration.

---

## Table of Contents

1. [Overview](#1-overview)
2. [saved_items](#2-saved_items)
3. [bio_state](#3-bio_state)
4. [username_state](#4-username_state)
5. [bot_logs](#5-bot_logs)
6. [panel_settings](#6-panel_settings)
7. [ai_config](#7-ai_config)
8. [ai_sessions](#8-ai_sessions)
9. [ai_messages](#9-ai_messages)
10. [ai_memories](#10-ai_memories)
11. [ai_tool_history](#11-ai_tool_history)
12. [ai_provider_stats](#12-ai_provider_stats)
13. [ai_usage](#13-ai_usage)
14. [ai_preferences](#14-ai_preferences)
15. [ai_tasks](#15-ai_tasks)
16. [ai_task_occurrences](#16-ai_task_occurrences)
17. [Relationships](#17-relationships)
18. [RLS Policy Model](#18-rls-policy-model)
19. [Panel Database](#19-panel-database)
20. [In-Memory Fallback](#20-in-memory-fallback)
21. [Known Inconsistencies](#21-known-inconsistencies)
22. [Migration Status](#22-migration-status)
23. [Ghost Seen / Ghost PV](#23-ghost-seen--ghost-pv)
24. [Migration Generation Rules](#24-migration-generation-rules)
25. [Self Bot Persistent State Inventory](#25-self-bot-persistent-state-inventory)
26. [Hermes Integration Boundary & Corrected Architecture](#26-hermes-integration-boundary--corrected-architecture)
27. [Font System Persistence](#27-font-system-persistence)
28. [Current vs Proposed Status Matrix](#28-current-vs-proposed-status-matrix)
29. [API Credential Vault (PART 1)](#29-api-credential-vault-part-1)
30. [Canonical Schema Reconciliation & Drift Repair](#30-canonical-schema-reconciliation--drift-repair)
31. [Canonical Database Setup — One Complete Supabase Setup Script](#31-canonical-database-setup--one-complete-supabase-setup-script)
32. [Emoji & Reaction Persistence](#32-emoji--reaction-persistence-premiumcustom-emoji-replacement--reactions)
33. [Private Message Management Persistence (human private messages only)](#33-private-message-management-persistence-human-private-messages-only)
34. [Anti-Edit / Anti-Delete Persistence (private human conversations only)](#34-anti-edit--anti-delete-persistence-private-human-conversations-only)
35. [Appearance Persistence (panel text + Storage gallery)](#35-appearance-persistence-panel-text--storage-gallery)

---

## 31. Canonical Database Setup — One Complete Supabase Setup Script

> > **Live status: the connected project has been audited and selectively hardened.**
> The canonical setup block remains the repository's one-paste schema artifact.
> The live project also has the separately tracked post-setup security migration
> `20261111143543_harden_public_schema_privileges.sql` applied. No Vault secret
> was created, and no table, column, row or stored value was deleted.

> **Placement.** This section sits directly under the table of contents, ahead of
> §1, because it is the section the owner needs *before* applying anything: it is
> the single, ordered, complete apply script. The per-object detail it refers to
> stays where it already lives (§2, §29, §30).

This section answers one operational question: **what exactly does the owner
paste?** The block in §31.3 remains the canonical schema setup: the reconciliation
snapshot first, then the seventeen additive migrations (parts 2–18). The live
project additionally requires the separately tracked post-setup privilege
hardening migration listed in §22; that operational hardening layer is not
embedded in the schema snapshot. There is
no "step 0", no second block to paste and no shell workflow. Open this section,
copy §31.3, paste it into the Supabase SQL Editor as `postgres` and run it. §31.1 is the
reconciliation audit that proves the block equals the effective final state of
the 44 schema migration files classified below — including the two Todo migrations
`20260926000001_add_todo_schedule_type.sql`,
`20260927000001_add_todo_steps.sql`, the Taskloom question-status widening
`20260927020000_add_waiting_answer_status.sql` (classified additive: it only
widens the `ai_task_occurrences` status CHECK, which part 1 already re-adds in
final form) and the Private Message automatic counter reset
`20261016000001_add_private_message_counter_reset.sql` (embedded as part 11:
it ALTERs the two tables part 10 creates and adds no table of its own) and the
Private Message access hardening
`20261020144423_harden_private_message_table_access.sql` (embedded as part 13:
it revokes the client grants and drops the permissive policies the two tables
were created with, and adds no table of its own) and the Auto-Reaction columns
`20261020160000_add_panel_settings_auto_reaction_settings.sql` (embedded as
part 14: the two `panel_settings` columns `settings_service` writes, which no
earlier migration created).

### 31.1 Reconciliation audit — 44 schema migrations; 18 embedded schema parts

The script in §31.3 was reconciled against **every file currently in
`supabase/migrations/` (46 files: 44 schema migrations — all 44 migrations are accounted for below — plus the two separately applied privilege-hardening migrations documented in §22)**, not against the list any earlier document
carried. Each migration was classified by its **effective schema change** —
what a fresh database must end up with after it runs — and the classification
is pinned by `tests/test_database_setup_order.py` (statement-identity for the
eighteen embedded parts). One schema migration is deliberately classified but
not embedded: `20261112160000_add_panel_settings_intelligent_reaction_probability.sql`
is additive POST-reconciliation — it adds exactly one `panel_settings` column
(`intelligent_reaction_probability integer NOT NULL DEFAULT 25`, with a 0–100
CHECK) and touches no other column, row, index, policy or grant, so embedding it
would renumber parts 1–18 for no schema benefit. §6 documents the column and §22
records that it is committed, not applied. and `tests/test_canonical_schema_reconciliation.py
(column/constraint/seed equivalence for the snapshot).

**The eighteen migrations whose SQL is embedded verbatim (parts 1–18 of §31.3):**

| Order | Migration | Objects it establishes | Its SQL in this document |
|---|---|---|---|
| 1 | `20260920000001_reconcile_canonical_schema.sql` | `pg_trgm`; all 16 canonical tables, every column re-asserted with `ADD COLUMN IF NOT EXISTS` + deterministic backfill + final default/NOT NULL binding; data-guarded constraints, indexes and identity constraints; RLS + SELECT-only `anon`/`authenticated` policies on all 16 tables; the `panel_settings('global')` and five `bot_settings` seeds; the post-`COMMIT` drift report | **§31.3, part 1 of 18** — the complete canonical reconciliation SQL, physically inside the one deployment block |
| 2 | `20260919000001_create_api_credential_vault.sql` | `supabase_vault` extension (`WITH SCHEMA vault`); `api_credentials` metadata table (no secret column) + `idx_api_credentials_provider_order`, `idx_api_credentials_owner`, `uq_api_credentials_vault_secret`; RLS, `REVOKE`/`GRANT` and the column/table `COMMENT`s; `api_credential_pool(text, bigint)`; deprecated alias `stt_credential_pool(text, bigint)`; `NOTIFY pgrst` | **§31.3, part 2 of 18** (the object contract is also documented in §29.10) |
| 3 | `20260919000002_credential_vault_management.sql` | `api_credential_list(bigint, text)`, `api_credential_create(bigint, text, text, text, integer, boolean)`, `api_credential_replace_secret(bigint, text, text)`, `api_credential_update(bigint, text, text, boolean, integer)`, `api_credential_delete(bigint, text)` — each `SECURITY DEFINER`, `SET search_path = ''`, `OWNER TO postgres`, `REVOKE`d from `PUBLIC`/`anon`/`authenticated`, `GRANT`ed to `service_role`, and carrying its own `COMMENT`; `NOTIFY pgrst` | **§31.3, part 3 of 18** (documented in §29.14) |
| 4 | `20260921000001_add_saved_items_display_name.sql` | `saved_items.display_name text` (nullable, no default, no backfill); `NOTIFY pgrst`; a `SELECT`-based verification query | **§31.3, part 4 of 18** |
| 5 | `20260922000001_add_saved_items_search_indexes.sql` | `pg_trgm` again (`IF NOT EXISTS`); `idx_saved_items_display_name_trgm` (GIN trigram on `display_name`); `idx_saved_items_tags` (GIN on `tags`); `NOTIFY pgrst`; a `SELECT`-based verification query | **§31.3, part 5 of 18** |
| 6 | `20260923000001_add_ai_config_tts_settings.sql` | `ai_config.tts_provider text`, `ai_config.tts_model text`, `ai_config.tts_voice text` (all nullable, no default, no backfill, no CHECK — the capability registry is the authority on the tokens); `NOTIFY pgrst`; a `SELECT`-based verification query over `information_schema.columns` | **§31.3, part 6 of 18** |
| 7 | `20260926000001_add_todo_schedule_type.sql` | `ai_tasks_schedule_type_check` re-added with `'todo'` in the enum (the basic Todo item — an unscheduled, owner-managed row); `ai_tasks_actions_count` re-added as a CONDITIONAL check so only a `'todo'` row may store 0 actions while every scheduled row keeps 1–5; `NOTIFY pgrst`. No table, no column, no index, no policy, no grant and no row change | **§31.3, part 7 of 18** (the row shape is documented in §15) |
| 8 | `20260927000001_add_todo_steps.sql` | The ONE new object of the multi-step phase: the `todo_steps` table — the ordered steps of ONE todo (`task_id` → `ai_tasks(id)` `ON DELETE CASCADE`; denormalized `owner_id`; 1-based `position` with `UNIQUE (task_id, position)`; nonblank ≤256-char `title`; `status` CHECK `active`/`completed`; CAS `version`; `completed_at` bound to the status; timestamps) + `RLS` + SELECT-only `anon`/`authenticated` policy + `NOTIFY pgrst` + a `SELECT`-based verification query. Additive: no existing table, column, index, policy, grant or row is touched | **§31.3, part 8 of 18** (the table is documented in §15) |
| 9 | `20260928000001_create_emoji_reaction_tables.sql` | The FIVE persistence tables of the Emoji & Reaction feature, in their final shape: `emoji_library` (owner-scoped premium-emoji definitions, `UNIQUE (owner_id, document_id)`, Telegram's own `alt_text`, `source`/`source_msg_id` provenance), `emoji_categories` (`UNIQUE (owner_id, name)`, the explicit `is_custom` flag and the ordered `source_category_ids` snapshot list of a Custom Category), `emoji_mappings` (`UNIQUE (owner_id, category_id, simple_emoji)` — references `document_id`, never duplicates a definition), `emoji_state` (ONE global row per owner: the `replacement_enabled` toggle defaulting to `false` — OFF on first boot — and the global default category) and `emoji_chat_overrides` (per-chat override state of the implemented-but-NOT-owner-approved override path; the approved Active Category scope is global-only, §32). Plus the three read indexes the repository actually uses, the Phase 5 columns re-asserted with `ADD COLUMN IF NOT EXISTS`, RLS + SELECT-only `anon`/`authenticated` policies on all five, table/column `COMMENT`s, `NOTIFY pgrst` and verification queries. Additive: no existing table, column, index, policy, grant or row is touched, and NO foreign key is created (the emoji references are application-level, like every other identifier relationship in this database) | **§31.3, part 9 of 18** (the tables are documented in §32) |
| 10 | `20260929000001_create_private_message_tables.sql` | The TWO persistence tables of Private Message Management (§33), in their final shape: `private_message_config` (ONE row per owner — the master `enabled` switch, the access state the panel edits (`mode`, `allowlist`, `exceptions`, `temporary`, `schedule`), the THREE independent action flags `delete_incoming` / `fixed_response_enabled` / `ai_response_enabled`, the `fixed_response_text`, the finite per-person allowance `ai_max_replies_per_person` with its explicit `ai_unlimited_replies` option, and `ai_interval_seconds` where `0` is a supported no-delay value) and `private_message_senders` (durable per-person AI-reply counters — `PRIMARY KEY (owner_id, sender_id)`, `ai_replies_used`, `last_ai_reply_at` — claimed by ONE bounded conditional update and given back by the compensating CAS when nothing was delivered). Plus the one read index, RLS + SELECT-only `anon`/`authenticated` policies on both, table/column `COMMENT`s, `NOTIFY pgrst`, table/column verification queries and a read-only legacy probe of the Phase-1 `bot_settings` document that is imported once by the application. Additive: no existing table, column, index, policy, grant or row is touched, and NO foreign key is created (the sender reference is application-level, like every other identifier relationship in this database). The scope (genuine human users in direct private chats only) is enforced in code and is NOT a schema-level or configuration-level choice. The `SELECT`-only `anon`/`authenticated` boundary this file establishes is SUPERSEDED by part 13 | **§31.3, part 10 of 18** (the tables are documented in §33) |
| 11 | `20261016000001_add_private_message_counter_reset.sql` | The automatic per-person counter reset of Private Message Management (§33.2): `private_message_config.ai_counter_reset_enabled boolean NOT NULL DEFAULT false` (the switch — OFF by default, so applying it can never start resetting anything), `private_message_config.ai_counter_reset_seconds integer NOT NULL DEFAULT 86400` with `private_message_config_reset_interval_range` CHECK `BETWEEN 60 AND 31536000` (the panel's own bounds), and `private_message_senders.window_started_at timestamptz` (NULLABLE on purpose — NULL is "no window recorded yet" and is started by the next counted reply; no default, no backfill). Plus the three column `COMMENT`s, `NOTIFY pgrst` and three verification queries (both config columns, the window column, the constraint). Additive ALTER only: it creates no table, no index, no policy, no grant and no row, rewrites nothing and changes no existing value | **§31.3, part 11 of 18** (the columns are documented in §33.1/§33.2) |
| 12 | `20261017000001_create_anti_edit_delete_tables.sql` | The TWO persistence tables of Anti-Edit / Anti-Delete (§34), in their final shape: `aed_config` (ONE row per owner — the master `enabled` switch, the `categories text[]` content filter that is never empty, and `retention_days` 1..3650) and `aed_archive_entries` (one row per observed archive record — the deterministic `id` primary key/idempotency key, `owner_id`, the POSITIVE private `chat_id` (`CHECK > 0` — a group/supergroup/channel row is structurally impossible), `message_id`, `kind` (`snapshot`/`edit`/`delete`), the content `category`, `has_caption`, `captured_at`, `message_date`, `edited_at`, `sender_id`, `out`, `has_media`, the bounded `body`, the media metadata (`media_type`/`media_name`/`media_size`/`media_stored`/`media_object`), `recoverable`/`recovered_from` and the bounded peer identity `peer_id`/`peer_username`/`peer_name`). Plus one read index, RLS enabled with ZERO policies and a service-role-only posture — every privilege revoked from `PUBLIC`/`anon`/`authenticated` (table-level AND column-level) and only SELECT/INSERT/UPDATE/DELETE granted to `service_role`, with the legacy permissive read policies dropped by name — table/column `COMMENT`s, `NOTIFY pgrst`, table/column verification queries and a read-only legacy probe of the Phase-1 `bot_settings` documents that are read while the tables are absent. Additive: no existing table, column, index, policy, grant or row is touched, and NO foreign key is created (the peer reference is application-level, like every other identifier relationship in this database). The scope (genuine private human-to-human conversations only) is enforced in code; the `chat_id > 0` CHECK is its structural backstop | **§31.3, part 12 of 18** (the tables are documented in §34) |
| 13 | `20261020144423_harden_private_message_table_access.sql` | The Private Message Management access hardening (§33.4): RLS re-asserted on both tables, the eight named policy drops — the two `anon_select_private_message_*` policies the creation migration actually created plus the `anon_insert_*` / `anon_update_*` / `anon_delete_*` names it already dropped defensively — so a database that still carries any of them converges to the restrictive posture; every privilege REVOKED from `PUBLIC`/`anon`/`authenticated` (table-level AND column-level, because a table `REVOKE` cannot clear a legacy per-column grant), and exactly SELECT/INSERT/UPDATE/DELETE GRANTed to `service_role` (the four verbs `backend/db/client.py` uses). It creates ZERO policies, so with RLS enabled every client role is denied at the table by construction while `service_role` bypasses RLS. Plus two table `COMMENT`s that state the posture, `NOTIFY pgrst` and five read-only verification queries (client table grants, client column grants, policy count, the two RLS flags, the four service-role grants). Grant/policy/comment change only: no table, column, index, constraint, row or stored value is created, dropped or rewritten, and no unrelated policy or grant is touched | **§31.3, part 13 of 18** (the model is documented in §33.4) |
| 14 | `20261020160000_add_panel_settings_auto_reaction_settings.sql` | The Auto-Reaction setting's TWO `panel_settings` columns (§6), which `settings_service` writes and `auto_reaction_service` reads on every outgoing message: `auto_reaction_enabled boolean NOT NULL DEFAULT false` (OFF by default — applying it can never enable a reaction) and `auto_reaction_emoji text NOT NULL DEFAULT ''` (`''` = none selected). Each is added WITHOUT a default first so an existing column keeps its value, then the final default is bound, only `NULL`s are backfilled, and the `NOT NULL` binding is applied — so no valid stored value is ever replaced. Plus `NOTIFY pgrst` and one column-count verification query. Additive ALTER only: no table, index, constraint, policy, grant or row is created, and the existing RLS/SELECT-only boundary is unchanged | **§31.3, part 14 of 18** (§6 documents the columns) |
| 15 | `20261109000000_add_panel_settings_appearance.sql` | The Appearance personalization's FIVE `panel_settings` columns (§6): `appearance_header_title text NOT NULL DEFAULT ''` and `appearance_header_body text NOT NULL DEFAULT ''` (the shared global header; `''` = built-in default, so a reset stores the empty value, never a copy of the current customization), `appearance_page_overrides jsonb NOT NULL DEFAULT '{}'` (page id → `{title?, body?}`, each text bounded), `appearance_preview_enabled boolean NOT NULL DEFAULT false` (the independent preview switch) and `appearance_preview_image_key text NOT NULL DEFAULT ''` (a Storage OBJECT KEY only — never image bytes and never a signed/expiring URL). Each is added WITHOUT a default first so an existing column keeps its value, then the final default is bound, only `NULL`s are backfilled, and the `NOT NULL` binding is applied. Adds length/NUL CHECKs on the two text columns, a `jsonb_typeof(appearance_page_overrides) = 'object'` CHECK and a Storage-path regex CHECK, re-seeds the `('global')` row idempotently, and ends with `NOTIFY pgrst`. Additive ALTER only: no table, index, policy, grant or row is created, and the existing RLS/SELECT-only boundary is unchanged | **§31.3, part 15 of 18** (§6 documents the columns; `IMPLEMENTATION_REPORT.md` documents the feature) |
| 16 | `20261112000000_add_panel_settings_outbound_bandwidth.sql` | The outbound bandwidth governor's ONE `panel_settings` column: `outbound_bandwidth_state jsonb NOT NULL DEFAULT '{}'`, constrained to a JSON object, holding the persisted UTC daily/monthly periods and reserved byte aggregates (`{version, daily:{period,bytes}, monthly:{period,bytes}}`). Read/written only by `outbound_bandwidth_service` through `panel_settings_repository`. Additive ALTER only: no table, index, policy, grant or row is created; re-seeds `('global')` and ends with `NOTIFY pgrst` | **§31.3, part 16 of 18** (§6 documents the column; `ROADMAP.md` documents the read-only Settings view) |

**The other 22 migrations — the history the reconciliation snapshot already
absorbs.** (The table below lists 21 of them; the twenty-second,
`20260927020000_add_waiting_answer_status.sql`, is classified in the §31 intro
above: it only widens the `ai_task_occurrences` status CHECK that part 1
already re-adds in its final form. It is not embedded as its own part because
its executable SQL adds nothing to the final state.) The snapshot of part 1 was
audited against this entire history: its
`CREATE TABLE IF NOT EXISTS` blocks declare exactly the FINAL shape every
historical migration converges to, its per-table `ADD COLUMN IF NOT EXISTS`
blocks re-assert those shapes on legacy tables, and its data-guarded
constraint blocks establish the final constraints. Each row states the
migration's effective change and where the final form lives in part 1:

| Historical migration | Effective change | Where the final form lives in part 1 |
|---|---|---|
| `20260712234229_lifeos_schema.sql` (superseded by the next file) | First `saved_items`/`bio_state`/`bot_logs` shape (serial PKs, anon WRITE policies) | Superseded — the next file is the authoritative creation; part 1's table blocks carry the final columns, its `DROP POLICY`/`CREATE POLICY` block removes every anon write policy |
| `20260714111706_create_lifeos_tables.sql` | Authoritative core tables: bigserial PKs, `bot_logs.level` DEFAULT, RLS + SELECT-only | part 1, sections 1–3 (`saved_items`, `bio_state`, `bot_logs`) |
| `20260718143752_…save_ux_redesign.sql.sql` | `saved_items.file_name`, `saved_items.short_code` (+ partial unique index), five trigram GIN indexes | part 1, section 1: both columns re-asserted, `idx_saved_items_short_code` re-created with its duplicate guard, all five trigram indexes |
| `20260726143924_create_panel_settings_table.sql` | `panel_settings` (3 columns) | part 1, section 5: all three re-asserted, then extended |
| `20260729213959_…create_bot_settings_table.sql` | `bot_settings` key/value/value_type + the four legacy seeds | part 1, section 6: the table plus all five seeds (`panel_auto_close_seconds`, `max_deep_save_mb`, `delete_batch_size`, `log_cleanup_days`, `auto_close_enabled`) with targetless `ON CONFLICT DO NOTHING` |
| `20260730210551_…add_update_stale_seconds.sql` | `panel_settings.update_stale_seconds integer NOT NULL DEFAULT 300` | part 1, section 5 (`ADD COLUMN IF NOT EXISTS update_stale_seconds`) |
| `20260801215007_create_username_state_table.sql` | `username_state` + `username_state_owner_id_key` UNIQUE | part 1, section 2b: columns re-asserted; the UNIQUE lands via the identity-constraint block (§30.4) |
| `20260804145402_create_ai_tables.sql` | `ai_sessions`, `ai_messages`, `ai_memories`, `ai_tool_history` (+ status/role/tier/category CHECKs, indexes) | part 1, sections 8–11: tables, columns, CHECKs and indexes in final form |
| `20260805075707_…create_ai_config_table.sql.sql` | `ai_config` base columns + `ai_config_owner_id_key` UNIQUE | part 1, section 7: columns re-asserted; the UNIQUE lands via the identity-constraint block |
| `20260822090000_create_ghost_chats_table.sql` | `ghost_chats` + index + SELECT policy (embedded verbatim in part 1 — it is one of the snapshot's own sections) | part 1, section 14 |
| `20260823120000_add_dashboard_font_and_ghost_seen_settings.sql` | `dashboard_font` (+ CHECK), `ghost_seen_retention_days` (+ CHECK) — the days column is REPLACED by the next file, so only `dashboard_font` and its CHECK survive in the final schema | part 1, section 5: `dashboard_font` column + `panel_settings_dashboard_font_check`; `ghost_seen_retention_days` and its `panel_settings_ghost_seen_retention_check` are deliberately absent (obsolete final state) |
| `20260823130000_ghost_seen_retention_duration.sql` | Replaces `ghost_seen_retention_days` with `ghost_seen_retention_seconds bigint NOT NULL DEFAULT 2592000` (+ range CHECK allowing 0) | part 1, section 5: `ghost_seen_retention_seconds` column + `panel_settings_ghost_seen_retention_seconds_check`; the days column is NOT recreated — migration semantics, applied |
| `20260827000001_add_missing_panel_settings_columns.sql` | The ten missing typed `panel_settings` columns + range CHECKs + the `panel_settings('global')` seed | part 1, section 5: all ten columns re-asserted, all six range CHECKs data-guarded, the seed present |
| `20260827000002_add_ai_config_trigger_columns.sql` | `ai_config.trigger_en`, `ai_config.trigger_fa` | part 1, section 7 (`ADD COLUMN IF NOT EXISTS` for both) |
| `20260827000003_create_ai_usage_table.sql` | `ai_usage` table + 2 indexes + SELECT policy | part 1, section 12 (columns, indexes, policy in final form) |
| `20260827000004_create_ai_provider_stats_table.sql` | `ai_provider_stats` with composite PK | part 1, section 13 (embedded verbatim — same statement text) |
| `20260829000001_create_ai_tasks.sql` | `ai_tasks` + `ai_task_occurrences` (all size/count/state CHECKs, indexes, `ON DELETE RESTRICT` FK) | part 1, sections 16–17: tables, columns, CHECKs, indexes, FK — all in final form |
| `20260904000001_add_event_schedule_type.sql` | `ai_tasks_schedule_type_check` gains `'event'` | part 1, section 16: the guarded schedule_type block already re-adds the enum WITH `'event'` (the check requires `'event'` in the constraint definition) |
| `20260912000001_add_ai_task_occurrences_preparation_metadata.sql` | `preparation_metadata` column + its object/size CHECKs on a table that predated the column | part 1, section 17: column re-asserted in CREATE and `ADD COLUMN`, both CHECKs data-guarded |
| `20260913000000_add_ai_config_show_question.sql` | `ai_config.show_question boolean NOT NULL DEFAULT false` | part 1, section 7 (`ADD COLUMN IF NOT EXISTS show_question`) |
| `20260917000001_add_ai_config_stt_settings.sql` | `ai_config.stt_model`, `stt_language`, `stt_passes` (+ `ai_config_stt_passes_range`) | part 1, section 7: all three columns + the data-guarded CHECK |

**Post-reconciliation additive migrations (repository files, NOT embedded in
the one-paste block).** Five migrations are deliberately outside parts 1–18:
`20261112160000_add_panel_settings_intelligent_reaction_probability.sql`
(one `panel_settings` column), the Evidence foundation
`20261117123943_create_evidence_foundation.sql` (single-source evidence
tables), its separately applied hardening file
`20261117124032_harden_evidence_privileges.sql` (service-role-only grants and
policies), `20261209000000_add_task_model_routing.sql` (the task-level route,
§15) and `20261210100017_add_occurrence_model_routing.sql` (the immutable
occurrence snapshot, §16.2). A fresh manual setup that pastes only §31.3 must
run these files afterwards. The occurrence file matches the verified live
migration version `20261210100017`; its SQL is idempotent. The task column is
live, but its exact remote migration version is not recorded in this
repository's history — the repository file is a forward-only reconciliation,
not a claim about that missing version. No historical migration was rewritten
and no remote history row was invented or edited.

Nothing in the final script is an obsolete intermediate state: where one
historical migration was later corrected (`ghost_seen_retention_days` →
`ghost_seen_retention_seconds`; the five-type → six-type `schedule_type`
enums), the script carries only the FINAL corrected form, and applying the
script is equivalent to applying the whole history in order. `ai_preferences`
and `ai_messages.tool_calls` remain deliberately non-canonical (§30.2) — no
migration creates them.

### 31.1.1 Reconciliation note — what changed while reconciling §31

1. **What is embedded, and when each part arrived.** The complete canonical
   reconciliation SQL (part 1), the two Vault migrations (parts 2–3), the two
   Save V2 migrations (parts 4–5), the TTS settings migration (part 6) and the
   Todo schedule-type migration (part 7) — all embedded statement-for-statement;
   part 8 (`20260927000001_add_todo_steps.sql`) was added by the multi-step
   phase, part 9 (`20260928000001_create_emoji_reaction_tables.sql`) by the
   Emoji & Reaction persistence phase, part 10
   (`20260929000001_create_private_message_tables.sql`) by the Private Message
   phase, part 11
   (`20261016000001_add_private_message_counter_reset.sql`) by the Private
   Message counter-reset phase, part 12
   (`20261017000001_create_anti_edit_delete_tables.sql`) by the Anti-Edit /
   Anti-Delete phase, part 13
   (`20261020144423_harden_private_message_table_access.sql`) by the Private
   Message access-hardening phase and part 14
   (`20261020160000_add_panel_settings_auto_reaction_settings.sql`) by the
   persistence-audit phase — the two Auto-Reaction settings columns no earlier
   migration created — and part 15
   (`20261109000000_add_panel_settings_appearance.sql`) by the Appearance
   audit — the five Appearance columns no earlier migration created; all are
   embedded the same way.
2. **What was missing, and when.** At the end of the Part 1 phase nothing was
   missing from the *block* relative to the migrations that existed then:
   parts 1–7 covered them. The gap opened afterwards, on two fronts. The
   previous §31 **prose** lacked the audit trail — the earlier §31.1 listed
   only the seven embedded migrations and was silent on the other 21 files
   that then existed in `supabase/migrations/`, leaving the reader unable to
   verify that a fresh database would end up equal to "all migrations
   applied". And a later audit of the files added by the subsequent phases
   found the one migration still missing from BOTH the block and those lists —
   `20261016000001_add_private_message_counter_reset.sql`: its three columns
   and its CHECK were absent from the block, so a fresh database built from
   §31.3 alone could not store any Private Message setting (the configuration
   write names those columns). Those two findings are what the fix addressed:
   the migration was subsequently incorporated verbatim as part 11, directly
   after part 10 (item 10 below), so no file is missing from the block any more.
3. **What was incomplete.** The per-historical-migration classification above
   (which migration's change lives where inside part 1) did not exist; it is
   now recorded.
4. **What conflicted.** Nothing executable conflicts. The one superseded pair
   (`ghost_seen_retention_days` → `ghost_seen_retention_seconds`, and the
   five-type → six-type schedule enums) is resolved inside part 1 by design:
   the script carries the final constraint, never the obsolete one, which is
   exactly the migration-equivalence requirement.
5. **What was added.** The §31.1 matrix row set above (22 historical
   classifications + the thirteen embedded parts) and this note. The SQL added
   after the reconciliation audit is additive only: part 8 — the `todo_steps`
   table of the multi-step phase —, part 9 — the five Emoji & Reaction
   persistence tables of the Emoji & Reaction feature (§32) —, part 10 — the
   two Private Message Management tables (§33) —, part 11 — that feature's
   counter-reset columns and CHECK —, part 12 — the two Anti-Edit /
   Anti-Delete tables (§34) —, part 13 — the Private Message access hardening
   (§33.4) — and part 14 — the two Auto-Reaction `panel_settings` columns (§6)
   — and part 15 — the five Appearance columns (§6) —, part 16 — the
   outbound-bandwidth accounting column (§6) — and part 17 — the Intelligent
   Reaction column (§6) — all embedded verbatim from their migration files.
6. **What was corrected.** Documentation: the §31 intro, §31.1 and §22 state
   the current count (46 migration files: 44 schema migrations plus the two separately tracked post-setup privilege-hardening migrations; 18 embedded parts; 16 canonical
   tables + `todo_steps` + the five Emoji & Reaction tables + the two Private
   Message tables + the two Anti-Edit / Anti-Delete tables), plus the
   counter-reset columns those two Private Message tables gain in part 11, the
   two Auto-Reaction columns part 14 adds, the five Appearance columns part 15
   adds, the one outbound-bandwidth JSONB column part 16 adds, and the
   reconciliation claim explicitly.
7. **Todo-specific database changes.** Part 7 of §31.3 carries
   `20260926000001_add_todo_schedule_type.sql` in full:
   `ai_tasks_schedule_type_check` re-added with `'todo'` in the enum, and
   `ai_tasks_actions_count` re-added as the CONDITIONAL check
   (`schedule_type = 'todo'` → 0–5 actions; otherwise 1–5). Part 8 carries
   `20260927000001_add_todo_steps.sql`: the `todo_steps` table — the ordered,
   owner-scoped, CAS-guarded steps of ONE todo, `ON DELETE CASCADE` so a step
   can never be orphaned. The final schema therefore accepts the unscheduled,
   zero-action Todo row AND its ordered steps while every scheduled task keeps
   the original guarantees. The row shape and the step table are documented in
   §15; no `parent_task_id`, no dependency/workflow/reminder object exists
   anywhere in the script, and a step is never an `ai_tasks` row.
8. **One script.** §31.3 is ONE fenced SQL block (banner
   `ONE COMPLETE SUPABASE SETUP SCRIPT`), self-contained for a fresh
   database: extensions, all 16 canonical tables + `api_credentials`, every
   column re-asserted, seeds, constraints, indexes, functions, RLS and
   policies, grants, the Todo constraints, the Emoji & Reaction tables, the
   Private Message tables with their counter-reset columns and the final drift
   report. There
   is no second block to combine, no shell step and no placeholder.
9. **Emoji & Reaction persistence (part 9).** Part 9 carries
   `20260928000001_create_emoji_reaction_tables.sql`: the five tables the
   Emoji & Reaction feature persists through (`emoji_library`,
   `emoji_categories`, `emoji_mappings`, `emoji_state`,
   `emoji_chat_overrides`), in their final shape — including the Phase 5
   `emoji_categories.is_custom` / `source_category_ids` columns, re-asserted
   with `ADD COLUMN IF NOT EXISTS` so a manually created Phase-2-shaped table
   still converges. The owner-approved decisions of that feature (Active
   Category scope **global-only**, send-first reconstruction, the existing
   bridge bot, custom-emoji entities through the bridge, dedicated mapping
   storage, snapshot-on-compose, structural loop prevention, the reply-mode
   reaction UX) are recorded in §32 and `ROADMAP.md` §34; the per-chat override
   table is created because the code still reads and writes it, and is
   documented as implemented-but-not-approved rather than silently removed.
10. **Private Message automatic counter reset (part 11).** Part 11 carries
   `20261016000001_add_private_message_counter_reset.sql`: the three columns
   and one CHECK the current code already writes
   (`private_message_config.ai_counter_reset_enabled`,
   `private_message_config.ai_counter_reset_seconds`,
   `private_message_senders.window_started_at`,
   `private_message_config_reset_interval_range`). It is an ALTER-only part and
   it sits directly after part 10 because it alters the two tables part 10
   creates; the two Private Message parts are therefore the ONE place the
   feature's final shape lives, and §33 records both. Before this part existed
   the block created a `private_message_config` without those columns, so the
   configuration write of the current code was rejected by a database built
   from this document alone — the defect this reconciliation fixes.
11. **Private Message access hardening (part 13).** Part 13 carries
   `20261020144423_harden_private_message_table_access.sql`: the two Private
   Message tables were created with the generic read-only dashboard boundary
   (`GRANT SELECT … TO anon, authenticated` plus a `USING (true)` SELECT policy
   on each), which let any holder of the project's anon key read the owner's
   allow-list, exception list, schedule, fixed response text and every
   per-person counter. Part 13 revokes every privilege from
   `PUBLIC`/`anon`/`authenticated` (table-level and column-level), drops the
   permissive policies by name and grants exactly SELECT/INSERT/UPDATE/DELETE to
   `service_role`, creating no policy at all — the same restrictive posture the
   Anti-Edit / Anti-Delete tables already carry (§34.7). It is placed LAST,
   after part 12, because it must follow the part that creates the two tables
   and the policies it removes; it is additive in the sense that matters here
   (no table, column, index, row or stored value changes), and it is the ONE
   part of this block whose purpose is to REDUCE access rather than add schema.
| 17 | `20261112140000_add_panel_settings_intelligent_reaction.sql` | The Intelligent Reaction setting's ONE `panel_settings` column (§6): `intelligent_reaction_enabled boolean NOT NULL DEFAULT false` — the independent, OFF-by-default switch for the AI-driven per-message reaction mode (`intelligent_reaction_service`). Added WITHOUT a default first so an existing column keeps its value, then the final default is bound, only `NULL`s are backfilled, and the `NOT NULL` binding is applied. Deliberately separate from the fixed Auto-Reaction columns of part 14 (the two modes are mutually exclusive). Plus `NOTIFY pgrst` and one column verification query. Additive ALTER only: no table, index, constraint, policy, grant or row is created | **§31.3, part 17 of 18** (§6 documents the column) |
| 18 | `20261114180758_create_history_schedules.sql` | The ONE cumulative Scheduled History state table (§16.1): `task_id` → `ai_tasks(id)` `ON DELETE CASCADE`, `owner_id` + `peer_id` with `UNIQUE (owner_id, peer_id)`, immutable `baseline_cursor`, monotonic `scanned_cursor` / `summarized_cursor` with `baseline <= summarized <= cursor`, a 32 KiB UTF-8-bounded `summary`, `revision` + CAS `version`, bounded error metadata, lifecycle status CHECK (including legacy `deleted` for explicit repair), one task-id index, and a service-role-only RLS posture (zero policies; all client privileges revoked; four DML verbs granted to `service_role`). No owner FK exists because the repository has no owner table. Additive: no existing table, column, index, policy, grant or row is touched | **§31.3, part 18 of 18** (§16.1 documents it) |

### 31.2 The order, and why it is this order (source-proven)

1. **The reconciliation snapshot runs first (part 1 of 18).** It is the only thing
   that creates `saved_items`, `ai_config`, `panel_settings`, `bot_settings`, the
   AI tables and the two task tables, and it is where every canonical column, the
   four `ai_config` columns and the drifted `panel_settings`/`bot_settings`
   columns are re-established (§30.2, §30.4). Everything after it either writes
   into those tables (parts 4–6) or is independent of them (parts 2–3).
2. **Vault PART 1 before Vault PART 2 (parts 2–3).** PART 2 adds five functions
   that read `public.api_credentials` and the PART 1 resolution boundary; it
   creates no table of its own. Applied in the wrong order, PART 2 leaves five
   `SECURITY DEFINER` functions whose bodies reference a table that does not exist
   yet, and the credential surface exists without its resolution boundary.
3. **`display_name` before the search indexes (part 4 before part 5) — the one
   dependency the requested order omitted.** `20260922000001` executes
   `CREATE INDEX … ON saved_items USING gin (display_name gin_trgm_ops)`, and
   `display_name` is created by `20260921000001`, **not** by the reconciliation
   snapshot: §30.4 records explicitly that the snapshot predates the column and
   that `saved_items.display_name` is added afterwards by that additive migration.
   On a database that has the snapshot but not the display-name migration, the
   index statement fails with `ERROR: 42703: column "display_name" does not
   exist`. The display-name migration is therefore placed immediately before the
   index migration, and **nothing else in the requested order moves**.
4. **The vault objects and the Save V2 objects are independent of each other.**
   The vault migrations never reference `saved_items`, and the Save V2 migrations
   never reference `api_credentials`, `vault.*` or either RPC — §29.19 and §30.7.5
   record both boundaries. Their relative order only has to satisfy rule 2 (inside
   the vault pair) and rule 3 (inside the Save V2 pair); the block keeps the
   requested order so the sequence stays deterministic.
5. **Every statement is idempotent.** Re-running any part — or the whole block —
   is a no-op rather than an error, and the two Save V2 migrations are each safe
   on any database that already has `saved_items`. Nothing in the block rewrites a
   row, a column or an existing value (the reconciliation's only `UPDATE`s are
   deterministic backfills of a column that was just added or was `NULL`), and
   nothing in it creates a Vault secret.

6. **The TTS settings migration follows the Save V2 pair (part 6).** It is purely
   additive: three nullable `ai_config` columns, no default binding, no backfill,
   no constraint and no index. It depends only on `ai_config` existing (part 1)
   and is independent of the Vault and Save V2 objects, so any position after
   part 1 is valid; it was appended after the recorded five files so their order
   stayed unchanged.

7. **The Todo schedule type runs last (part 7).** It widens exactly two existing
   `ai_tasks` constraints — the `schedule_type` enum gains `'todo'`, and
   `ai_tasks_actions_count` becomes conditional so only a `'todo'` row may store
   no action — and touches nothing else. It depends only on `ai_tasks` existing
   (part 1; the two constraints themselves come from the reconciliation) and is
   independent of the Vault, Save V2 and TTS objects, so any position after part
   1 is valid; it is appended LAST so the recorded order of the pre-existing six
   files is unchanged. It is a LATER schema change carried by its own additive
   migration — the same rule the TTS part followed. The application works
   without it for every scheduled task (only a basic Todo row needs the widened
   enum), and reports the affected operation honestly instead of pretending it
   was persisted.

8. **The Todo steps table runs last (part 8).** It is the one new object of the
   multi-step phase: `CREATE TABLE IF NOT EXISTS todo_steps` with
   `task_id bigint NOT NULL REFERENCES ai_tasks(id) ON DELETE CASCADE`. It
   depends on exactly two things: `ai_tasks` existing (part 1) and the
   schedule-type enum of part 7 being in place so the parent rows the table's
   comments describe are legal. It touches no existing table, column, index,
   policy or grant, so any position after part 7 is valid; it is appended last,
   newest last, like every LATER schema change before it (§30.11). Without it
   the application keeps every Part 1 Todo behaviour and reports step
   operations as not-durable instead of pretending they persisted.

9. **The Emoji & Reaction tables run next-to-last (part 9).** They are an
   additive change: five `CREATE TABLE IF NOT EXISTS` statements (plus the
   Phase 5 column re-assertions, three indexes, RLS, SELECT-only policies and
   comments). They depend on nothing in the earlier parts — no canonical table
   is referenced, and no foreign key is created (the emoji references are
   application-level, and the code fails closed on a dangling reference) — so
   any position after part 1 is valid; they are appended immediately before the
   newest part, newest last, like every LATER schema change before them
   (§30.11). Without part 9 the Emoji & Reaction feature still starts and runs
   on the in-memory fallback (its durable reads/writes report the failure
   honestly); nothing else in the database is affected.

10. **The Private Message Management tables follow (part 10).** They are an
    additive change: two `CREATE TABLE IF NOT EXISTS` statements (plus one
    index, RLS, SELECT-only policies, comments and verification queries). They
    reference no canonical table and create no foreign key (the sender reference
    is application-level), the `private_message_senders.sender_id` constraint
    only requires a positive id, and every column carries a default so the
    tables are usable the moment they exist — so any position after part 1 is
    valid; they are appended after part 9, newest last (§30.11). Without part 10
    the feature is INERT: the configuration read degrades to "no row", which the
    service treats as disabled, so nothing is deleted, no response is sent and
    no counter is consumed — and the panel reports the refused write honestly
    instead of pretending a setting was saved.

11. **The Private Message counter reset follows its own tables (part 11), the
    Anti-Edit / Anti-Delete tables follow it (part 12), and the Private Message
    access hardening closes the block (part 13).** Part 11 is
    ALTER-only and depends on BOTH tables part 10 creates: a database without
    them fails the `ALTER TABLE private_message_config` / `ALTER TABLE
    private_message_senders` statements, so it can never be moved earlier. It
    creates no table, so parts 11 and 12 do not depend on each other; the block
    keeps the repository's migration order (`20260929…` → `20261016…` →
    `20261017…`), which keeps the two Private Message parts adjacent. Part 12 is
    two `CREATE TABLE IF NOT EXISTS` statements, one index, a service-role-only
    posture and verification queries, and it is an exception to "every column
    carries a default" above in the same way part 10 is: it needs nothing from
    an earlier part but `public` itself.

12. **The Private Message access hardening runs last (part 13), because it
    removes what part 10 created.** It addresses both tables part 10 creates
    (`ALTER TABLE … ENABLE ROW LEVEL SECURITY`, the eight `DROP POLICY`
    statements, the two table-level `REVOKE`s, the column-level `REVOKE` block
    and the two `GRANT`s to `service_role`), so it can never be moved before
    part 10: on a database without those tables the first statement fails with
    "relation does not exist" and nothing is changed. It does not depend on
    part 11 or part 12 — it touches no column either of them adds — and it is
    appended last so the recorded order of every earlier part stays
    byte-identical. Running it twice is a no-op; running it on a database that
    still carries the permissive policies leaves the restrictive posture, which
    is exactly the convergence the repository wants.

13. **The Auto-Reaction columns (part 14).** Two `ALTER TABLE
    panel_settings` column additions with their defaults, a `NULL`-only backfill
    and the `NOT NULL` binding; they depend only on `panel_settings` existing
    (part 1) and touch no other table, so any position after part 1 is valid.
    They were appended after part 13 (§30.11), and they are the ONE part that
    exists because an application-required column pair had no migration at all
    — the reason the block was previously unable to persist the Auto-Reaction
    setting. Running it twice is a no-op, and it can never enable a reaction:
    the default is FALSE and the emoji default is the empty string.

14. **The Intelligent Reaction column (part 17).** One
    `ALTER TABLE panel_settings` column addition with its default, a `NULL`-only
    backfill and the `NOT NULL` binding; it depends only on `panel_settings`
    existing (part 1) and touches no other table. It is the independent,
    OFF-by-default switch for the AI-driven reaction mode, deliberately separate
    from the fixed Auto-Reaction columns of part 14 (the two modes are mutually
    exclusive), and it can never enable itself: the default is FALSE. Running it
    twice is a no-op.

15. **The Scheduled History state table closes the block (part 18).** One
    `CREATE TABLE IF NOT EXISTS history_schedules` with its owner+peer
    uniqueness, cascading task FK, bounded summary and cursor CHECKs; RLS is
    service-role-only (zero policies, client privileges revoked, four DML verbs
    granted to `service_role`). It depends only on `ai_tasks` existing (part 1)
    and is independent of every other part, so any position after part 1 is
    valid; it is appended last, newest last (§30.11). Without it, every durable
    Phase 3B History operation fails closed (`HistoryStorageUnavailable`); the
    schedule repository never reports a schedule as durably persisted and never
    substitutes process memory.

> **The order is repository-proven, recorded honestly.** The requested set named
> four files, with the canonical reconciliation first and the Save V2 search
> indexes last. The source proves that the search-index migration depends on a
> fifth file — `20260921000001_add_saved_items_display_name.sql` — which was not in
> the set, and that applying the index without the column fails. The single block
> therefore contains seven migrations, with the display-name migration placed
> immediately before the index migration and every other position unchanged. This
> is the repository-proven order; it is the only change this audit made to the
> requested sequence. The sixth file is a LATER schema change carried by its own
> additive migration — exactly what this document's own rule requires (§30.11) — so
> it is appended last rather than folded into the snapshot. The seventh file
> (`20260926000001_add_todo_schedule_type.sql`, the basic Todo row), the eighth
> file (`20260927000001_add_todo_steps.sql`, the ordered steps of one todo), the
> ninth file (`20260928000001_create_emoji_reaction_tables.sql`, the five
> Emoji & Reaction tables), the tenth file
> (`20260929000001_create_private_message_tables.sql`, the two Private Message
> tables), the eleventh file
> (`20261016000001_add_private_message_counter_reset.sql`, that feature's three
> counter-reset columns and its CHECK), the twelfth file
> (`20261017000001_create_anti_edit_delete_tables.sql`, the two Anti-Edit /
> Anti-Delete tables) and the thirteenth file
> (`20261020144423_harden_private_message_table_access.sql`, that feature's
> service-role-only access posture) and the fourteenth file
> (`20261020160000_add_panel_settings_auto_reaction_settings.sql`, the two
> Auto-Reaction settings columns) and the fifteenth file
> (`20261112000000_add_panel_settings_outbound_bandwidth.sql`, the outbound
> bandwidth governor's accounting column) are appended the same way, for the same
> reason — and the
> eleventh file additionally had to sit AFTER the tenth, because it alters the
> tables that file creates.

### 31.3 ONE COMPLETE SUPABASE SETUP SCRIPT

Copy the entire SQL block below and paste it into the Supabase SQL Editor as
`postgres`. This block contains the complete ordered setup. No other SQL block in
this document needs to be executed manually.

The block is the eighteen migrations' executable SQL concatenated in order, with a
part banner before each and the migrations' prose comments removed so the whole
artifact is pure, runnable SQL. Every statement is verbatim from its migration,
and `tests/test_database_setup_order.py` pins each one back to the file it came
from. It is idempotent and additive: no row, column or existing value is rewritten
and no Vault secret is created. On a FRESH Supabase database the block is the
complete setup: part 1 creates every canonical table in its final shape (the
shape the 22 pre-reconciliation migrations converge to — see §31.1) and parts
2–17 add the Vault, Save V2, TTS, Todo, Emoji & Reaction, Private Message
(including its counter-reset columns and its service-role-only access posture),
Anti-Edit / Anti-Delete objects, the Auto-Reaction columns, the Appearance
columns, the outbound-bandwidth accounting column and the Intelligent Reaction
column. No
placeholder, no omitted section and no comment form like "add the remaining
tables here" appears in it.

```sql
-- ============================================================================
-- LifeOS — ONE COMPLETE SUPABASE SETUP SCRIPT (DATABASE_ARCHITECTURE.md §31.3)
--
-- Copy this whole block and paste it into the Supabase SQL Editor as `postgres`.
-- It is the complete ordered setup: the canonical reconciliation snapshot first,
-- then the seventeen later additive migrations (parts 2-17).
--
-- Order (source-derived from supabase/migrations/):
--   1. 20260920000001_reconcile_canonical_schema.sql     (canonical snapshot)
--   2. 20260919000001_create_api_credential_vault.sql    (Vault PART 1)
--   3. 20260919000002_credential_vault_management.sql    (Vault PART 2)
--   4. 20260921000001_add_saved_items_display_name.sql   (Save V2 column)
--   5. 20260922000001_add_saved_items_search_indexes.sql (Save V2 indexes)
--   6. 20260923000001_add_ai_config_tts_settings.sql     (TTS settings)
--   7. 20260926000001_add_todo_schedule_type.sql         (basic Todo items)
--   8. 20260927000001_add_todo_steps.sql                 (multi-step todo steps)
--   9. 20260928000001_create_emoji_reaction_tables.sql   (Emoji & Reaction tables)
--  10. 20260929000001_create_private_message_tables.sql  (Private Message tables)
--  11. 20261016000001_add_private_message_counter_reset.sql (PM counter reset)
--  12. 20261017000001_create_anti_edit_delete_tables.sql (Anti-Edit / Anti-Delete)
--  13. 20261020144423_harden_private_message_table_access.sql (Private Message service-role-only)
--  14. 20261020160000_add_panel_settings_auto_reaction_settings.sql (Auto-Reaction columns)
--
-- Idempotent and additive: no row, column or existing value is rewritten and no
-- Vault secret is created. Every statement is verbatim from its migration; the
-- migrations' prose comments are removed so the artifact is pure executable SQL.
-- ============================================================================

-- ─── PART 1 of 18 — 20260920000001_reconcile_canonical_schema.sql (canonical snapshot) ───

BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS saved_items (
    id              bigserial    PRIMARY KEY,
    save_code       text         NOT NULL UNIQUE,
    save_type       text         NOT NULL DEFAULT 'forward',
    origin_chat_id  bigint,
    origin_msg_id   bigint,
    saved_chat_id   bigint,
    saved_msg_id    bigint,
    sender_name     text,
    sender_id       bigint,
    mime_type       text,
    file_id         text,
    file_size       bigint,
    media_type      text,
    tags            text[]       DEFAULT '{}',
    caption         text,
    file_name       text,
    short_code      text,
    owner_id        bigint       NOT NULL,
    created_at      timestamptz  DEFAULT now()
);

ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS id              bigserial;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS save_code       text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS save_type       text        NOT NULL DEFAULT 'forward';
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS origin_chat_id  bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS origin_msg_id   bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS saved_chat_id   bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS saved_msg_id    bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS sender_name     text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS sender_id       bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS mime_type       text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS file_id         text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS file_size       bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS media_type      text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS tags            text[]      DEFAULT '{}';
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS caption         text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS file_name       text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS short_code      text;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS owner_id        bigint;
ALTER TABLE saved_items ADD COLUMN IF NOT EXISTS created_at      timestamptz DEFAULT now();

UPDATE saved_items SET save_code  = 'S' || lpad(id::text, 4, '0') WHERE save_code  IS NULL;
UPDATE saved_items SET save_type  = 'forward'  WHERE save_type  IS NULL;
UPDATE saved_items SET tags       = '{}'       WHERE tags       IS NULL;
UPDATE saved_items SET created_at = now()      WHERE created_at IS NULL;
UPDATE saved_items SET owner_id   = 0          WHERE owner_id   IS NULL;

ALTER TABLE saved_items ALTER COLUMN save_type  SET DEFAULT 'forward';
ALTER TABLE saved_items ALTER COLUMN tags       SET DEFAULT '{}';
ALTER TABLE saved_items ALTER COLUMN created_at SET DEFAULT now();

ALTER TABLE saved_items ALTER COLUMN save_code SET NOT NULL;
ALTER TABLE saved_items ALTER COLUMN save_type SET NOT NULL;
ALTER TABLE saved_items ALTER COLUMN owner_id  SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_saved_items_owner          ON saved_items (owner_id);
CREATE INDEX IF NOT EXISTS idx_saved_items_save_code      ON saved_items (save_code);
CREATE INDEX IF NOT EXISTS idx_saved_items_created_at     ON saved_items (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_saved_items_owner_created  ON saved_items (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_saved_items_caption_trgm   ON saved_items USING gin (caption gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_saved_items_file_name_trgm ON saved_items USING gin (file_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_saved_items_save_code_trgm ON saved_items USING gin (save_code gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_saved_items_short_code_trgm ON saved_items USING gin (short_code gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_saved_items_mime_trgm      ON saved_items USING gin (mime_type gin_trgm_ops);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'idx_saved_items_short_code') THEN
        IF NOT EXISTS (
            SELECT 1 FROM saved_items
            WHERE short_code IS NOT NULL
            GROUP BY short_code HAVING count(*) > 1
        ) THEN
            CREATE UNIQUE INDEX idx_saved_items_short_code
                ON saved_items (short_code) WHERE short_code IS NOT NULL;
        ELSE
            RAISE WARNING 'saved_items: idx_saved_items_short_code NOT created - duplicate non-NULL short_code values exist. Resolve them and re-run this script.';
        END IF;
    END IF;
END $$;

ALTER TABLE saved_items ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_saved_items" ON saved_items;
DROP POLICY IF EXISTS "anon_update_saved_items" ON saved_items;
DROP POLICY IF EXISTS "anon_delete_saved_items" ON saved_items;
DROP POLICY IF EXISTS "anon_select_saved_items" ON saved_items;
CREATE POLICY "anon_select_saved_items" ON saved_items FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS bio_state (
    id           bigserial    PRIMARY KEY,
    owner_id     bigint       NOT NULL UNIQUE,
    template     text         NOT NULL DEFAULT '🕒 {time} | 💭 {mood}',
    mood         text         NOT NULL DEFAULT '😊',
    custom_text  text         NOT NULL DEFAULT '',
    is_active    boolean      NOT NULL DEFAULT false,
    last_bio     text         NOT NULL DEFAULT '',
    updated_at   timestamptz  DEFAULT now()
);

ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS id          bigserial;
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS owner_id    bigint      NOT NULL DEFAULT 0;
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS template    text        NOT NULL DEFAULT '🕒 {time} | 💭 {mood}';
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS mood        text        NOT NULL DEFAULT '😊';
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS custom_text text        NOT NULL DEFAULT '';
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS is_active   boolean     NOT NULL DEFAULT false;
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS last_bio    text        NOT NULL DEFAULT '';
ALTER TABLE bio_state ADD COLUMN IF NOT EXISTS updated_at  timestamptz DEFAULT now();

UPDATE bio_state SET owner_id    = 0                       WHERE owner_id    IS NULL;
UPDATE bio_state SET template    = '🕒 {time} | 💭 {mood}' WHERE template    IS NULL;
UPDATE bio_state SET mood        = '😊'                    WHERE mood        IS NULL;
UPDATE bio_state SET custom_text = ''                      WHERE custom_text IS NULL;
UPDATE bio_state SET is_active   = false                   WHERE is_active   IS NULL;
UPDATE bio_state SET last_bio    = ''                      WHERE last_bio    IS NULL;
UPDATE bio_state SET updated_at  = now()                   WHERE updated_at  IS NULL;

ALTER TABLE bio_state ALTER COLUMN template    SET DEFAULT '🕒 {time} | 💭 {mood}';
ALTER TABLE bio_state ALTER COLUMN mood        SET DEFAULT '😊';
ALTER TABLE bio_state ALTER COLUMN custom_text SET DEFAULT '';
ALTER TABLE bio_state ALTER COLUMN is_active   SET DEFAULT false;
ALTER TABLE bio_state ALTER COLUMN last_bio    SET DEFAULT '';
ALTER TABLE bio_state ALTER COLUMN updated_at  SET DEFAULT now();

ALTER TABLE bio_state ALTER COLUMN owner_id    SET NOT NULL;
ALTER TABLE bio_state ALTER COLUMN template    SET NOT NULL;
ALTER TABLE bio_state ALTER COLUMN mood        SET NOT NULL;
ALTER TABLE bio_state ALTER COLUMN custom_text SET NOT NULL;
ALTER TABLE bio_state ALTER COLUMN is_active   SET NOT NULL;
ALTER TABLE bio_state ALTER COLUMN last_bio    SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bio_state_owner ON bio_state (owner_id);

ALTER TABLE bio_state ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_bio_state" ON bio_state;
DROP POLICY IF EXISTS "anon_update_bio_state" ON bio_state;
DROP POLICY IF EXISTS "anon_delete_bio_state" ON bio_state;
DROP POLICY IF EXISTS "anon_select_bio_state" ON bio_state;
CREATE POLICY "anon_select_bio_state" ON bio_state FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS username_state (
    id           bigserial    PRIMARY KEY,
    owner_id     bigint       NOT NULL UNIQUE,
    template     text         NOT NULL DEFAULT '{time} | {mood}',
    mood         text         NOT NULL DEFAULT '😊',
    custom_text  text         NOT NULL DEFAULT '',
    is_active    boolean      NOT NULL DEFAULT false,
    last_name    text         NOT NULL DEFAULT '',
    updated_at   timestamptz  DEFAULT now()
);

ALTER TABLE username_state ADD COLUMN IF NOT EXISTS id          bigserial;
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS owner_id    bigint      NOT NULL DEFAULT 0;
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS template    text        NOT NULL DEFAULT '{time} | {mood}';
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS mood        text        NOT NULL DEFAULT '😊';
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS custom_text text        NOT NULL DEFAULT '';
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS is_active   boolean     NOT NULL DEFAULT false;
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS last_name   text        NOT NULL DEFAULT '';
ALTER TABLE username_state ADD COLUMN IF NOT EXISTS updated_at  timestamptz DEFAULT now();

UPDATE username_state SET owner_id    = 0                 WHERE owner_id    IS NULL;
UPDATE username_state SET template    = '{time} | {mood}' WHERE template    IS NULL;
UPDATE username_state SET mood        = '😊'              WHERE mood        IS NULL;
UPDATE username_state SET custom_text = ''                WHERE custom_text IS NULL;
UPDATE username_state SET is_active   = false             WHERE is_active   IS NULL;
UPDATE username_state SET last_name   = ''                WHERE last_name   IS NULL;
UPDATE username_state SET updated_at  = now()             WHERE updated_at  IS NULL;

ALTER TABLE username_state ALTER COLUMN template    SET DEFAULT '{time} | {mood}';
ALTER TABLE username_state ALTER COLUMN mood        SET DEFAULT '😊';
ALTER TABLE username_state ALTER COLUMN custom_text SET DEFAULT '';
ALTER TABLE username_state ALTER COLUMN is_active   SET DEFAULT false;
ALTER TABLE username_state ALTER COLUMN last_name   SET DEFAULT '';
ALTER TABLE username_state ALTER COLUMN updated_at  SET DEFAULT now();

ALTER TABLE username_state ALTER COLUMN owner_id    SET NOT NULL;
ALTER TABLE username_state ALTER COLUMN template    SET NOT NULL;
ALTER TABLE username_state ALTER COLUMN mood        SET NOT NULL;
ALTER TABLE username_state ALTER COLUMN custom_text SET NOT NULL;
ALTER TABLE username_state ALTER COLUMN is_active   SET NOT NULL;
ALTER TABLE username_state ALTER COLUMN last_name   SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_username_state_owner ON username_state (owner_id);

ALTER TABLE username_state ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_username_state" ON username_state;
DROP POLICY IF EXISTS "anon_update_username_state" ON username_state;
DROP POLICY IF EXISTS "anon_delete_username_state" ON username_state;
DROP POLICY IF EXISTS "anon_select_username_state" ON username_state;
CREATE POLICY "anon_select_username_state" ON username_state FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS bot_logs (
    id         bigserial    PRIMARY KEY,
    owner_id   bigint       NOT NULL,
    level      text         NOT NULL DEFAULT 'INFO',
    message    text         NOT NULL,
    context    jsonb        DEFAULT '{}',
    created_at timestamptz  DEFAULT now()
);

ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS id         bigserial;
ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS owner_id   bigint      NOT NULL DEFAULT 0;
ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS level      text        NOT NULL DEFAULT 'INFO';
ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS message    text;
ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS context    jsonb       DEFAULT '{}';
ALTER TABLE bot_logs ADD COLUMN IF NOT EXISTS created_at timestamptz DEFAULT now();

UPDATE bot_logs SET owner_id   = 0      WHERE owner_id   IS NULL;
UPDATE bot_logs SET level      = 'INFO' WHERE level      IS NULL;
UPDATE bot_logs SET message    = ''     WHERE message    IS NULL;
UPDATE bot_logs SET context    = '{}'   WHERE context    IS NULL;
UPDATE bot_logs SET created_at = now()  WHERE created_at IS NULL;

ALTER TABLE bot_logs ALTER COLUMN level      SET DEFAULT 'INFO';
ALTER TABLE bot_logs ALTER COLUMN context    SET DEFAULT '{}';
ALTER TABLE bot_logs ALTER COLUMN created_at SET DEFAULT now();

ALTER TABLE bot_logs ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE bot_logs ALTER COLUMN level    SET NOT NULL;
ALTER TABLE bot_logs ALTER COLUMN message  SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bot_logs_owner      ON bot_logs (owner_id);
CREATE INDEX IF NOT EXISTS idx_bot_logs_created_at ON bot_logs (created_at DESC);

ALTER TABLE bot_logs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_bot_logs" ON bot_logs;
DROP POLICY IF EXISTS "anon_update_bot_logs" ON bot_logs;
DROP POLICY IF EXISTS "anon_delete_bot_logs" ON bot_logs;
DROP POLICY IF EXISTS "anon_select_bot_logs" ON bot_logs;
CREATE POLICY "anon_select_bot_logs" ON bot_logs FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS panel_settings (
    key                          text        PRIMARY KEY,
    auto_close_enabled           boolean     NOT NULL DEFAULT true,
    auto_close_delay             integer     NOT NULL DEFAULT 120,
    max_deep_save_mb             integer     NOT NULL DEFAULT 50,
    delete_batch_size            integer     NOT NULL DEFAULT 100,
    log_retention_days           integer     NOT NULL DEFAULT 7,
    panel_timeout_seconds        integer     NOT NULL DEFAULT 300,
    allow_multiple_panels        boolean     NOT NULL DEFAULT false,
    reuse_existing_panel         boolean     NOT NULL DEFAULT true,
    language                     text        NOT NULL DEFAULT 'en',
    debug_callbacks              boolean     NOT NULL DEFAULT false,
    owner_only                   boolean     NOT NULL DEFAULT true,
    dashboard_font               text        NOT NULL DEFAULT 'default',
    update_stale_seconds         integer     NOT NULL DEFAULT 300,
    ghost_seen_retention_seconds bigint      NOT NULL DEFAULT 2592000,
    updated_at                   timestamptz DEFAULT now()
);

ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS key                          text;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS auto_close_enabled           boolean     NOT NULL DEFAULT true;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS auto_close_delay             integer     NOT NULL DEFAULT 120;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS max_deep_save_mb             integer     NOT NULL DEFAULT 50;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS delete_batch_size            integer     NOT NULL DEFAULT 100;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS log_retention_days           integer     NOT NULL DEFAULT 7;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS panel_timeout_seconds        integer     NOT NULL DEFAULT 300;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS allow_multiple_panels        boolean     NOT NULL DEFAULT false;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS reuse_existing_panel         boolean     NOT NULL DEFAULT true;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS language                     text        NOT NULL DEFAULT 'en';
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS debug_callbacks              boolean     NOT NULL DEFAULT false;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS owner_only                   boolean     NOT NULL DEFAULT true;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS dashboard_font               text        NOT NULL DEFAULT 'default';
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS update_stale_seconds         integer     NOT NULL DEFAULT 300;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS ghost_seen_retention_seconds bigint      NOT NULL DEFAULT 2592000;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS updated_at                   timestamptz DEFAULT now();

UPDATE panel_settings SET auto_close_enabled           = true      WHERE auto_close_enabled           IS NULL;
UPDATE panel_settings SET auto_close_delay             = 120       WHERE auto_close_delay             IS NULL;
UPDATE panel_settings SET max_deep_save_mb             = 50        WHERE max_deep_save_mb             IS NULL;
UPDATE panel_settings SET delete_batch_size            = 100       WHERE delete_batch_size            IS NULL;
UPDATE panel_settings SET log_retention_days           = 7         WHERE log_retention_days           IS NULL;
UPDATE panel_settings SET panel_timeout_seconds        = 300       WHERE panel_timeout_seconds        IS NULL;
UPDATE panel_settings SET allow_multiple_panels        = false     WHERE allow_multiple_panels        IS NULL;
UPDATE panel_settings SET reuse_existing_panel         = true      WHERE reuse_existing_panel         IS NULL;
UPDATE panel_settings SET language                     = 'en'      WHERE language                     IS NULL;
UPDATE panel_settings SET debug_callbacks              = false     WHERE debug_callbacks              IS NULL;
UPDATE panel_settings SET owner_only                   = true      WHERE owner_only                   IS NULL;
UPDATE panel_settings SET dashboard_font               = 'default' WHERE dashboard_font               IS NULL;
UPDATE panel_settings SET update_stale_seconds         = 300       WHERE update_stale_seconds         IS NULL;
UPDATE panel_settings SET ghost_seen_retention_seconds = 2592000   WHERE ghost_seen_retention_seconds IS NULL;
UPDATE panel_settings SET updated_at                   = now()     WHERE updated_at                   IS NULL;

ALTER TABLE panel_settings ALTER COLUMN auto_close_enabled           SET DEFAULT true;
ALTER TABLE panel_settings ALTER COLUMN auto_close_delay             SET DEFAULT 120;
ALTER TABLE panel_settings ALTER COLUMN max_deep_save_mb             SET DEFAULT 50;
ALTER TABLE panel_settings ALTER COLUMN delete_batch_size            SET DEFAULT 100;
ALTER TABLE panel_settings ALTER COLUMN log_retention_days           SET DEFAULT 7;
ALTER TABLE panel_settings ALTER COLUMN panel_timeout_seconds        SET DEFAULT 300;
ALTER TABLE panel_settings ALTER COLUMN allow_multiple_panels        SET DEFAULT false;
ALTER TABLE panel_settings ALTER COLUMN reuse_existing_panel         SET DEFAULT true;
ALTER TABLE panel_settings ALTER COLUMN language                     SET DEFAULT 'en';
ALTER TABLE panel_settings ALTER COLUMN debug_callbacks              SET DEFAULT false;
ALTER TABLE panel_settings ALTER COLUMN owner_only                   SET DEFAULT true;
ALTER TABLE panel_settings ALTER COLUMN dashboard_font               SET DEFAULT 'default';
ALTER TABLE panel_settings ALTER COLUMN update_stale_seconds         SET DEFAULT 300;
ALTER TABLE panel_settings ALTER COLUMN ghost_seen_retention_seconds SET DEFAULT 2592000;
ALTER TABLE panel_settings ALTER COLUMN updated_at                   SET DEFAULT now();

ALTER TABLE panel_settings ALTER COLUMN auto_close_enabled           SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN auto_close_delay             SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN max_deep_save_mb             SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN delete_batch_size            SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN log_retention_days           SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN panel_timeout_seconds        SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN allow_multiple_panels        SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN reuse_existing_panel         SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN language                     SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN debug_callbacks              SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN owner_only                   SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN dashboard_font               SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN update_stale_seconds         SET NOT NULL;
ALTER TABLE panel_settings ALTER COLUMN ghost_seen_retention_seconds SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_auto_close_delay_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE auto_close_delay IS NULL OR auto_close_delay NOT BETWEEN 5 AND 3600) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_auto_close_delay_check
                CHECK (auto_close_delay BETWEEN 5 AND 3600);
        ELSE
            RAISE WARNING 'panel_settings_auto_close_delay_check NOT added - % row(s) have auto_close_delay outside 5..3600.',
                (SELECT count(*) FROM panel_settings WHERE auto_close_delay IS NULL OR auto_close_delay NOT BETWEEN 5 AND 3600);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_max_deep_save_mb_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE max_deep_save_mb IS NULL OR max_deep_save_mb NOT BETWEEN 1 AND 500) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_max_deep_save_mb_check
                CHECK (max_deep_save_mb BETWEEN 1 AND 500);
        ELSE
            RAISE WARNING 'panel_settings_max_deep_save_mb_check NOT added - % row(s) have max_deep_save_mb outside 1..500.',
                (SELECT count(*) FROM panel_settings WHERE max_deep_save_mb IS NULL OR max_deep_save_mb NOT BETWEEN 1 AND 500);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_delete_batch_size_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE delete_batch_size IS NULL OR delete_batch_size NOT BETWEEN 1 AND 1000) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_delete_batch_size_check
                CHECK (delete_batch_size BETWEEN 1 AND 1000);
        ELSE
            RAISE WARNING 'panel_settings_delete_batch_size_check NOT added - % row(s) have delete_batch_size outside 1..1000.',
                (SELECT count(*) FROM panel_settings WHERE delete_batch_size IS NULL OR delete_batch_size NOT BETWEEN 1 AND 1000);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_log_retention_days_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE log_retention_days IS NULL OR log_retention_days NOT BETWEEN 1 AND 365) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_log_retention_days_check
                CHECK (log_retention_days BETWEEN 1 AND 365);
        ELSE
            RAISE WARNING 'panel_settings_log_retention_days_check NOT added - % row(s) have log_retention_days outside 1..365.',
                (SELECT count(*) FROM panel_settings WHERE log_retention_days IS NULL OR log_retention_days NOT BETWEEN 1 AND 365);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_panel_timeout_seconds_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE panel_timeout_seconds IS NULL OR panel_timeout_seconds NOT BETWEEN 30 AND 86400) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_panel_timeout_seconds_check
                CHECK (panel_timeout_seconds BETWEEN 30 AND 86400);
        ELSE
            RAISE WARNING 'panel_settings_panel_timeout_seconds_check NOT added - % row(s) have panel_timeout_seconds outside 30..86400.',
                (SELECT count(*) FROM panel_settings WHERE panel_timeout_seconds IS NULL OR panel_timeout_seconds NOT BETWEEN 30 AND 86400);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_language_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE language IS NULL OR length(btrim(language)) = 0) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_language_check
                CHECK (length(btrim(language)) > 0);
        ELSE
            RAISE WARNING 'panel_settings_language_check NOT added - % row(s) have a blank language.',
                (SELECT count(*) FROM panel_settings WHERE language IS NULL OR length(btrim(language)) = 0);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_dashboard_font_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE dashboard_font IS NULL OR dashboard_font NOT IN (
                'default', 'serif_bold', 'serif_italic', 'serif_bold_italic',
                'sans', 'sans_bold', 'sans_italic', 'sans_bold_italic',
                'script', 'script_bold', 'fraktur', 'fraktur_bold',
                'double_struck', 'mono', 'small_caps', 'circled',
                'circled_dark', 'fullwidth', 'parenthesized', 'underline',
                'strikethrough', 'overline', 'wavy_underline'
            )) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_dashboard_font_check
                CHECK (dashboard_font IN (
                    'default', 'serif_bold', 'serif_italic', 'serif_bold_italic',
                    'sans', 'sans_bold', 'sans_italic', 'sans_bold_italic',
                    'script', 'script_bold', 'fraktur', 'fraktur_bold',
                    'double_struck', 'mono', 'small_caps', 'circled',
                    'circled_dark', 'fullwidth', 'parenthesized', 'underline',
                    'strikethrough', 'overline', 'wavy_underline'
                ));
        ELSE
            RAISE WARNING 'panel_settings_dashboard_font_check NOT added - % row(s) have a dashboard_font outside the 23-key list.',
                (SELECT count(*) FROM panel_settings WHERE dashboard_font IS NULL OR dashboard_font NOT IN (
                    'default', 'serif_bold', 'serif_italic', 'serif_bold_italic',
                    'sans', 'sans_bold', 'sans_italic', 'sans_bold_italic',
                    'script', 'script_bold', 'fraktur', 'fraktur_bold',
                    'double_struck', 'mono', 'small_caps', 'circled',
                    'circled_dark', 'fullwidth', 'parenthesized', 'underline',
                    'strikethrough', 'overline', 'wavy_underline'
                ));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'panel_settings_ghost_seen_retention_seconds_check') THEN
        IF NOT EXISTS (SELECT 1 FROM panel_settings WHERE ghost_seen_retention_seconds IS NULL
                       OR NOT (ghost_seen_retention_seconds = 0
                               OR ghost_seen_retention_seconds BETWEEN 300 AND 31536000)) THEN
            ALTER TABLE panel_settings ADD CONSTRAINT panel_settings_ghost_seen_retention_seconds_check
                CHECK (ghost_seen_retention_seconds = 0
                       OR ghost_seen_retention_seconds BETWEEN 300 AND 31536000);
        ELSE
            RAISE WARNING 'panel_settings_ghost_seen_retention_seconds_check NOT added - % row(s) have an out-of-range retention window.',
                (SELECT count(*) FROM panel_settings WHERE ghost_seen_retention_seconds IS NULL
                   OR NOT (ghost_seen_retention_seconds = 0
                           OR ghost_seen_retention_seconds BETWEEN 300 AND 31536000));
        END IF;
    END IF;
END $$;

INSERT INTO panel_settings (key) VALUES ('global')
ON CONFLICT DO NOTHING;

ALTER TABLE panel_settings ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_panel_settings" ON panel_settings;
DROP POLICY IF EXISTS "anon_update_panel_settings" ON panel_settings;
DROP POLICY IF EXISTS "anon_delete_panel_settings" ON panel_settings;
DROP POLICY IF EXISTS "anon_select_panel_settings" ON panel_settings;
CREATE POLICY "anon_select_panel_settings" ON panel_settings FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS bot_settings (
    key         text        PRIMARY KEY,
    value       text        NOT NULL,
    value_type  text        NOT NULL DEFAULT 'str',
    updated_at  timestamptz DEFAULT now()
);

ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS key        text;
ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS value      text;
ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS value_type text        NOT NULL DEFAULT 'str';
ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS updated_at timestamptz DEFAULT now();

UPDATE bot_settings SET value      = ''    WHERE value      IS NULL;
UPDATE bot_settings SET value_type = 'str' WHERE value_type IS NULL;
UPDATE bot_settings SET updated_at = now() WHERE updated_at IS NULL;

ALTER TABLE bot_settings ALTER COLUMN value_type SET DEFAULT 'str';
ALTER TABLE bot_settings ALTER COLUMN updated_at SET DEFAULT now();

ALTER TABLE bot_settings ALTER COLUMN value      SET NOT NULL;
ALTER TABLE bot_settings ALTER COLUMN value_type SET NOT NULL;

INSERT INTO bot_settings (key, value, value_type) VALUES
    ('auto_close_enabled', 'true', 'bool'),
    ('panel_auto_close_seconds', '120', 'int'),
    ('max_deep_save_mb', '50', 'int'),
    ('delete_batch_size', '100', 'int'),
    ('log_cleanup_days', '7', 'int')
ON CONFLICT DO NOTHING;

ALTER TABLE bot_settings ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_bot_settings" ON bot_settings;
DROP POLICY IF EXISTS "anon_update_bot_settings" ON bot_settings;
DROP POLICY IF EXISTS "anon_delete_bot_settings" ON bot_settings;
DROP POLICY IF EXISTS "anon_select_bot_settings" ON bot_settings;
CREATE POLICY "anon_select_bot_settings" ON bot_settings FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_config (
    id              bigserial    PRIMARY KEY,
    owner_id        bigint       NOT NULL UNIQUE,
    provider        text         DEFAULT '',
    model           text         DEFAULT '',
    temperature     real         DEFAULT 1.0,
    max_tokens      integer      DEFAULT 4096,
    system_prompt   text         DEFAULT '',
    history_budget  integer      DEFAULT 4000,
    is_configured   boolean      DEFAULT false,
    trigger_en      text         DEFAULT NULL,
    trigger_fa      text         DEFAULT NULL,
    show_question   boolean      NOT NULL DEFAULT false,
    stt_model       text         DEFAULT NULL,
    stt_language    text         DEFAULT NULL,
    stt_passes      integer      NOT NULL DEFAULT 1,
    last_request_at timestamptz,
    last_latency_ms real         DEFAULT 0,
    created_at      timestamptz  DEFAULT now(),
    updated_at      timestamptz  DEFAULT now()
);

ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS id              bigserial;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS owner_id        bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS provider        text        DEFAULT '';
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS model           text        DEFAULT '';
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS temperature     real        DEFAULT 1.0;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS max_tokens      integer     DEFAULT 4096;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS system_prompt   text        DEFAULT '';
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS history_budget  integer     DEFAULT 4000;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS is_configured   boolean     DEFAULT false;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS trigger_en      text        DEFAULT NULL;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS trigger_fa      text        DEFAULT NULL;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS show_question   boolean     NOT NULL DEFAULT false;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS stt_model       text        DEFAULT NULL;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS stt_language    text        DEFAULT NULL;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS stt_passes      integer     NOT NULL DEFAULT 1;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS last_request_at timestamptz;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS last_latency_ms real        DEFAULT 0;
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS created_at      timestamptz DEFAULT now();
ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS updated_at      timestamptz DEFAULT now();

UPDATE ai_config SET owner_id        = 0     WHERE owner_id        IS NULL;
UPDATE ai_config SET provider        = ''    WHERE provider        IS NULL;
UPDATE ai_config SET model           = ''    WHERE model           IS NULL;
UPDATE ai_config SET temperature     = 1.0   WHERE temperature     IS NULL;
UPDATE ai_config SET max_tokens      = 4096  WHERE max_tokens      IS NULL;
UPDATE ai_config SET system_prompt   = ''    WHERE system_prompt   IS NULL;
UPDATE ai_config SET history_budget  = 4000  WHERE history_budget  IS NULL;
UPDATE ai_config SET is_configured   = false WHERE is_configured   IS NULL;
UPDATE ai_config SET show_question   = false WHERE show_question   IS NULL;
UPDATE ai_config SET stt_passes      = 1     WHERE stt_passes      IS NULL;
UPDATE ai_config SET last_latency_ms = 0     WHERE last_latency_ms IS NULL;
UPDATE ai_config SET created_at      = now() WHERE created_at      IS NULL;
UPDATE ai_config SET updated_at      = now() WHERE updated_at      IS NULL;

ALTER TABLE ai_config ALTER COLUMN provider        SET DEFAULT '';
ALTER TABLE ai_config ALTER COLUMN model           SET DEFAULT '';
ALTER TABLE ai_config ALTER COLUMN temperature     SET DEFAULT 1.0;
ALTER TABLE ai_config ALTER COLUMN max_tokens      SET DEFAULT 4096;
ALTER TABLE ai_config ALTER COLUMN system_prompt   SET DEFAULT '';
ALTER TABLE ai_config ALTER COLUMN history_budget  SET DEFAULT 4000;
ALTER TABLE ai_config ALTER COLUMN is_configured   SET DEFAULT false;
ALTER TABLE ai_config ALTER COLUMN show_question   SET DEFAULT false;
ALTER TABLE ai_config ALTER COLUMN stt_passes      SET DEFAULT 1;
ALTER TABLE ai_config ALTER COLUMN last_latency_ms SET DEFAULT 0;
ALTER TABLE ai_config ALTER COLUMN created_at      SET DEFAULT now();
ALTER TABLE ai_config ALTER COLUMN updated_at      SET DEFAULT now();

ALTER TABLE ai_config ALTER COLUMN owner_id      SET NOT NULL;
ALTER TABLE ai_config ALTER COLUMN show_question SET NOT NULL;
ALTER TABLE ai_config ALTER COLUMN stt_passes    SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_config_stt_passes_range') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_config WHERE stt_passes IS NULL OR stt_passes NOT BETWEEN 1 AND 3) THEN
            ALTER TABLE ai_config ADD CONSTRAINT ai_config_stt_passes_range
                CHECK (stt_passes BETWEEN 1 AND 3);
        ELSE
            RAISE WARNING 'ai_config_stt_passes_range NOT added - % row(s) have stt_passes outside 1..3.',
                (SELECT count(*) FROM ai_config WHERE stt_passes IS NULL OR stt_passes NOT BETWEEN 1 AND 3);
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_config_owner ON ai_config (owner_id);

ALTER TABLE ai_config ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_config" ON ai_config;
DROP POLICY IF EXISTS "anon_update_ai_config" ON ai_config;
DROP POLICY IF EXISTS "anon_delete_ai_config" ON ai_config;
DROP POLICY IF EXISTS "anon_select_ai_config" ON ai_config;
CREATE POLICY "anon_select_ai_config" ON ai_config FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_sessions (
    id            bigserial    PRIMARY KEY,
    session_id    text         NOT NULL UNIQUE,
    owner_id      bigint       NOT NULL,
    provider      text         DEFAULT '',
    model         text         DEFAULT '',
    status        text         DEFAULT 'active',
    total_tokens  integer      DEFAULT 0,
    message_count integer      DEFAULT 0,
    created_at    timestamptz  DEFAULT now(),
    updated_at    timestamptz  DEFAULT now()
);

ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS id            bigserial;
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS session_id    text;
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS owner_id      bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS provider      text        DEFAULT '';
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS model         text        DEFAULT '';
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS status        text        DEFAULT 'active';
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS total_tokens  integer     DEFAULT 0;
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS message_count integer     DEFAULT 0;
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS created_at    timestamptz DEFAULT now();
ALTER TABLE ai_sessions ADD COLUMN IF NOT EXISTS updated_at    timestamptz DEFAULT now();

UPDATE ai_sessions SET session_id    = 'recovered-' || id WHERE session_id    IS NULL;
UPDATE ai_sessions SET owner_id      = 0         WHERE owner_id      IS NULL;
UPDATE ai_sessions SET provider      = ''        WHERE provider      IS NULL;
UPDATE ai_sessions SET model         = ''        WHERE model         IS NULL;
UPDATE ai_sessions SET status        = 'active'  WHERE status        IS NULL;
UPDATE ai_sessions SET total_tokens  = 0         WHERE total_tokens  IS NULL;
UPDATE ai_sessions SET message_count = 0         WHERE message_count IS NULL;
UPDATE ai_sessions SET created_at    = now()     WHERE created_at    IS NULL;
UPDATE ai_sessions SET updated_at    = now()     WHERE updated_at    IS NULL;

ALTER TABLE ai_sessions ALTER COLUMN provider      SET DEFAULT '';
ALTER TABLE ai_sessions ALTER COLUMN model         SET DEFAULT '';
ALTER TABLE ai_sessions ALTER COLUMN status        SET DEFAULT 'active';
ALTER TABLE ai_sessions ALTER COLUMN total_tokens  SET DEFAULT 0;
ALTER TABLE ai_sessions ALTER COLUMN message_count SET DEFAULT 0;
ALTER TABLE ai_sessions ALTER COLUMN created_at    SET DEFAULT now();
ALTER TABLE ai_sessions ALTER COLUMN updated_at    SET DEFAULT now();

ALTER TABLE ai_sessions ALTER COLUMN session_id SET NOT NULL;
ALTER TABLE ai_sessions ALTER COLUMN owner_id   SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_sessions_status_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_sessions WHERE status IS NULL OR status NOT IN ('active', 'completed', 'error', 'closed')) THEN
            ALTER TABLE ai_sessions ADD CONSTRAINT ai_sessions_status_check
                CHECK (status IN ('active', 'completed', 'error', 'closed'));
        ELSE
            RAISE WARNING 'ai_sessions_status_check NOT added - % row(s) have an unrecognized status.',
                (SELECT count(*) FROM ai_sessions WHERE status IS NULL OR status NOT IN ('active', 'completed', 'error', 'closed'));
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_sessions_owner      ON ai_sessions (owner_id);
CREATE INDEX IF NOT EXISTS idx_ai_sessions_session_id ON ai_sessions (session_id);

ALTER TABLE ai_sessions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_sessions" ON ai_sessions;
DROP POLICY IF EXISTS "anon_update_ai_sessions" ON ai_sessions;
DROP POLICY IF EXISTS "anon_delete_ai_sessions" ON ai_sessions;
DROP POLICY IF EXISTS "anon_select_ai_sessions" ON ai_sessions;
CREATE POLICY "anon_select_ai_sessions" ON ai_sessions FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_messages (
    id          bigserial    PRIMARY KEY,
    session_id  text         NOT NULL,
    owner_id    bigint       NOT NULL,
    role        text         NOT NULL DEFAULT 'user',
    content     text         NOT NULL DEFAULT '',
    token_count integer      DEFAULT 0,
    provider    text         DEFAULT '',
    model       text         DEFAULT '',
    created_at  timestamptz  DEFAULT now()
);

ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS id          bigserial;
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS session_id  text;
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS owner_id    bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS role        text        NOT NULL DEFAULT 'user';
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS content     text        NOT NULL DEFAULT '';
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS token_count integer     DEFAULT 0;
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS provider    text        DEFAULT '';
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS model       text        DEFAULT '';
ALTER TABLE ai_messages ADD COLUMN IF NOT EXISTS created_at  timestamptz DEFAULT now();

UPDATE ai_messages SET session_id  = ''     WHERE session_id  IS NULL;
UPDATE ai_messages SET owner_id    = 0      WHERE owner_id    IS NULL;
UPDATE ai_messages SET role        = 'user' WHERE role        IS NULL;
UPDATE ai_messages SET content     = ''     WHERE content     IS NULL;
UPDATE ai_messages SET token_count = 0      WHERE token_count IS NULL;
UPDATE ai_messages SET provider    = ''     WHERE provider    IS NULL;
UPDATE ai_messages SET model       = ''     WHERE model       IS NULL;
UPDATE ai_messages SET created_at  = now()  WHERE created_at  IS NULL;

ALTER TABLE ai_messages ALTER COLUMN role        SET DEFAULT 'user';
ALTER TABLE ai_messages ALTER COLUMN content     SET DEFAULT '';
ALTER TABLE ai_messages ALTER COLUMN token_count SET DEFAULT 0;
ALTER TABLE ai_messages ALTER COLUMN provider    SET DEFAULT '';
ALTER TABLE ai_messages ALTER COLUMN model       SET DEFAULT '';
ALTER TABLE ai_messages ALTER COLUMN created_at  SET DEFAULT now();

ALTER TABLE ai_messages ALTER COLUMN session_id SET NOT NULL;
ALTER TABLE ai_messages ALTER COLUMN owner_id   SET NOT NULL;
ALTER TABLE ai_messages ALTER COLUMN role       SET NOT NULL;
ALTER TABLE ai_messages ALTER COLUMN content    SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_messages_role_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_messages WHERE role IS NULL OR role NOT IN ('system', 'user', 'assistant', 'tool')) THEN
            ALTER TABLE ai_messages ADD CONSTRAINT ai_messages_role_check
                CHECK (role IN ('system', 'user', 'assistant', 'tool'));
        ELSE
            RAISE WARNING 'ai_messages_role_check NOT added - % row(s) have an unrecognized role.',
                (SELECT count(*) FROM ai_messages WHERE role IS NULL OR role NOT IN ('system', 'user', 'assistant', 'tool'));
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_messages_session ON ai_messages (session_id);
CREATE INDEX IF NOT EXISTS idx_ai_messages_owner   ON ai_messages (owner_id);
CREATE INDEX IF NOT EXISTS idx_ai_messages_created ON ai_messages (created_at DESC);

ALTER TABLE ai_messages ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_messages" ON ai_messages;
DROP POLICY IF EXISTS "anon_update_ai_messages" ON ai_messages;
DROP POLICY IF EXISTS "anon_delete_ai_messages" ON ai_messages;
DROP POLICY IF EXISTS "anon_select_ai_messages" ON ai_messages;
CREATE POLICY "anon_select_ai_messages" ON ai_messages FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_memories (
    id          bigserial    PRIMARY KEY,
    owner_id    bigint       NOT NULL,
    tier        text         NOT NULL DEFAULT 'long',
    category    text         NOT NULL DEFAULT 'context',
    content     text         NOT NULL,
    importance  real         DEFAULT 0.5,
    expires_at  timestamptz,
    metadata    jsonb        DEFAULT '{}',
    created_at  timestamptz  DEFAULT now()
);

ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS id         bigserial;
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS owner_id   bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS tier       text        NOT NULL DEFAULT 'long';
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS category   text        NOT NULL DEFAULT 'context';
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS content    text;
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS importance real        DEFAULT 0.5;
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS expires_at timestamptz;
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS metadata   jsonb       DEFAULT '{}';
ALTER TABLE ai_memories ADD COLUMN IF NOT EXISTS created_at timestamptz DEFAULT now();

UPDATE ai_memories SET owner_id   = 0         WHERE owner_id   IS NULL;
UPDATE ai_memories SET tier       = 'long'    WHERE tier       IS NULL;
UPDATE ai_memories SET category   = 'context' WHERE category   IS NULL;
UPDATE ai_memories SET content    = ''        WHERE content    IS NULL;
UPDATE ai_memories SET importance = 0.5       WHERE importance IS NULL;
UPDATE ai_memories SET metadata   = '{}'      WHERE metadata   IS NULL;
UPDATE ai_memories SET created_at = now()     WHERE created_at IS NULL;

ALTER TABLE ai_memories ALTER COLUMN tier       SET DEFAULT 'long';
ALTER TABLE ai_memories ALTER COLUMN category   SET DEFAULT 'context';
ALTER TABLE ai_memories ALTER COLUMN importance SET DEFAULT 0.5;
ALTER TABLE ai_memories ALTER COLUMN metadata   SET DEFAULT '{}';
ALTER TABLE ai_memories ALTER COLUMN created_at SET DEFAULT now();

ALTER TABLE ai_memories ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE ai_memories ALTER COLUMN tier     SET NOT NULL;
ALTER TABLE ai_memories ALTER COLUMN category SET NOT NULL;
ALTER TABLE ai_memories ALTER COLUMN content  SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_memories_tier_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_memories WHERE tier IS NULL OR tier NOT IN ('short', 'long', 'permanent')) THEN
            ALTER TABLE ai_memories ADD CONSTRAINT ai_memories_tier_check
                CHECK (tier IN ('short', 'long', 'permanent'));
        ELSE
            RAISE WARNING 'ai_memories_tier_check NOT added - % row(s) have an unrecognized tier.',
                (SELECT count(*) FROM ai_memories WHERE tier IS NULL OR tier NOT IN ('short', 'long', 'permanent'));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_memories_category_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_memories WHERE category IS NULL OR category NOT IN ('fact', 'preference', 'context', 'summary', 'instruction')) THEN
            ALTER TABLE ai_memories ADD CONSTRAINT ai_memories_category_check
                CHECK (category IN ('fact', 'preference', 'context', 'summary', 'instruction'));
        ELSE
            RAISE WARNING 'ai_memories_category_check NOT added - % row(s) have an unrecognized category.',
                (SELECT count(*) FROM ai_memories WHERE category IS NULL OR category NOT IN ('fact', 'preference', 'context', 'summary', 'instruction'));
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_memories_owner      ON ai_memories (owner_id);
CREATE INDEX IF NOT EXISTS idx_ai_memories_tier       ON ai_memories (tier);
CREATE INDEX IF NOT EXISTS idx_ai_memories_owner_tier ON ai_memories (owner_id, tier);

ALTER TABLE ai_memories ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_memories" ON ai_memories;
DROP POLICY IF EXISTS "anon_update_ai_memories" ON ai_memories;
DROP POLICY IF EXISTS "anon_delete_ai_memories" ON ai_memories;
DROP POLICY IF EXISTS "anon_select_ai_memories" ON ai_memories;
CREATE POLICY "anon_select_ai_memories" ON ai_memories FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_tool_history (
    id             bigserial    PRIMARY KEY,
    owner_id       bigint       NOT NULL,
    session_id     text         DEFAULT '',
    tool_name      text         NOT NULL,
    arguments      jsonb        DEFAULT '{}',
    result_success boolean      DEFAULT false,
    result_message text         DEFAULT '',
    result_data    jsonb        DEFAULT '{}',
    latency_ms     real         DEFAULT 0,
    created_at     timestamptz  DEFAULT now()
);

ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS id             bigserial;
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS owner_id       bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS session_id     text        DEFAULT '';
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS tool_name      text;
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS arguments      jsonb       DEFAULT '{}';
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS result_success boolean     DEFAULT false;
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS result_message text        DEFAULT '';
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS result_data    jsonb       DEFAULT '{}';
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS latency_ms     real        DEFAULT 0;
ALTER TABLE ai_tool_history ADD COLUMN IF NOT EXISTS created_at     timestamptz DEFAULT now();

UPDATE ai_tool_history SET owner_id       = 0         WHERE owner_id       IS NULL;
UPDATE ai_tool_history SET session_id     = ''        WHERE session_id     IS NULL;
UPDATE ai_tool_history SET tool_name      = 'unknown' WHERE tool_name      IS NULL;
UPDATE ai_tool_history SET arguments      = '{}'      WHERE arguments      IS NULL;
UPDATE ai_tool_history SET result_success = false     WHERE result_success IS NULL;
UPDATE ai_tool_history SET result_message = ''        WHERE result_message IS NULL;
UPDATE ai_tool_history SET result_data    = '{}'      WHERE result_data    IS NULL;
UPDATE ai_tool_history SET latency_ms     = 0         WHERE latency_ms     IS NULL;
UPDATE ai_tool_history SET created_at     = now()     WHERE created_at     IS NULL;

ALTER TABLE ai_tool_history ALTER COLUMN session_id     SET DEFAULT '';
ALTER TABLE ai_tool_history ALTER COLUMN arguments      SET DEFAULT '{}';
ALTER TABLE ai_tool_history ALTER COLUMN result_success SET DEFAULT false;
ALTER TABLE ai_tool_history ALTER COLUMN result_message SET DEFAULT '';
ALTER TABLE ai_tool_history ALTER COLUMN result_data    SET DEFAULT '{}';
ALTER TABLE ai_tool_history ALTER COLUMN latency_ms     SET DEFAULT 0;
ALTER TABLE ai_tool_history ALTER COLUMN created_at     SET DEFAULT now();

ALTER TABLE ai_tool_history ALTER COLUMN owner_id  SET NOT NULL;
ALTER TABLE ai_tool_history ALTER COLUMN tool_name SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_ai_tool_history_owner   ON ai_tool_history (owner_id);
CREATE INDEX IF NOT EXISTS idx_ai_tool_history_created ON ai_tool_history (created_at DESC);

ALTER TABLE ai_tool_history ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_tool_history" ON ai_tool_history;
DROP POLICY IF EXISTS "anon_update_ai_tool_history" ON ai_tool_history;
DROP POLICY IF EXISTS "anon_delete_ai_tool_history" ON ai_tool_history;
DROP POLICY IF EXISTS "anon_select_ai_tool_history" ON ai_tool_history;
CREATE POLICY "anon_select_ai_tool_history" ON ai_tool_history FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_usage (
    id                bigserial    PRIMARY KEY,
    owner_id          bigint       NOT NULL,
    session_id        text,
    provider          text,
    model             text,
    prompt_tokens     integer      DEFAULT 0,
    completion_tokens integer      DEFAULT 0,
    total_tokens      integer      DEFAULT 0,
    latency_ms        real         DEFAULT 0,
    token_source      text         DEFAULT NULL,
    created_at        timestamptz  DEFAULT now()
);

ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS id                bigserial;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS owner_id          bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS session_id        text;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS provider          text;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS model             text;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS prompt_tokens     integer     DEFAULT 0;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS completion_tokens integer     DEFAULT 0;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS total_tokens      integer     DEFAULT 0;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS latency_ms        real        DEFAULT 0;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS token_source      text        DEFAULT NULL;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS created_at        timestamptz DEFAULT now();

UPDATE ai_usage SET owner_id          = 0     WHERE owner_id          IS NULL;
UPDATE ai_usage SET prompt_tokens     = 0     WHERE prompt_tokens     IS NULL;
UPDATE ai_usage SET completion_tokens = 0     WHERE completion_tokens IS NULL;
UPDATE ai_usage SET total_tokens      = 0     WHERE total_tokens      IS NULL;
UPDATE ai_usage SET latency_ms        = 0     WHERE latency_ms        IS NULL;
UPDATE ai_usage SET created_at        = now() WHERE created_at        IS NULL;

ALTER TABLE ai_usage ALTER COLUMN prompt_tokens     SET DEFAULT 0;
ALTER TABLE ai_usage ALTER COLUMN completion_tokens SET DEFAULT 0;
ALTER TABLE ai_usage ALTER COLUMN total_tokens      SET DEFAULT 0;
ALTER TABLE ai_usage ALTER COLUMN latency_ms        SET DEFAULT 0;
ALTER TABLE ai_usage ALTER COLUMN created_at        SET DEFAULT now();

ALTER TABLE ai_usage ALTER COLUMN owner_id SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_ai_usage_owner      ON ai_usage (owner_id);
CREATE INDEX IF NOT EXISTS idx_ai_usage_created_at ON ai_usage (created_at);

ALTER TABLE ai_usage ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_usage" ON ai_usage;
DROP POLICY IF EXISTS "anon_update_ai_usage" ON ai_usage;
DROP POLICY IF EXISTS "anon_delete_ai_usage" ON ai_usage;
DROP POLICY IF EXISTS "anon_select_ai_usage" ON ai_usage;
CREATE POLICY "anon_select_ai_usage" ON ai_usage FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_provider_stats (
    provider_name            text        NOT NULL,
    owner_id                 bigint      NOT NULL DEFAULT 0,
    total_requests           integer     NOT NULL DEFAULT 0,
    successful_requests      integer     NOT NULL DEFAULT 0,
    failed_requests          integer     NOT NULL DEFAULT 0,
    total_prompt_tokens      integer     NOT NULL DEFAULT 0,
    total_completion_tokens  integer     NOT NULL DEFAULT 0,
    avg_latency_ms           real        NOT NULL DEFAULT 0,
    last_request_at          timestamptz,
    updated_at               timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider_name, owner_id)
);

ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS provider_name           text        NOT NULL DEFAULT '';
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS owner_id                bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS total_requests          integer     NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS successful_requests     integer     NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS failed_requests         integer     NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS total_prompt_tokens     integer     NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS total_completion_tokens integer     NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS avg_latency_ms          real        NOT NULL DEFAULT 0;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS last_request_at         timestamptz;
ALTER TABLE ai_provider_stats ADD COLUMN IF NOT EXISTS updated_at              timestamptz NOT NULL DEFAULT now();

UPDATE ai_provider_stats SET provider_name           = ''    WHERE provider_name           IS NULL;
UPDATE ai_provider_stats SET owner_id                = 0     WHERE owner_id                IS NULL;
UPDATE ai_provider_stats SET total_requests          = 0     WHERE total_requests          IS NULL;
UPDATE ai_provider_stats SET successful_requests     = 0     WHERE successful_requests     IS NULL;
UPDATE ai_provider_stats SET failed_requests         = 0     WHERE failed_requests         IS NULL;
UPDATE ai_provider_stats SET total_prompt_tokens     = 0     WHERE total_prompt_tokens     IS NULL;
UPDATE ai_provider_stats SET total_completion_tokens = 0     WHERE total_completion_tokens IS NULL;
UPDATE ai_provider_stats SET avg_latency_ms          = 0     WHERE avg_latency_ms          IS NULL;
UPDATE ai_provider_stats SET updated_at              = now() WHERE updated_at              IS NULL;

ALTER TABLE ai_provider_stats ALTER COLUMN provider_name           SET DEFAULT '';
ALTER TABLE ai_provider_stats ALTER COLUMN owner_id                SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN total_requests          SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN successful_requests     SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN failed_requests         SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN total_prompt_tokens     SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN total_completion_tokens SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN avg_latency_ms          SET DEFAULT 0;
ALTER TABLE ai_provider_stats ALTER COLUMN updated_at              SET DEFAULT now();

ALTER TABLE ai_provider_stats ALTER COLUMN provider_name           SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN owner_id                SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN total_requests          SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN successful_requests     SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN failed_requests         SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN total_prompt_tokens     SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN total_completion_tokens SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN avg_latency_ms          SET NOT NULL;
ALTER TABLE ai_provider_stats ALTER COLUMN updated_at              SET NOT NULL;

ALTER TABLE ai_provider_stats ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ai_provider_stats" ON ai_provider_stats;
DROP POLICY IF EXISTS "anon_update_ai_provider_stats" ON ai_provider_stats;
DROP POLICY IF EXISTS "anon_delete_ai_provider_stats" ON ai_provider_stats;
DROP POLICY IF EXISTS "anon_select_ai_provider_stats" ON ai_provider_stats;
CREATE POLICY "anon_select_ai_provider_stats" ON ai_provider_stats FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ghost_chats (
    chat_id         bigint       PRIMARY KEY,
    display_name    text         NOT NULL DEFAULT '',
    last_preview    text         NOT NULL DEFAULT '',
    last_message_at timestamptz,
    unread_count    integer      NOT NULL DEFAULT 0,
    created_at      timestamptz  DEFAULT now(),
    updated_at      timestamptz  DEFAULT now()
);

ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS chat_id         bigint;
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS display_name    text        NOT NULL DEFAULT '';
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS last_preview    text        NOT NULL DEFAULT '';
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS last_message_at timestamptz;
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS unread_count    integer     NOT NULL DEFAULT 0;
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS created_at      timestamptz DEFAULT now();
ALTER TABLE ghost_chats ADD COLUMN IF NOT EXISTS updated_at      timestamptz DEFAULT now();

UPDATE ghost_chats SET display_name = ''    WHERE display_name IS NULL;
UPDATE ghost_chats SET last_preview = ''    WHERE last_preview IS NULL;
UPDATE ghost_chats SET unread_count = 0     WHERE unread_count IS NULL;
UPDATE ghost_chats SET created_at   = now() WHERE created_at   IS NULL;
UPDATE ghost_chats SET updated_at   = now() WHERE updated_at   IS NULL;

ALTER TABLE ghost_chats ALTER COLUMN display_name SET DEFAULT '';
ALTER TABLE ghost_chats ALTER COLUMN last_preview SET DEFAULT '';
ALTER TABLE ghost_chats ALTER COLUMN unread_count SET DEFAULT 0;
ALTER TABLE ghost_chats ALTER COLUMN created_at   SET DEFAULT now();
ALTER TABLE ghost_chats ALTER COLUMN updated_at   SET DEFAULT now();

ALTER TABLE ghost_chats ALTER COLUMN display_name SET NOT NULL;
ALTER TABLE ghost_chats ALTER COLUMN last_preview SET NOT NULL;
ALTER TABLE ghost_chats ALTER COLUMN unread_count SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_ghost_chats_last_message
    ON ghost_chats (last_message_at DESC);

ALTER TABLE ghost_chats ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "anon_insert_ghost_chats" ON ghost_chats;
DROP POLICY IF EXISTS "anon_update_ghost_chats" ON ghost_chats;
DROP POLICY IF EXISTS "anon_delete_ghost_chats" ON ghost_chats;
DROP POLICY IF EXISTS "anon_select_ghost_chats" ON ghost_chats;
CREATE POLICY "anon_select_ghost_chats" ON ghost_chats FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_tasks (
    id                         bigserial    PRIMARY KEY,
    owner_id                   bigint       NOT NULL,
    label                      text         NOT NULL,
    status                     text         NOT NULL DEFAULT 'active',
    version                    integer      NOT NULL DEFAULT 1,
    schedule_type              text         NOT NULL,
    schedule                   jsonb        NOT NULL,
    timezone                   text         NOT NULL,
    next_run_at                timestamptz,
    actions                    jsonb        NOT NULL,
    notification_destination   jsonb        NOT NULL,
    ai_instruction             text,
    created_at                 timestamptz  NOT NULL DEFAULT now(),
    updated_at                 timestamptz  NOT NULL DEFAULT now(),
    terminal_at                timestamptz,
    CONSTRAINT ai_tasks_label_not_blank CHECK (length(btrim(label)) > 0),
    CONSTRAINT ai_tasks_actions_count CHECK (jsonb_array_length(actions) BETWEEN 1 AND 5),
    CONSTRAINT ai_tasks_payload_size CHECK (octet_length(actions::text) <= 32768),
    CONSTRAINT ai_tasks_schedule_size CHECK (octet_length(schedule::text) <= 16384),
    CONSTRAINT ai_tasks_destination_size CHECK (octet_length(notification_destination::text) <= 4096),
    CONSTRAINT ai_tasks_ai_instruction_size
        CHECK (ai_instruction IS NULL OR (length(btrim(ai_instruction)) > 0 AND octet_length(ai_instruction) <= 16384))
);

ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS id                       bigserial;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS owner_id                 bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS label                    text;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS status                   text        NOT NULL DEFAULT 'active';
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS version                  integer     NOT NULL DEFAULT 1;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS schedule_type            text;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS schedule                 jsonb;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS timezone                 text;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS next_run_at              timestamptz;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS actions                  jsonb;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS notification_destination jsonb;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS ai_instruction           text;
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS created_at               timestamptz NOT NULL DEFAULT now();
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS updated_at               timestamptz NOT NULL DEFAULT now();
ALTER TABLE ai_tasks ADD COLUMN IF NOT EXISTS terminal_at              timestamptz;

UPDATE ai_tasks SET owner_id                 = 0           WHERE owner_id                 IS NULL;
UPDATE ai_tasks SET label                    = 'recovered' WHERE label                    IS NULL;
UPDATE ai_tasks SET status                   = 'active'    WHERE status                   IS NULL;
UPDATE ai_tasks SET version                  = 1           WHERE version                  IS NULL;
UPDATE ai_tasks SET schedule_type            = 'once'      WHERE schedule_type            IS NULL;
UPDATE ai_tasks SET schedule                 = '{}'        WHERE schedule                 IS NULL;
UPDATE ai_tasks SET timezone                 = 'UTC'       WHERE timezone                 IS NULL;
UPDATE ai_tasks SET actions                  = '[]'        WHERE actions                  IS NULL;
UPDATE ai_tasks SET notification_destination = '{}'        WHERE notification_destination IS NULL;
UPDATE ai_tasks SET created_at               = now()       WHERE created_at               IS NULL;
UPDATE ai_tasks SET updated_at               = now()       WHERE updated_at               IS NULL;

ALTER TABLE ai_tasks ALTER COLUMN status     SET DEFAULT 'active';
ALTER TABLE ai_tasks ALTER COLUMN version    SET DEFAULT 1;
ALTER TABLE ai_tasks ALTER COLUMN created_at SET DEFAULT now();
ALTER TABLE ai_tasks ALTER COLUMN updated_at SET DEFAULT now();

ALTER TABLE ai_tasks ALTER COLUMN owner_id                 SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN label                    SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN status                   SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN version                  SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN schedule_type            SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN schedule                 SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN timezone                 SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN actions                  SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN notification_destination SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN created_at               SET NOT NULL;
ALTER TABLE ai_tasks ALTER COLUMN updated_at               SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_label_not_blank') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE length(btrim(label)) = 0) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_label_not_blank CHECK (length(btrim(label)) > 0);
        ELSE
            RAISE WARNING 'ai_tasks_label_not_blank NOT added - % row(s) have a blank label.',
                (SELECT count(*) FROM ai_tasks WHERE length(btrim(label)) = 0);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_status_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE status NOT IN ('active', 'paused', 'completed', 'failed', 'expired', 'deleted')) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_status_check
                CHECK (status IN ('active', 'paused', 'completed', 'failed', 'expired', 'deleted'));
        ELSE
            RAISE WARNING 'ai_tasks_status_check NOT added - % row(s) have an unrecognized status.',
                (SELECT count(*) FROM ai_tasks WHERE status NOT IN ('active', 'paused', 'completed', 'failed', 'expired', 'deleted'));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_version_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE version <= 0) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_version_check CHECK (version > 0);
        ELSE
            RAISE WARNING 'ai_tasks_version_check NOT added - % row(s) have version <= 0.',
                (SELECT count(*) FROM ai_tasks WHERE version <= 0);
        END IF;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ai_tasks_schedule_type_check'
          AND pg_get_constraintdef(oid) LIKE '%event%'
    ) THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE schedule_type NOT IN ('once', 'interval', 'daily', 'weekly', 'event')) THEN
            ALTER TABLE ai_tasks DROP CONSTRAINT IF EXISTS ai_tasks_schedule_type_check;
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_schedule_type_check
                CHECK (schedule_type IN ('once', 'interval', 'daily', 'weekly', 'event'));
        ELSE
            RAISE WARNING 'ai_tasks_schedule_type_check NOT replaced - % row(s) have an unrecognized schedule_type.',
                (SELECT count(*) FROM ai_tasks WHERE schedule_type NOT IN ('once', 'interval', 'daily', 'weekly', 'event'));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_actions_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE jsonb_typeof(actions) IS DISTINCT FROM 'array') THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_actions_check CHECK (jsonb_typeof(actions) = 'array');
        ELSE
            RAISE WARNING 'ai_tasks_actions_check NOT added - % row(s) have a non-array actions value.',
                (SELECT count(*) FROM ai_tasks WHERE jsonb_typeof(actions) IS DISTINCT FROM 'array');
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_actions_count') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE jsonb_array_length(actions) NOT BETWEEN 1 AND 5) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_actions_count CHECK (jsonb_array_length(actions) BETWEEN 1 AND 5);
        ELSE
            RAISE WARNING 'ai_tasks_actions_count NOT added - % row(s) have an actions array outside 1..5 elements.',
                (SELECT count(*) FROM ai_tasks WHERE jsonb_array_length(actions) NOT BETWEEN 1 AND 5);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_payload_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE octet_length(actions::text) > 32768) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_payload_size CHECK (octet_length(actions::text) <= 32768);
        ELSE
            RAISE WARNING 'ai_tasks_payload_size NOT added - % row(s) exceed 32768 bytes.',
                (SELECT count(*) FROM ai_tasks WHERE octet_length(actions::text) > 32768);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_schedule_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE octet_length(schedule::text) > 16384) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_schedule_size CHECK (octet_length(schedule::text) <= 16384);
        ELSE
            RAISE WARNING 'ai_tasks_schedule_size NOT added - % row(s) exceed 16384 bytes.',
                (SELECT count(*) FROM ai_tasks WHERE octet_length(schedule::text) > 16384);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_destination_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_tasks WHERE octet_length(notification_destination::text) > 4096) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_destination_size CHECK (octet_length(notification_destination::text) <= 4096);
        ELSE
            RAISE WARNING 'ai_tasks_destination_size NOT added - % row(s) exceed 4096 bytes.',
                (SELECT count(*) FROM ai_tasks WHERE octet_length(notification_destination::text) > 4096);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_tasks_ai_instruction_size') THEN
        IF NOT EXISTS (
            SELECT 1 FROM ai_tasks
            WHERE ai_instruction IS NOT NULL
              AND NOT (length(btrim(ai_instruction)) > 0 AND octet_length(ai_instruction) <= 16384)
        ) THEN
            ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_ai_instruction_size
                CHECK (ai_instruction IS NULL OR (length(btrim(ai_instruction)) > 0 AND octet_length(ai_instruction) <= 16384));
        ELSE
            RAISE WARNING 'ai_tasks_ai_instruction_size NOT added - % row(s) have an empty or oversized ai_instruction.',
                (SELECT count(*) FROM ai_tasks
                   WHERE ai_instruction IS NOT NULL
                     AND NOT (length(btrim(ai_instruction)) > 0 AND octet_length(ai_instruction) <= 16384));
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_tasks_status_next_run
    ON ai_tasks (status, next_run_at);
CREATE INDEX IF NOT EXISTS idx_ai_tasks_owner_updated
    ON ai_tasks (owner_id, updated_at DESC);

ALTER TABLE ai_tasks ENABLE ROW LEVEL SECURITY;

GRANT SELECT ON ai_tasks TO anon, authenticated;

DROP POLICY IF EXISTS "anon_insert_ai_tasks" ON ai_tasks;
DROP POLICY IF EXISTS "anon_update_ai_tasks" ON ai_tasks;
DROP POLICY IF EXISTS "anon_delete_ai_tasks" ON ai_tasks;
DROP POLICY IF EXISTS "anon_select_ai_tasks" ON ai_tasks;
CREATE POLICY "anon_select_ai_tasks" ON ai_tasks FOR SELECT
    TO anon, authenticated USING (true);

CREATE TABLE IF NOT EXISTS ai_task_occurrences (
    id                    bigserial    PRIMARY KEY,
    task_id               bigint       NOT NULL REFERENCES ai_tasks(id) ON DELETE RESTRICT,
    owner_id              bigint       NOT NULL,
    occurrence_key        text         NOT NULL,
    definition_version    integer      NOT NULL,
    action_snapshot       jsonb        NOT NULL,
    scheduled_for         timestamptz  NOT NULL,
    attempt               smallint     NOT NULL DEFAULT 1,
    status                text         NOT NULL DEFAULT 'claimed',
    claimed_at            timestamptz,
    started_at            timestamptz,
    finished_at           timestamptz,
    retry_at              timestamptz,
    error_metadata        jsonb        NOT NULL DEFAULT '{}',
    result_metadata       jsonb        NOT NULL DEFAULT '{}',
    preparation_metadata  jsonb        NOT NULL DEFAULT '{}',
    created_at            timestamptz  NOT NULL DEFAULT now(),
    updated_at            timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ai_task_occurrences_key_not_blank CHECK (length(btrim(occurrence_key)) > 0),
    CONSTRAINT ai_task_occurrences_action_count CHECK (jsonb_array_length(action_snapshot) BETWEEN 1 AND 5),
    CONSTRAINT ai_task_occurrences_payload_size CHECK (octet_length(action_snapshot::text) <= 32768),
    CONSTRAINT ai_task_occurrences_error_metadata_check CHECK (jsonb_typeof(error_metadata) = 'object'),
    CONSTRAINT ai_task_occurrences_preparation_metadata_object CHECK (jsonb_typeof(preparation_metadata) = 'object'),
    CONSTRAINT ai_task_occurrences_error_size CHECK (octet_length(error_metadata::text) <= 8192),
    CONSTRAINT ai_task_occurrences_result_size CHECK (octet_length(result_metadata::text) <= 8192),
    CONSTRAINT ai_task_occurrences_preparation_size CHECK (octet_length(preparation_metadata::text) <= 8192),
    CONSTRAINT ai_task_occurrences_retry_state CHECK (
        (status = 'retry_pending' AND retry_at IS NOT NULL)
        OR (status <> 'retry_pending')
    )
);

ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS id                   bigserial;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS task_id              bigint;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS owner_id             bigint      NOT NULL DEFAULT 0;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS occurrence_key       text;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS definition_version   integer;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS action_snapshot      jsonb;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS scheduled_for        timestamptz;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS attempt              smallint    NOT NULL DEFAULT 1;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS status               text        NOT NULL DEFAULT 'claimed';
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS claimed_at           timestamptz;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS started_at           timestamptz;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS finished_at          timestamptz;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS retry_at             timestamptz;
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS error_metadata       jsonb       NOT NULL DEFAULT '{}';
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS result_metadata      jsonb       NOT NULL DEFAULT '{}';
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS preparation_metadata jsonb       NOT NULL DEFAULT '{}';
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS created_at           timestamptz NOT NULL DEFAULT now();
ALTER TABLE ai_task_occurrences ADD COLUMN IF NOT EXISTS updated_at           timestamptz NOT NULL DEFAULT now();

UPDATE ai_task_occurrences SET task_id              = COALESCE((SELECT min(id) FROM ai_tasks), 0) WHERE task_id              IS NULL;
UPDATE ai_task_occurrences SET owner_id             = 0                            WHERE owner_id             IS NULL;
UPDATE ai_task_occurrences SET occurrence_key       = 'recovered-' || id            WHERE occurrence_key       IS NULL;
UPDATE ai_task_occurrences SET definition_version   = 1                            WHERE definition_version   IS NULL;
UPDATE ai_task_occurrences SET action_snapshot      = '[]'                          WHERE action_snapshot      IS NULL;
UPDATE ai_task_occurrences SET scheduled_for        = now()                         WHERE scheduled_for        IS NULL;
UPDATE ai_task_occurrences SET attempt              = 1                             WHERE attempt              IS NULL;
UPDATE ai_task_occurrences SET status               = 'claimed'                     WHERE status               IS NULL;
UPDATE ai_task_occurrences SET error_metadata       = '{}'                          WHERE error_metadata       IS NULL;
UPDATE ai_task_occurrences SET result_metadata      = '{}'                          WHERE result_metadata      IS NULL;
UPDATE ai_task_occurrences SET preparation_metadata = '{}'                          WHERE preparation_metadata IS NULL;
UPDATE ai_task_occurrences SET created_at           = now()                         WHERE created_at           IS NULL;
UPDATE ai_task_occurrences SET updated_at           = now()                         WHERE updated_at           IS NULL;

ALTER TABLE ai_task_occurrences ALTER COLUMN attempt              SET DEFAULT 1;
ALTER TABLE ai_task_occurrences ALTER COLUMN status               SET DEFAULT 'claimed';
ALTER TABLE ai_task_occurrences ALTER COLUMN error_metadata       SET DEFAULT '{}';
ALTER TABLE ai_task_occurrences ALTER COLUMN result_metadata      SET DEFAULT '{}';
ALTER TABLE ai_task_occurrences ALTER COLUMN preparation_metadata SET DEFAULT '{}';
ALTER TABLE ai_task_occurrences ALTER COLUMN created_at           SET DEFAULT now();
ALTER TABLE ai_task_occurrences ALTER COLUMN updated_at           SET DEFAULT now();

ALTER TABLE ai_task_occurrences ALTER COLUMN task_id              SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN owner_id             SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN occurrence_key       SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN definition_version   SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN action_snapshot      SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN scheduled_for        SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN attempt              SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN status               SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN error_metadata       SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN result_metadata      SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN preparation_metadata SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN created_at           SET NOT NULL;
ALTER TABLE ai_task_occurrences ALTER COLUMN updated_at           SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_task_id_fkey') THEN
        IF NOT EXISTS (
            SELECT 1 FROM ai_task_occurrences o
            LEFT JOIN ai_tasks t ON t.id = o.task_id
            WHERE t.id IS NULL
        ) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_task_id_fkey
                FOREIGN KEY (task_id) REFERENCES ai_tasks(id) ON DELETE RESTRICT;
        ELSE
            RAISE WARNING 'ai_task_occurrences_task_id_fkey NOT added - % row(s) reference a task_id with no ai_tasks row. Resolve them and re-run this script.',
                (SELECT count(*) FROM ai_task_occurrences o
                   LEFT JOIN ai_tasks t ON t.id = o.task_id
                  WHERE t.id IS NULL);
        END IF;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_key_not_blank') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE length(btrim(occurrence_key)) = 0) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_key_not_blank
                CHECK (length(btrim(occurrence_key)) > 0);
        ELSE
            RAISE WARNING 'ai_task_occurrences_key_not_blank NOT added - % row(s) have a blank occurrence_key.',
                (SELECT count(*) FROM ai_task_occurrences WHERE length(btrim(occurrence_key)) = 0);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_definition_version_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE definition_version <= 0) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_definition_version_check
                CHECK (definition_version > 0);
        ELSE
            RAISE WARNING 'ai_task_occurrences_definition_version_check NOT added - % row(s) have definition_version <= 0.',
                (SELECT count(*) FROM ai_task_occurrences WHERE definition_version <= 0);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_action_count') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE jsonb_array_length(action_snapshot) NOT BETWEEN 1 AND 5) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_action_count
                CHECK (jsonb_array_length(action_snapshot) BETWEEN 1 AND 5);
        ELSE
            RAISE WARNING 'ai_task_occurrences_action_count NOT added - % row(s) have an action_snapshot outside 1..5 elements.',
                (SELECT count(*) FROM ai_task_occurrences WHERE jsonb_array_length(action_snapshot) NOT BETWEEN 1 AND 5);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_payload_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE octet_length(action_snapshot::text) > 32768) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_payload_size
                CHECK (octet_length(action_snapshot::text) <= 32768);
        ELSE
            RAISE WARNING 'ai_task_occurrences_payload_size NOT added - % row(s) exceed 32768 bytes.',
                (SELECT count(*) FROM ai_task_occurrences WHERE octet_length(action_snapshot::text) > 32768);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_attempt_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE attempt NOT BETWEEN 1 AND 3) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_attempt_check
                CHECK (attempt BETWEEN 1 AND 3);
        ELSE
            RAISE WARNING 'ai_task_occurrences_attempt_check NOT added - % row(s) have attempt outside 1..3.',
                (SELECT count(*) FROM ai_task_occurrences WHERE attempt NOT BETWEEN 1 AND 3);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_status_check') THEN
        IF NOT EXISTS (
            SELECT 1 FROM ai_task_occurrences
            WHERE status NOT IN ('claimed', 'running', 'succeeded', 'failed', 'retry_pending', 'cancelled', 'expired', 'interrupted', 'waiting_answer')
        ) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_status_check
                CHECK (status IN ('claimed', 'running', 'succeeded', 'failed', 'retry_pending', 'cancelled', 'expired', 'interrupted', 'waiting_answer'));
        ELSE
            RAISE WARNING 'ai_task_occurrences_status_check NOT added - % row(s) have an unrecognized status.',
                (SELECT count(*) FROM ai_task_occurrences
                  WHERE status NOT IN ('claimed', 'running', 'succeeded', 'failed', 'retry_pending', 'cancelled', 'expired', 'interrupted', 'waiting_answer'));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_error_metadata_check') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE jsonb_typeof(error_metadata) IS DISTINCT FROM 'object') THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_error_metadata_check
                CHECK (jsonb_typeof(error_metadata) = 'object');
        ELSE
            RAISE WARNING 'ai_task_occurrences_error_metadata_check NOT added - % row(s) have a non-object error_metadata.',
                (SELECT count(*) FROM ai_task_occurrences WHERE jsonb_typeof(error_metadata) IS DISTINCT FROM 'object');
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_retry_state') THEN
        IF NOT EXISTS (
            SELECT 1 FROM ai_task_occurrences
            WHERE NOT ((status = 'retry_pending' AND retry_at IS NOT NULL) OR (status <> 'retry_pending'))
        ) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_retry_state CHECK (
                (status = 'retry_pending' AND retry_at IS NOT NULL)
                OR (status <> 'retry_pending')
            );
        ELSE
            RAISE WARNING 'ai_task_occurrences_retry_state NOT added - % row(s) have status=retry_pending without retry_at.',
                (SELECT count(*) FROM ai_task_occurrences
                  WHERE NOT ((status = 'retry_pending' AND retry_at IS NOT NULL) OR (status <> 'retry_pending')));
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_preparation_metadata_object') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE jsonb_typeof(preparation_metadata) IS DISTINCT FROM 'object') THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_preparation_metadata_object
                CHECK (jsonb_typeof(preparation_metadata) = 'object');
        ELSE
            RAISE WARNING 'ai_task_occurrences_preparation_metadata_object NOT added - % row(s) have a non-object preparation_metadata.',
                (SELECT count(*) FROM ai_task_occurrences WHERE jsonb_typeof(preparation_metadata) IS DISTINCT FROM 'object');
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_error_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE octet_length(error_metadata::text) > 8192) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_error_size
                CHECK (octet_length(error_metadata::text) <= 8192);
        ELSE
            RAISE WARNING 'ai_task_occurrences_error_size NOT added - % row(s) exceed 8192 bytes.',
                (SELECT count(*) FROM ai_task_occurrences WHERE octet_length(error_metadata::text) > 8192);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_result_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE octet_length(result_metadata::text) > 8192) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_result_size
                CHECK (octet_length(result_metadata::text) <= 8192);
        ELSE
            RAISE WARNING 'ai_task_occurrences_result_size NOT added - % row(s) exceed 8192 bytes.',
                (SELECT count(*) FROM ai_task_occurrences WHERE octet_length(result_metadata::text) > 8192);
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ai_task_occurrences_preparation_size') THEN
        IF NOT EXISTS (SELECT 1 FROM ai_task_occurrences WHERE octet_length(preparation_metadata::text) > 8192) THEN
            ALTER TABLE ai_task_occurrences ADD CONSTRAINT ai_task_occurrences_preparation_size
                CHECK (octet_length(preparation_metadata::text) <= 8192);
        ELSE
            RAISE WARNING 'ai_task_occurrences_preparation_size NOT added - % row(s) exceed 8192 bytes.',
                (SELECT count(*) FROM ai_task_occurrences WHERE octet_length(preparation_metadata::text) > 8192);
        END IF;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'uq_ai_task_occurrences_task_key') THEN
        IF NOT EXISTS (
            SELECT 1 FROM ai_task_occurrences
            GROUP BY task_id, occurrence_key HAVING count(*) > 1
        ) THEN
            CREATE UNIQUE INDEX uq_ai_task_occurrences_task_key
                ON ai_task_occurrences (task_id, occurrence_key);
        ELSE
            RAISE WARNING 'ai_task_occurrences: uq_ai_task_occurrences_task_key NOT created - duplicate (task_id, occurrence_key) pairs exist. Resolve them and re-run this script.';
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ai_task_occurrences_owner_scheduled
    ON ai_task_occurrences (owner_id, scheduled_for DESC);
CREATE INDEX IF NOT EXISTS idx_ai_task_occurrences_task_scheduled
    ON ai_task_occurrences (task_id, scheduled_for DESC);

ALTER TABLE ai_task_occurrences ENABLE ROW LEVEL SECURITY;

GRANT SELECT ON ai_task_occurrences TO anon, authenticated;

DROP POLICY IF EXISTS "anon_insert_ai_task_occurrences" ON ai_task_occurrences;
DROP POLICY IF EXISTS "anon_update_ai_task_occurrences" ON ai_task_occurrences;
DROP POLICY IF EXISTS "anon_delete_ai_task_occurrences" ON ai_task_occurrences;
DROP POLICY IF EXISTS "anon_select_ai_task_occurrences" ON ai_task_occurrences;
CREATE POLICY "anon_select_ai_task_occurrences" ON ai_task_occurrences FOR SELECT
    TO anon, authenticated USING (true);

DO $$
DECLARE
    r record;
    ok boolean;
BEGIN
    FOR r IN
        SELECT * FROM (VALUES
            ('saved_items',         'saved_items_pkey',            'p', 'id',                      'id',            'id'),
            ('saved_items',         'saved_items_save_code_key',   'u', 'save_code',               'save_code',     'save_code'),
            ('bio_state',           'bio_state_pkey',              'p', 'id',                      'id',            'id'),
            ('bio_state',           'bio_state_owner_id_key',      'u', 'owner_id',                'owner_id',      'owner_id'),
            ('username_state',      'username_state_pkey',         'p', 'id',                      'id',            'id'),
            ('username_state',      'username_state_owner_id_key', 'u', 'owner_id',                'owner_id',      'owner_id'),
            ('bot_logs',            'bot_logs_pkey',               'p', 'id',                      'id',            'id'),
            ('panel_settings',      'panel_settings_pkey',         'p', 'key',                     'key',           'key'),
            ('bot_settings',        'bot_settings_pkey',           'p', 'key',                     'key',           'key'),
            ('ai_config',           'ai_config_pkey',              'p', 'id',                      'id',            'id'),
            ('ai_config',           'ai_config_owner_id_key',      'u', 'owner_id',                'owner_id',      'owner_id'),
            ('ai_sessions',         'ai_sessions_pkey',            'p', 'id',                      'id',            'id'),
            ('ai_sessions',         'ai_sessions_session_id_key',  'u', 'session_id',              'session_id',    'session_id'),
            ('ai_messages',         'ai_messages_pkey',            'p', 'id',                      'id',            'id'),
            ('ai_memories',         'ai_memories_pkey',            'p', 'id',                      'id',            'id'),
            ('ai_tool_history',     'ai_tool_history_pkey',        'p', 'id',                      'id',            'id'),
            ('ai_usage',            'ai_usage_pkey',               'p', 'id',                      'id',            'id'),
            ('ai_provider_stats',   'ai_provider_stats_pkey',      'p', 'provider_name, owner_id', 'provider_name', 'provider_name, owner_id'),
            ('ghost_chats',         'ghost_chats_pkey',            'p', 'chat_id',                 'chat_id',       'chat_id'),
            ('ai_tasks',            'ai_tasks_pkey',               'p', 'id',                      'id',            'id'),
            ('ai_task_occurrences', 'ai_task_occurrences_pkey',    'p', 'id',                      'id',            'id')
        ) AS v(tbl, cname, kind, cols, nullexpr, distinctexpr)
    LOOP
        IF NOT EXISTS (
            SELECT 1
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public'
              AND t.relname = r.tbl
              AND (CASE WHEN r.kind = 'p' THEN c.contype = 'p' ELSE c.conname = r.cname END)
        ) THEN
            EXECUTE format('SELECT (count(*) = count(%s)) AND (count(DISTINCT %s) = count(*)) FROM %I',
                           r.nullexpr, r.distinctexpr, r.tbl) INTO ok;
            IF ok THEN
                EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I ' ||
                               CASE WHEN r.kind = 'p' THEN 'PRIMARY KEY (' ELSE 'UNIQUE (' END ||
                               r.cols || ')', r.tbl, r.cname);
            ELSE
                RAISE WARNING '%: constraint % NOT added - existing rows contain NULLs or duplicates in (%). Resolve them and re-run this script.',
                    r.tbl, r.cname, r.cols;
            END IF;
        END IF;
    END LOOP;
END $$;

NOTIFY pgrst, 'reload schema';

COMMIT;

SELECT v.tbl || '.' || v.col AS missing_canonical_column
FROM (VALUES
    ('saved_items','id'), ('saved_items','save_code'), ('saved_items','save_type'),
    ('saved_items','origin_chat_id'), ('saved_items','origin_msg_id'),
    ('saved_items','saved_chat_id'), ('saved_items','saved_msg_id'),
    ('saved_items','sender_name'), ('saved_items','sender_id'), ('saved_items','mime_type'),
    ('saved_items','file_id'), ('saved_items','file_size'), ('saved_items','media_type'),
    ('saved_items','tags'), ('saved_items','caption'), ('saved_items','file_name'),
    ('saved_items','short_code'), ('saved_items','owner_id'), ('saved_items','created_at'),
    ('bio_state','id'), ('bio_state','owner_id'), ('bio_state','template'), ('bio_state','mood'),
    ('bio_state','custom_text'), ('bio_state','is_active'), ('bio_state','last_bio'), ('bio_state','updated_at'),
    ('username_state','id'), ('username_state','owner_id'), ('username_state','template'),
    ('username_state','mood'), ('username_state','custom_text'), ('username_state','is_active'),
    ('username_state','last_name'), ('username_state','updated_at'),
    ('bot_logs','id'), ('bot_logs','owner_id'), ('bot_logs','level'), ('bot_logs','message'),
    ('bot_logs','context'), ('bot_logs','created_at'),
    ('panel_settings','key'), ('panel_settings','auto_close_enabled'), ('panel_settings','auto_close_delay'),
    ('panel_settings','max_deep_save_mb'), ('panel_settings','delete_batch_size'),
    ('panel_settings','log_retention_days'), ('panel_settings','panel_timeout_seconds'),
    ('panel_settings','allow_multiple_panels'), ('panel_settings','reuse_existing_panel'),
    ('panel_settings','language'), ('panel_settings','debug_callbacks'), ('panel_settings','owner_only'),
    ('panel_settings','dashboard_font'), ('panel_settings','update_stale_seconds'),
    ('panel_settings','ghost_seen_retention_seconds'), ('panel_settings','updated_at'),
    ('bot_settings','key'), ('bot_settings','value'), ('bot_settings','value_type'), ('bot_settings','updated_at'),
    ('ai_config','id'), ('ai_config','owner_id'), ('ai_config','provider'), ('ai_config','model'),
    ('ai_config','temperature'), ('ai_config','max_tokens'), ('ai_config','system_prompt'),
    ('ai_config','history_budget'), ('ai_config','is_configured'), ('ai_config','trigger_en'),
    ('ai_config','trigger_fa'), ('ai_config','show_question'), ('ai_config','stt_model'),
    ('ai_config','stt_language'), ('ai_config','stt_passes'), ('ai_config','last_request_at'),
    ('ai_config','last_latency_ms'), ('ai_config','created_at'), ('ai_config','updated_at'),
    ('ai_sessions','id'), ('ai_sessions','session_id'), ('ai_sessions','owner_id'),
    ('ai_sessions','provider'), ('ai_sessions','model'), ('ai_sessions','status'),
    ('ai_sessions','total_tokens'), ('ai_sessions','message_count'), ('ai_sessions','created_at'),
    ('ai_sessions','updated_at'),
    ('ai_messages','id'), ('ai_messages','session_id'), ('ai_messages','owner_id'),
    ('ai_messages','role'), ('ai_messages','content'), ('ai_messages','token_count'),
    ('ai_messages','provider'), ('ai_messages','model'), ('ai_messages','created_at'),
    ('ai_memories','id'), ('ai_memories','owner_id'), ('ai_memories','tier'), ('ai_memories','category'),
    ('ai_memories','content'), ('ai_memories','importance'), ('ai_memories','expires_at'),
    ('ai_memories','metadata'), ('ai_memories','created_at'),
    ('ai_tool_history','id'), ('ai_tool_history','owner_id'), ('ai_tool_history','session_id'),
    ('ai_tool_history','tool_name'), ('ai_tool_history','arguments'), ('ai_tool_history','result_success'),
    ('ai_tool_history','result_message'), ('ai_tool_history','result_data'),
    ('ai_tool_history','latency_ms'), ('ai_tool_history','created_at'),
    ('ai_usage','id'), ('ai_usage','owner_id'), ('ai_usage','session_id'), ('ai_usage','provider'),
    ('ai_usage','model'), ('ai_usage','prompt_tokens'), ('ai_usage','completion_tokens'),
    ('ai_usage','total_tokens'), ('ai_usage','latency_ms'), ('ai_usage','token_source'),
    ('ai_usage','created_at'),
    ('ai_provider_stats','provider_name'), ('ai_provider_stats','owner_id'),
    ('ai_provider_stats','total_requests'), ('ai_provider_stats','successful_requests'),
    ('ai_provider_stats','failed_requests'), ('ai_provider_stats','total_prompt_tokens'),
    ('ai_provider_stats','total_completion_tokens'), ('ai_provider_stats','avg_latency_ms'),
    ('ai_provider_stats','last_request_at'), ('ai_provider_stats','updated_at'),
    ('ghost_chats','chat_id'), ('ghost_chats','display_name'), ('ghost_chats','last_preview'),
    ('ghost_chats','last_message_at'), ('ghost_chats','unread_count'),
    ('ghost_chats','created_at'), ('ghost_chats','updated_at'),
    ('ai_tasks','id'), ('ai_tasks','owner_id'), ('ai_tasks','label'), ('ai_tasks','status'),
    ('ai_tasks','version'), ('ai_tasks','schedule_type'), ('ai_tasks','schedule'),
    ('ai_tasks','timezone'), ('ai_tasks','next_run_at'), ('ai_tasks','actions'),
    ('ai_tasks','notification_destination'), ('ai_tasks','ai_instruction'),
    ('ai_tasks','created_at'), ('ai_tasks','updated_at'), ('ai_tasks','terminal_at'),
    ('ai_task_occurrences','id'), ('ai_task_occurrences','task_id'), ('ai_task_occurrences','owner_id'),
    ('ai_task_occurrences','occurrence_key'), ('ai_task_occurrences','definition_version'),
    ('ai_task_occurrences','action_snapshot'), ('ai_task_occurrences','scheduled_for'),
    ('ai_task_occurrences','attempt'), ('ai_task_occurrences','status'),
    ('ai_task_occurrences','claimed_at'), ('ai_task_occurrences','started_at'),
    ('ai_task_occurrences','finished_at'), ('ai_task_occurrences','retry_at'),
    ('ai_task_occurrences','error_metadata'), ('ai_task_occurrences','result_metadata'),
    ('ai_task_occurrences','preparation_metadata'), ('ai_task_occurrences','created_at'),
    ('ai_task_occurrences','updated_at')
) AS v(tbl, col)
LEFT JOIN information_schema.columns c
    ON c.table_schema = 'public' AND c.table_name = v.tbl AND c.column_name = v.col
WHERE c.column_name IS NULL
ORDER BY 1;

-- ─── PART 2 of 18 — 20260919000001_create_api_credential_vault.sql (Vault PART 1) ───

CREATE EXTENSION IF NOT EXISTS supabase_vault WITH SCHEMA vault;


CREATE TABLE IF NOT EXISTS public.api_credentials (
    credential_id    text        PRIMARY KEY,
    provider         text        NOT NULL,
    label            text        NOT NULL,
    owner_id         bigint      NOT NULL,
    enabled          boolean     NOT NULL DEFAULT true,
    priority         integer     NOT NULL DEFAULT 0,
    vault_secret_id  uuid        NOT NULL
                                 REFERENCES vault.secrets(id) ON DELETE CASCADE,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT api_credentials_id_format
        CHECK (credential_id ~ '^[A-Za-z0-9._-]{1,64}$'),
    CONSTRAINT api_credentials_provider_format
        CHECK (provider ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    CONSTRAINT api_credentials_label_not_blank
        CHECK (length(btrim(label)) > 0 AND length(label) <= 80),
    CONSTRAINT api_credentials_owner_positive
        CHECK (owner_id > 0),
    CONSTRAINT api_credentials_priority_range
        CHECK (priority BETWEEN 0 AND 1000000)
);

CREATE INDEX IF NOT EXISTS idx_api_credentials_provider_order
    ON public.api_credentials (provider, priority, created_at, credential_id);
CREATE INDEX IF NOT EXISTS idx_api_credentials_owner
    ON public.api_credentials (owner_id, provider);
CREATE UNIQUE INDEX IF NOT EXISTS uq_api_credentials_vault_secret
    ON public.api_credentials (vault_secret_id);

ALTER TABLE public.api_credentials ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.api_credentials FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.api_credentials TO service_role;

COMMENT ON TABLE public.api_credentials IS
    'API credential METADATA for every provider. Stores NO secret: the key lives in Supabase Vault and is referenced by vault_secret_id. Service-role only.';
COMMENT ON COLUMN public.api_credentials.credential_id IS
    'Stable, non-secret identifier (1-64 chars, [A-Za-z0-9._-]). This is the only credential name that may appear in a log line.';
COMMENT ON COLUMN public.api_credentials.provider IS
    'Provider token shared with the runtime registry (e.g. gemini, groq, speechmatics, openai).';
COMMENT ON COLUMN public.api_credentials.label IS
    'Non-secret human label for the owner.';
COMMENT ON COLUMN public.api_credentials.priority IS
    'Deterministic ordering; a LOWER value is tried first. Ties fall back to created_at then credential_id.';
COMMENT ON COLUMN public.api_credentials.vault_secret_id IS
    'Reference to vault.secrets(id). The raw key exists only in Vault; deleting the secret cascades this metadata row.';


CREATE OR REPLACE FUNCTION public.api_credential_pool(
    p_provider text,
    p_owner_id bigint DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    secret        text,
    priority      integer,
    enabled       boolean
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT c.credential_id,
           d.decrypted_secret AS secret,
           c.priority,
           c.enabled
      FROM public.api_credentials AS c
      JOIN vault.decrypted_secrets AS d
        ON d.id = c.vault_secret_id
     WHERE c.provider = p_provider
       AND c.enabled
       AND (p_owner_id IS NULL OR c.owner_id = p_owner_id)
     ORDER BY c.priority ASC, c.created_at ASC, c.credential_id ASC
     LIMIT 8;
$$;

ALTER FUNCTION public.api_credential_pool(text, bigint) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_pool(text, bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_pool(text, bigint) TO service_role;

COMMENT ON FUNCTION public.api_credential_pool(text, bigint) IS
    'Returns the ordered, ENABLED credentials of ONE provider with each secret decrypted from Supabase Vault. At most 8 rows. Callable by service_role only.';


CREATE OR REPLACE FUNCTION public.stt_credential_pool(
    p_provider text,
    p_owner_id bigint DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    secret        text,
    priority      integer,
    enabled       boolean
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT * FROM public.api_credential_pool(p_provider, p_owner_id);
$$;

ALTER FUNCTION public.stt_credential_pool(text, bigint) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.stt_credential_pool(text, bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.stt_credential_pool(text, bigint) TO service_role;

COMMENT ON FUNCTION public.stt_credential_pool(text, bigint) IS
    'Deprecated compatibility alias of api_credential_pool. Use api_credential_pool.';


NOTIFY pgrst, 'reload schema';

-- ─── PART 3 of 18 — 20260919000002_credential_vault_management.sql (Vault PART 2) ───

CREATE OR REPLACE FUNCTION public.api_credential_list(
    p_owner_id bigint,
    p_provider text DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT c.credential_id,
           c.provider,
           c.label,
           c.enabled,
           c.priority,
           c.created_at,
           c.updated_at
      FROM public.api_credentials AS c
     WHERE c.owner_id = p_owner_id
       AND (p_provider IS NULL OR c.provider = p_provider)
     ORDER BY c.provider ASC, c.priority ASC, c.created_at ASC, c.credential_id ASC
     LIMIT 64;
$$;

ALTER FUNCTION public.api_credential_list(bigint, text) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_list(bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_list(bigint, text) TO service_role;

COMMENT ON FUNCTION public.api_credential_list(bigint, text) IS
    'Owner-scoped credential METADATA listing (no secret column is read or returned). Deterministic order: provider, priority, created_at, credential_id. At most 64 rows. Callable by service_role only.';


CREATE OR REPLACE FUNCTION public.api_credential_create(
    p_owner_id bigint,
    p_provider text,
    p_label    text,
    p_secret   text,
    p_priority integer DEFAULT 0,
    p_enabled  boolean DEFAULT true
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_provider   text;
    v_label      text;
    v_secret     text;
    v_priority   integer;
    v_enabled    boolean;
    v_id         text;
    v_attempt    integer := 0;
    v_secret_id  uuid;
    v_row        public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_provider := btrim(coalesce(p_provider, ''));
    IF v_provider !~ '^[a-z0-9][a-z0-9._-]{0,31}$' THEN
        RAISE EXCEPTION 'invalid_provider' USING ERRCODE = '22023';
    END IF;

    v_label := btrim(coalesce(p_label, ''));
    IF length(v_label) = 0 OR length(v_label) > 80 THEN
        RAISE EXCEPTION 'invalid_label' USING ERRCODE = '22023';
    END IF;

    v_secret := coalesce(p_secret, '');
    IF length(v_secret) = 0 THEN
        RAISE EXCEPTION 'empty_secret' USING ERRCODE = '22023';
    END IF;
    IF length(v_secret) > 8192 THEN
        RAISE EXCEPTION 'secret_too_long' USING ERRCODE = '22023';
    END IF;

    v_priority := greatest(0, least(coalesce(p_priority, 0), 1000000));
    v_enabled  := coalesce(p_enabled, true);

    LOOP
        v_attempt := v_attempt + 1;
        v_id := 'c' || substr(replace(gen_random_uuid()::text, '-', ''), 1, 12);
        EXIT WHEN NOT EXISTS (
            SELECT 1 FROM public.api_credentials AS c
             WHERE c.credential_id = v_id
        );
        IF v_attempt >= 3 THEN
            RAISE EXCEPTION 'credential_id_collision' USING ERRCODE = '23505';
        END IF;
    END LOOP;

    v_secret_id := vault.create_secret(
        v_secret,
        'api_credential:' || v_id,
        'LifeOS API credential for provider ' || v_provider
    );

    BEGIN
        INSERT INTO public.api_credentials AS c (
            credential_id, provider, label, owner_id, enabled, priority, vault_secret_id
        ) VALUES (
            v_id, v_provider, v_label, p_owner_id, v_enabled, v_priority, v_secret_id
        )
        RETURNING * INTO v_row;
    EXCEPTION WHEN OTHERS THEN
        BEGIN
            DELETE FROM vault.secrets WHERE id = v_secret_id;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
        RAISE;
    END;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean) IS
    'Creates one Vault secret and the owner-scoped metadata row referencing it. Accepts a raw secret ONLY as an argument, stores it ONLY in Supabase Vault, and returns metadata only. Removes the just-created secret if the metadata insert fails. Callable by service_role only.';


CREATE OR REPLACE FUNCTION public.api_credential_replace_secret(
    p_owner_id bigint,
    p_credential_id text,
    p_secret text
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id        text;
    v_secret    text;
    v_old_id    uuid;
    v_new_id    uuid;
    v_row       public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    v_secret := coalesce(p_secret, '');
    IF length(v_secret) = 0 THEN
        RAISE EXCEPTION 'empty_secret' USING ERRCODE = '22023';
    END IF;
    IF length(v_secret) > 8192 THEN
        RAISE EXCEPTION 'secret_too_long' USING ERRCODE = '22023';
    END IF;

    SELECT c.vault_secret_id INTO v_old_id
      FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
       FOR UPDATE;

    IF v_old_id IS NULL THEN
        RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
    END IF;

    v_new_id := vault.create_secret(
        v_secret,
        'api_credential:' || v_id || ':' || substr(md5(gen_random_uuid()::text), 1, 8),
        'LifeOS API credential for provider (replaced)'
    );

    BEGIN
        UPDATE public.api_credentials AS c
           SET vault_secret_id = v_new_id,
               updated_at = now()
         WHERE c.credential_id = v_id
           AND c.owner_id = p_owner_id
        RETURNING * INTO v_row;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
        END IF;
    EXCEPTION WHEN OTHERS THEN
        BEGIN
            DELETE FROM vault.secrets WHERE id = v_new_id;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
        RAISE;
    END;

    BEGIN
        DELETE FROM vault.secrets WHERE id = v_old_id;
    EXCEPTION WHEN OTHERS THEN
        NULL;
    END;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_replace_secret(bigint, text, text)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_replace_secret(bigint, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_replace_secret(bigint, text, text)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_replace_secret(bigint, text, text) IS
    'Replaces the Vault secret of ONE owner-scoped credential. Never returns the old or the new secret and never changes label/enabled/priority. Callable by service_role only.';


CREATE OR REPLACE FUNCTION public.api_credential_update(
    p_owner_id bigint,
    p_credential_id text,
    p_label text DEFAULT NULL,
    p_enabled boolean DEFAULT NULL,
    p_priority integer DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id      text;
    v_label   text;
    v_row     public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    IF p_label IS NOT NULL THEN
        v_label := btrim(p_label);
        IF length(v_label) = 0 OR length(v_label) > 80 THEN
            RAISE EXCEPTION 'invalid_label' USING ERRCODE = '22023';
        END IF;
    END IF;

    IF p_priority IS NOT NULL AND (p_priority < 0 OR p_priority > 1000000) THEN
        RAISE EXCEPTION 'invalid_priority' USING ERRCODE = '22023';
    END IF;

    UPDATE public.api_credentials AS c
       SET label      = coalesce(v_label, c.label),
           enabled    = coalesce(p_enabled, c.enabled),
           priority   = coalesce(p_priority, c.priority),
           updated_at = now()
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
    RETURNING * INTO v_row;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
    END IF;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer) IS
    'Updates the owner-scoped METADATA of ONE credential (label / enabled / priority). A NULL argument leaves that field unchanged. Reads and writes no secret. Callable by service_role only.';


CREATE OR REPLACE FUNCTION public.api_credential_delete(
    p_owner_id bigint,
    p_credential_id text
)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id        text;
    v_secret_id uuid;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    SELECT c.vault_secret_id INTO v_secret_id
      FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
       FOR UPDATE;

    IF v_secret_id IS NULL THEN
        RETURN false;
    END IF;

    DELETE FROM vault.secrets WHERE id = v_secret_id;

    DELETE FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id;

    RETURN true;
END;
$$;

ALTER FUNCTION public.api_credential_delete(bigint, text) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_delete(bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_delete(bigint, text) TO service_role;

COMMENT ON FUNCTION public.api_credential_delete(bigint, text) IS
    'Deletes ONE owner-scoped credential: the Vault secret first (which cascades the metadata row), then the metadata row. Returns false when the owner has no such credential. Callable by service_role only.';


NOTIFY pgrst, 'reload schema';

-- ─── PART 4 of 18 — 20260921000001_add_saved_items_display_name.sql (Save V2 column) ───

ALTER TABLE saved_items
    ADD COLUMN IF NOT EXISTS display_name text;

NOTIFY pgrst, 'reload schema';

SELECT v.tbl || '.' || v.col AS missing_canonical_column
FROM (VALUES ('saved_items','display_name')) AS v(tbl, col)
LEFT JOIN information_schema.columns c
    ON c.table_schema = 'public' AND c.table_name = v.tbl AND c.column_name = v.col
WHERE c.column_name IS NULL
ORDER BY 1;

-- ─── PART 5 of 18 — 20260922000001_add_saved_items_search_indexes.sql (Save V2 indexes) ───

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_saved_items_display_name_trgm
    ON saved_items USING gin (display_name gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_saved_items_tags
    ON saved_items USING gin (tags);

NOTIFY pgrst, 'reload schema';

SELECT v.idx AS missing_save_v2_index
FROM (VALUES ('idx_saved_items_display_name_trgm'), ('idx_saved_items_tags')) AS v(idx)
LEFT JOIN pg_indexes i
    ON i.schemaname = 'public' AND i.indexname = v.idx
WHERE i.indexname IS NULL
ORDER BY 1;

-- ─── PART 6 of 18 — 20260923000001_add_ai_config_tts_settings.sql (TTS settings) ───

ALTER TABLE ai_config
    ADD COLUMN IF NOT EXISTS tts_provider text;
ALTER TABLE ai_config
    ADD COLUMN IF NOT EXISTS tts_model text;
ALTER TABLE ai_config
    ADD COLUMN IF NOT EXISTS tts_voice text;
NOTIFY pgrst, 'reload schema';
SELECT 'ai_config tts settings' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'ai_config'
  AND column_name IN ('tts_provider', 'tts_model', 'tts_voice');

-- ─── PART 7 of 18 — 20260926000001_add_todo_schedule_type.sql (basic Todo items) ───

ALTER TABLE ai_tasks DROP CONSTRAINT IF EXISTS ai_tasks_schedule_type_check;

ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_schedule_type_check
    CHECK (schedule_type IN ('once', 'interval', 'daily', 'weekly', 'event', 'todo'));

ALTER TABLE ai_tasks DROP CONSTRAINT IF EXISTS ai_tasks_actions_count;

ALTER TABLE ai_tasks ADD CONSTRAINT ai_tasks_actions_count CHECK (
    (schedule_type = 'todo' AND jsonb_array_length(actions) BETWEEN 0 AND 5)
    OR (schedule_type <> 'todo' AND jsonb_array_length(actions) BETWEEN 1 AND 5)
);

NOTIFY pgrst, 'reload schema';


-- ─── PART 8 of 18 — 20260927000001_add_todo_steps.sql (multi-step todo steps) ───

CREATE TABLE IF NOT EXISTS todo_steps (
    id           bigserial   PRIMARY KEY,
    task_id      bigint      NOT NULL REFERENCES ai_tasks(id) ON DELETE CASCADE,
    owner_id     bigint      NOT NULL,
    position     integer     NOT NULL,
    title        text        NOT NULL,
    status       text        NOT NULL DEFAULT 'active',
    version      integer     NOT NULL DEFAULT 1,
    completed_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT todo_steps_position_positive
        CHECK (position > 0),
    CONSTRAINT todo_steps_title_not_blank
        CHECK (length(btrim(title)) > 0 AND length(title) <= 256),
    CONSTRAINT todo_steps_status_check
        CHECK (status IN ('active', 'completed')),
    CONSTRAINT todo_steps_version_check
        CHECK (version >= 1),
    CONSTRAINT todo_steps_completed_state
        CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
    CONSTRAINT todo_steps_task_position_key
        UNIQUE (task_id, position)
);
ALTER TABLE todo_steps ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON todo_steps TO anon, authenticated;
DROP POLICY IF EXISTS "anon_insert_todo_steps" ON todo_steps;
DROP POLICY IF EXISTS "anon_update_todo_steps" ON todo_steps;
DROP POLICY IF EXISTS "anon_delete_todo_steps" ON todo_steps;
DROP POLICY IF EXISTS "anon_select_todo_steps" ON todo_steps;
CREATE POLICY "anon_select_todo_steps" ON todo_steps FOR SELECT
    TO anon, authenticated USING (true);
COMMENT ON TABLE todo_steps IS
    'The ordered steps of ONE todo (ai_tasks row with schedule_type = ''todo''). A step is not a task: it has no schedule, no action and no occurrence, and it is never executed or scheduled.';
COMMENT ON COLUMN todo_steps.task_id IS
    'Parent todo. ON DELETE CASCADE: deleting the todo deletes its steps, so a step can never be orphaned.';
COMMENT ON COLUMN todo_steps.position IS
    '1-based order inside the parent todo. Never renumbered; UNIQUE (task_id, position) makes a duplicated order impossible.';
COMMENT ON COLUMN todo_steps.status IS
    'active (still remaining) or completed. No other state exists in this architecture.';
COMMENT ON COLUMN todo_steps.version IS
    'Compare-and-set counter; a stale step mutation fails and writes nothing.';
NOTIFY pgrst, 'reload schema';
SELECT 'todo_steps' AS check, count(*) AS present
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name   = 'todo_steps';

-- ─── PART 9 of 18 — 20260928000001_create_emoji_reaction_tables.sql (Emoji & Reaction tables) ───

CREATE TABLE IF NOT EXISTS emoji_library (
    id            bigserial   PRIMARY KEY,
    owner_id      bigint      NOT NULL,
    document_id   bigint      NOT NULL,
    alt_text      text        NOT NULL DEFAULT '',
    source        text        NOT NULL DEFAULT 'imported',
    source_msg_id bigint,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT emoji_library_document_positive
        CHECK (document_id > 0),
    CONSTRAINT emoji_library_source_check
        CHECK (source IN ('imported', 'manual')),
    CONSTRAINT emoji_library_owner_document_key
        UNIQUE (owner_id, document_id)
);
CREATE TABLE IF NOT EXISTS emoji_categories (
    id                  bigserial   PRIMARY KEY,
    owner_id            bigint      NOT NULL,
    name                text        NOT NULL,
    is_custom           boolean     NOT NULL DEFAULT false,
    source_category_ids jsonb       NOT NULL DEFAULT '[]'::jsonb,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT emoji_categories_name_not_blank
        CHECK (length(btrim(name)) > 0 AND length(name) <= 64),
    CONSTRAINT emoji_categories_source_ids_array
        CHECK (jsonb_typeof(source_category_ids) = 'array'),
    CONSTRAINT emoji_categories_owner_name_key
        UNIQUE (owner_id, name)
);
ALTER TABLE emoji_categories
    ADD COLUMN IF NOT EXISTS is_custom boolean NOT NULL DEFAULT false;
ALTER TABLE emoji_categories
    ADD COLUMN IF NOT EXISTS source_category_ids jsonb NOT NULL DEFAULT '[]'::jsonb;
CREATE TABLE IF NOT EXISTS emoji_mappings (
    id           bigserial   PRIMARY KEY,
    owner_id     bigint      NOT NULL,
    category_id  bigint      NOT NULL,
    simple_emoji text        NOT NULL,
    document_id  bigint      NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT emoji_mappings_simple_emoji_not_blank
        CHECK (length(btrim(simple_emoji)) > 0 AND length(simple_emoji) <= 32),
    CONSTRAINT emoji_mappings_document_positive
        CHECK (document_id > 0),
    CONSTRAINT emoji_mappings_owner_category_emoji_key
        UNIQUE (owner_id, category_id, simple_emoji)
);
CREATE TABLE IF NOT EXISTS emoji_state (
    owner_id                   bigint      PRIMARY KEY,
    replacement_enabled        boolean     NOT NULL DEFAULT false,
    global_default_category_id bigint,
    updated_at                 timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS emoji_chat_overrides (
    owner_id             bigint      NOT NULL,
    chat_id              bigint      NOT NULL,
    override_category_id bigint,
    updated_at           timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, chat_id)
);
CREATE INDEX IF NOT EXISTS idx_emoji_library_owner_created
    ON emoji_library (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_emoji_categories_owner_created
    ON emoji_categories (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_emoji_mappings_owner_category_created
    ON emoji_mappings (owner_id, category_id, created_at DESC);
ALTER TABLE emoji_library ENABLE ROW LEVEL SECURITY;
ALTER TABLE emoji_categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE emoji_mappings ENABLE ROW LEVEL SECURITY;
ALTER TABLE emoji_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE emoji_chat_overrides ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON emoji_library TO anon, authenticated;
GRANT SELECT ON emoji_categories TO anon, authenticated;
GRANT SELECT ON emoji_mappings TO anon, authenticated;
GRANT SELECT ON emoji_state TO anon, authenticated;
GRANT SELECT ON emoji_chat_overrides TO anon, authenticated;
DROP POLICY IF EXISTS "anon_insert_emoji_library" ON emoji_library;
DROP POLICY IF EXISTS "anon_update_emoji_library" ON emoji_library;
DROP POLICY IF EXISTS "anon_delete_emoji_library" ON emoji_library;
DROP POLICY IF EXISTS "anon_select_emoji_library" ON emoji_library;
CREATE POLICY "anon_select_emoji_library" ON emoji_library FOR SELECT
    TO anon, authenticated USING (true);
DROP POLICY IF EXISTS "anon_insert_emoji_categories" ON emoji_categories;
DROP POLICY IF EXISTS "anon_update_emoji_categories" ON emoji_categories;
DROP POLICY IF EXISTS "anon_delete_emoji_categories" ON emoji_categories;
DROP POLICY IF EXISTS "anon_select_emoji_categories" ON emoji_categories;
CREATE POLICY "anon_select_emoji_categories" ON emoji_categories FOR SELECT
    TO anon, authenticated USING (true);
DROP POLICY IF EXISTS "anon_insert_emoji_mappings" ON emoji_mappings;
DROP POLICY IF EXISTS "anon_update_emoji_mappings" ON emoji_mappings;
DROP POLICY IF EXISTS "anon_delete_emoji_mappings" ON emoji_mappings;
DROP POLICY IF EXISTS "anon_select_emoji_mappings" ON emoji_mappings;
CREATE POLICY "anon_select_emoji_mappings" ON emoji_mappings FOR SELECT
    TO anon, authenticated USING (true);
DROP POLICY IF EXISTS "anon_insert_emoji_state" ON emoji_state;
DROP POLICY IF EXISTS "anon_update_emoji_state" ON emoji_state;
DROP POLICY IF EXISTS "anon_delete_emoji_state" ON emoji_state;
DROP POLICY IF EXISTS "anon_select_emoji_state" ON emoji_state;
CREATE POLICY "anon_select_emoji_state" ON emoji_state FOR SELECT
    TO anon, authenticated USING (true);
DROP POLICY IF EXISTS "anon_insert_emoji_chat_overrides" ON emoji_chat_overrides;
DROP POLICY IF EXISTS "anon_update_emoji_chat_overrides" ON emoji_chat_overrides;
DROP POLICY IF EXISTS "anon_delete_emoji_chat_overrides" ON emoji_chat_overrides;
DROP POLICY IF EXISTS "anon_select_emoji_chat_overrides" ON emoji_chat_overrides;
CREATE POLICY "anon_select_emoji_chat_overrides" ON emoji_chat_overrides FOR SELECT
    TO anon, authenticated USING (true);
COMMENT ON TABLE emoji_library IS
    'The owner''s premium/custom emoji definitions (one row per Telegram custom-emoji document). UNIQUE (owner_id, document_id) is the deduplication identity; alt_text is Telegram''s own fallback text.';
COMMENT ON COLUMN emoji_library.source IS
    '''imported'' (the only producer today) or ''manual'' (documented, currently unproduced).';
COMMENT ON COLUMN emoji_library.source_msg_id IS
    'The Saved Messages message the entry was imported from; NULL for sticker-set members, which carry no message origin.';
COMMENT ON TABLE emoji_categories IS
    'The owner''s emoji categories. is_custom is the EXPLICIT Custom-Category flag (never inferred from the name); source_category_ids is the ordered source list of a composed Custom Category.';
COMMENT ON COLUMN emoji_categories.is_custom IS
    'TRUE for a Custom Category composed from other categories (Phase 5). Ordinary rows default to FALSE.';
COMMENT ON COLUMN emoji_categories.source_category_ids IS
    'Ordered id list of a Custom Category''s sources (snapshot-on-compose); [] for ordinary categories.';
COMMENT ON TABLE emoji_mappings IS
    'simple emoji → library entry, inside one category. References document_id only; premium emoji definitions are never duplicated. UNIQUE (owner_id, category_id, simple_emoji) makes a silent overwrite impossible.';
COMMENT ON COLUMN emoji_mappings.category_id IS
    'Application-level reference to emoji_categories.id (owner-scoped, validated by the service). Deliberately not a foreign key: dangling references fail closed in code.';
COMMENT ON TABLE emoji_state IS
    'ONE global replacement-state row per owner: the replacement toggle (default FALSE — the feature is OFF on first boot) and the global default category.';
COMMENT ON COLUMN emoji_state.global_default_category_id IS
    'The owner-approved (global-only) active category. Application-level reference; NULL means none.';
COMMENT ON TABLE emoji_chat_overrides IS
    'Per-chat category overrides: IMPLEMENTED state of a code path the owner did NOT approve (the approved Active Category scope is global-only). Kept additively; the approved resolution order never consults it.';
COMMENT ON COLUMN emoji_chat_overrides.override_category_id IS
    'The per-chat override category (application-level reference). NULL restores the global default at resolution time.';
NOTIFY pgrst, 'reload schema';
SELECT 'emoji tables' AS check, count(*) AS present
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN ('emoji_library', 'emoji_categories', 'emoji_mappings',
                     'emoji_state', 'emoji_chat_overrides');
SELECT 'emoji_categories.is_custom' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'emoji_categories'
  AND column_name IN ('is_custom', 'source_category_ids');

-- ─── PART 10 of 18 — 20260929000001_create_private_message_tables.sql (Private Message tables) ───

CREATE TABLE IF NOT EXISTS private_message_config (
    owner_id                  bigint      PRIMARY KEY,
    enabled                   boolean     NOT NULL DEFAULT false,
    mode                      text        NOT NULL DEFAULT 'open',
    delete_incoming           boolean     NOT NULL DEFAULT false,
    fixed_response_enabled    boolean     NOT NULL DEFAULT false,
    fixed_response_text       text        NOT NULL DEFAULT '',
    ai_response_enabled       boolean     NOT NULL DEFAULT false,
    ai_max_replies_per_person integer     NOT NULL DEFAULT 10,
    ai_unlimited_replies      boolean     NOT NULL DEFAULT false,
    ai_interval_seconds       integer     NOT NULL DEFAULT 0,
    allowlist                 bigint[]    NOT NULL DEFAULT '{}',
    exceptions                bigint[]    NOT NULL DEFAULT '{}',
    temporary                 jsonb,
    schedule                  jsonb,
    updated_at                timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT private_message_config_mode_valid
        CHECK (mode IN ('open', 'whitelist_only', 'closed')),
    CONSTRAINT private_message_config_max_replies_range
        CHECK (ai_max_replies_per_person BETWEEN 1 AND 10000),
    CONSTRAINT private_message_config_interval_range
        CHECK (ai_interval_seconds BETWEEN 0 AND 86400),
    CONSTRAINT private_message_config_fixed_text_length
        CHECK (length(fixed_response_text) <= 512)
);

CREATE TABLE IF NOT EXISTS private_message_senders (
    owner_id         bigint      NOT NULL,
    sender_id        bigint      NOT NULL,
    ai_replies_used  integer     NOT NULL DEFAULT 0,
    last_ai_reply_at timestamptz,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, sender_id),
    CONSTRAINT private_message_senders_used_nonnegative
        CHECK (ai_replies_used >= 0),
    CONSTRAINT private_message_senders_sender_positive
        CHECK (sender_id > 0)
);

CREATE INDEX IF NOT EXISTS idx_private_message_senders_owner_updated
    ON private_message_senders (owner_id, updated_at DESC);

ALTER TABLE private_message_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE private_message_senders ENABLE ROW LEVEL SECURITY;

GRANT SELECT ON private_message_config TO anon, authenticated;
GRANT SELECT ON private_message_senders TO anon, authenticated;

DROP POLICY IF EXISTS "anon_insert_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_update_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_delete_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_select_private_message_config" ON private_message_config;
CREATE POLICY "anon_select_private_message_config" ON private_message_config FOR SELECT
    TO anon, authenticated USING (true);

DROP POLICY IF EXISTS "anon_insert_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_update_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_delete_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_select_private_message_senders" ON private_message_senders;
CREATE POLICY "anon_select_private_message_senders" ON private_message_senders FOR SELECT
    TO anon, authenticated USING (true);

COMMENT ON TABLE private_message_config IS
    'ONE Private Message Management configuration row per owner. The scope (genuine human users in direct private chats only) is NOT configurable: the delete, fixed-response and AI-response actions each have their own independent enable flag, the feature defaults to OFF, and ai_interval_seconds = 0 is a supported no-delay value.';
COMMENT ON COLUMN private_message_config.ai_max_replies_per_person IS
    'Finite per-person AI allowance (1..10000). ai_unlimited_replies = TRUE disables the limit; the per-person counters live in private_message_senders.';
COMMENT ON COLUMN private_message_config.ai_interval_seconds IS
    'Minimum seconds between two AI replies to the SAME person. 0 means no delay.';
COMMENT ON COLUMN private_message_config.allowlist IS
    'User ids that whitelist_only mode lets through, in ascending order (Phase 1 semantics, unchanged).';
COMMENT ON COLUMN private_message_config.exceptions IS
    'User ids that closed mode lets through, in ascending order (Phase 1 semantics, unchanged).';
COMMENT ON COLUMN private_message_config.temporary IS
    'The active temporary override: {mode, activated_at, expires_at} or NULL. It stops applying by itself at expires_at — no ticker is involved.';
COMMENT ON COLUMN private_message_config.schedule IS
    'The weekly schedule: {enabled, timezone (IANA), rules: [{id, days, start, end, mode}]}. A rule whose end is at or before its start spans midnight.';
COMMENT ON TABLE private_message_senders IS
    'Durable per-person AI-reply counters for Private Message Management. Only an event that passed the human-private scope gate is ever counted. Counters are never reset implicitly: the owner''s explicit reset action is the only edge.';
COMMENT ON COLUMN private_message_senders.ai_replies_used IS
    'Count of DELIVERED AI replies to this person. Claimed by one conditional (CAS) increment before generation and given back by the compensating CAS when no reply was delivered, so only a delivered reply consumes the allowance.';
COMMENT ON COLUMN private_message_senders.last_ai_reply_at IS
    'When the last AI reply was delivered; the configured interval check reads this instant.';

NOTIFY pgrst, 'reload schema';

SELECT 'private message tables' AS check, count(*) AS present
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN ('private_message_config', 'private_message_senders');

SELECT 'private_message_config columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'private_message_config'
  AND column_name IN ('enabled', 'mode', 'delete_incoming',
                      'fixed_response_enabled', 'fixed_response_text',
                      'ai_response_enabled', 'ai_max_replies_per_person',
                      'ai_unlimited_replies', 'ai_interval_seconds',
                      'allowlist', 'exceptions', 'temporary', 'schedule');

SELECT 'private_message_senders columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'private_message_senders'
  AND column_name IN ('owner_id', 'sender_id', 'ai_replies_used',
                      'last_ai_reply_at', 'updated_at');

SELECT 'legacy private_message settings' AS check, key
FROM bot_settings
WHERE key LIKE 'private_message%';

-- ─── PART 11 of 18 — 20261016000001_add_private_message_counter_reset.sql (Private Message counter reset) ───

-- ALTER only: this part adds the automatic per-person counter reset to the two
-- tables part 10 created. It creates no table, no index, no policy and no grant,
-- and it backfills nothing (the new configuration columns take their defaults;
-- window_started_at stays NULL = "no window recorded yet").
ALTER TABLE private_message_config
    ADD COLUMN IF NOT EXISTS ai_counter_reset_enabled boolean NOT NULL DEFAULT false;

ALTER TABLE private_message_config
    ADD COLUMN IF NOT EXISTS ai_counter_reset_seconds integer NOT NULL DEFAULT 86400;

ALTER TABLE private_message_config
    DROP CONSTRAINT IF EXISTS private_message_config_reset_interval_range;
ALTER TABLE private_message_config
    ADD CONSTRAINT private_message_config_reset_interval_range
    CHECK (ai_counter_reset_seconds BETWEEN 60 AND 31536000);

ALTER TABLE private_message_senders
    ADD COLUMN IF NOT EXISTS window_started_at timestamptz;

COMMENT ON COLUMN private_message_config.ai_counter_reset_enabled IS
    'Automatic per-person counter reset switch. FALSE means counters change only through the owner''s explicit reset action.';
COMMENT ON COLUMN private_message_config.ai_counter_reset_seconds IS
    'Length of one automatic-reset window in seconds (60..31536000). A window starts at a person''s first counted reply and is rolled by the next eligible message after it expires.';
COMMENT ON COLUMN private_message_senders.window_started_at IS
    'Instant of this person''s first counted AI reply in the current reset window. NULL means no window is recorded yet and the next counted reply starts one. Rolled ONLY inside the claim CAS in the incoming-message quota path.';

NOTIFY pgrst, 'reload schema';

SELECT 'private_message_config reset columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'private_message_config'
  AND column_name IN ('ai_counter_reset_enabled', 'ai_counter_reset_seconds');

SELECT 'private_message_senders window column' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'private_message_senders'
  AND column_name IN ('window_started_at');

SELECT 'private_message_config reset constraint' AS check, count(*) AS present
FROM information_schema.table_constraints
WHERE table_schema    = 'public'
  AND table_name      = 'private_message_config'
  AND constraint_name = 'private_message_config_reset_interval_range'
  AND constraint_type = 'CHECK';

-- ─── PART 12 of 18 — 20261017000001_create_anti_edit_delete_tables.sql (Anti-Edit / Anti-Delete tables) ───

CREATE TABLE IF NOT EXISTS aed_config (
    owner_id       bigint      PRIMARY KEY,
    enabled        boolean     NOT NULL DEFAULT false,
    categories     text[]      NOT NULL DEFAULT '{text,captions,photos,videos,voice,documents,other}',
    retention_days integer     NOT NULL DEFAULT 30,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT aed_config_retention_range
        CHECK (retention_days BETWEEN 1 AND 3650)
);

CREATE TABLE IF NOT EXISTS aed_archive_entries (
    id             text        PRIMARY KEY,
    owner_id       bigint      NOT NULL,
    chat_id        bigint      NOT NULL,
    message_id     bigint      NOT NULL,
    kind           text        NOT NULL,
    category       text        NOT NULL,
    has_caption    boolean     NOT NULL DEFAULT false,
    captured_at    timestamptz NOT NULL DEFAULT now(),
    message_date   timestamptz,
    edited_at      timestamptz,
    sender_id      bigint      NOT NULL DEFAULT 0,
    out            boolean     NOT NULL DEFAULT false,
    has_media      boolean     NOT NULL DEFAULT false,
    body           text        NOT NULL DEFAULT '',
    media_type     text,
    media_name     text,
    media_size     bigint,
    media_stored   boolean     NOT NULL DEFAULT false,
    media_object   text,
    recoverable    boolean     NOT NULL DEFAULT false,
    recovered_from text,
    peer_id        bigint,
    peer_username  text,
    peer_name      text,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT aed_archive_entries_kind_valid
        CHECK (kind IN ('snapshot', 'edit', 'delete')),
    CONSTRAINT aed_archive_entries_category_valid
        CHECK (category IN ('text', 'captions', 'photos', 'videos',
                            'voice', 'documents', 'other')),
    CONSTRAINT aed_archive_entries_chat_positive
        CHECK (chat_id > 0),
    CONSTRAINT aed_archive_entries_message_positive
        CHECK (message_id > 0),
    CONSTRAINT aed_archive_entries_body_length
        CHECK (length(body) <= 4096)
);

CREATE INDEX IF NOT EXISTS idx_aed_archive_entries_owner_captured
    ON aed_archive_entries (owner_id, captured_at DESC);

ALTER TABLE aed_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE aed_archive_entries ENABLE ROW LEVEL SECURITY;

-- Service-role only: no client role may read a private message body. A previous
-- revision of this migration (and any setup that copied it) created permissive
-- read policies; remove them by name, idempotently.
DROP POLICY IF EXISTS "anon_insert_aed_config" ON aed_config;
DROP POLICY IF EXISTS "anon_update_aed_config" ON aed_config;
DROP POLICY IF EXISTS "anon_delete_aed_config" ON aed_config;
DROP POLICY IF EXISTS "anon_select_aed_config" ON aed_config;

DROP POLICY IF EXISTS "anon_insert_aed_archive_entries" ON aed_archive_entries;
DROP POLICY IF EXISTS "anon_update_aed_archive_entries" ON aed_archive_entries;
DROP POLICY IF EXISTS "anon_delete_aed_archive_entries" ON aed_archive_entries;
DROP POLICY IF EXISTS "anon_select_aed_archive_entries" ON aed_archive_entries;

REVOKE ALL ON TABLE aed_config FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE aed_archive_entries FROM PUBLIC, anon, authenticated;

-- Column privileges are granted independently of table privileges, so a table
-- REVOKE cannot clear a legacy grant that was made per column.
DO $$
DECLARE
    tbl  text;
    cols text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['aed_config', 'aed_archive_entries'] LOOP
        SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position)
          INTO cols
          FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name   = tbl;
        IF cols IS NOT NULL THEN
            EXECUTE format(
                'REVOKE ALL (%s) ON TABLE public.%I FROM PUBLIC, anon, authenticated',
                cols, tbl);
        END IF;
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE aed_config TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE aed_archive_entries TO service_role;

COMMENT ON TABLE aed_config IS
    'ONE Anti-Edit / Anti-Delete configuration row per owner. The feature defaults to OFF; categories is the content filter (never empty) and retention_days (1..3650) is applied by the existing periodic memory-cleanup worker, not by a scheduler.';
COMMENT ON COLUMN aed_config.categories IS
    'The content-category filter the panel edits. The service refuses to store an empty filter (an empty filter would archive nothing).';
COMMENT ON COLUMN aed_config.retention_days IS
    'Retention window in days (1..3650). Read per owner by anti_edit_delete_service.cleanup_expired.';
COMMENT ON TABLE aed_archive_entries IS
    'One Anti-Edit / Anti-Delete archive record: a bounded snapshot of a private message, an observed edit version, or an honest deletion event. Only genuine private human-to-human conversations are archived — the scope is enforced in code and the chat_id > 0 CHECK is its structural backstop.';
COMMENT ON COLUMN aed_archive_entries.id IS
    'Deterministic archive id (bare lowercase hex, 16 chars) — the idempotency key of one redelivered update; the primary key.';
COMMENT ON COLUMN aed_archive_entries.kind IS
    'snapshot (new message), edit (an observed edit version) or delete (a deletion event). A deletion is recoverable only when its content was stored beforehand.';
COMMENT ON COLUMN aed_archive_entries.recoverable IS
    'TRUE only for a deletion whose original content was observed and stored before the deletion; a miss is recorded honestly as FALSE and never fabricated.';
COMMENT ON COLUMN aed_archive_entries.media_object IS
    'Storage object path of a bounded media snapshot, when one was uploaded; NULL when only media metadata is retained (the default).';
COMMENT ON COLUMN aed_archive_entries.chat_id IS
    'The POSITIVE private-chat id (the other participant''s id). The CHECK (> 0) makes storing a group/supergroup/channel row (negative ids) impossible.';

NOTIFY pgrst, 'reload schema';

SELECT 'anti edit delete tables' AS check, count(*) AS present
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN ('aed_config', 'aed_archive_entries');

SELECT 'aed_config columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'aed_config'
  AND column_name IN ('owner_id', 'enabled', 'categories', 'retention_days',
                      'updated_at');

SELECT 'aed_archive_entries columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'aed_archive_entries'
  AND column_name IN ('id', 'owner_id', 'chat_id', 'message_id', 'kind',
                      'category', 'has_caption', 'captured_at', 'message_date',
                      'edited_at', 'sender_id', 'out', 'has_media', 'body',
                      'media_type', 'media_name', 'media_size', 'media_stored',
                      'media_object', 'recoverable', 'recovered_from', 'peer_id',
                      'peer_username', 'peer_name', 'updated_at');

-- Read-only legacy probe: the documents this feature reads READ-ONLY while the
-- dedicated store above is unavailable. A row here means the pre-migration
-- archive is still present (nothing is modified by this query).
SELECT 'legacy anti edit delete settings' AS check, key
FROM bot_settings
WHERE key LIKE 'anti_edit_delete%';

-- ─── PART 13 of 18 — 20261020144423_harden_private_message_table_access.sql (Private Message service-role-only) ───

ALTER TABLE private_message_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE private_message_senders ENABLE ROW LEVEL SECURITY;

-- Service-role only: no client role may read the owner's configuration, the
-- allow/exception lists, the schedule or a person's counters. Drop every
-- permissive policy the table-creation migration created, by name, so a re-run
-- on a database that still carries them ends in the restrictive posture.
DROP POLICY IF EXISTS "anon_insert_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_update_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_delete_private_message_config" ON private_message_config;
DROP POLICY IF EXISTS "anon_select_private_message_config" ON private_message_config;

DROP POLICY IF EXISTS "anon_insert_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_update_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_delete_private_message_senders" ON private_message_senders;
DROP POLICY IF EXISTS "anon_select_private_message_senders" ON private_message_senders;

REVOKE ALL ON TABLE private_message_config FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE private_message_senders FROM PUBLIC, anon, authenticated;

-- Column privileges are granted independently of table privileges, so a table
-- REVOKE cannot clear a legacy grant that was made per column.
DO $$
DECLARE
    tbl  text;
    cols text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['private_message_config', 'private_message_senders'] LOOP
        SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position)
          INTO cols
          FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name   = tbl;
        IF cols IS NOT NULL THEN
            EXECUTE format(
                'REVOKE ALL (%s) ON TABLE public.%I FROM PUBLIC, anon, authenticated',
                cols, tbl);
        END IF;
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE private_message_config TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE private_message_senders TO service_role;

COMMENT ON TABLE private_message_config IS
    'ONE Private Message Management configuration row per owner. Service-role only: RLS is enabled with zero policies and every privilege is revoked from PUBLIC/anon/authenticated, so no client role can read the allow-list, exceptions, schedule or fixed response. The scope (genuine human users in direct private chats only) is NOT configurable: the delete, fixed-response and AI-response actions each have their own independent enable flag, the feature defaults to OFF, and ai_interval_seconds = 0 is a supported no-delay value.';
COMMENT ON TABLE private_message_senders IS
    'Durable per-person AI-reply counters for Private Message Management. Service-role only: RLS is enabled with zero policies and every privilege is revoked from PUBLIC/anon/authenticated. Only an event that passed the human-private scope gate is ever counted. Counters are never reset implicitly: the owner''s explicit reset action is the only edge, plus the optional automatic rolling window when ai_counter_reset_enabled is TRUE.';

NOTIFY pgrst, 'reload schema';

SELECT 'private_message client grants' AS check, count(*) AS present
FROM information_schema.role_table_grants
WHERE table_schema = 'public'
  AND table_name   IN ('private_message_config', 'private_message_senders')
  AND grantee      IN ('PUBLIC', 'anon', 'authenticated');

SELECT 'private_message client column grants' AS check, count(*) AS present
FROM information_schema.column_privileges
WHERE table_schema = 'public'
  AND table_name   IN ('private_message_config', 'private_message_senders')
  AND grantee      IN ('PUBLIC', 'anon', 'authenticated');

SELECT 'private_message policies' AS check, count(*) AS present
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename  IN ('private_message_config', 'private_message_senders');

SELECT 'private_message rls enabled' AS check, count(*) AS present
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname IN ('private_message_config', 'private_message_senders')
  AND c.relrowsecurity;

SELECT 'private_message service_role grants' AS check, count(*) AS present
FROM information_schema.role_table_grants
WHERE table_schema = 'public'
  AND table_name   IN ('private_message_config', 'private_message_senders')
  AND grantee      = 'service_role';

-- ─── PART 14 of 18 — 20261020160000_add_panel_settings_auto_reaction_settings.sql (Auto-Reaction columns) ───

-- The two Auto-Reaction settings columns. No earlier migration created them, so
-- the Panel Settings write was rejected and the toggle survived only in the
-- process cache. ADD COLUMN without a default preserves any existing value; only
-- NULLs are backfilled, and the default is FALSE / '' (reaction OFF).
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS auto_reaction_enabled boolean;
ALTER TABLE panel_settings ALTER COLUMN auto_reaction_enabled SET DEFAULT false;
UPDATE panel_settings SET auto_reaction_enabled = false WHERE auto_reaction_enabled IS NULL;
ALTER TABLE panel_settings ALTER COLUMN auto_reaction_enabled SET NOT NULL;

ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS auto_reaction_emoji text;
ALTER TABLE panel_settings ALTER COLUMN auto_reaction_emoji SET DEFAULT '';
UPDATE panel_settings SET auto_reaction_emoji = '' WHERE auto_reaction_emoji IS NULL;
ALTER TABLE panel_settings ALTER COLUMN auto_reaction_emoji SET NOT NULL;

NOTIFY pgrst, 'reload schema';

SELECT 'panel_settings auto-reaction columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'panel_settings'
  AND column_name IN ('auto_reaction_enabled', 'auto_reaction_emoji');
-- ─── PART 15 of 18 — 20261109000000_add_panel_settings_appearance.sql (Appearance columns) ───

-- The five Appearance settings columns. No earlier migration created them, so the writes
-- would be rejected and the customization would survive only in the process cache.
-- ADD COLUMN without a default preserves any existing value; only NULLs are backfilled,
-- and the defaults are '' / '{}' / false (text-only, no stored image).

ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS appearance_header_title text;
ALTER TABLE panel_settings ALTER COLUMN appearance_header_title SET DEFAULT '';
UPDATE panel_settings SET appearance_header_title = '' WHERE appearance_header_title IS NULL;
ALTER TABLE panel_settings ALTER COLUMN appearance_header_title SET NOT NULL;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS appearance_header_body text;
ALTER TABLE panel_settings ALTER COLUMN appearance_header_body SET DEFAULT '';
UPDATE panel_settings SET appearance_header_body = '' WHERE appearance_header_body IS NULL;
ALTER TABLE panel_settings ALTER COLUMN appearance_header_body SET NOT NULL;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS appearance_page_overrides jsonb;
ALTER TABLE panel_settings ALTER COLUMN appearance_page_overrides SET DEFAULT '{}'::jsonb;
UPDATE panel_settings SET appearance_page_overrides = '{}'::jsonb WHERE appearance_page_overrides IS NULL;
ALTER TABLE panel_settings ALTER COLUMN appearance_page_overrides SET NOT NULL;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS appearance_preview_enabled boolean;
ALTER TABLE panel_settings ALTER COLUMN appearance_preview_enabled SET DEFAULT false;
UPDATE panel_settings SET appearance_preview_enabled = false WHERE appearance_preview_enabled IS NULL;
ALTER TABLE panel_settings ALTER COLUMN appearance_preview_enabled SET NOT NULL;
ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS appearance_preview_image_key text;
ALTER TABLE panel_settings ALTER COLUMN appearance_preview_image_key SET DEFAULT '';
UPDATE panel_settings SET appearance_preview_image_key = '' WHERE appearance_preview_image_key IS NULL;
ALTER TABLE panel_settings ALTER COLUMN appearance_preview_image_key SET NOT NULL;
INSERT INTO panel_settings (key)
VALUES ('global')
ON CONFLICT (key) DO NOTHING;
ALTER TABLE panel_settings DROP CONSTRAINT IF EXISTS panel_settings_appearance_header_title_check;
ALTER TABLE panel_settings
    ADD CONSTRAINT panel_settings_appearance_header_title_check
    CHECK (length(appearance_header_title) <= 1024 AND position(chr(0) in appearance_header_title) = 0);
ALTER TABLE panel_settings DROP CONSTRAINT IF EXISTS panel_settings_appearance_header_body_check;
ALTER TABLE panel_settings
    ADD CONSTRAINT panel_settings_appearance_header_body_check
    CHECK (length(appearance_header_body) <= 1024 AND position(chr(0) in appearance_header_body) = 0);
ALTER TABLE panel_settings DROP CONSTRAINT IF EXISTS panel_settings_appearance_page_overrides_check;
ALTER TABLE panel_settings
    ADD CONSTRAINT panel_settings_appearance_page_overrides_check
    CHECK (jsonb_typeof(appearance_page_overrides) = 'object');
ALTER TABLE panel_settings DROP CONSTRAINT IF EXISTS panel_settings_appearance_preview_image_key_check;
ALTER TABLE panel_settings
    ADD CONSTRAINT panel_settings_appearance_preview_image_key_check
    CHECK (appearance_preview_image_key = '' OR appearance_preview_image_key ~ '^[A-Za-z0-9][A-Za-z0-9/_.-]*$');
NOTIFY pgrst, 'reload schema';


-- ─── PART 16 of 18 — 20261112000000_add_panel_settings_outbound_bandwidth.sql (bandwidth governor state) ───
-- 17. 20261112140000_add_panel_settings_intelligent_reaction.sql (Intelligent Reaction column)

ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS outbound_bandwidth_state jsonb;
ALTER TABLE panel_settings ALTER COLUMN outbound_bandwidth_state SET DEFAULT '{}'::jsonb;
UPDATE panel_settings SET outbound_bandwidth_state = '{}'::jsonb WHERE outbound_bandwidth_state IS NULL;
ALTER TABLE panel_settings ALTER COLUMN outbound_bandwidth_state SET NOT NULL;

ALTER TABLE panel_settings DROP CONSTRAINT IF EXISTS panel_settings_outbound_bandwidth_state_check;
ALTER TABLE panel_settings
    ADD CONSTRAINT panel_settings_outbound_bandwidth_state_check
    CHECK (jsonb_typeof(outbound_bandwidth_state) = 'object');

INSERT INTO panel_settings (key)
VALUES ('global')
ON CONFLICT (key) DO NOTHING;

NOTIFY pgrst, 'reload schema';

-- ─── PART 17 of 18 — 20261112140000_add_panel_settings_intelligent_reaction.sql (Intelligent Reaction column) ───

ALTER TABLE panel_settings ADD COLUMN IF NOT EXISTS intelligent_reaction_enabled boolean;
ALTER TABLE panel_settings ALTER COLUMN intelligent_reaction_enabled SET DEFAULT false;
UPDATE panel_settings SET intelligent_reaction_enabled = false WHERE intelligent_reaction_enabled IS NULL;
ALTER TABLE panel_settings ALTER COLUMN intelligent_reaction_enabled SET NOT NULL;

NOTIFY pgrst, 'reload schema';

SELECT 'panel_settings intelligent-reaction column' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'panel_settings'
  AND column_name  = 'intelligent_reaction_enabled';


-- ─── PART 18 of 18 — 20261114180758_create_history_schedules.sql (Scheduled History state) ───

/*
# Scheduled History state (Phase 3B)

ONE cumulative History state per (owner_id, peer_id). A row belongs to a durable
`ai_tasks` row and is deleted with it (`ON DELETE CASCADE`). The row owns the
approved baseline cursor, the scanned cursor, the summarized cursor, the bounded
cumulative summary, and the revision/version plus error metadata needed for an
atomic compare-and-set commit and restart recovery.

Lifecycle rules:

- `UNIQUE (owner_id, peer_id)` is the ownership invariant. A second schedule for
  the same owner and peer is refused while the state exists, regardless of the
  owning task's status (`active`, `paused`, `completed`, `failed`, `expired`).
- `status = 'deleted'` is accepted only as a legacy invariant-repair case: a row
  carrying it does not permanently block an explicit owner-authorized create,
  which reuses that row after resetting its cursors and summary.
- `baseline_cursor` is immutable after creation. `scanned_cursor` and
  `summarized_cursor` are Telegram message ids, are exclusive lower cursors for
  incremental retrieval, and may only advance together with a successful commit.
  `summarized_cursor <= scanned_cursor` is legal: content may be scanned (and
  explicitly skipped) without being summarized.
- The cumulative summary is text, never bytes in settings or occurrence
  metadata, and is hard-bounded to 32 KiB of UTF-8. An over-limit new summary
  must fail; the repository never truncates it.
- `revision` counts successful content revisions (including an explicit reset);
  `version` is the compare-and-set token and increments on every accepted write,
  including a recorded failure, so a stale commit can never overwrite newer
  state.

This migration is additive and idempotent. It creates no owner foreign key
because the repository has no owner table. It is service-role-only: RLS is
enabled with ZERO policies, every privilege is revoked from PUBLIC/anon/
authenticated, and exactly SELECT/INSERT/UPDATE/DELETE are granted to
service_role.

Applying this to Supabase is a manual owner action (SQL editor as `postgres`, or
the one-paste setup in DATABASE_ARCHITECTURE.md §31.3). No agent executes it.

Rollback (dependency-safe: no other object references this table):

    DROP TABLE IF EXISTS history_schedules;
*/

CREATE TABLE IF NOT EXISTS history_schedules (
    id                  bigserial    PRIMARY KEY,
    task_id             bigint       NOT NULL REFERENCES ai_tasks(id) ON DELETE CASCADE,
    owner_id            bigint       NOT NULL,
    peer_id             bigint       NOT NULL,
    status              text         NOT NULL DEFAULT 'active',
    baseline_cursor     bigint       NOT NULL DEFAULT 0,
    scanned_cursor      bigint       NOT NULL DEFAULT 0,
    summarized_cursor   bigint       NOT NULL DEFAULT 0,
    summary             text         NOT NULL DEFAULT '',
    revision            bigint       NOT NULL DEFAULT 0,
    version             integer      NOT NULL DEFAULT 1,
    last_error          text         NOT NULL DEFAULT '',
    last_error_at       timestamptz,
    last_committed_at   timestamptz,
    created_at          timestamptz  NOT NULL DEFAULT now(),
    updated_at          timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT history_schedules_owner_peer_key UNIQUE (owner_id, peer_id),
    CONSTRAINT history_schedules_peer_nonzero CHECK (peer_id <> 0),
    CONSTRAINT history_schedules_status_check CHECK (
        status IN ('active', 'paused', 'completed', 'failed', 'expired', 'deleted')
    ),
    CONSTRAINT history_schedules_baseline_nonnegative CHECK (baseline_cursor >= 0),
    CONSTRAINT history_schedules_scanned_nonnegative CHECK (scanned_cursor >= 0),
    CONSTRAINT history_schedules_summarized_nonnegative CHECK (summarized_cursor >= 0),
    CONSTRAINT history_schedules_cursor_order CHECK (
        baseline_cursor <= summarized_cursor
        AND summarized_cursor <= scanned_cursor
    ),
    CONSTRAINT history_schedules_summary_size CHECK (octet_length(summary) <= 32768),
    CONSTRAINT history_schedules_revision_nonnegative CHECK (revision >= 0),
    CONSTRAINT history_schedules_version_positive CHECK (version > 0),
    CONSTRAINT history_schedules_error_size CHECK (octet_length(last_error) <= 2048),
    CONSTRAINT history_schedules_error_pair CHECK (
        (last_error = '') = (last_error_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_history_schedules_task_id
    ON history_schedules (task_id);

ALTER TABLE history_schedules ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE history_schedules FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE history_schedules TO service_role;

COMMENT ON TABLE history_schedules IS
    'ONE cumulative scheduled-History state per (owner_id, peer_id), owned by an ai_tasks row and deleted with it. Service-role only: RLS is enabled with zero policies and every privilege is revoked from PUBLIC/anon/authenticated. Cursors advance only through a successful compare-and-set commit; failures never replace the previous summary or advance either cursor.';
COMMENT ON COLUMN history_schedules.baseline_cursor IS
    'Immutable exclusive lower bound chosen at creation. Messages at or below it are outside this schedule.';
COMMENT ON COLUMN history_schedules.scanned_cursor IS
    'Exclusive lower cursor through which content has been successfully processed or explicitly safely skipped.';
COMMENT ON COLUMN history_schedules.summarized_cursor IS
    'Exclusive lower cursor through which content is actually covered by the cumulative summary; never greater than scanned_cursor.';
COMMENT ON COLUMN history_schedules.summary IS
    'Cumulative summary, at most 32 KiB of UTF-8. Never truncated on write; an over-limit result fails.';
COMMENT ON COLUMN history_schedules.revision IS
    'Successful content revisions (summary/reset commits); a recorded failure does not change it.';
COMMENT ON COLUMN history_schedules.version IS
    'Compare-and-set token incremented by every accepted write, including a recorded failure.';
COMMENT ON COLUMN history_schedules.last_error IS
    'Bounded diagnostic from the last failed processing attempt; empty when no error is recorded.';
COMMENT ON COLUMN history_schedules.last_committed_at IS
    'Timestamp of the last successful summary commit; NULL until the first commit.';

NOTIFY pgrst, 'reload schema';

SELECT 'history_schedules table' AS check, count(*) AS present
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name   = 'history_schedules';

SELECT 'history_schedules columns' AS check, count(*) AS present
FROM information_schema.columns
WHERE table_schema = 'public'
  AND table_name   = 'history_schedules';

SELECT 'history_schedules policies' AS check, count(*) AS present
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename  = 'history_schedules';

```

### 31.4 Verification after the run

The block's canonical part ends with a drift report that runs **after `COMMIT`**
(§30.6): `missing_canonical_column` must come back **empty**, and any `WARNING`
line names a data-guarded constraint that a pre-existing row blocked. Its Save V2
parts each end with their own verification query (`missing_canonical_column` /
`missing_save_v2_index`: zero rows means the column / both indexes now exist), and
its Vault parts end with `NOTIFY pgrst, 'reload schema'`. Its TTS part ends with
its own count query over `information_schema.columns`, its Todo schedule-type
part ends with `NOTIFY pgrst, 'reload schema'` alone (it adds no column and no
index, so there is nothing for it to count), and its Todo steps part ends with
its own count query over `information_schema.tables` (zero rows would mean the
table was not created). Its Emoji & Reaction part (part 9) ends with two count
queries — one over `information_schema.tables` (all five emoji tables present)
and one over `information_schema.columns` (the two Phase 5
`emoji_categories` columns present). The functions, indexes and tables can be
confirmed read-only:

```sql
SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'public'
   AND p.proname IN ('api_credential_pool', 'stt_credential_pool',
                     'api_credential_list', 'api_credential_create',
                     'api_credential_replace_secret', 'api_credential_update',
                     'api_credential_delete')
 ORDER BY 1, 2;

SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = 'public'
   AND indexname IN ('idx_api_credentials_provider_order',
                     'idx_api_credentials_owner',
                     'uq_api_credentials_vault_secret',
                     'idx_saved_items_display_name_trgm',
                     'idx_saved_items_tags',
                     'idx_emoji_library_owner_created',
                     'idx_emoji_categories_owner_created',
                     'idx_emoji_mappings_owner_category_created')
 ORDER BY 1;

SELECT table_name, count(*) AS columns
  FROM information_schema.columns
 WHERE table_schema = 'public'
   AND table_name IN ('emoji_library', 'emoji_categories', 'emoji_mappings',
                      'emoji_state', 'emoji_chat_overrides')
 GROUP BY table_name
 ORDER BY table_name;
```

Its Private Message tables part (part 10) and its Anti-Edit / Anti-Delete part
(part 12) each end with two count queries over `information_schema.tables` and
`information_schema.columns` (their two tables and their columns present) plus a
read-only probe of the legacy `bot_settings` documents the feature read before
the migration; neither probe writes anything. The AED part's `aed_archive_entries`
count query covers all 25 of its columns, and its `aed_config` query covers all 5.
Its Private Message counter-reset part (part 11) is ALTER-only, so it ends with
three count queries: both new `private_message_config` columns in
`information_schema.columns`, the `private_message_senders.window_started_at`
column, and the `private_message_config_reset_interval_range` CHECK in
`information_schema.table_constraints`. Every one of these must return its full
count — a zero would mean the automatic counter reset is not representable and a
Private Message configuration save would be refused by the database.

Its Auto-Reaction part (part 14) ends with ONE read-only count query over
`information_schema.columns`; it must return **2**. A `0` would mean the
`panel_settings` Auto-Reaction setting still has no column and the toggle keeps
surviving only in the process cache.

Its Scheduled History part (part 18) ends with three read-only count queries
over `information_schema.tables` (the table), `information_schema.columns` (its
columns) and `pg_policies` (zero policies, proving the service-role-only
posture).

Its Private Message access-hardening part (part 13) ends with five read-only
count queries whose expected values are the posture itself: **0** client table
grants and **0** client column privileges (`PUBLIC`/`anon`/`authenticated` on
both tables), **0** rows in `pg_policies` for the two tables, **2** rows from the
`pg_class.relrowsecurity` probe (RLS enabled on both) and **8** service-role
grants (the four verbs × the two tables). Any non-zero in the first three, or a
short last two, means the live posture is not the intended one and the file must
be re-run. These queries read catalogs only; they change nothing.

Whether a given migration was already applied cannot be decided from this
repository, which is exactly why every statement in the block is idempotent.

### 31.5 Reversal

* **The Vault and Save V2 parts** — §29.15 reverses the five PART 2 management
  functions, §29.11 reverses the PART 1 table and both resolution functions, and
  the two Save V2 migrations state their own reversal in their headers
  (`ALTER TABLE saved_items DROP COLUMN IF EXISTS display_name;` and
  `DROP INDEX IF EXISTS idx_saved_items_display_name_trgm, idx_saved_items_tags;`).
  None of them drops `supabase_vault`, deletes a Vault secret, or rewrites a row.
* **The TTS settings part** — `ALTER TABLE ai_config DROP COLUMN IF EXISTS
  tts_voice;` / `tts_model` / `tts_provider;` (stated in the migration's own header).
  Dropping them loses the stored selection only: `get_config` then serves the
  defaults, i.e. the default provider and its default model and voice.
* **The Todo schedule type part** — reversible only while **no** `ai_tasks` row
  has `schedule_type = 'todo'`: narrowing the enum again fails validation on
  such a row, and `ai_tasks_actions_count` must stay conditional while a
  zero-action row exists. The two `DROP CONSTRAINT IF EXISTS` / `ADD
  CONSTRAINT` pairs in the migration's own header (`… todo_schedule_type.sql`,
  *Rollback*) restore the exact pre-migration constraints. No row is deleted.
* **The Todo steps part** — `DROP TABLE IF EXISTS todo_steps;` (stated in the
  migration's own header). It destroys the step rows only: the Todos
  themselves are untouched and keep working, and only their step lists are
  lost. No other table, column, policy or grant is affected.
* **The Private Message Management part** — `DROP TABLE IF EXISTS
  private_message_senders;` then `DROP TABLE IF EXISTS private_message_config;`
  (stated in the migration's own header). It destroys the owner's configuration
  and the per-person counters only: the Phase-1 `bot_settings` document is NOT
  touched, so the previous configuration is still there, the feature reports
  honestly that its durable store is missing and stays OFF, and no other table,
  column, index, policy, grant or row is affected.
* **The Private Message counter-reset part** — reversible only while no stored
  `ai_counter_reset_seconds` value is outside 60..31536000 (the constraint's own
  bounds, so in practice always): the migration's header states the rollback as
  `DROP CONSTRAINT IF EXISTS private_message_config_reset_interval_range;`,
  then `DROP COLUMN IF EXISTS ai_counter_reset_seconds`, `ai_counter_reset_enabled`
  and `window_started_at`. It destroys the automatic-reset configuration and every
  person's window anchor only — the counters themselves (`ai_replies_used`,
  `last_ai_reply_at`) are preserved and keep working with the manual reset edge,
  and no other table, column, index, policy, grant or row is affected. Dropping
  the columns is *not* part of the setup block; it is a separate owner action.
* **The Private Message access-hardening part** — its reversal is stated in the
  migration's own header and it is deliberately a **SECURITY REGRESSION**, not a
  repair: `GRANT SELECT ON private_message_config TO anon, authenticated;` and
  `… private_message_senders …` plus the two `CREATE POLICY
  "anon_select_private_message_*" … FOR SELECT TO anon, authenticated USING
  (true);` statements. Restoring it re-opens the exposure this part closed. No
  table, column, index, constraint, row or stored value is touched in either
  direction.
* **The Anti-Edit / Anti-Delete part** — `DROP TABLE IF EXISTS
  aed_archive_entries;` then `DROP TABLE IF EXISTS aed_config;` (stated in the
  migration's own header). It destroys the owner's dedicated configuration and
  the archive rows only: the Phase-1 `bot_settings` shard documents are NOT
  touched, so the pre-migration archive is still there, the feature reports
  honestly that its durable store is missing and stays OFF, and no other table,
  column, index, policy, grant or row is affected. The tables were never applied
  anywhere by this repository, so this reversal has never been executed either.
* **The Emoji & Reaction part** — `DROP TABLE IF EXISTS` for the five tables
  in reverse dependency order (`emoji_chat_overrides`, `emoji_state`,
  `emoji_mappings`, `emoji_categories`, `emoji_library`; stated in the
  migration's own header). It destroys the owner's emoji library, categories,
  mappings and replacement state only: no existing table, column, index,
  policy, grant or row is affected, and the feature keeps starting on the
  in-memory fallback while its durable reads/writes report the failure
  honestly. The five tables were never applied anywhere by this repository, so
  this reversal has never been executed either.
* **The Auto-Reaction part** — `ALTER TABLE panel_settings DROP COLUMN IF EXISTS
  auto_reaction_emoji;` then `… auto_reaction_enabled;` (stated in the
  migration's own header). It destroys the stored toggle and emoji only: every
  other `panel_settings` value is untouched, the setting reverts to the
  in-memory cache (OFF after a restart), and `auto_reaction_service` keeps
  working with the default OFF state.
* **The Scheduled History part** — `DROP TABLE IF EXISTS history_schedules;`
  (stated in the migration's own header). It destroys the cumulative history
  state only; the owning `ai_tasks` rows are untouched, and no other table,
  column, index, policy, grant or row is affected. No agent has executed it.
* **The reconciliation part** — §30.9. The reconciliation is additive and has no
  safe automatic rollback; the only destructive cleanup in this repository is the
  explicitly OPTIONAL, owner-gated §30.10.

### 31.6 What this section does not claim

* It is not a substitute for executing the SQL: **no database was contacted and no
  statement of §31.3 was run** against any Supabase project by the coding agent.
* It does not assert the live database state, and it does not change §29 or §30:
  the per-object contracts, the byte-identical snapshot copies and the
  credential-vault documentation all stay exactly as they were.
* Its §31.1/§31.2 documentation and the part 8/part 9/part 10/part 11/
  part 12/part 13 embeds change no runtime behaviour, provider, handler,
  service, dependency or environment variable, and add no configuration store
  and no second secret path. The ONE table the block's Todo steps part creates (`todo_steps`) is the
  documented additive schema change of the multi-step phase itself (§15), the
  five tables the Emoji & Reaction part creates are that feature's own
  documented persistence (§32), the two tables the Private Message part creates
  and the three columns part 11 adds are that feature's own documented
  persistence (§33), and the two tables the Anti-Edit / Anti-Delete part creates
  are that feature's own documented persistence (§34) — not changes this
  documentation pass introduced silently. Part 13 creates nothing: it only
  revokes client privileges, drops the named permissive policies and grants the
  four backend verbs to `service_role`, which is the posture §33.4 documents and
  the backend already relied on (its one client is built from
  `SUPABASE_SERVICE_ROLE_KEY`). Apart from part 8's `todo_steps.task_id →
  ai_tasks(id) ON DELETE CASCADE` foreign key, the last six parts add no foreign
  key, no trigger, no function and no seed row; only part 11 alters an existing
  table's shape (columns and one CHECK), and part 13 alters only access, not
  shape.
* **It now closes the last known column gap.** `settings_service` writes
  `panel_settings.auto_reaction_enabled` and `auto_reaction_emoji` (the
  Auto-Reaction setting read by `auto_reaction_service.process_outgoing_message`)
  and no migration created them; part 14 is that additive migration, so the
  single paste now establishes the pair with the same types, defaults and
  empty-string semantics the application uses. Every table, column, index,
  constraint, function, grant and policy the current code addresses is therefore
  in the block. Whether the LIVE project has received the part is still an owner
  action (§31.4).
* The §31.1 reconciliation matrix is documentation derived from the repository
  files (migrations, source, tests); it was verified statically — statement
  identity and semantic equivalence — and **no SQL was executed against any
  database** to produce it.

---

## 1. Overview

The migrations in `supabase/migrations/` create **28 tables** in the
`public` schema: 6 core LifeOS/configuration tables, 10 AI/automation tables
and 12 feature tables. One further table name, `ai_preferences`, exists only as
a repository interface (`backend/ai/database/preferences_repository.py`); it has
**no migration and no producer**, so it is NOT part of the schema the migrations
establish (§14, §19.17). `ai_usage`, `ai_provider_stats`, `ai_tasks` and
`ai_task_occurrences` are created by their own `20260827…`/`20260829…`
migrations, which part 1 of the one-paste setup (§31.3) absorbs.
The exact status of every table is in [§19](#19-known-inconsistencies),
[§22](#22-migration-status), and [§25](#25-self-bot-persistent-state-inventory).

### Core Tables

| Table | Purpose | PK | Used by |
|---|---|---|---|
| `saved_items` | Media save records (forward + deep) | `id` (bigserial) | `db/client.py`, `save_service`, `retrieve_service`, `delete_service`, `discover_service`, `database_service`, `organize_service`, `web/app` |
| `bio_state` | Bio cron engine state per owner | `id` (bigserial) | `db/client.py`, `bio_service`, `bio/engine`, `organize_service`, `web/app` |
| `username_state` | Username cron engine state per owner | `id` (bigserial) | `db/client.py`, `username_service`, `username/engine` |
| `bot_logs` | Structured activity log | `id` (bigserial) | `db/client.py` (via `log()`), nearly every service, `web/app` |
| `panel_settings` | Glass Panel configuration (column-per-setting, singleton `key='global'`) | `key` (text) | `panel_settings_repository`, `settings_service`, `web/app` |
| `bot_settings` | Key-value JSON documents that predate the column model; still live for `ghost_seen_allowed_chats`, the AED legacy shards, the Private Message Phase-1 document and the Test Modules snapshot | `key` (text) | `ghost_seen_v2`, `settings_document_state`/`settings_document_write` (`db/client.py`), `ai/test_snapshot.py`, AED + Private Message services |

### AI Tables

| Table | Purpose | PK | Used by |
|---|---|---|---|
| `ai_config` | Per-owner AI configuration (provider, model, triggers, settings) | `id` (bigserial) | `ai/config_store.py`, `bot/handlers/ai_trigger.py`, `bot/handlers/ai.py`, `web/app` |
| `ai_sessions` | AI conversation session metadata | `id` (bigserial); `session_id` UNIQUE (not the PK — §19.19) | `ai/persistence.py`, `ai/database/session_repository.py` |
| `ai_messages` | Individual AI messages within a session | `id` (bigserial) | `ai/persistence.py`, `ai/database/message_repository.py` |
| `ai_memories` | Three-tier memory (short, long, permanent) | `id` (bigserial) | `ai/persistence.py`, `ai/database/memory_repository.py` |
| `ai_tool_history` | Log of every tool call the AI made | `id` (bigserial) | `ai/persistence.py`, `ai/database/tool_history_repository.py` |
| `ai_provider_stats` | Per-provider aggregate statistics | `(provider_name, owner_id)` | `ai/database/provider_stats_repository.py` |
| `ai_usage` | Per-request token usage log | `id` (bigserial) | `ai/database/usage_repository.py`, `usage_recorder` |
| `ai_tasks` | Scheduled/event/todo task definitions and their actions | `id` (bigserial) | `ai/database/task_repository.py`, the scheduler |
| `ai_task_occurrences` | Per-occurrence execution ledger (RUNNING/WAITING/etc.) | `id` (bigserial) | `ai/database/task_repository.py`, the scheduler |
| `todo_steps` | Ordered steps of ONE `ai_tasks` todo row | `id` (bigserial) | `ai/database/task_repository.py` |

### Feature Tables (all created by their own additive migrations)

| Table | Migration | Code usage | Status |
|---|---|---|---|
| `ghost_chats` | `20260822090000` | none | **Unused** — no code reads or writes it (§19.12). |
| `emoji_library`, `emoji_categories`, `emoji_mappings`, `emoji_state`, `emoji_chat_overrides` | `20260928000001` | Emoji services + Glass UI | **MANUAL-ONLY** — §31.3 part 9; see §32. |
| `private_message_config`, `private_message_senders` | `20260929000001` + `20261016000001` + `20261020144423` | `private_message_service`, `db/client.py` | **MANUAL-ONLY** — §31.3 parts 10/11/13; see §33. |
| `aed_config`, `aed_archive_entries` | `20261017000001` | `anti_edit_delete_service`, `db/client.py` | **MANUAL-ONLY** — §31.3 part 12; see §34. |
| `api_credentials` | `20260919000001` + `20260919000002` | credential-vault code (§29); secrets live in Supabase Vault, never in this table | **MANUAL-ONLY** — §31.3 parts 2/3; see §29. |
| `history_schedules` | `20261114180758` | `TaskRepository` history-schedule primitives (Phase 3B) | **APPLIED** (remote version `20261114180758`, 2026-11-14) — §31.3 part 18; see §16.1. The repository filename now matches the recorded remote version. Live structure, constraints, RLS/grants, sequence privileges and a transactional CAS probe were verified; the probe was rolled back with no row left behind. The owner wizard and registered `scheduled_history` action are implemented; live scheduled execution remains unverified. |
| `ai_preferences` | none | repository interface + in-memory only | Specified (§14), **no producer, no migration**. |

### Emoji & Reaction Tables (MANUAL-ONLY migration)

The Emoji & Reaction feature (premium/custom emoji replacement + reactions,
§32) persists through five dedicated tables created by
`20260928000001_create_emoji_reaction_tables.sql` — part 9 of the ONE setup
script in §31.3:

| Table | Purpose | PK / identity | Code usage |
|---|---|---|---|
| `emoji_library` | The owner's premium-emoji definitions | `id` (bigserial); `UNIQUE (owner_id, document_id)` | `db/client.py` emoji helpers, `emoji_library_service`, `emoji_category_service`, `emoji_replacement_service`, the Emoji Glass UI |
| `emoji_categories` | The owner's categories (ordinary + Custom) | `id` (bigserial); `UNIQUE (owner_id, name)` | `emoji_category_service`, the Emoji Glass UI |
| `emoji_mappings` | `simple emoji → library entry`, per category | `id` (bigserial); `UNIQUE (owner_id, category_id, simple_emoji)` | `emoji_category_service`, `emoji_replacement_service`, `emoji_transformer` |
| `emoji_state` | ONE global replacement-state row per owner | `owner_id` | `emoji_state_service`, `emoji_replacement_service` |
| `emoji_chat_overrides` | Per-chat category overrides — **implemented, NOT owner-approved** (§32.6) | `(owner_id, chat_id)` | `emoji_state_service` (the approved behaviour is global-only) |

Status: **MANUAL-ONLY — never applied anywhere.** The migration file exists and
part 9 of §31.3 carries its SQL verbatim; until the owner runs that block, a
configured Supabase reports honest durable-store failures and the feature runs
on the in-memory fallback (§20). Owner decision (2026-10-07): the approved
Active Category scope of this feature is **GLOBAL-ONLY** — the effective
category comes from `emoji_state.global_default_category_id` alone, and the
per-chat override path is implemented-but-not-approved (§32.6,
`ROADMAP.md` §34).

### Access Model

All access goes through the Supabase PostgREST API via the `supabase-py`
client. The backend uses the **service-role key**, which bypasses RLS.
The frontend reads via the backend API — it never touches Supabase
directly.

---

## 2. saved_items

Stores metadata for every media save operation. Deep Save is the ONLY
save method in the current code (`save_service.py::execute_save` always
writes `save_type='deep'`); the `'forward'` value exists only for the
column CHECK constraint and legacy rows. `forward_messages` exists
exclusively inside retrieval (`retrieve_service.do_retrieve`), never in
the Save path (see AGENTS.md §6).

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `save_code` | `text` | NO | — | Compact code, format `S` + 4 chars (e.g. `S0001`; random `SXXXX` on collision), generated by `db/client.py::get_next_save_code`. Unique. The legacy `SV-NNNNNN` format was retired by the short-code redesign; historical rows keep their original codes. |
| `save_type` | `text` | NO | — | `'forward'` or `'deep'`. CHECK constraint enforced. |
| `origin_chat_id` | `bigint` | YES | — | Telegram chat ID where the message originated |
| `origin_msg_id` | `bigint` | YES | — | Telegram message ID of the original message |
| `saved_chat_id` | `bigint` | YES | — | Telegram chat ID where the message was saved |
| `saved_msg_id` | `bigint` | YES | — | Telegram message ID of the saved message |
| `sender_name` | `text` | YES | — | Display name of the original sender |
| `sender_id` | `bigint` | YES | — | Telegram user ID of the original sender |
| `mime_type` | `text` | YES | — | MIME type of the media (e.g. `image/jpeg`) |
| `file_id` | `text` | YES | — | Telegram file ID |
| `file_size` | `bigint` | YES | — | File size in bytes |
| `media_type` | `text` | YES | — | Human-readable media type label (Photo, Video, etc.) |
| `display_name` | `text` | YES | — | **Owner-supplied name** for the item (e.g. `University Weekly Schedule — Semester Two`). Added by `20260921000001_add_saved_items_display_name.sql` — part 4 of the one-paste setup (§31.3). `NULL` = the owner gave no name: display falls back to the source filename and then to `media_type`. Never auto-filled and never LLM-generated; independent of `save_code`, `caption` and `file_name` (see *User-facing metadata* below). Searched by the saved-item resolver (`retrieve_service.resolve_saved_items`). |
| `tags` | `text[]` | YES | `'{}'` | **Owner-supplied semantic tags** (e.g. `{university, semester-2}`). Since Save V2 the column holds only what the owner provided — a save with no tags stores `'{}'` — while the machine-generated hashtags (`#saved`, `#saved_photo`, …) are rendered into `caption` instead. Historical rows keep the hashtags they were saved with; nothing is backfilled or rewritten, and a `#`-prefixed entry is not an owner tag (see *User-facing metadata* below). Searched by the saved-item resolver as whole-tag equality. |
| `caption` | `text` | YES | — | Caption attached to the saved message |

### User-facing metadata — Save V2 part 1 (owner-supplied name and tags)

Save V2 separates four concepts that were previously conflated:

| Concept | Where it lives | Mutability |
|---|---|---|
| Internal identity | `save_code` (`S` + 4 chars, UNIQUE) | **immutable** — no code path updates it, and naming/renaming never touches it |
| The SOURCE file's own name | `file_name` (Telegram's filename, or the generated `photo_<code>.jpg` / `<code>.bin`) | technical metadata; still not written by `execute_save` |
| The owner's name for the item | `display_name` | owner-editable; never invented |
| The owner's semantic tags | `tags` | owner-editable; never invented |

- **One representation, one writer.** `backend/services/save_service.py::SaveMetadata` (`display_name`, `tags`) is the single metadata object, and `execute_save(..., metadata=…)` is the only writer of both columns. The Glass Save panel and the AI `SaveTool` are thin adapters over that same pipeline — no second metadata type, no second store, no second writer.
- **`NULL`/`'{}'` are meanings, not gaps.** No name is stored as `NULL` (never `''`), no tags as `'{}'`. Nothing is inferred from the caption, the filename or the media type, and nothing is generated by a model.
- **Normalization is deterministic and shared** (`normalize_display_name`, `normalize_tags`): trim plus collapse of internal whitespace; empty/whitespace-only input means “no value”; tags are deduped case-insensitively (the owner's spelling is preserved) with a bounded count (`10`) and per-tag length (`40`); a name is bounded at `120` characters. Anything over a bound is **refused, never truncated** — invalid metadata cancels the save before any download or upload. Matching-time folding of Arabic/Persian letter variants is deliberately NOT applied to storage; it belongs to the retrieval phase.
- **Deploy order.** `execute_save` omits the `display_name` key entirely when the owner gave no name, so every metadata-less save keeps working against a database that has not applied the migration yet (PostgREST rejects an insert naming an unknown column). A save *with* a name requires the column: without it the insert fails honestly and the name is never silently lost. Apply `20260921000001_add_saved_items_display_name.sql` before any surface starts offering names.
- **Indexing is deliberately deferred.** No query reads `display_name` or `tags` yet, so this phase adds no index. When the retrieval phase starts matching on them the only indexes worth adding are `(owner_id, display_name)` btree and a GIN index on `tags`.
- **Retrieval, search, ambiguity handling and the management UI are NOT part of this phase.** `save_code` remains the only handle any current query uses.
| `owner_id` | `bigint` | NO | `0` | Telegram user ID of the bot owner |
| `created_at` | `timestamptz` | NO | `now()` | When the save was created |

### Dead Columns (exist in migrations, never used by code)

| Column | SQL Type | Added by | Notes |
|---|---|---|---|
| `short_code` | `text` | `20260718143752` | Never read or written by any Python module. Orphan trigram indexes depend on it. Must be dropped in a future cleanup migration along with its dependent indexes. |
| `file_name` | `text` | `20260718143752` | Never included in the insert payload built by `save_service.py`. Orphan trigram indexes depend on it. Must be dropped in a future cleanup migration. |

### Indexes

| Index | Columns | Type | Notes |
|---|---|---|---|
| `saved_items_pkey` | `id` | btree (PK) | |
| `saved_items_save_code_key` | `save_code` | btree (UNIQUE) | |
| `idx_saved_items_owner` | `owner_id` | btree | |
| `idx_saved_items_created_at` | `created_at` | btree | |
| `idx_saved_items_save_type` | `save_type` | btree | |
| `idx_saved_items_owner_created` | `(owner_id, created_at)` | btree | Added by migration `20260718143752`. Composite index for `list_saves` + `list_recent_saves` queries, and the owner filter + `created_at DESC` ordering of the Save V2 resolver. |
| `idx_saved_items_display_name_trgm` | `display_name` | GIN (trigram) | Save V2 — supports the resolver's owner-scoped `display_name ILIKE '%token%'` prefilter. Added by `20260922000001_add_saved_items_search_indexes.sql` — part 5 of the one-paste setup (§31.3). Requires `pg_trgm` (already enabled by the canonical script). |
| `idx_saved_items_tags` | `tags` | GIN | Save V2 — supports the resolver's whole-tag containment (`tags.cs.{term}`). Added by the same migration (part 5 of the one-paste setup, §31.3). |

### Dead Indexes (depend on dead columns, should be dropped)

| Index | Columns | Type | Notes |
|---|---|---|---|
| `idx_saved_items_caption_trgm` | `caption` | GIN (trigram) | Depends on `pg_trgm` extension. Only useful if full-text search on `caption` is implemented — it is not. |
| `idx_saved_items_file_name_trgm` | `file_name` | GIN (trigram) | Depends on dead `file_name` column. |
| `idx_saved_items_save_code_trgm` | `save_code` | GIN (trigram) | Redundant — `save_code` already has a unique btree index. |
| `idx_saved_items_short_code_trgm` | `short_code` | GIN (trigram) | Depends on dead `short_code` column. |
| `idx_saved_items_mime_trgm` | `mime_type` | GIN (trigram) | No search query uses trigram on `mime_type`. (Documented as `idx_saved_items_mime_type_trgm` before the drift repair; the SQL name is authoritative.) |

### CHECK Constraints

- `saved_items_save_type_check`: `save_type IN ('forward', 'deep')`

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Repository

**`backend/db/client.py`** — all CRUD via `insert_save`, `query_save`,
`list_saves`, `list_recent_saves`, `search_saves`, `delete_save_row`,
`update_save_field`, `count_saves`, `list_all_saves`, `cleanup_orphans`,
`get_stats`, `get_next_save_code`.

**`backend/services/save_service.py`** — builds the insert payload with
all live columns (including `display_name` and the owner's `tags`, both carried
by `SaveMetadata`), calls `insert_save`. It is the only writer of those two
columns.

---

## 3. bio_state

Singleton bio engine state per owner. One row per owner (enforced by
UNIQUE constraint on `owner_id`).

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | `0` | Telegram user ID of the bot owner. UNIQUE. |
| `template` | `text` | NO | `'🕒 {time} \| 💭 {mood}'` | Bio template with `{time}`, `{mood}`, `{text}` tokens |
| `mood` | `text` | NO | `'😊'` | Current mood value |
| `custom_text` | `text` | NO | `''` | Custom text for `{text}` token |
| `is_active` | `boolean` | NO | `false` | Whether the bio cron is running |
| `last_bio` | `text` | YES | — | Last successfully rendered bio string |
| `updated_at` | `timestamptz` | NO | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `bio_state_pkey` | `id` | btree (PK) |
| `bio_state_owner_id_key` | `owner_id` | btree (UNIQUE) |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.

### Repository

**`backend/db/client.py`** — `get_bio_state`, `get_or_create_bio_state`,
`update_bio_state`.

**Defaults from code** (`get_or_create_bio_state`):
template `'🕒 {time} | 💭 {mood}'`, mood `'😊'`, custom_text `''`,
is_active `false`, last_bio `''`.

---

## 4. username_state

Singleton username engine state per owner. Mirrors `bio_state` in
structure but controls the Telegram `first_name` field instead of the
`about` field. Completely independent from the Bio Engine.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | `0` | Telegram user ID of the bot owner. UNIQUE. |
| `template` | `text` | NO | `'{time} \| {mood}'` | Username template with `{time}`, `{mood}`, `{text}` tokens |
| `mood` | `text` | NO | `'😊'` | Current mood value |
| `custom_text` | `text` | NO | `''` | Custom text for `{text}` token |
| `is_active` | `boolean` | NO | `false` | Whether the username cron is running |
| `last_name` | `text` | NO | `''` | Last successfully rendered username string |
| `updated_at` | `timestamptz` | NO | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `username_state_pkey` | `id` | btree (PK) |
| `username_state_owner_id_key` | `owner_id` | btree (UNIQUE) |
| `idx_username_state_owner` | `owner_id` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.

### Repository

**`backend/db/client.py`** — `get_username_state`,
`get_or_create_username_state`, `update_username_state`.

**Defaults from code** (`get_or_create_username_state`):
template `'{time} | {mood}'`, mood `'😊'`, custom_text `''`,
is_active `false`, last_name `''`.

---

## 5. bot_logs

Structured activity log.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | `0` | Telegram user ID of the bot owner |
| `level` | `text` | NO | `'INFO'` | Log level: `INFO`, `WARN`, `ERROR` |
| `message` | `text` | NO | — | Log message |
| `context` | `jsonb` | YES | — | Structured context (JSON) |
| `created_at` | `timestamptz` | NO | `now()` | When the log entry was created |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `bot_logs_pkey` | `id` | btree (PK) |
| `idx_bot_logs_owner` | `owner_id` | btree |
| `idx_bot_logs_created_at` | `created_at` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.

### Repository

**`backend/db/client.py`** — `log`, `count_logs`, `list_logs`,
`clean_logs`.

---

## 6. panel_settings

Glass Panel configuration. Singleton row (key = `"global"`). Uses a
**column-per-setting** model — each setting is a real typed column, not
a key-value store.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `key` | `text` | NO | — | Primary key, always `"global"` |
| `auto_close_enabled` | `boolean` | NO | `true` | Whether panels auto-close |
| `auto_close_delay` | `integer` | NO | `120` | Auto-close delay in seconds |
| `max_deep_save_mb` | `integer` | NO | `50` | Max file size for deep save (MB) |
| `delete_batch_size` | `integer` | NO | `100` | Batch size for message deletion |
| `log_retention_days` | `integer` | NO | `7` | Days to retain logs |
| `panel_timeout_seconds` | `integer` | NO | `300` | Panel timeout in seconds |
| `allow_multiple_panels` | `boolean` | NO | `false` | Allow multiple simultaneous panels |
| `reuse_existing_panel` | `boolean` | NO | `true` | Reuse an existing panel instead of creating new |
| `language` | `text` | NO | `'en'` | Language code |
| `debug_callbacks` | `boolean` | NO | `false` | Debug callback tracing |
| `owner_only` | `boolean` | NO | `true` | Restrict commands to owner only |
| `dashboard_font` | `text` | NO | `'default'` | Glass UI / dashboard font key — one of `FONT_KEYS` in `backend/helper/font_style.py` (`DASHBOARD_FONTS` == `FONT_KEYS`); never free-text CSS |
| `auto_reaction_enabled` | `boolean` | NO | `false` | Auto-Reaction setting (Emoji Stage 1) — whether the owner has enabled automatic reactions to their own outgoing messages. The setting is stored/read through `settings_service` and consumed by `auto_reaction_service.process_outgoing_message`. Created by `20261020160000_add_panel_settings_auto_reaction_settings.sql` — part 14 of the one-paste setup (§31.3). FALSE is the OFF default: applying the schema can never enable a reaction |
| `auto_reaction_emoji` | `text` | NO | `''` | Auto-Reaction setting (Emoji Stage 2) — the exact Telegram reaction emoji the owner selected through the General panel selector, stored/read through `settings_service` and consumed by `auto_reaction_service.process_outgoing_message`. Created by the same migration — part 14 of the one-paste setup (§31.3). `''` is "none selected"; any other value is the exact Telegram reaction emoji |
| `appearance_header_title` | `text` | NO | `''` | Appearance: the shared global header title shown above every customizable main page. `''` = built-in default. Written/read only through `settings_service`, composed by `appearance_service`. Part 15 of §31.3 |
| `appearance_header_body` | `text` | NO | `''` | Appearance: the shared global header description. `''` = built-in default. Part 15 of §31.3 |
| `appearance_page_overrides` | `jsonb` | NO | `'{}'` | Appearance: per-main-page text overrides; only the eligible top-level pages are accepted, and an absent field keeps the page's own default. Part 15 of §31.3 |
| `appearance_preview_enabled` | `boolean` | NO | `false` | Appearance: the independent preview-image switch. OFF retains the stored image and renders a genuinely text-only panel. Part 15 of §31.3 |
| `appearance_preview_image_key` | `text` | NO | `''` | Appearance: the durable Supabase Storage OBJECT KEY of the preview image (never bytes, never a signed/expiring URL). `''` = no image. Part 15 of §31.3 |
| `outbound_bandwidth_state` | `jsonb` | NO | `'{}'` | Outbound bandwidth governor accounting: `{version, daily:{period,bytes}, monthly:{period,bytes}}` for the CURRENT UTC day/month; older periods read as zero and are pruned on the next reservation. Written only by `outbound_bandwidth_service.reserve_outbound_bytes` through `panel_settings_repository`; read by the governor and by the read-only Settings → Bandwidth Usage panel. Part 16 of §31.3 |
| `intelligent_reaction_enabled` | `boolean` | NO | `false` | Intelligent Reaction: the independent, OFF-by-default switch for the AI-driven per-message reaction mode. Never reads `auto_reaction_emoji`; mutually exclusive with `auto_reaction_enabled`. Written/read through `settings_service`, consumed by `intelligent_reaction_service.process_outgoing_message`. Created by `20261112140000_add_panel_settings_intelligent_reaction.sql` — part 17 of §31.3 |
| `intelligent_reaction_probability` | `integer` | NO | `25` | Intelligent Reaction: the OWNER's fixed reaction percentage, 0–100 inclusive, enforced by a CHECK constraint. Read for every eligible outgoing message, so a saved change applies to the next message without a restart. The AI never decides or overrides it: the model only picks a reaction from Telegram's catalog (or none). 0% never reacts and costs no catalog/AI call; 100% always reacts; every other value performs exactly one independent draw per message. Created by `20261112160000_add_panel_settings_intelligent_reaction_probability.sql` (additive, post-reconciliation; §31.1) and needed by the running backend |
| `ghost_seen_retention_seconds` | `bigint` | NO | `2592000` | Ghost Seen registry retention window in seconds (30 min–365 days); presets include sub-day durations |
| `update_stale_seconds` | `integer` | NO | `300` | Update staleness threshold (seconds) |
| `updated_at` | `timestamptz` | YES | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `panel_settings_pkey` | `key` | btree (PK) |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.

### Repository

**`backend/services/panel_settings_repository.py`** — `load`,
`update_field`, `update_fields`, `reload`.

**`backend/services/settings_service.py`** — cache-first reads,
write-through cache, **21 typed getters + 21 typed setters**, per-setting
validators (`auto_close_enabled`, `auto_close_delay`, `max_deep_save_mb`,
`delete_batch_size`, `log_retention_days`, `panel_timeout_seconds`,
`allow_multiple_panels`, `reuse_existing_panel`, `language`,
`debug_callbacks`, `owner_only`, `dashboard_font`,
`auto_reaction_enabled`, `auto_reaction_emoji`, `intelligent_reaction_enabled`,
`intelligent_reaction_probability`,
and the five Appearance
accessors `appearance_header_title`, `appearance_header_body`,
`appearance_page_overrides`, `appearance_preview_enabled`,
`appearance_preview_image_key`). `ghost_seen_retention_seconds` and
`update_stale_seconds` are the only two of the 23 setting columns with **no
accessor and no production consumer** (see §19.13, §19.14). See
[§17 Panel Database](#17-panel-database) for the cache/validation model.

### Migration Status

The initial migration (`20260726143924`) created only 3 columns
(`key`, `auto_close_enabled`, `updated_at`). A later migration
(`20260730210551`) added `update_stale_seconds`. The remaining 10
columns were supposed to be added by migrations
`20260730220000_panel_settings_column_model.sql` and
`20260730230000_panel_settings_full_13_columns.sql`, but **these
migration files do not exist** in the repository. Migration
`20260827000001_add_missing_panel_settings_columns.sql` now adds all
10 missing columns (idempotent, with CHECK constraints mirroring the
`settings_service` validators) — embedded in part 1 of the one-paste setup
(§31.3). Migration
`20260823120000_add_dashboard_font_and_ghost_seen_settings.sql`
(idempotent) covers `dashboard_font` and (originally)
`ghost_seen_retention_days`; it was applied to the live database and
verified by the project owner. The follow-up migration
`20260823130000_ghost_seen_retention_duration.sql` (idempotent)
replaces the days column with `ghost_seen_retention_seconds`
(backfilling `days × 86400`) to support sub-day retention windows; it is
also embedded in part 1 of the one-paste setup (§31.3), which carries only the
final `ghost_seen_retention_seconds` shape. See [§22](#22-migration-status) and
[§19](#19-known-inconsistencies).

**Auto-Reaction (Emoji Stage 1 + 2) — migration `20261020160000_add_panel_settings_auto_reaction_settings.sql`:**
the two settings columns are
`panel_settings.auto_reaction_enabled boolean NOT NULL DEFAULT false`
(mirroring the `settings_service` `_validate_bool` validator) and
`panel_settings.auto_reaction_emoji text NOT NULL DEFAULT ''` (the exact
Telegram reaction emoji, with `''` meaning "none selected"). No earlier
migration created them, which is why the setting previously survived only in
the process cache and reset on every redeploy (§31.6). The migration adds each
column WITHOUT a default first (so an existing column keeps its stored value),
then binds the final default, backfills only `NULL`s and applies `NOT NULL`;
it is additive, idempotent and can never enable a reaction. It is embedded as
**part 14 of the one-paste setup (§31.3)** — there is no separate snippet to
apply. No CHECK is added on purpose: `settings_service` is the authority on the
valid setting values, exactly as for every other `panel_settings` column.

**Appearance — migration `20261109000000_add_panel_settings_appearance.sql`:**
the five Appearance columns (`appearance_header_title text NOT NULL DEFAULT ''`,
`appearance_header_body text NOT NULL DEFAULT ''`,
`appearance_page_overrides jsonb NOT NULL DEFAULT '{}'`,
`appearance_preview_enabled boolean NOT NULL DEFAULT false`,
`appearance_preview_image_key text NOT NULL DEFAULT ''`) are added the same
way (add without a default, bind the default, backfill only `NULL`s, then
`NOT NULL`) and with the same idempotent `('global')` seed. Unlike the
Auto-Reaction pair this migration DOES add CHECKs that mirror the service
boundaries: `length(...) <= 1024` and no NUL on both text columns,
`jsonb_typeof(appearance_page_overrides) = 'object'`, and
`appearance_preview_image_key = '' OR appearance_preview_image_key ~
'^[A-Za-z0-9][A-Za-z0-9/_.-]*$'`. It is **part 15 of §31.3** and adds no
table, index, policy or grant. The gallery itself is not in the database: the
image objects live in a dedicated private Supabase Storage bucket and the
column stores only the selected object key (§35).

### Removed / phantom columns

The following columns were referenced in older documentation or the
`bot_settings` transition table but are **not** in the canonical schema:

- ~~`panel_auto_close_seconds`~~ — superseded by `auto_close_delay`
- ~~`log_cleanup_days`~~ — superseded by `log_retention_days`
- ~~`diagnostics_enabled`~~ — never implemented in `settings_service.py`
- ~~`bot_settings` table~~ — this earlier removal proposal is superseded.
  The current Ghost Seen implementation actively requires `bot_settings`
  for the `ghost_seen_allowed_chats` durable allow-list; do not drop it
  until a replacement persistence design and data migration are implemented.

---

## 7. ai_config

Per-owner AI configuration. **One row per owner** — enforced by a
UNIQUE constraint on `owner_id`. This is the canonical storage for
provider selection, model selection, trigger words, and tuning
parameters.

> **Current status:** The `ai_config` table is referenced by
> `backend/ai/config_store.py` but may not exist in the live database.
> The initial migration (`20260805075707`) creates the base columns but
> does NOT include `trigger_en`, `trigger_fa`, `show_question`, the
> three Gemini STT settings (`stt_model`, `stt_language`,
> `stt_passes`) or the three Text-to-Speech settings (`tts_provider`,
> `tts_model`, `tts_voice`). Migrations
> `20260827000002_add_ai_config_trigger_columns.sql`,
> `20260913000000_add_ai_config_show_question.sql`,
> `20260917000001_add_ai_config_stt_settings.sql` and
> `20260923000001_add_ai_config_tts_settings.sql` (all idempotent, all
> embedded in the §31.3 setup block) add them — pending manual
> application.
>
> **Persistence contract while they are pending:** the Text-to-Speech
> selection is written by ONE dedicated statement
> (`config_store.save_tts_settings`, `TTS_STORAGE_KEYS`) that names only
> `tts_provider` / `tts_model` / `tts_voice`, so a table without those
> columns rejects only that write — never the shared upsert, whose
> payload deliberately names no TTS column (a shared payload naming a
> missing column is rejected as a WHOLE statement, 42703, and would take
> `provider`, `model`, `trigger_en`, `trigger_fa`, `show_question` and
> the STT settings with it). An unwritten trio is never presented as
> stored: `save_config` / `save_tts_settings` report whether the durable
> row was written, and `get_config` labels every key it answered from the
> in-process fallback through `SESSION_ONLY_KEY`. See
> [§19 Known Inconsistencies](#19-known-inconsistencies).

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | `0` | Telegram user ID of the bot owner. UNIQUE. One config row per owner. |
| `provider` | `text` | NO | `''` | Active provider name (e.g. `gemini`, `openai`, `openrouter`, `groq`, `mistral`, `cerebras`, `dummy`) |
| `model` | `text` | NO | `''` | Active model name |
| `temperature` | `double precision` | NO | `1.0` | Sampling temperature [0.0, 2.0] |
| `max_tokens` | `integer` | NO | `4096` | Max output tokens |
| `system_prompt` | `text` | NO | `''` | Custom system prompt (empty = default) |
| `history_budget` | `integer` | NO | `4000` | Context budget in tokens |
| `is_configured` | `boolean` | NO | `false` | Whether the user completed setup |
| `trigger_en` | `text` | YES | `NULL` | English trigger word (case-insensitive matching). NULL = not set. |
| `trigger_fa` | `text` | YES | `NULL` | Persian trigger word (exact matching). NULL = not set. |
| `show_question` | `boolean` | NO | `false` | Presentation-only "Show my message in AI replies" preference. Read/written by `config_store` (`_DEFAULTS` merge + upsert payload); toggled from AI → Settings. Consumed only by the Telegram reply renderer. Added by `20260913000000_add_ai_config_show_question.sql` — part 1 of the one-paste setup (§31.3). |
| `stt_model` | `text` | YES | `NULL` | Dedicated Gemini transcription model. Read/written by `config_store` (`_DEFAULTS` merge + upsert payload), edited from AI → Settings → Advanced, consumed at runtime by `services/gemini_media_engine.py` (`stt_settings_from` / `apply_stt_settings`). NULL = the general media model answers the STT instruction. Added by `20260917000001_add_ai_config_stt_settings.sql` — part 1 of the one-paste setup (§31.3). |
| `stt_language` | `text` | YES | `NULL` | BCP-47 language hint for transcription (e.g. `fa-IR`). Same read/write/consumer path as `stt_model`. NULL = automatic language detection. Added by `20260917000001_add_ai_config_stt_settings.sql` — part 1 of the one-paste setup (§31.3). |
| `stt_passes` | `integer` | NO | `1` | Bounded number of recognition passes (CHECK `BETWEEN 1 AND 3`; 1 = the single-pass route). Same read/write/consumer path as `stt_model`. Added by `20260917000001_add_ai_config_stt_settings.sql` — part 1 of the one-paste setup (§31.3). |
| `tts_provider` | `text` | YES | `NULL` | Registered Text-to-Speech provider id (e.g. `openai`). Read/written by `config_store` (`_DEFAULTS` merge + upsert payload), resolved by `backend/ai/tts_control_plane.py`, edited from AI → Media Analysis → Text-to-Speech, and consumed at runtime by `services/tts_service.py` (`apply_tts_settings` / `apply_tts_settings_async`). NULL = the default provider. Added by `20260923000001_add_ai_config_tts_settings.sql` — part 6 of the one-paste setup (§31.3). |
| `tts_model` | `text` | YES | `NULL` | A model id the selected TTS provider offers. Same read/write/consumer path as `tts_provider`. NULL = that provider's default model. Added by `20260923000001_add_ai_config_tts_settings.sql` — part 6 of the one-paste setup (§31.3). |
| `tts_voice` | `text` | YES | `NULL` | A voice id the selected model offers. Same read/write/consumer path as `tts_provider`. NULL = that model's default voice. Added by `20260923000001_add_ai_config_tts_settings.sql` — part 6 of the one-paste setup (§31.3). |
| `last_request_at` | `timestamptz` | YES | `NULL` | Timestamp of the last AI request. **Currently never persisted** — see [§19](#19-known-inconsistencies). |
| `last_latency_ms` | `real` | YES | `NULL` | Latency of the last AI request in ms. **Currently never persisted** — see [§19](#19-known-inconsistencies). |
| `created_at` | `timestamptz` | YES | `now()` | When the config row was created |
| `updated_at` | `timestamptz` | YES | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_config_pkey` | `id` | btree (PK) |
| `ai_config_owner_id_key` | `owner_id` | btree (UNIQUE) |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Trigger Validation Rules (enforced in application code)

- Both `trigger_en` and `trigger_fa` are optional individually (NULL or
  empty string).
- At least one must be non-empty before AI can be activated.
- The two values must not be identical (case-insensitive comparison).
- Triggers must be single words (no spaces).
- `trigger_en` matching is case-insensitive.
- `trigger_fa` matching is exact (no case folding).
- When a trigger matches, the trigger word is stripped from the message
  before being sent to the provider.

### Repository

**`backend/ai/config_store.py`** — `get_config`, `save_config`,
`update_provider`, `update_model`, `update_setting`, `record_request`,
`is_configured`, `validate_triggers`, `update_triggers`,
`get_triggers`, `match_trigger`.

**In-memory fallback:** `_fallback_config` dict keyed by `owner_id`.
Used when the DB is unavailable. All reads return fallback data; all
writes update the fallback dict. The fallback is also updated on
successful DB writes so the in-memory state stays consistent.

### Defaults from code (`_DEFAULT_CONFIG`)

```
provider: "", model: "", temperature: 1.0, max_tokens: 4096,
system_prompt: "", history_budget: 4000, is_configured: False,
trigger_en: "", trigger_fa: ""
```

---

## 8. ai_sessions

AI conversation session metadata. One row per active AI conversation.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key (the migration's actual PK) |
| `session_id` | `text` | NO | — | UNIQUE, **not** the primary key (§19.19). Format: `owner-{owner_id}` |
| `owner_id` | `bigint` | NO | — | Telegram user ID of the bot owner |
| `provider` | `text` | YES | `''` | Active provider name |
| `model` | `text` | YES | `''` | Active model name |
| `status` | `text` | NO | `'active'` | Session status: `active`, `completed`, `closed`, `error` |
| `total_tokens` | `integer` | YES | `0` | Cumulative token count |
| `message_count` | `integer` | YES | `0` | Number of messages in session |
| `created_at` | `timestamptz` | YES | `now()` | When the session was created |
| `updated_at` | `timestamptz` | YES | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_sessions_pkey` | `id` | btree (PK) |
| `ai_sessions_session_id_key` | `session_id` | btree (UNIQUE) |
| `idx_ai_sessions_owner` | `owner_id` | btree |
| `idx_ai_sessions_session_id` | `session_id` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Repository

**`backend/ai/persistence.py`** — `create_session`, `update_session`,
`get_session`. Only inserts `session_id` and `owner_id` on creation;
other fields are updated via `update_session`.

**`backend/ai/database/session_repository.py`** — interface +
in-memory fallback (`SessionRecord`, `SessionRepository`,
`InMemorySessionRepository`). `SessionRecord` fields: `session_id`,
`owner_id`, `provider`, `model`, `status`, `total_tokens`,
`message_count`. No Supabase-backed implementation is wired here yet.

---

## 9. ai_messages

Individual AI messages within a conversation session.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `session_id` | `text` | NO | — | FK → `ai_sessions.session_id` (logical, not enforced) |
| `owner_id` | `bigint` | NO | — | Telegram user ID of the bot owner |
| `role` | `text` | NO | — | `user`, `assistant`, or `system` |
| `content` | `text` | NO | — | Message content (truncated to 8000 chars on write) |
| `token_count` | `integer` | YES | `0` | Estimated token count |
| `tool_calls` | `jsonb` | YES | `'[]'` | Tool calls made in this message (JSON array). **Defined in `MessageRecord` but not written by `persistence.py` and not in the applied migration.** See [§19](#19-known-inconsistencies). |
| `provider` | `text` | YES | — | Provider that generated this message |
| `model` | `text` | YES | — | Model that generated this message |
| `created_at` | `timestamptz` | YES | `now()` | When the message was created |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_messages_pkey` | `id` | btree (PK) |
| `idx_ai_messages_session` | `session_id` | btree |
| `idx_ai_messages_owner` | `owner_id` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Repository

**`backend/ai/persistence.py`** — `add_message`, `get_messages`.
Inserts: `session_id`, `owner_id`, `role`, `content` (truncated),
`token_count`, `provider`, `model`. Does NOT insert `tool_calls`.

**`backend/ai/database/message_repository.py`** — interface +
in-memory fallback (`MessageRecord`, `MessageRepository`,
`InMemoryMessageRepository`). `MessageRecord` fields include
`tool_calls` and `metadata` — neither is written by `persistence.py`
nor created by the applied migration. See [§19](#19-known-inconsistencies).

---

## 10. ai_memories

Three-tier memory system: short, long, and permanent memories.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | — | Telegram user ID of the bot owner |
| `tier` | `text` | NO | — | `short`, `long`, or `permanent` |
| `category` | `text` | NO | — | `fact`, `preference`, `context`, `summary`, `instruction` |
| `content` | `text` | NO | — | Memory text (truncated to 8000 chars on write) |
| `importance` | `real` | YES | `0.5` | Score 0.0–1.0 (higher = more relevant) |
| `expires_at` | `timestamptz` | YES | — | When the memory expires (NULL = never) |
| `metadata` | `jsonb` | YES | `'{}'` | Arbitrary extra metadata |
| `created_at` | `timestamptz` | YES | `now()` | When the memory was created |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_memories_pkey` | `id` | btree (PK) |
| `idx_ai_memories_owner_tier` | `(owner_id, tier)` | btree |
| `idx_ai_memories_importance` | `importance` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Repository

**`backend/ai/persistence.py`** — `save_memory`, `query_memories`,
`delete_expired_memories`.

**`backend/ai/database/memory_repository.py`** — interface +
in-memory fallback (`MemoryRepository`, `InMemoryMemoryRepository`).
Filters by: `owner_id`, `tier`, `category`, `importance` (gte),
query text (substring), `expires_at`.

**`backend/ai/memory/`** — `MemoryManager`, `ShortMemory`,
`LongMemory`, `PermanentMemory`.

---

## 11. ai_tool_history

Log of every tool call the AI has made. Used for auditing and debugging.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | — | Telegram user ID of the bot owner |
| `session_id` | `text` | YES | — | AI session ID |
| `tool_name` | `text` | NO | — | Name of the tool called |
| `arguments` | `jsonb` | YES | — | Arguments passed to the tool |
| `result_success` | `boolean` | YES | `false` | Whether the tool succeeded |
| `result_message` | `text` | YES | — | Result message (truncated to 2000 chars) |
| `result_data` | `jsonb` | YES | `'{}'` | Result data payload. **Defined in `ToolHistoryRecord` and migration but never written by `persistence.py`.** See [§19](#19-known-inconsistencies). |
| `latency_ms` | `real` | YES | `0` | Execution latency in milliseconds |
| `created_at` | `timestamptz` | YES | `now()` | When the tool was called |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_tool_history_pkey` | `id` | btree (PK) |
| `idx_ai_tool_history_owner` | `owner_id` | btree |
| `idx_ai_tool_history_session` | `session_id` | btree |

### RLS

RLS is enabled. Only SELECT is granted to `anon` + `authenticated`.
All writes go through the backend service-role key.

### Repository

**`backend/ai/persistence.py`** — `record_tool_call`. Inserts:
`owner_id`, `session_id`, `tool_name`, `arguments`, `result_success`,
`result_message` (truncated), `latency_ms`. Does NOT insert
`result_data`.

**`backend/ai/database/tool_history_repository.py`** — interface +
in-memory fallback (`ToolHistoryRecord`, `ToolHistoryRepository`,
`InMemoryToolHistoryRepository`). `ToolHistoryRecord` fields include
`result_data` — not written by `persistence.py`.

---

## 12. ai_provider_stats

Per-provider aggregate statistics. One row per (provider, owner) pair.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `provider_name` | `text` | NO | — | Provider name (part of composite PK) |
| `owner_id` | `bigint` | NO | `0` | Owner ID (part of composite PK) |
| `total_requests` | `integer` | NO | `0` | Total requests made |
| `successful_requests` | `integer` | NO | `0` | Successful requests |
| `failed_requests` | `integer` | NO | `0` | Failed requests |
| `total_prompt_tokens` | `integer` | NO | `0` | Cumulative prompt tokens |
| `total_completion_tokens` | `integer` | NO | `0` | Cumulative completion tokens |
| `avg_latency_ms` | `real` | NO | `0` | Average latency |
| `last_request_at` | `timestamptz` | YES | — | Last request timestamp |
| `updated_at` | `timestamptz` | NO | `now()` | Last update |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_provider_stats_pkey` | `(provider_name, owner_id)` | btree (composite PK) |

### RLS

RLS should be enabled. Only SELECT is granted to `anon` +
`authenticated`. All writes go through the backend service-role key.

### Repository

**`backend/ai/database/provider_stats_repository.py`** — interface +
in-memory fallback (`ProviderStatsRecord`, `ProviderStatsRepository`,
`InMemoryProviderStatsRepository`) plus a Supabase-backed implementation
(`SupabaseProviderStatsRepository`) wired into `RepositoryManager` when
Supabase is available. Updates come from
`backend/ai/database/usage_recorder.py` (read-modify-write upsert per
(provider, owner)). Methods: `get_or_create`, `record_request`, `get`,
`list_all`. Migration `20260827000004_create_ai_provider_stats_table.sql`
has been generated from this section (the composite PK matches the
writer's upsert conflict target) and is created by part 1 of the one-paste setup
(§31.3).

---

## 13. ai_usage

Per-request token usage log. One row per AI API call.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `id` | `bigserial` | NO | `nextval(...)` | Primary key |
| `owner_id` | `bigint` | NO | — | Telegram user ID of the bot owner |
| `session_id` | `text` | YES | — | AI session ID |
| `provider` | `text` | YES | — | Provider name |
| `model` | `text` | YES | — | Model name |
| `prompt_tokens` | `integer` | YES | `0` | Prompt token count |
| `completion_tokens` | `integer` | YES | `0` | Completion token count |
| `total_tokens` | `integer` | YES | `0` | Total token count |
| `latency_ms` | `real` | YES | `0` | Request latency in milliseconds |
| `token_source` | `text` | YES | `NULL` | `actual` / `estimated` / `unavailable` — the honesty label for the token counts (never fabricated) |
| `created_at` | `timestamptz` | YES | `now()` | When the usage was recorded |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_usage_pkey` | `id` | btree (PK) |
| `idx_ai_usage_owner` | `owner_id` | btree |
| `idx_ai_usage_created_at` | `created_at` | btree |

### RLS

RLS should be enabled. Only SELECT is granted to `anon` +
`authenticated`. All writes go through the backend service-role key.

### Repository

**`backend/ai/database/usage_repository.py`** — interface +
in-memory fallback (`UsageRecord`, `UsageRepository`,
`InMemoryUsageRepository`) plus a Supabase-backed implementation
(`SupabaseUsageRepository`) wired into `RepositoryManager` when Supabase
is available. Writes come from `backend/ai/database/usage_recorder.py`,
which persists the normalized `AIExecutionRecord` exactly once per
request. Methods: `create`, `total_tokens`, `daily_tokens`, `recent`.
Migration `20260827000003_create_ai_usage_table.sql` has been generated
from this section (bigserial `id` — the Supabase writer never sends
`id`) and is created by part 1 of the one-paste setup (§31.3).

---

## 14. ai_preferences

Per-owner AI personality and behavior preferences. One row per owner.

### Columns

| Column | SQL Type | Nullable | Default | Notes |
|---|---|---|---|---|
| `owner_id` | `bigint` | NO | — | Primary key. Telegram user ID of the bot owner. |
| `language` | `text` | NO | `'en'` | Preferred language |
| `personality` | `text` | NO | `'helpful'` | Personality mode |
| `response_style` | `text` | NO | `'concise'` | Response style |
| `custom_instructions` | `text` | NO | `''` | Custom system instructions |
| `auto_memory` | `boolean` | NO | `true` | Whether auto-memory is enabled |
| `auto_tools` | `boolean` | NO | `true` | Whether auto-tools are enabled |
| `metadata` | `jsonb` | YES | `'{}'` | Arbitrary extra metadata |
| `created_at` | `timestamptz` | YES | `now()` | When the preference row was created |
| `updated_at` | `timestamptz` | YES | `now()` | Last update timestamp |

### Indexes

| Index | Columns | Type |
|---|---|---|
| `ai_preferences_pkey` | `owner_id` | btree (PK) |

### RLS

RLS should be enabled. Only SELECT is granted to `anon` +
`authenticated`. All writes go through the backend service-role key.

### Repository

**`backend/ai/database/preferences_repository.py`** — interface +
in-memory fallback (`PreferencesRecord`, `PreferencesRepository`,
`InMemoryPreferencesRepository`). Methods: `get_or_create`, `update`,
`get`. No Supabase-backed implementation is wired here yet. No
migration has been applied for this table.

---

## 15. ai_tasks

Durable owner-scoped AI task definitions for the scheduler. This table exists in the repository migration `supabase/migrations/20260829000001_create_ai_tasks.sql`. The live project also carries `model_routing` (owner-verified). The repository migration is `20261209000000_add_task_model_routing.sql`; the exact version recorded in the remote migration history is not present in this repository, so the filename is the reconciliation artifact, not a claim about that remote version. The file is additive and idempotent.

| Column | Type | Nullable | Default / constraint |
|---|---|---:|---|
| `id` | `bigserial` | NO | PRIMARY KEY |
| `owner_id` | `bigint` | NO | Authenticated Telegram owner; no owner FK |
| `label` | `text` | NO | Nonblank; max 256 enforced by repository |
| `status` | `text` | NO | `'active'`; CHECK `active`, `paused`, `completed`, `failed`, `expired`, `deleted` |
| `version` | `integer` | NO | `1`; CHECK `> 0` |
| `schedule_type` | `text` | NO | CHECK `once`, `interval`, `daily`, `weekly`, `event` (extended by migration `20260904000001_add_event_schedule_type.sql`), `todo` (added by migration `20260926000001_add_todo_schedule_type.sql`) |
| `schedule` | `jsonb` | NO | Max 16,384 bytes by migration. Time schedules: `{seconds}`, `{at,timezone}`, `{hour,minute,timezone}`, `{weekday,hour,timezone}`. Event schedule: `{"trigger": {...}}` — the resolved trigger spec below |
| `timezone` | `text` | NO | Explicit IANA identifier validated by application |
| `next_run_at` | `timestamptz` | YES | UTC due instant |
| `actions` | `jsonb` | NO | JSON array, max 32,768 bytes; 1–5 actions for every scheduled type, 0–5 for a `todo` row (always 0 in practice) — the conditional `ai_tasks_actions_count` of migration `20260926000001_add_todo_schedule_type.sql` |
| `notification_destination` | `jsonb` | NO | Max 4,096 bytes; explicit owner-scoped destination |
| `created_at` | `timestamptz` | NO | `now()` |
| `updated_at` | `timestamptz` | NO | `now()` |
| `terminal_at` | `timestamptz` | YES | Terminal lifecycle timestamp |
| `ai_instruction` | `text` | YES | Explicit bounded natural-language instruction for future per-occurrence AI preparation; never an executable action; max 4,096 UTF-8 characters in application contract |
| `model_routing` | `jsonb` | NO | `'{}'`; CHECK `jsonb_typeof(model_routing) = 'object'`. `{}` = auto (the existing owner-wide routing). Canonical manual is `{mode:'manual', provider, model, fallback:<boolean>}` (primary pair + Automatic Fallback on/off only). Older rows may contain legacy `fallback_scope`/`fallbacks`; the application ignores and strips them on validated reads/writes, and they never restrict the shared Model Testing pool. Added by `20261209000000_add_task_model_routing.sql`; copied ONCE into each new occurrence (§16.2). No migration is needed for the canonical toggle-only contract |

### Event trigger spec (schedule_type `event`)

An event-triggered task has no wall-clock time: `next_run_at` stays NULL and
`schedule` carries a single `trigger` object. The AI produces the
model-facing (unresolved) form — `sender`/`chat` are semantic NAMES, never
numeric ids — and the Self Bot resolves names against its own trusted
dialogs at creation time. The persisted (resolved) form is:

```json
{
  "trigger": {
    "type": "telegram_message",
    "sender_id": 123456,            // resolved; optional
    "sender_name": "John",           // display only
    "chat_id": -100123456,          // resolved; optional
    "chat_title": "Chat name",       // display only
    "contains": ["urgent"],          // all terms must appear (case-insensitive)
    "text_equals": "...",            // exact match
    "starts_with": "...",
    "has_media": true,
    "is_reply": true,
    "direction": "incoming"          // incoming | outgoing | any (default incoming)
  }
}
```

Validation is application-side (`backend/ai/task_trigger.py`): bounded
fields only, at least one matching condition, unknown keys rejected,
resolved ids must be positive integers. The runtime evaluates triggers
deterministically against incoming Telegram events — no LLM per message.
Matching occurrences use key `"<task_id>:ev:<chat_id>:<message_id>"` (unique
with `task_id`), so duplicate delivery of the same event cannot create a
second occurrence.

### Todo row shape (schedule_type `todo`)

A basic Todo item is an ordinary `ai_tasks` row: `schedule_type = 'todo'`,
`schedule = {}`, `actions = []` and `next_run_at` NULL. It carries no action, so
the scheduler never claims it and it produces no occurrence; `label` is the Todo
title (nonblank, max 256 characters). The lifecycle is `active` → `completed`,
and `completed` → `active` reopens it; both go through the same compare-and-set
version check as every other task mutation, and so does a title edit. The
migration's widened `ai_tasks_schedule_type_check` is what makes the row legal,
and its conditional `ai_tasks_actions_count` is what makes the empty `actions`
legal without relaxing the 1–5 guarantee for scheduled tasks.

Indexes are `idx_ai_tasks_status_next_run (status, next_run_at)` and `idx_ai_tasks_owner_updated (owner_id, updated_at DESC)`. There is no trigger or SQL schedule logic. Task version edits and lifecycle validation are repository/application responsibilities. Actions are bounded JSON; no dependency, workflow or reminder object exists — the ONLY Todo-child table is `todo_steps` (below), added by the multi-step phase.

RLS is enabled. The migration grants SELECT to `anon` and `authenticated` and adds no public write policy. Backend access uses the service-role client and repository methods must still filter by `owner_id`. Retain task definitions until explicit owner deletion/terminal cleanup policy is approved.

### Todo steps (`todo_steps` — the multi-step Todo table)

The multi-step phase adds exactly ONE new object: a Todo may own an ordered
list of steps, each either still remaining (`active`) or `completed`. The
table exists in the repository migration
`supabase/migrations/20260927000001_add_todo_steps.sql`; live Supabase
application is a separate manual deployment step and has not been verified.

A step is NOT a task: it has no schedule, no action, no occurrence and no
notification destination, it is never claimed or executed, and it is never
returned by any task query. The durable-task tables and the Taskloom
scheduler are untouched.

    ai_tasks (schedule_type = 'todo')  1 ─── * todo_steps (ordered by position)

| Column | Type | Nullable | Default / constraint |
|---|---|---:|---|
| `id` | `bigserial` | NO | PRIMARY KEY — stable step identity |
| `task_id` | `bigint` | NO | The parent Todo; REFERENCES `ai_tasks(id)` **ON DELETE CASCADE** — deleting the Todo deletes its steps in the same statement, so a step can never be orphaned and no cleanup worker exists |
| `owner_id` | `bigint` | NO | Denormalized owning Telegram user; every repository read/write filters by it (owner isolation is enforced in the repository/service, never by trusting an id from the AI) |
| `position` | `integer` | NO | 1-based order inside the parent; never renumbered; `UNIQUE (task_id, position)` (`todo_steps_task_position_key`) makes a duplicated order structurally impossible; the user-facing step NUMBER is the ordinal in position order, always contiguous |
| `title` | `text` | NO | The owner's own words; CHECK nonblank, ≤256 characters (the same bound as `ai_tasks.label`) |
| `status` | `text` | NO | `'active'`; CHECK `active`, `completed` — deliberately no BLOCKED/CANCELLED/PAUSED/IN_PROGRESS, because nothing in this architecture can produce one |
| `version` | `integer` | NO | `1`; CHECK `>= 1` — the same compare-and-set counter `ai_tasks.version` uses; a stale mutation fails closed and writes nothing |
| `completed_at` | `timestamptz` | YES | Set when completed, NULL while active; CHECK `(status = 'completed') = (completed_at IS NOT NULL)` so the pair can never disagree |
| `created_at` / `updated_at` | `timestamptz` | NO | `now()` |

`UNIQUE (task_id, position)` is the ONLY index: it serves the ordered per-Todo
read and the parent-key lookup `ON DELETE CASCADE` uses, and a Todo holds at
most 50 steps, so no additional owner/task index is warranted. There is no
`ON DELETE RESTRICT` choice here on purpose — an occurrence is execution
history the repository deliberately deletes first (§16), while a step has no
history value outside its parent.

RLS is enabled with SELECT granted to `anon` and `authenticated` and no public
write policy — the same read-only dashboard boundary every other table has.
Every write goes through the backend's service-role client.

**Parent/step lifecycle semantics** (application-enforced,
`backend/ai/task_management.py`):

* Creating a Todo with steps is one service operation backed by an atomic
  repository path — Supabase writes run in one transaction (a step-insert
  failure rolls the whole creation back), and the in-memory fallback uses a
  compensating delete — so a Todo is never left half-created: either the
  Todo and all its requested steps exist, or neither does.
* Plain Todo completion is REFUSED while a step still remains; the Todo
  detail offers an explicit **Complete all (n/m)** button that completes the
  remaining steps and the Todo together under the Todo's CAS version.
  Reopening a Todo never touches its steps.
* Step completion/reopen/rename/delete each carry the step's own CAS
  `version`; step operations are refused while the parent Todo is
  `completed`, and completing a Todo that has remaining steps without the
  explicit operation is refused.
* Editing a Todo's title never renames a step; editing a step's title never
  renames the Todo. Deleting one step never deletes the Todo and never
  renumbers the survivors' `position` (the displayed ordinal is computed in
  position order).

Repository: `backend/ai/database/task_repository.py` (Supabase +
`InMemoryTaskRepository` fallback, `TodoStepRecord`); service:
`backend/ai/task_management.py` (`TaskManagementService` step operations +
deterministic step resolution); manual UI: `backend/bot/handlers/todo.py`
(`todo_steps` panel); AI tools: `backend/ai/tools/todo_step_tools.py`.

## 16. ai_task_occurrences

Multi-turn question checkpoints (Todo Part 3E) store everything inside this existing row — each question is an action of the bounded `action_snapshot`, each answer an entry of the bounded per-action run record in `result_metadata`/`error_metadata`, and the ONE active checkpoint is the bounded `pending_question` record the park write replaces — so **no schema change was required**. Durable occurrence/attempt history for `ai_tasks`. The base definition lives in `20260829000001_create_ai_tasks.sql`; `preparation_metadata` was added to that file later, and because the table is created with `CREATE TABLE IF NOT EXISTS`, a database whose table predates the column never received it. `20260912000001_add_ai_task_occurrences_preparation_metadata.sql` is the idempotent repair (`ADD COLUMN IF NOT EXISTS` + the object/size CHECK constraints + a PostgREST schema-cache reload). Live Supabase deployment is manual and must be verified by the operator; the application additionally keeps the durable STATE transition working when only this optional column is missing, and reports the dropped diagnostics field explicitly (never as a durable store outage).

| Column | Type | Nullable | Default / constraint |
|---|---|---:|---|
| `id` | `bigserial` | NO | PRIMARY KEY |
| `task_id` | `bigint` | NO | REFERENCES `ai_tasks(id)` ON DELETE RESTRICT |
| `owner_id` | `bigint` | NO | Denormalized owner; no owner FK |
| `occurrence_key` | `text` | NO | Nonblank; unique with `task_id` |
| `definition_version` | `integer` | NO | CHECK `> 0` |
| `action_snapshot` | `jsonb` | NO | JSON array, 1–5 actions, max 32,768 bytes |
| `scheduled_for` | `timestamptz` | NO | UTC scheduled instant |
| `attempt` | `smallint` | NO | `1`; CHECK 1–3 |
| `status` | `text` | NO | `'claimed'`; CHECK `claimed`, `running`, `succeeded`, `failed`, `retry_pending`, `cancelled`, `expired`, `interrupted`, `waiting_answer` |
| `claimed_at` | `timestamptz` | YES | Claim timestamp |
| `started_at` | `timestamptz` | YES | Start timestamp |
| `finished_at` | `timestamptz` | YES | Finish timestamp |
| `retry_at` | `timestamptz` | YES | Required by migration for `retry_pending` |
| `error_metadata` | `jsonb` | NO | `'{}'`; object, max 8,192 bytes |
| `result_metadata` | `jsonb` | NO | `'{}'`; object, max 8,192 bytes |
| `created_at` | `timestamptz` | NO | `now()` |
| `updated_at` | `timestamptz` | NO | `now()` |
| `preparation_metadata` | `jsonb` | NO | `'{}'`; empty or explicit `prepared_action` envelope containing only bounded validated action data, matching `definition_version` and `prepared_at`; max 8,192 bytes |
| `model_routing` | `jsonb` | NO | `'{}'`; CHECK `jsonb_typeof(model_routing) = 'object'`. Immutable snapshot copied from `ai_tasks.model_routing` at creation. Claim, retry, resume and terminal transitions never write it. Added by the applied migration `20261210100017_add_occurrence_model_routing.sql` |

Indexes are unique `uq_ai_task_occurrences_task_key (task_id, occurrence_key)`, `idx_ai_task_occurrences_owner_scheduled (owner_id, scheduled_for DESC)`, and `idx_ai_task_occurrences_task_scheduled (task_id, scheduled_for DESC)`. No `(status, retry_at)` index is present because the current repository does not issue that query. The unique index prevents duplicate durable occurrences, not duplicate Telegram side effects.

RLS is enabled. SELECT is granted to `anon` and `authenticated`; no public write policy is added. The task FK uses `ON DELETE RESTRICT`, preserving history. Occurrences snapshot `definition_version`, `action_snapshot` and `model_routing`; later task edits do not rewrite history. Recommended retention is bounded terminal history (initially 90 days, subject to operations approval).

### 16.2 Immutable model-routing snapshot

The live project records migration version `20261210100017`
(`add_occurrence_model_routing`) and the column exists with
`jsonb NOT NULL DEFAULT '{}'::jsonb` plus the object CHECK. The repository file
`supabase/migrations/20261210100017_add_occurrence_model_routing.sql` records
the same change; it is idempotent, so it is a no-op on the already-migrated
project. The task-level contract and its catalog validation live in
`backend/ai/task_model_routing.py`.

`backend/ai/task_model_routing.py` owns the bounded document and the snapshot rules:

* **Creation** — `TaskRepository.create_occurrence` copies the task's current
  `model_routing` into the new row. A caller may supply an explicit snapshot;
  the task copy is used only when none is supplied.
* **Immutability** — `claim_occurrence` never touches the column, and
  `transition_occurrence` rejects any update that names it. Retry, resume,
  wait-park, question-park and terminal writes therefore keep the original
  snapshot. A later task edit cannot rewrite an existing occurrence.
* **Legacy rows** — an occurrence created before the column existed keeps `{}`.
  Execution reads the task row for that occurrence WITHOUT writing it back, so
  history is never overwritten. An occurrence with a non-empty snapshot always
  wins over the task row.
* **Execution** — `AIActionPreparator` passes the snapshot to
  `ProviderManager.chat(routing=...)`. The routing stores only the primary
  pair and the Automatic Fallback boolean; legacy stored `fallback_scope` and
  `fallbacks` fields are ignored and never expose a user selection or restrict
  the pool. The primary is tried first. When Automatic Fallback is enabled
  (task toggle and global switch both on), the manager appends up to 3 deduped
  eligible candidates from the dynamic shared Model Testing pool, excluding the
  primary and any failed, unavailable, cooling, quarantined or incompatible
  pair; with either toggle off the route is primary-only. A pair already
  attempted in the same execution is skipped (`attempted_in_this_execution`).
  The manager still owns eligibility, cooldown and retry. Response evidence
  records the configured primary, `fallback_enabled`,
  `automatic_fallback_enabled`, actual provider/model, `fallback_occurred`,
  `fallback_reason` and bounded attempts; legacy `configured_fallbacks` and
  `fallback_scope` fields are not emitted.

No historical row was backfilled, and no second scheduler, executor or router
was added.

## 32. Emoji & Reaction Persistence (premium/custom emoji replacement + reactions)

> **Status: documented from the actual repository. The migration that creates
> these tables is created but NOT APPLIED to Supabase — manual-only (§31.3,
> part 9 of 18).
> Phase 2 (Private Message Management, §33) adds two more tables in part 10 of
> the same block. No agent has ever executed SQL against Supabase.**

The Emoji & Reaction feature — the owner's premium (custom) emoji library,
categories (ordinary + Custom), `simple emoji → premium emoji` mappings, the
replacement state, and the Phase 6 reaction **action** — is the feature the
owner planned in `ROADMAP.md` §27 and approved in §34. Five dedicated tables
carry all of its durable state. **Reactions persist nothing** (§32.7).

The migration
`supabase/migrations/20260928000001_create_emoji_reaction_tables.sql` creates
the five tables in their FINAL shape (the two Phase 5 columns are re-asserted
with `ADD COLUMN IF NOT EXISTS` so a manually created Phase-2-shaped
`emoji_categories` converges too). It is forward-only and additive: it touches
no existing table, column, index, policy, grant or row, and — like the rest of
this database — it creates **no foreign keys**. Supabase stays manual-only; the
application never executes schema changes.

### Code map (who owns each table)

| Layer | Module | Tables |
|---|---|---|
| DB access | `backend/db/client.py` — the `emoji_*` helper family (`list_emoji_document_ids`, `insert_emoji_entry`, `list_emoji_entries`, `get_emoji_entry`, `insert_emoji_category`, `get_emoji_category`, `get_emoji_category_by_name`, `list_emoji_categories`, `update_emoji_category`, `set_emoji_category_sources`, `delete_emoji_category`, `insert_emoji_mapping`, `get_emoji_mapping`, `list_emoji_mappings`, `update_emoji_mapping`, `delete_emoji_mapping`, `delete_emoji_mappings_for_category`, `count_emoji_mappings_by_category`, `get_emoji_state`, `upsert_emoji_state`, `get_emoji_chat_override`, `upsert_emoji_chat_override`) | all five |
| Library service | `backend/services/emoji_library_service.py` (Saved-Messages import + real sticker-set enumeration) | `emoji_library` |
| Category service | `backend/services/emoji_category_service.py`; `backend/services/emoji_transformer.py` is the read path that expands a category into its mappings | `emoji_categories`, `emoji_mappings`, `emoji_library` |
| State service | `backend/services/emoji_state_service.py` (toggle, global default, per-chat override, resolution) | `emoji_state`, `emoji_chat_overrides` |
| Replacement service | `backend/services/emoji_replacement_service.py` (reconstruct one outgoing message through the bridge) | read-only, through the services above |
| Glass UI | `backend/bot/handlers/emoji.py`, `backend/bot/handlers/emoji_replacement.py` | through the services above |
| Reactions (Phase 6) | `backend/services/reaction_service.py`, `backend/telegram_api/reactions.py` | **none — nothing persisted** |

Every read and write is owner-scoped and goes through the backend's
service-role client. The AI never reaches these tables: there is no AI tool
that writes them, and the replacement/import/reaction path is deterministic
service code. When Supabase is unconfigured or the migration has not been
applied, every helper degrades honestly to the in-memory fallback (§20) and the
feature reports the durable-store failure instead of pretending it persisted.

### 32.1 emoji_library

The owner's premium/custom emoji definitions — one row per Telegram
custom-emoji document. The library is populated by the importer from the
owner's Saved Messages (and by real sticker-set enumeration, whose members
carry no message origin) and is the single source of premium-emoji identity for
every mapping; mappings reference it and never duplicate it.

| Column | Type | Nullable | Default | Meaning |
|---|---|---|---|---|
| `id` | `bigserial` | NO | identity | Surrogate PK |
| `owner_id` | `bigint` | NO | — | Owning Telegram user; every query filters by it |
| `document_id` | `bigint` | NO | — | Telegram custom-emoji document id; `> 0` (CHECK) |
| `alt_text` | `text` | NO | `''` | Telegram's own Unicode fallback text, stored verbatim — never invented |
| `source` | `text` | NO | `'imported'` | `imported` \| `manual` (CHECK). `imported` is the only producer today; `manual` is the documented, currently unproduced second source |
| `source_msg_id` | `bigint` | YES | — | The Saved Messages message the entry was imported from; NULL for sticker-set members |
| `created_at` | `timestamptz` | NO | `now()` | Durable timestamp; the browser reads newest-first |

- `PRIMARY KEY (id)`.
- `CONSTRAINT emoji_library_document_positive CHECK (document_id > 0)`.
- `CONSTRAINT emoji_library_source_check CHECK (source IN ('imported','manual'))`.
- `CONSTRAINT emoji_library_owner_document_key UNIQUE (owner_id, document_id)` — the deduplication identity the importer and the manual entry paths rely on, and the entry lookup; it is also the durable backstop for libraries larger than the bounded dedup read.
- `idx_emoji_library_owner_created (owner_id, created_at DESC)` — the newest-first library browser (`list_emoji_entries`).

### 32.2 emoji_categories

The owner's categories: ordinary categories and the **Custom Category** type
(Phase 5). Type is an EXPLICIT column, never inferred from the name.

| Column | Type | Nullable | Default | Meaning |
|---|---|---|---|---|
| `id` | `bigserial` | NO | identity | Surrogate PK |
| `owner_id` | `bigint` | NO | — | Owning Telegram user |
| `name` | `text` | NO | — | The owner's own label: nonblank and ≤ 64 characters (`MAX_CATEGORY_NAME_LEN`) via CHECK |
| `is_custom` | `boolean` | NO | `false` | **Phase 5**: TRUE for a composed Custom Category. Ordinary rows are inserted without this column and take the default |
| `source_category_ids` | `jsonb` | NO | `'[]'::jsonb` | **Phase 5**: ordered id list of a Custom Category's sources (snapshot-on-compose). `[]` for ordinary categories; a CHECK keeps the column a JSON array |
| `created_at` | `timestamptz` | NO | `now()` | Durable timestamp |
| `updated_at` | `timestamptz` | NO | `now()` | Durable timestamp |

- `PRIMARY KEY (id)`.
- `CONSTRAINT emoji_categories_name_not_blank CHECK (length(btrim(name)) > 0 AND length(name) <= 64)`.
- `CONSTRAINT emoji_categories_source_ids_array CHECK (jsonb_typeof(source_category_ids) = 'array')`.
- `CONSTRAINT emoji_categories_owner_name_key UNIQUE (owner_id, name)` — the uniqueness contract the service checks against.
- `idx_emoji_categories_owner_created (owner_id, created_at DESC)` — the categories grid (`list_emoji_categories`).

**Phase 5 verification:** both `is_custom` and `source_category_ids` are
present in the canonical SQL, with the CHECK/defaults above, and both are
re-asserted with `ADD COLUMN IF NOT EXISTS` so a Phase-2-shaped table created
by hand still converges to the final shape.

### 32.3 emoji_mappings

`simple emoji → library entry`, inside one category. A mapping references a
library definition by `document_id`; premium emoji definitions are never
duplicated here.

| Column | Type | Nullable | Default | Meaning |
|---|---|---|---|---|
| `id` | `bigserial` | NO | identity | Surrogate PK |
| `owner_id` | `bigint` | NO | — | Owning Telegram user |
| `category_id` | `bigint` | NO | — | Application-level reference to `emoji_categories.id` (owner-scoped, validated by the service before every write) — deliberately NOT a foreign key |
| `simple_emoji` | `text` | NO | — | The mapping KEY the owner types: nonblank and ≤ 32 characters (`MAX_SIMPLE_EMOJI_LEN`) via CHECK. Its emoji semantics are Telegram's business at replacement time |
| `document_id` | `bigint` | NO | — | Application-level reference to a library entry; `> 0` (CHECK) |
| `created_at` | `timestamptz` | NO | `now()` | Durable timestamp |
| `updated_at` | `timestamptz` | NO | `now()` | Durable timestamp |

- `PRIMARY KEY (id)`.
- `CONSTRAINT emoji_mappings_simple_emoji_not_blank CHECK (length(btrim(simple_emoji)) > 0 AND length(simple_emoji) <= 32)`.
- `CONSTRAINT emoji_mappings_document_positive CHECK (document_id > 0)`.
- `CONSTRAINT emoji_mappings_owner_category_emoji_key UNIQUE (owner_id, category_id, simple_emoji)` — one definition per simple emoji per category: a shared emoji is never silently overwritten (the service resolves the conflict explicitly).
- `idx_emoji_mappings_owner_category_created (owner_id, category_id, created_at DESC)` — the paged per-category mapping list and the owner-scoped per-category counts (`count_emoji_mappings_by_category`).

### 32.4 emoji_state

ONE global replacement-state row per owner.

| Column | Type | Nullable | Default | Meaning |
|---|---|---|---|---|
| `owner_id` | `bigint` | NO | — | **PK** — exactly one state row per owner |
| `replacement_enabled` | `boolean` | NO | `false` | The replacement toggle. Default `false`: the feature is OFF on first boot, and a failed write can never silently switch it ON |
| `global_default_category_id` | `bigint` | YES | — | The **owner-approved (global-only) active category**; application-level reference, NULL means none |
| `updated_at` | `timestamptz` | NO | `now()` | Durable timestamp |

- `PRIMARY KEY (owner_id)`; no extra index — every read is a primary-key lookup.
- Resolution is validated at read time: a category id whose category row no longer exists resolves to none (fail closed) instead of substituting another category; the toggle gates everything, so an OFF feature resolves to none regardless of any stored category.

### 32.5 Access model, indexes and security

All five tables: RLS enabled, `anon`/`authenticated` granted **SELECT only**, with
a single read-only `SELECT` policy per table (`USING (true)`) matching every
other table in this database. Every write goes through the backend's
service-role client, which bypasses RLS; the repository filters by `owner_id`,
so one owner can never read or mutate another owner's rows. The React dashboard
reads through the backend API — it never touches Supabase directly.

The indexes are exactly the three secondary indexes the repository's reads
need (`emoji_library`, `emoji_categories`, `emoji_mappings`) plus primary keys;
no speculative index exists. Table and column `COMMENT`s are part of the
migration because these tables document their own scope (notably that the
mapping references are application-level and that the override table is not
part of the approved behaviour). The migration ends with `NOTIFY pgrst,
'reload schema'` and two verification queries (table presence, and the two
Phase 5 columns), so the owner can confirm the result immediately after running
the block.

### 32.6 emoji_chat_overrides — IMPLEMENTED, NOT owner-approved

> **Approved product behaviour: the Active Category scope is GLOBAL-ONLY.**
> There is NO per-chat active-category override in the owner-approved
> behaviour. The effective category for replacement is determined from the
> global default only (`emoji_state.global_default_category_id`).

| Column | Type | Nullable | Default | Meaning |
|---|---|---|---|---|
| `owner_id` | `bigint` | NO | — | Owning Telegram user |
| `chat_id` | `bigint` | NO | — | The chat the override applies to |
| `override_category_id` | `bigint` | YES | — | The override category (application-level reference); NULL restores the global default at resolution time |
| `updated_at` | `timestamptz` | NO | `now()` | Durable timestamp |

- `PRIMARY KEY (owner_id, chat_id)` — at most one override row per owner/chat; no extra index (primary-key lookups only).

**The distinction this chapter records, and that must not be blurred:**

| | Value |
|---|---|
| Existing implementation (Phase 3 code, unchanged) | `resolve_effective_category` resolves per-chat override → global default → none, and `emoji_chat_overrides` is read and written by it; the Glass UI's category view can set a per-chat override |
| Owner-approved product behaviour (2026-10-07, `ROADMAP.md` §34) | **Global-only.** The override path is not part of the approved behaviour; the approved effective category comes from the global default alone |

This documentation task did **not** delete, rewrite or disable the implemented
code path, and did **not** invent a removal migration: the table is created by
the additive migration because the current code still reads and writes it. The
table is therefore documented as **implemented-but-not-approved**. If the owner
later wants the code path gone (so the implementation matches the decision),
that is a separate, explicitly requested change covering code + documentation +
migration — and the removal migration would then be justified by that request,
not by this reconciliation.

### 32.7 Reactions persist nothing

Reactions (Phase 6, §27 of the roadmap) are an ACTION, not configuration: the
owner enters reaction mode, replies to the target message, the replied-to
message is the target, and the reply's content (its custom-emoji entity, else
its stripped text) is the reaction. Execution goes self-client RPC → typed
wrapper (`backend/telegram_api/reactions.py`) → deterministic service
(`backend/services/reaction_service.py`) → the existing Glass UI action, with
validation before any RPC, one attempt, and no fallback representation.

Consequently the canonical schema contains **no reaction table, column or
migration**, and the canonical SQL adds none. If a future phase gives reactions
durable configuration, that requires its own additive migration — it must not
be smuggled into this schema contract.

### 32.8 Migration & manual-application status

| Item | Value |
|---|---|
| Migration file | `supabase/migrations/20260928000001_create_emoji_reaction_tables.sql` |
| Canonical location | `DATABASE_ARCHITECTURE.md` §31.3, **part 9 of 18** (verbatim; run the one block) |
| Applied by | **The project owner, manually, in the Supabase SQL Editor** |
| Applied by any agent | **NO — never.** No SQL was executed against Supabase; Supabase remains manual-only and its physical schema unmodified by this repository |
| Until applied | Configured Supabase reports the missing tables; every emoji helper degrades to the in-memory fallback (§20) and the feature reports the durable-store failure honestly |
| Reversal | Drop the five tables (see the migration's rollback block: `emoji_chat_overrides`, `emoji_state`, `emoji_mappings`, `emoji_categories`, `emoji_library`). No other object changes |

### 32.9 Reconstruction knowledge this chapter intentionally preserves

- The migration is a **forward-only additive successor** to the reconciliation
  snapshot (`20260920000001_reconcile_canonical_schema.sql`), exactly like the
  other successor migrations; the emoji tables are deliberately absent from
  that snapshot's 16-table canonical set and are carried as a later part of the
  same §31.3 block.
- **No foreign keys anywhere in this subsystem**: `emoji_mappings.category_id`,
  `emoji_mappings.document_id`, `emoji_state.global_default_category_id` and
  `emoji_chat_overrides.override_category_id` are application-level references,
  consistent with this database's documented model. Dangling references fail
  closed in code rather than cascading silently at the SQL layer.
- The CHECK constraints mirror the service's own bounds
  (`MAX_CATEGORY_NAME_LEN = 64`, `MAX_SIMPLE_EMOJI_LEN = 32`, positive document
  ids, the `source` domain, the JSON-array shape of `source_category_ids`), so
  the durable layer and the service layer enforce the same contract.
- The two Phase 5 columns are both created **and** re-asserted, so the owner can
  run the block on a database where an earlier shape was created by hand.
- Owner decisions (A–J of `ROADMAP.md` §34) are recorded in the migration's
  own header comment and in §32.6 / §31.1.1; the Global-only Active Category
  decision is stated in §1, §31.1.1, the §31.3 part 9 audit row of §31.1 and
  §32.6.

---

## 33. Private Message Management Persistence (human private messages only)

> **Status: IMPLEMENTED + UNIT-TESTED offline. NOT APPLIED to any Supabase
> project, and no agent has executed any SQL.** The feature's durable layer is
> the ONE setup block in §31.3, **parts 10, 11 and 13 of 15** (the two tables,
> the counter-reset columns they gain, then the service-role-only access posture
> that closes their public read path).

Private Message Management is the closed-PV policy for **genuine human users in
direct private chats with the owner's account**. Phase 2 moves its state out of
the generic `bot_settings` document (Phase 1) into dedicated, owner-scoped
tables, and adds the durable per-person AI-reply counters the configured limit
and interval need.

| Item | Value |
|---|---|
| Migrations | `supabase/migrations/20260929000001_create_private_message_tables.sql` (the two tables), `supabase/migrations/20261016000001_add_private_message_counter_reset.sql` (the automatic per-person counter reset) and `supabase/migrations/20261020144423_harden_private_message_table_access.sql` (the service-role-only access posture) |
| Canonical location | `DATABASE_ARCHITECTURE.md` §31.3, **parts 10, 11 and 13 of 15** (verbatim; run the one block) |
| Tables | `private_message_config` (ONE row per owner), `private_message_senders` (ONE row per owner + sender) |
| Indexes | `idx_private_message_senders_owner_updated (owner_id, updated_at DESC)` |
| Foreign keys | **None** — the sender reference is application-level, like every other identifier relationship in this database |
| Scope enforcement | Application code (`private_message_service.classify_scope`, called by the enforcement entry point). The scope is deliberately **not** a schema-level, column-level or configuration-level choice |
| Manual application | Required. See §30.11; the SQL of both parts matches its migration exactly |
| Reversal | `DROP TABLE IF EXISTS private_message_senders;` / `private_message_config;` after the counter-reset columns and their CHECK are dropped — destroys the configuration, the automatic-reset settings and the counters only, never the legacy `bot_settings` document (the exact statements are in §33.5) |

### 33.1 `private_message_config` — ONE row per owner

`owner_id bigint PRIMARY KEY`; `enabled boolean NOT NULL DEFAULT false` (the
master switch — applying the migration can never start enforcing by itself);
`mode text NOT NULL DEFAULT 'open'` CHECK `open` /
`whitelist_only` / `closed`; the THREE independent action flags
`delete_incoming`, `fixed_response_enabled`, `ai_response_enabled` (`boolean NOT
NULL DEFAULT false`); `fixed_response_text text NOT NULL DEFAULT ''` (CHECK
`length(...) <= 512`, matching `MAX_FIXED_RESPONSE_LENGTH`);
`ai_max_replies_per_person integer NOT NULL DEFAULT 10` (CHECK 1..10000);
`ai_unlimited_replies boolean NOT NULL DEFAULT false`;
`ai_interval_seconds integer NOT NULL DEFAULT 0` (CHECK 0..86400, where `0` is a
supported no-delay value); the access state the Phase-1 panel already edited —
`allowlist bigint[]`, `exceptions bigint[]`, `temporary jsonb`,
`schedule jsonb`, all `NOT NULL DEFAULT`-bound except the two JSONB documents;
and `updated_at timestamptz NOT NULL DEFAULT now()`.

**The automatic counter reset lives on the same row** (added by
`20261016000001_add_private_message_counter_reset.sql`, §31.3 part 11):
`ai_counter_reset_enabled boolean NOT NULL DEFAULT false` (the switch — OFF by
default, so applying the migration can never start resetting anything) and
`ai_counter_reset_seconds integer NOT NULL DEFAULT 86400` with the CHECK
constraint `private_message_config_reset_interval_range`
(`BETWEEN 60 AND 31536000` — one minute to 365 days, exactly
`MIN_AI_COUNTER_RESET_SECONDS`..`MAX_AI_COUNTER_RESET_SECONDS`, the bounds the
panel validates, so a value the panel refuses can never be stored). The
configuration write names both columns, which is why the canonical setup block
could not store ANY Private Message setting before part 11 existed.

**Independence is structural, not cosmetic.** Each action owns exactly one
column; the repository writes one flag per control (`set_action(field, value)`)
and never derives one flag from another, so no combination of enablement can be
invented by the store. The deterministic execution order (delete → fixed
response → AI response) and the failure semantics live in the service and are
pinned by tests, not by the schema.

**Defaults are the fail-closed answer.** A missing row and an unreadable store
both resolve to `enabled = false`, so the feature is INERT — never partially
active — until the owner explicitly enables it.

### 33.2 `private_message_senders` — durable per-person counters

`owner_id bigint NOT NULL`, `sender_id bigint NOT NULL` (CHECK `> 0` — a
positive real user id), `ai_replies_used integer NOT NULL DEFAULT 0` (CHECK
`>= 0`), `last_ai_reply_at timestamptz`, `window_started_at timestamptz`
(NULLABLE on purpose — added by
`20261016000001_add_private_message_counter_reset.sql`, §31.3 part 11),
`updated_at timestamptz NOT NULL DEFAULT now()`, `PRIMARY KEY (owner_id,
sender_id)` — one counter row per owner and person, which is also the claim's
CAS identity and the duplicate-insert backstop.

**`window_started_at` is "no window recorded yet" when NULL.** It is written by
the claim that delivers the person's first counted reply in the current window,
and deliberately has NO `DEFAULT now()`: a default would silently backfill every
existing person with an artificial window instant the migration cannot know. A
NULL window can never expire, so enabling the feature changes nothing for a
person until they are answered again; a row that already sits at its ceiling
without a window stays there (the manual reset or a higher limit is the way out)
— the feature never grants an allowance it cannot justify. The window is DURABLE,
so a process restart cannot reset a counter or restart anyone's window, and it is
part of the claim's CAS filter (read together with `ai_replies_used`), so two
concurrent claims at a window boundary can never both roll the same expired
window. The window is still maintained while the automatic reset is OFF, so
enabling it later never loses a person's position, and an automatic reset rolls
the COUNT only — `ai_max_replies_per_person`, `ai_unlimited_replies`,
`ai_interval_seconds`, the three action flags and the eligible-message scope are
unaffected, so a reset never shortens the anti-spam floor (which reads
`last_ai_reply_at`).

**Claim → send → (compensate on failure).** `claim_private_message_ai_reply`
reads the row, evaluates the limit (`ai_replies_used >=
ai_max_replies_per_person` unless `ai_unlimited_replies`) and the interval
(`now - last_ai_reply_at < ai_interval_seconds` when the interval is positive),
and only then increments — with the read value as the CAS guard
(`.eq("ai_replies_used", used)`). One bounded number of attempts (`_PM_CAS_ATTEMPTS`)
re-reads on a lost CAS instead of overwriting a concurrent writer.
`release_private_message_ai_reply` restores exactly the pair the claim replaced
(`ai_replies_used` **and** `last_ai_reply_at`, both CAS-guarded) after a
generation, length or delivery failure, so **only a DELIVERED reply consumes the
allowance**. An inability to claim (store unreadable, CAS contended) returns an
explicit failure envelope and the caller sends nothing.

**Reset policy (explicit and predictable).** There are exactly TWO edges, and
both are the owner's choice:

1. **The manual reset** — the "Reset AI counters" panel action
   (`reset_private_message_counters`, a delete filtered by `owner_id`). It always
   works and is never disabled by the automatic reset.
2. **The optional automatic reset** (`ai_counter_reset_enabled`, OFF by default)
   — a ROLLING WINDOW anchored to a person's FIRST counted reply in the current
   window (`private_message_senders.window_started_at`, added by the same
   migration; its semantics are stated above). When it is FALSE nothing ever
   expires and
   the counters behave exactly as they did before the feature existed: no TTL,
   no reset on restart, no reset on a configuration change.

There is no periodic task, scheduler or background loop: expiry is evaluated
ONLY inside the incoming-message quota claim, so a restart cannot reset a counter
or restart anyone's window. The migration seeds no counter row and performs no
backfill.

**Rejected events never reach this table.** The scope gate runs before every
action, so a bot, a group, a supergroup, a channel, a linked discussion group,
an unresolved/malformed entity or a contradictory event produces no counter read
and no counter write — a person's allowance cannot be spent by anything the
gate rejected.

### 33.3 Backfill strategy for the existing configuration

Phase 1 stored the whole configuration in ONE `bot_settings` row
(`key = 'private_message_management'`). That document is **preserved**: on the
first read after the migration the service finds no dedicated row, reads the
legacy document, translates it (`sanitize_state`; the legacy single `policy`
value maps `delete` → `delete_incoming`, `autoreply` → `fixed_response_enabled`
+ `fixed_response_text`, `ignore` → nothing enabled, while `enabled`, `mode`,
`allowlist`, `exceptions`, `temporary` and `schedule` carry over unchanged) and
immediately writes the dedicated row. The import therefore happens exactly once,
no configured rule is discarded, and a document that already carries the Phase-2
flags is never re-interpreted. The migration itself reads no other table, copies
nothing and deletes nothing; its final read-only probe shows the owner the legacy
document (`SELECT key FROM bot_settings WHERE key LIKE 'private_message%'`).

The counter-reset migration (`20261016000001`, §31.3 part 11) performs **no**
backfill either, on purpose: the new configuration columns take their defaults on
every existing row (automatic reset OFF, interval one day) and
`window_started_at` stays NULL on existing counter rows, which is the documented
"no window yet" state. No counter is reset and no reply allowance is handed out
by applying it.

### 33.4 Security and access model

Both tables are **service-role only**. The posture is established by
`20261020144423_harden_private_message_table_access.sql` (§31.3 part 13 of 18),
which runs after the part that creates the tables and the policies it removes:

| Property | Intended posture after part 13 is applied |
|---|---|
| RLS | **ENABLED** on `private_message_config` and `private_message_senders` (re-asserted by part 13) |
| Policies | **ZERO** — part 13 creates none; the two permissive `anon_select_private_message_*` policies part 10 created are dropped by name, together with the `anon_insert_*` / `anon_update_*` / `anon_delete_*` names part 10 already dropped defensively |
| `PUBLIC` / `anon` / `authenticated` | **no privilege at all** — table-level `REVOKE ALL` on both tables, plus a column-level `REVOKE ALL (…)` (a table `REVOKE` cannot clear a legacy per-column grant) |
| `service_role` | exactly `SELECT, INSERT, UPDATE, DELETE` on both tables — the four verbs `backend/db/client.py` uses: SELECT (`get_private_message_config`, `list_private_message_senders`), INSERT (`save_private_message_config`, the claim's counter insert), UPDATE (the config save, the claim CAS, the compensating release CAS), DELETE (`reset_private_message_counters`) |
| Backend behaviour | **unchanged** — the ONE Supabase client is built from `SUPABASE_SERVICE_ROLE_KEY` (`backend/db/client.py`) and `service_role` bypasses RLS, so no repository call changes |

With RLS enabled and no policy applicable to a public client role, PostgreSQL
denies those roles at the table by construction; `service_role` needs no policy
because it bypasses RLS. This adds no new client, access layer, scheduler,
executor or runtime loop — the repository functions and their queries are
untouched.

Every repository query also filters by `owner_id`, so one owner can never read or
mutate another owner's rows. The AI has no tool that reaches either table: the
scope gate, the configuration and the counters are deterministic service code,
and the model never decides eligibility.

**Repository posture vs live posture — kept separate on purpose.**

- **Intended repository posture** is the table above: what the migration and
  §31.3 part 13 define, and what
  `tests/test_private_message_db_security.py` pins (grants, policies, RLS and the
  canonical embed).
- **Live Supabase posture is UNVERIFIED, and until the owner applies part 13 it
  is still permissive.** This repository cannot observe the live database and no
  agent has executed SQL against it. The table-creation migration granted
  `SELECT` to `anon`/`authenticated` with a `USING (true)` policy on each table,
  so any project that applied it — alone or by running §31.3 as it stood before
  part 13 — still exposes the configuration row (master switch, `mode`,
  allow-list, exception list, temporary override, weekly schedule,
  `fixed_response_text`) and every per-person counter row to any holder of the
  project's anon key. **Applying part 13 is the fix, and that is an owner
  action.** The five read-only queries at the end of the migration report the
  live posture afterwards: 0 client table grants, 0 client column privileges,
  0 policies, RLS on both tables and the 8 service-role grants.

§18 lists these two tables among its documented server-only exceptions, so no
other section claims a client read path for them.

### 33.5 Manual application and reversal

Apply the §31.3 block: part 10 carries
`20260929000001_create_private_message_tables.sql` verbatim, part 11 carries
`20261016000001_add_private_message_counter_reset.sql` verbatim and part 13
carries
`20261020144423_harden_private_message_table_access.sql` verbatim, in that order
(part 11 alters the tables part 10 creates, and part 13 removes the grants and
policies part 10 created, so both orders are real dependencies).
Until parts 10 and 11 run, saving ANY Private Message setting fails honestly:
the configuration write names the counter-reset columns, so a database with the
tables but not the columns rejects the statement, the service keeps the previous
in-memory state and the panel reports the failed save instead of pretending the
setting was stored. **Until part 13 runs, the two tables keep their permissive
public read path** (see §33.4): the feature works, but the anon key can still
read the configuration and the counters. Nothing here has been executed by an
agent, and no live database was modified.

After applying, the owner verifies the posture with the five read-only queries
at the end of part 13 — 0 client table grants, 0 client column privileges,
0 policies, RLS enabled on both tables, 8 service-role grants — or, equivalently:

```sql
SELECT tablename, policyname, roles, cmd
  FROM pg_policies
 WHERE schemaname = 'public'
   AND tablename IN ('private_message_config', 'private_message_senders')
 ORDER BY 1, 2;

SELECT table_name, grantee, privilege_type
  FROM information_schema.role_table_grants
 WHERE table_schema = 'public'
   AND table_name IN ('private_message_config', 'private_message_senders')
   AND grantee IN ('PUBLIC', 'anon', 'authenticated')
 ORDER BY 1, 2, 3;
```

Both must come back empty apart from the expected `service_role` rows in the
second query if the grantee filter is widened. Neither query writes anything.

Reversal of parts 10 and 11, in the order the migration headers state:
`DROP CONSTRAINT IF EXISTS private_message_config_reset_interval_range;`,
`DROP COLUMN IF EXISTS ai_counter_reset_seconds` / `ai_counter_reset_enabled` /
`window_started_at`, then `DROP TABLE IF EXISTS private_message_senders;` and
`DROP TABLE IF EXISTS private_message_config;` — the automatic-reset
configuration, the configuration and the counters are destroyed, the legacy
`bot_settings` document is not, and the feature reports honestly that its
durable store is missing and stays OFF.

Reversal of part 13 is deliberately a **security regression**, not a repair:
`GRANT SELECT ON private_message_config TO anon, authenticated;` and the same on
`private_message_senders`, then the two `CREATE POLICY
"anon_select_private_message_*" … FOR SELECT TO anon, authenticated USING
(true);` statements (stated in the migration's own header). Restoring it
re-opens the exposure §33.4 describes; it exists only so the change is
documented as reversible, and nothing else in the schema is involved either way.

### 33.6 What this section does not claim

- It does **not** claim the tables exist in any Supabase project. They exist as
  SQL in this repository only; §30.12's limitation applies unchanged.
- It does **not** claim live Telegram behaviour was verified. The scope gate, the
  action order, the allowance claim and the panel were proven by the offline
  test suite (`tests/test_private_message_scope.py`,
  `tests/test_private_message_management.py`, `tests/test_private_message_panel.py`).
- It does **not** claim the scope can be configured. The human-private boundary
  is code, not data.
- It does **not** claim the live Supabase project is hardened. The restrictive
  posture exists as SQL in this repository (§33.4); no SQL was executed, and the
  live grants and policies are unverified until the owner applies part 13 and
  runs its verification queries.

---

## 34. Anti-Edit / Anti-Delete Persistence (private human conversations only)

Anti-Edit / Anti-Delete (AED) is the owner's private archive of the messages the
owner can still see but the other side can no longer hide: a bounded snapshot of
each observed private message, an observed edit version, and an honest deletion
event with its recoverability. This section documents the feature's **dedicated**
persistence — the two tables that replace the generic `bot_settings` shards.

### 34.1 Before this migration: the `bot_settings` shards

The feature originally persisted everything through the generic key/value store
(`backend/db/client.py`, §19.4):

- **ONE configuration document**, key `anti_edit_delete_config:<owner>` — the
  enabled switch, the content-category filter and the retention window, JSON.
- **A fixed set of JSON shard documents**, keys
  `anti_edit_delete_archive_shard:0..3` — the archive rows, split across
  `SHARD_COUNT` shards of `ROWS_PER_SHARD = MAX_ARCHIVE_ROWS // SHARD_COUNT`
  rows each, each shard a JSON array.

This works, but it shares one row-per-shard document with every other
`bot_settings` consumer, cannot be indexed or queried per row, and rewrites a
whole shard for a single record. The migration moves the feature to its own
tables, exactly as Private Message Management did (§33).

### 34.2 The two tables

**`aed_config`** — ONE row per owner.

| Column | Type | Meaning |
|---|---|---|
| `owner_id` | `bigint` PRIMARY KEY | The owner. One configuration row per owner |
| `enabled` | `boolean NOT NULL DEFAULT false` | The master switch. OFF on first boot — applying the migration can never start archiving by itself |
| `categories` | `text[] NOT NULL DEFAULT '{text,captions,photos,videos,voice,documents,other}'` | The content-category filter the panel edits. The service refuses to store an empty filter (an empty filter would archive nothing), so the default is the full vocabulary |
| `retention_days` | `integer NOT NULL DEFAULT 30` | The retention window the panel enforces, `CHECK (retention_days BETWEEN 1 AND 3650)` |
| `updated_at` | `timestamptz NOT NULL DEFAULT now()` | Durable timestamp |

**`aed_archive_entries`** — one row per observed archive record.

| Column | Type | Meaning |
|---|---|---|
| `id` | `text` PRIMARY KEY | The deterministic archive id (bare lowercase hex, 16 chars) — also the idempotency key of one redelivered update |
| `owner_id` | `bigint NOT NULL` | Owning Telegram user. Every repository read/write filters by it |
| `chat_id` | `bigint NOT NULL` | The POSITIVE private-chat id. `CHECK (chat_id > 0)` makes a group/supergroup/channel row structurally impossible |
| `message_id` | `bigint NOT NULL` | The Telegram message id within that chat (`CHECK (> 0)`) |
| `kind` | `text NOT NULL` | `snapshot` / `edit` / `delete` (`CHECK`) |
| `category` | `text NOT NULL` | The row's single primary content category (`CHECK` over the seven-value vocabulary) |
| `has_caption` | `boolean NOT NULL DEFAULT false` | Whether the media carried a caption |
| `captured_at` | `timestamptz NOT NULL DEFAULT now()` | When the archive observed the row (retention reads it) |
| `message_date` | `timestamptz` | The message's own Telegram date, when known |
| `edited_at` | `timestamptz` | The edit date of an edit version, when known |
| `sender_id` | `bigint NOT NULL DEFAULT 0` | The resolved sender's id (0 when unknown) |
| `out` | `boolean NOT NULL DEFAULT false` | Whether the message was outgoing from the owner |
| `has_media` | `boolean NOT NULL DEFAULT false` | Whether the message carried media |
| `body` | `text NOT NULL DEFAULT ''` | The bounded message text/caption (`CHECK (length(body) <= 4096)`) |
| `media_type` / `media_name` / `media_size` / `media_stored` / `media_object` | `text` / `text` / `bigint` / `boolean` / `text` | Bounded media metadata; `media_object` is the storage object path, `NULL` when only metadata is retained (the default) |
| `recoverable` | `boolean NOT NULL DEFAULT false` | TRUE only for a deletion whose content was stored beforehand; a miss is recorded honestly as FALSE and never fabricated |
| `recovered_from` | `text` | The id of the content version a deletion recovered from |
| `peer_id` / `peer_username` / `peer_name` | `bigint` / `text` / `text` | The bounded peer identity; `peer_username` is the public username without the sigil, never inferred |
| `updated_at` | `timestamptz NOT NULL DEFAULT now()` | Durable timestamp |

Plus one read index, `idx_aed_archive_entries_owner_captured` on
`(owner_id, captured_at DESC)` — the shape every archive read uses.

### 34.3 Scope (code, with one structural backstop)

The archive holds genuine **private human-to-human** conversations only. The
boundary is enforced in code, unchanged: the capture gate excludes groups and
channels (negative chat ids), Saved Messages (`chat_id == owner_id`), inline-bot
messages and resolved Telegram bots. The migration adds ONE structural backstop —
`CHECK (chat_id > 0)` — and deliberately nothing more: the human-vs-bot decision
is code, not data, exactly as in §33.3.

### 34.4 Access, idempotency and the ONE store decision

- **Owner isolation** — every repository query filters by `owner_id`, and RLS is
  enabled on both tables with **ZERO policies**: every privilege is revoked from
  `PUBLIC`/`anon`/`authenticated` (table-level and column-level) and only
  SELECT/INSERT/UPDATE/DELETE are granted to `service_role`, so no client role —
  the dashboard included — has any path to a private message body. Every write
  goes through the backend service-role client, which bypasses RLS. The AI has no
  tool that reaches either table: capture, browsing and cleanup are deterministic
  service code.
- **Idempotency** — the `id` primary key is the deterministic archive id, so a
  redelivered update can never store the same record twice (the repository upserts
  on `id`).
- **ONE store per process** — `backend/db/client.py::aed_store_mode()` probes once
  whether the dedicated tables are readable and then routes EVERY AED read and
  write to that one store for the rest of the process. Before the migration the
  probe finds no table (the legacy shards are used, read and written exactly as
  before); after it, the dedicated tables are the ONLY store and the legacy shards
  are neither read nor written — so the two stores can never disagree. Only a
  DEFINITIVE "table missing" result is cached; a transient error is used for that
  call only and re-probed next time.
- **Retention** — read per owner from `aed_config.retention_days` and applied by
  the EXISTING periodic memory-cleanup worker (`cleanup_expired`), which loads the
  expired rows' ids and deletes them with one bounded `delete ... in_` — no
  scheduler is added.
- **Fail closed** — every dedicated repository function returns `None`/`False` on
  failure (never raises), so the service never mistakes an unreadable store for an
  empty one; a refused write leaves the in-memory state unchanged and the panel
  reports the failure honestly.

### 34.5 Transition from the legacy shards

This migration does **not** move any existing record. The dedicated tables become
the authoritative store for every NEW write; the legacy shard documents are left
exactly as the owner left them and are read READ-ONLY only while the dedicated
store is unavailable. No row is copied, rewritten or deleted. The safe migration
of the pre-existing records is a SEPARATE, later task; until it runs, records
written before this migration are not shown once the tables exist.

### 34.6 What this section does not claim

- It does **not** claim the tables exist in any Supabase project. They exist as
  SQL in this repository only; §30.12's limitation applies unchanged.
- It does **not** claim live Telegram behaviour was verified. The store decision,
  the dedicated reads/writes, the idempotency, the owner isolation, the retention
  sweep and the legacy fallback were proven by the offline test suite
  (`tests/test_anti_edit_delete.py`).
- It does **not** claim the scope can be configured. The human-private boundary is
  code, not data.

### 34.7 Security correction: the restrictive service-role-only posture

The AED tables were first defined with the generic read-only dashboard boundary
(`GRANT SELECT … TO anon, authenticated` plus a `USING (true)` SELECT policy on
each table). That is inappropriate for an archive of private message bodies, and
it has been corrected in the migration itself (and therefore in part 12 of
§31.3):

| Aspect | Corrected definition |
|---|---|
| RLS | `ENABLE ROW LEVEL SECURITY` on both tables, **ZERO policies** — no SELECT, INSERT, UPDATE or DELETE policy is created for any role |
| `PUBLIC` / `anon` / `authenticated` | `REVOKE ALL ON TABLE` for both tables, plus a bounded `DO` block that revokes the **column-level** privileges of every column (a table `REVOKE` cannot clear a per-column grant) |
| `service_role` | `GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE` — exactly the four verbs `backend/db/client.py` uses for AED (read, upsert, bounded delete) |
| Legacy permissive policies | `DROP POLICY IF EXISTS "anon_select_aed_config" ON aed_config;` and `DROP POLICY IF EXISTS "anon_select_aed_archive_entries" ON aed_archive_entries;` — idempotent removal by name, so re-running the migration on a database that still carries them converges to the restrictive posture |
| FORCE ROW LEVEL SECURITY | deliberately **not** used: `service_role` bypasses RLS in Supabase and the table owner keeps its normal rights, so forcing it would only add a failure mode |

Consequences: `anon` and `authenticated` hold no effective table or column
privilege on either AED table and match no policy, so PostgREST returns nothing
for them (the dashboard has no AED endpoint and never had one — §12); the
backend keeps the access it needs through `service_role`; and neither the table
schemas, the constraints, the index, the comments, the retention semantics, the
legacy-shard fallback nor the feature scope change.

This is a **repository-only** correction. The live Supabase project was
configured by the owner directly (RLS enabled, no policies, service_role-only
column privileges on both tables); no SQL of this repository was executed by a
coding agent and the live database was not modified. `tests/test_aed_db_security.py`
pins the corrected grant/policy model against the migration text and against part
11 of §31.3, so the defect cannot return silently.

---

## 35. Appearance Persistence (panel text + Storage gallery)

Appearance (Glass UI → Appearance) customizes the shared header of the eleven
eligible main pages and can render one selected preview image above a page's
body. It persists in exactly two places and adds **no table**:

1. five columns on the existing singleton `panel_settings` row
   (`key = 'global'`), and
2. image OBJECTS in a dedicated private Supabase Storage bucket, addressed by
   the object key stored in `appearance_preview_image_key`.

The database never stores image bytes, signed/expiring URLs, Telegram file IDs
or original filenames, and there is **no gallery table**: the gallery IS the
Storage listing under the feature's prefix. The migration is
`20261109000000_add_panel_settings_appearance.sql` — part 15 of §31.3.

### 35.1 The five `panel_settings` columns

| Column | SQL type | Null | Default | Migration CHECK | Service validator |
|---|---|---|---|---|---|
| `appearance_header_title` | `text` | NO | `''` | `length(...) <= 1024` and no NUL (`position(chr(0) in …) = 0`) | `_validate_appearance_text`: string, ≤1024 chars, NUL-free |
| `appearance_header_body` | `text` | NO | `''` | same | same |
| `appearance_page_overrides` | `jsonb` | NO | `'{}'` | `jsonb_typeof(appearance_page_overrides) = 'object'` | `_validate_page_overrides`: dict ≤64 entries; page id non-empty ≤64 chars; only `title`/`body`; each a non-blank string ≤1024 chars |
| `appearance_preview_enabled` | `boolean` | NO | `false` | — (boolean type) | `_validate_bool` |
| `appearance_preview_image_key` | `text` | NO | `''` | `''` OR `~ '^[A-Za-z0-9][A-Za-z0-9/_.-]*$'` | `_validate_storage_key`: string ≤256 chars, NUL-free, empty or the same path regex |

The ownership chain is one-directional:
`backend/bot/handlers/appearance.py` (UI) → `appearance_service` (page ids,
composition, Storage operations) → `settings_service` (typed accessors, cache,
per-key validators, `_DEFAULTS`) →
`panel_settings_repository` (the ONLY module that touches the table) →
`panel_settings`. No handler writes the table directly.

`''` / `'{}'` mean **use the built-in default**: resetting a header writes the
empty value rather than a copy of the current customization, and resetting a
page override removes that page's entry. Only the eleven `MAIN_PAGE_IDS`
(`menu`, `save`, `del`, `profile`, `db`, `general`, `settings`, `cipher`,
`todo`, `ai`, `appearance`) are eligible; sub-panels, inputs and pickers are not
customizable. An absent page field keeps the page's own default, and because an
empty default body means “render live content”, an override body for such a page
is shown ABOVE that live content rather than replacing it.

### 35.2 The gallery is Storage, not a table

- **Bucket:** `appearance_service.bucket()` returns
  `os.getenv("APPEARANCE_MEDIA_BUCKET", "").strip()` — the dedicated private
  Appearance bucket only, never the AED/archive bucket. An empty value makes
  `storage_available()` false (the function also requires the Supabase client,
  i.e. `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`), and every gallery action
  reports the configuration help instead of pretending to work.
- **Prefix and key:** objects live under `IMAGES_PREFIX = "appearance/preview"`,
  named `appearance/preview/<32 lowercase hex>.<png|jpg|webp>`. The UI receives a
  32-hex **token**; the durable key is derived from it and validated against
  `^appearance/preview/([0-9a-f]{32})\.(png|jpg|webp)$`.
- **Inventory:** `gallery()` calls Storage `list()` on that prefix, reads each
  object's `size`/`created_at` metadata and maps the extension to a MIME type.
  It issues no table query. A listing failure returns `known=False` plus an
  error — never an “empty gallery”. `missing_selected` is reported when the
  stored key no longer appears in the listing.
- **Selection:** `panel_settings.appearance_preview_image_key` stores the
  selected object's key. It is the only durable link between the database and
  Storage; deleting the key clears the selection but never the bytes.

### 35.3 Upload, selection, deletion and reset

- **Validation (`validate_image`)** runs off the event loop and rejects, with a
  message and no stored object: empty files; more than **25 MiB**
  (`MAX_IMAGE_BYTES = 26_214_400`); anything that is not a decodable
  **PNG, JPEG or WebP** (format is read from the decoded image, not the
  filename); more than **8192 px per side**; more than **50 megapixels**; a
  declared MIME that contradicts the real format; and truncated/corrupt pixel
  data (full decode, or a bounded structural proof above 12 MP). The original
  bytes are stored untouched — no re-encode on upload.
- **Upload (`install_image`)** holds one in-process upload lock, re-reads the
  gallery, refuses at **10 images** (`MAX_GALLERY_IMAGES`) instead of evicting,
  validates, writes a NEW object, re-lists to confirm the object exists, and only
  then persists the key. If confirmation or the key write fails, the just-written
  object is deleted, so an unselected orphan is not left behind.
- **Select (`select_image`)** accepts only a token currently present in the
  listing, writes that key through `settings_service`, and never uploads, copies
  or deletes an object. Re-selecting the active image is a no-op.
- **Delete (`delete_image`)** resolves the token in the listing; if it is the
  SELECTED image it clears the stored key FIRST, then deletes exactly that one
  object. If Storage refuses, the owner is told the image is no longer selected
  but still stored. No other object is touched.
- **Clear selection (`clear_selection`)** writes `''` and deletes nothing; every
  stored image remains in the gallery.
- **Video support (no schema change):** the same key column selects either an
  image or a video object under `IMAGES_PREFIX`; the shared bounded gallery
  holds at most 10 images/videos. Videos are stored untouched (no transcode,
  resize or quality change), bounded only by Telegram's upload ceiling
  (`MAX_VIDEO_BYTES = 2 GiB`). Delivery uses only a Helper Bot direct upload
  (`messages.UploadMediaRequest` with `InputPeerEmpty` and
  `InputMediaUploadedDocument`, no chat message); the prepared Helper
  `InputDocument` is cached and persisted in the existing `bot_settings` JSON
  document `appearance_media_refs:v1`, and attached with the panel keyboard to
  the same inline panel message in the originating chat. Saved Messages is not
  used, and a missing/expired/refused reference shows a bounded error notice
  with the keyboard and refreshes through one bounded direct upload outside the
  inline window. Owner-initiated preview uploads use the narrow
  `appearance_preview_scope` exception for staged percentage tiers only; the
  hard limit, daily limit, concurrency, fail-closed accounting and ledger stay
  enforced.
- **Reset (`reset_header` / `reset_page_text`)** writes `''` or drops the page
  entry; it does not touch the preview image or the gallery.

### 35.4 What survives a restart, and what is process-local

Durable and restart-surviving: the five columns (hence the header text, page
overrides and the preview switch) and the selected object key; the image objects
themselves live in the bucket independently of the process. The gallery is
re-derived from Storage on demand.

Process-local only (never a source of truth, lost on restart and rebuilt):
`_DELIVERED` (panel/message id → composed text + rendition + version),
`_BUILT` (per-panel composed state), the bounded image byte/rendition cache
(`IMAGE_CACHE_BUDGET_BYTES`) and the ≤30 s delivery-readiness probe
(`_READY_*`). Losing them loses no customization.

`appearance_preview_enabled = false` renders a genuinely text-only panel while
keeping the stored key; a key missing from Storage yields `missing_selected` and
a text-only panel — no image is invented and the key is not silently replaced.

### 35.5 RLS and the access model are unchanged

`panel_settings` already has RLS enabled with SELECT-only grants for
`anon`/`authenticated`; the Appearance migration creates **no policy and no
grant**, so the boundary is identical. All writes go through the backend's
service-role client (which bypasses RLS), the dashboard reads through the
backend API, and the Storage bucket is private and reached only by the backend
service-role client. Appearance adds no anonymous or browser read path.

### 35.6 Migration status and rollback

The migration is **not applied** by any coding agent; applying it is a manual
owner action (the one-paste setup in §31.3, part 15, or the migration file).
Its header carries the idempotent rollback: drop the four Appearance CHECKs,
then the five columns. The rollback does **not** delete stored images, and after
it the five values degrade to the process cache and reset on restart — exactly
the state the migration fixes. Nothing in this section claims the live Supabase
project has the migration applied.

---

### 16.1 history_schedules (scheduled History state)

Phase 3B adds ONE cumulative History state per `(owner_id, peer_id)`, stored in
the dedicated `history_schedules` table. The migration is
`supabase/migrations/20261114180758_create_history_schedules.sql` (embedded as
§31.3 part 18). It has been applied to the connected Supabase project by the
owner; the live migration history records version `20261114180758`, name
`create_history_schedules`, and the repository filename now matches that
version. The live table structure, constraints, RLS posture, grants, sequence
privileges and a transactional CAS probe were checked; the probe was rolled
back and left no test row behind. No coding agent executed SQL or modified the
migration history. The Phase 4 owner wizard and the registered Phase 5
`scheduled_history` action use this state through the existing task path; live
scheduled execution remains unverified.

The table is owned by one `ai_tasks` row and is never a second task system:

    ai_tasks 1 ─── 1 history_schedules   (UNIQUE owner_id, peer_id)

| Column | Type | Nullable | Default / constraint |
|---|---|---:|---|
| `id` | `bigserial` | NO | PRIMARY KEY |
| `task_id` | `bigint` | NO | REFERENCES `ai_tasks(id)` **ON DELETE CASCADE** — physically deleting the owning task deletes its History state in the same statement. No cleanup worker and no second owner table exist |
| `owner_id` | `bigint` | NO | Owning Telegram user; every repository read/write filters by it. No owner FK exists because the repository has no owner table |
| `peer_id` | `bigint` | NO | The one Telegram peer this state belongs to; nonzero (`CHECK peer_id <> 0`) |
| `status` | `text` | NO | `'active'`; CHECK `active`, `paused`, `completed`, `failed`, `expired`, `deleted`. `deleted` is a **legacy invariant-repair** value, not a normal target; a `deleted` row is explicitly reused by an owner-authorized create instead of permanently blocking the peer |
| `baseline_cursor` | `bigint` | NO | `0`; CHECK `>= 0`. Immutable after creation — the id at or below which this schedule has no interest |
| `scanned_cursor` | `bigint` | NO | `0`; CHECK `>= 0`. Exclusive lower cursor through which raw messages were successfully committed as summarized or explicitly safely skipped |
| `summarized_cursor` | `bigint` | NO | `0`; CHECK `>= 0`. Exclusive lower cursor actually covered by `summary`; may be lower than `scanned_cursor` |
| `summary` | `text` | NO | `''`; CHECK `octet_length(summary) <= 32768` (32 KiB of UTF-8). Never truncated on write: an over-limit result fails and the previous summary remains |
| `revision` | `bigint` | NO | `0`; CHECK `>= 0`. Counts successful content revisions (summary commits and explicit resets); a recorded failure does not change it |
| `version` | `integer` | NO | `1`; CHECK `> 0`. Compare-and-set token incremented by **every** accepted write, including a recorded failure, so a stale commit cannot overwrite newer state |
| `last_error` | `text` | NO | `''`; CHECK `octet_length(last_error) <= 2048`. Bounded diagnostic from the last failure |
| `last_error_at` | `timestamptz` | YES | Set exactly when `last_error` is non-empty (`CHECK (last_error = '') = (last_error_at IS NULL)`) |
| `last_committed_at` | `timestamptz` | YES | Last successful summary commit; NULL until then |
| `created_at` / `updated_at` | `timestamptz` | NO | `now()` |

`CONSTRAINT history_schedules_owner_peer_key UNIQUE (owner_id, peer_id)` is the
ownership invariant: active, paused, completed, failed and expired tasks all
retain their state, so a second schedule for the same owner and peer is refused
while that row exists. A legacy `status = 'deleted'` row is the one explicit
repair edge: an owner-authorized create reuses that same row after resetting its
task, baseline/cursors and summary, advancing revision/version. Replacement or
transfer is never implicit.

`CONSTRAINT history_schedules_cursor_order CHECK (baseline_cursor <=
summarized_cursor AND summarized_cursor <= scanned_cursor)` ties the three
cursors together. `idx_history_schedules_task_id (task_id)` serves the owning
task lookup and the cascade; the unique constraint serves owner+peer reads.
There is no scheduler query and therefore no status/next-run index in Phase 3B.

**RLS and access.** RLS is enabled with **zero policies**. Every privilege is
revoked from `PUBLIC`, `anon` and `authenticated`, and exactly
`SELECT, INSERT, UPDATE, DELETE` are granted to `service_role` (the backend's
one client uses `SUPABASE_SERVICE_ROLE_KEY`). No client role can read the
summary, cursors or error metadata.

**Repository contract** (`backend/ai/database/task_repository.py`, shared by the
Supabase repository and `InMemoryTaskRepository`):

- `create_history_schedule(owner_id, task_id, peer_id, baseline_cursor)` —
  verifies the task belongs to the owner, refuses a live existing owner+peer
  row, and repairs a legacy `deleted` row in place. The `InMemoryTaskRepository`
  test fake (never a production fallback) removes the state when the task is
  physically deleted, mirroring the FK cascade.
- `get_history_schedule(owner_id, task_id)` / `get_history_schedule_by_peer`.
- `commit_history_success(...)` — ONE CAS update of summary, both cursors,
  revision, status and version together, guarded by `owner_id + peer_id +
  version`. A stale version writes nothing. An empty summary is allowed only
  when it equals the previous summary (the safe skipped-only case); it can
  never wipe a durable non-empty summary.
- `record_history_failure(...)` — ONE CAS update of error/status/version only;
  it never touches the summary or either cursor, and never bumps revision.
- `reset_history_summary(...)` — explicit owner-authorized reset of the summary
  to `''`, with `summarized_cursor = scanned_cursor`, revision/version advanced.
  Compaction is never automatic or destructive. The reset intentionally
  abandons prior coverage; it does not claim the abandoned content is
  summarized (the cursor is the next processing boundary, not a coverage
  assertion by itself).

**Durable-only contract.** History state is a durable checkpoint. When Supabase
is unavailable, times out, or the table is absent, every History read and
write raises `HistoryStorageUnavailable` and writes nothing. A commit is
reported successful only when the durable row is returned; process memory is
never substituted for the table, and a restart therefore cannot silently lose a
checkpoint that was reported as committed. `InMemoryTaskRepository` remains
available only as an explicitly injected test fake.

No scheduler, execution coordinator, UI or natural-language schedule parser is
part of Phase 3B. The repository primitives are foundation only.

## 17. Relationships

The task foundation and the Todo steps table are the two intentional enforced
relationships (`ai_task_occurrences.task_id` → `ai_tasks.id` RESTRICT;
`todo_steps.task_id` → `ai_tasks.id` CASCADE, §15). The following logical
relationships exist without foreign keys:

- `ai_messages.session_id` → `ai_sessions.session_id` (logical)
- `ai_tool_history.session_id` → `ai_sessions.session_id` (logical)
- `ai_usage.session_id` → `ai_sessions.session_id` (logical)
- `ai_task_occurrences.owner_id` must match `ai_tasks.owner_id` by repository validation; there is no owner FK.
- `owner_id` on existing tables links rows to the bot owner but is not a foreign key.

`ai_task_occurrences.task_id` → `ai_tasks.id` is enforced by the task
migration with `ON DELETE RESTRICT`. Other relationships remain logical;
future changes require separate review.

---

## 18. RLS Policy Model

All 29 application tables have RLS enabled. The live project currently has
22 canonical SELECT policies for `anon` + `authenticated`; seven tables have
zero policies. All backend reads and writes use the service-role client.

The live audit and hardening migration
`20261111143543_harden_public_schema_privileges.sql` established these
additional guarantees:

- `anon` and `authenticated` have **no INSERT, UPDATE, DELETE, TRUNCATE,
  REFERENCES or TRIGGER table privileges** on any table in `public`.
- They have no privileges on sequences in `public`.
- PostgreSQL's `postgres` role default privileges for future public tables
  and sequences no longer grant those client privileges.
- Fourteen redundant/non-canonical policies were removed. The remaining
  22 policies are the canonical `anon_select_*` policies.
- The three application trigger functions pin `search_path = pg_catalog`.
- Direct EXECUTE on `rls_auto_enable()` is revoked from `PUBLIC`, `anon`
  and `authenticated`. The registered `ensure_rls` event trigger remains
  enabled and continues to invoke it.

### Documented exceptions — tables with zero policies

The following five tables are deliberately service-role-only:
`api_credentials`, `aed_config`, `aed_archive_entries`,
`private_message_config` and `private_message_senders`. They have RLS
enabled and no client grants. `ai_preferences` is the sixth no-policy table:
it is non-canonical, empty, has no current repository consumer and is retained
for now rather than destructively dropped. The Phase 3B table
`history_schedules` (§16.1) is the seventh zero-policy, service-role-only table;
it is part of the live 29-table inventory since its migration was applied on
2026-11-14.

### Remaining public-read exposure — unresolved

The 22 canonical SELECT policies still use `USING (true)`. A holder of the
project's anon key can therefore read every row in those tables, including
sensitive records in `ai_messages`, `ai_sessions`, `ai_memories`,
`ai_tool_history`, `saved_items` and `bot_logs`.

The current repository says the React dashboard does **not** use the anon key
and reads through the backend API; `backend/db/client.py` uses only
`SUPABASE_SERVICE_ROLE_KEY`. That supports a service-role-only model, but the
live SELECT boundary was deliberately not changed in this migration. Revoking
SELECT and dropping the remaining 22 policies is a separate access-model
change and must be reviewed before application.

### Required policy model

- Server-only tables: RLS enabled, zero policies, no grants to
  `PUBLIC`/`anon`/`authenticated`; grant only the verbs required to
  `service_role`.
- Current dashboard-readable tables: one canonical SELECT policy per table,
  no client write grants. This is the existing compatibility posture, not a
  privacy boundary: `USING (true)` is public read access.
- New tables: RLS enabled at creation. Do not rely on RLS alone; define
  explicit table and sequence grants. The `postgres` default ACLs now fail
  closed for client write privileges.

The Supabase-managed `supabase_admin` default ACL could not be altered from
the available database role (PostgreSQL returned permission denied). The
application migration path uses the `postgres` owner; do not claim that
Supabase-managed defaults were changed.

---

## 19. Panel Database

The Glass Panel system uses a **column-per-setting** model on the
`panel_settings` table. Each setting is a real typed column — no
key-value store, no JSONB blobs.

### Architecture

```
Supabase (panel_settings table)
  ↓
PanelSettingsRepository  (raw DB access — backend/services/panel_settings_repository.py)
  ↓
PanelSettingsService     (cache + validation — backend/services/settings_service.py)
  ↓
Glass Panel (reads via get_*(), writes via set_*())
```

### Cache-First Reads

Every getter reads from an in-memory cache. The database is NEVER
queried on a button click. The cache is loaded once at startup from
the DB (or from hardcoded defaults if the DB is unavailable).

### Write-Through Cache

On any `set_*()` call, the service:
1. Validates the value against a type/range validator.
2. Writes to the DB via the repository.
3. Reloads the cache from the DB.

Cache and DB are never left inconsistent.

### Settings (12 wired columns + `ghost_seen_retention_seconds` migrated-but-unwired)

| Column | Type | Default | Range/Constraint |
|---|---|---|---|
| `auto_close_enabled` | bool | `true` | must be boolean |
| `auto_close_delay` | int | `120` | 5..3600 (seconds) |
| `max_deep_save_mb` | int | `50` | 1..500 (MB) |
| `delete_batch_size` | int | `100` | 1..1000 |
| `log_retention_days` | int | `7` | 1..365 (days) |
| `panel_timeout_seconds` | int | `300` | 30..86400 (seconds) |
| `allow_multiple_panels` | bool | `false` | must be boolean |
| `reuse_existing_panel` | bool | `true` | must be boolean |
| `language` | str | `"en"` | non-empty string |
| `debug_callbacks` | bool | `false` | must be boolean |
| `owner_only` | bool | `true` | must be boolean |
| `dashboard_font` | str | `"default"` | one of `FONT_KEYS` |
| `ghost_seen_retention_seconds` | int | `2592000` | `0` (Never) or 300..31536000 (5 min..365 days) |

`ghost_seen_retention_seconds` has **no accessor in `settings_service`
and no production consumer** (see §19.13); it is listed here because
the column exists and the Glass UI presets are tested, not because it
is wired. If the DB is unavailable, the service uses hardcoded
`_DEFAULTS` for all 12 wired settings. The bot continues to function
normally — all panel operations work with default values. Every
Supabase call that fails logs a warning and falls back silently.

---

## 20. In-Memory Fallback

The bot is designed to run **with or without Supabase**. When the DB
is unavailable, all operations use in-memory fallbacks:

| Table | Fallback mechanism |
|---|---|
| `saved_items` | in-memory list in `db/client.py` |
| `bio_state` | in-memory dict in `db/client.py` |
| `username_state` | in-memory dict in `db/client.py` |
| `bot_logs` | in-memory list in `db/client.py` |
| `panel_settings` | hardcoded `_DEFAULTS` dict in `settings_service.py` |
| `ai_config` | `_fallback_config` dict in `config_store.py` |
| `ai_sessions` | `InMemorySessionRepository` in `database/manager.py` |
| `ai_messages` | `InMemoryMessageRepository` in `database/manager.py` |
| `ai_memories` | `InMemoryMemoryRepository` in `database/manager.py` |
| `ai_tool_history` | `InMemoryToolHistoryRepository` in `database/manager.py` |
| `ai_provider_stats` | `InMemoryProviderStatsRepository` in `database/manager.py` |
| `ai_usage` | `InMemoryUsageRepository` in `database/manager.py` |
| `ai_preferences` | `InMemoryPreferencesRepository` in `database/manager.py` |
| `aed_config` | in-memory dict in `db/client.py` (`_fallback["aed_config"]`) |
| `aed_archive_entries` | in-memory list in `db/client.py` (`_fallback["aed_archive_entries"]`) |

The bot never crashes due to a database error. Every Supabase call that
fails logs a warning and falls back silently.

> **Design concern:** The silent fallback means schema problems are
> invisible at runtime. A table can be missing or a column can be absent
> and the bot will appear to function normally — but data is not
> persisted. The `ai_config` table is the most affected: trigger words
> and provider/model selections set by the user are lost on restart if
> the table or columns are missing. See [§19](#19-known-inconsistencies).

---

## 21. Known Inconsistencies

This section documents every discrepancy between the repository code,
the applied migrations, and this specification. Future migrations
MUST resolve all items marked **[MIGRATION REQUIRED]**.

### 19.1 `ai_config` — trigger columns not in any migration file

**Severity:** High

**Problem:** `config_store.py` reads and writes `trigger_en` and
`trigger_fa` columns on `ai_config`. The base migration
(`20260805075707`) creates `ai_config` but does NOT include these
columns. A migration file named `20260805130000_add_ai_trigger_columns`
was referenced in prior documentation but **does not exist** in the
`supabase/migrations/` directory.

**Impact:** When the bot tries to save trigger words to the database,
the Supabase API will either error (column does not exist) or silently
ignore the fields. The in-memory fallback catches the error, so the
bot continues running, but trigger words are lost on restart.

**Resolution [MIGRATION CREATED]:** Migration
`20260827000002_add_ai_config_trigger_columns.sql` adds
`trigger_en TEXT DEFAULT NULL` and `trigger_fa TEXT DEFAULT NULL` to
the `ai_config` table — embedded in part 1 of the one-paste setup (§31.3).

### 19.2 `ai_config` — `last_request_at` / `last_latency_ms` (RESOLVED in code)

**Severity:** Resolved

**Status:** `config_store.py::_save_config_sync` now includes
`last_request_at` and `last_latency_ms` in the DB payload, and
`record_request()` performs a targeted update of only those two columns.
The columns exist in the migration (`20260805075707`). No action
remaining for this item.

### 19.2a `ai_config` — `show_question` presentation preference

**Severity:** Medium

**Problem:** `config_store.py` includes `show_question` (boolean, the
durable "Show my message in AI replies" presentation preference) in every
`ai_config` upsert payload and merges it in `get_config` with a `False`
default. The base migration does not create this column. As with the
trigger columns (§19.1), an un-migrated database makes the whole upsert
degrade to the in-memory fallback, so the preference would be lost on
restart.

**Resolution [MIGRATION CREATED]:** Migration
`20260913000000_add_ai_config_show_question.sql` adds
`show_question BOOLEAN NOT NULL DEFAULT false` (idempotent, with
rollback SQL) — embedded in part 1 of the one-paste setup (§31.3). On a
database that has not run the setup, the application still serves the default
(`false`) and the toggle degrades to the in-memory fallback exactly like every
other `ai_config` key.
No second preference store exists; the RAM-only `ExecutionTelemetry`
store is NOT a source of truth for this preference.

### 19.2b `ai_config` — the three Gemini STT settings

**Severity:** Medium

**Problem:** `config_store.py` includes `stt_model`, `stt_language` and
`stt_passes` (the owner-editable speech-to-text behavior settings,
edited from AI → Settings → Advanced) in every `ai_config` upsert
payload and merges them in `get_config` with the defaults (empty model,
empty language, one pass). The base migration does not create these
columns. As with the trigger columns (§19.1) and `show_question`
(§19.2a), an un-migrated database makes the whole upsert degrade to the
in-memory fallback, so a Telegram change would be lost on restart.

**Resolution [MIGRATION CREATED]:** Migration
`20260917000001_add_ai_config_stt_settings.sql` adds
`stt_model TEXT`, `stt_language TEXT` and
`stt_passes INTEGER NOT NULL DEFAULT 1` (plus the
`ai_config_stt_passes_range` CHECK `BETWEEN 1 AND 3`) — idempotent, with
rollback SQL, embedded in part 1 of the one-paste setup (§31.3). On a database
that has not run the setup, the application still serves the defaults (the
single-pass route) and the Settings controls degrade to the in-memory fallback
exactly like every other `ai_config` key. These values are behavior, not deployment
configuration: no ENV variable is required for them and no second
settings store exists.

### 19.3 `panel_settings` — 10 columns missing from migrations

**Severity:** High

**Problem:** `settings_service.py` reads and writes 12 typed settings
columns on `panel_settings` (11 base settings + `dashboard_font`).
The base applied migrations only create 4 columns:
`key`, `auto_close_enabled`, `updated_at`, `update_stale_seconds`.
The remaining 10 columns (`auto_close_delay`, `max_deep_save_mb`,
`delete_batch_size`, `log_retention_days`, `panel_timeout_seconds`,
`allow_multiple_panels`, `reuse_existing_panel`, `language`,
`debug_callbacks`, `owner_only`) were supposed to be added by
migrations `20260730220000_panel_settings_column_model.sql` and
`20260730230000_panel_settings_full_13_columns.sql`, but **neither
file exists** in the repository.

**Impact:** When `panel_settings_repository.load()` tries to `SELECT *`
from the table, it will only get 4 columns. The missing columns will
be absent from the response dict. The `settings_service` cache-first
approach will fall back to hardcoded defaults for all missing columns.
Settings changes by the user are not persisted.

**Resolution [MIGRATION CREATED]:** Migration
`20260827000001_add_missing_panel_settings_columns.sql` adds all
10 missing columns to `panel_settings` with the types and defaults
listed in [§6](#6-panel_settings) (plus CHECK constraints mirroring the
`settings_service` validators) — embedded in part 1 of the one-paste setup
(§31.3).

Migration `20260823120000_add_dashboard_font_and_ghost_seen_settings.sql`
now exists and covers `dashboard_font` and (originally)
`ghost_seen_retention_days`; it was applied to the live database and
verified by the owner. `20260823130000_ghost_seen_retention_duration.sql`
then migrates that setting to `ghost_seen_retention_seconds`
(idempotent; backfills and drops the days column) — pending manual
application. The remaining 10 columns are delivered by
`20260827000001_add_missing_panel_settings_columns.sql`; see §30 for the
existing-database reconciliation that makes them land on a live table.

### 19.4 `bot_settings` table — NOT orphaned; Ghost Seen allow-list lives here

**Severity:** Corrected (previous doc claim was wrong)

**Problem:** This document previously claimed `bot_settings` had no
code references and should be dropped. That is false: Ghost Seen v2
(`backend/services/ghost_seen_v2.py`) actively reads and writes the
key `ghost_seen_allowed_chats` (JSON array of chat IDs) — loaded once
per process by `_ensure_allowed_loaded_async()` and persisted on every
Manage toggle by `_persist_allowed_to_db()`. It is the **only durable
store for the Ghost Seen per-chat privacy allow-list**.

**Verified restart lifecycle (persistence audit):** toggles run
`Manage → _toggle_permission_action → await _ensure_allowed_loaded_async()
→ allow_chat()/disallow_chat() → _persist_allowed_to_db()` (UPDATE, or
INSERT on first write, of the JSON array at `key =
'ghost_seen_allowed_chats'`). After a restart the handler `register()`
fires a background preload, and Browser/Manage open plus every toggle
await the SAME single in-flight load task; the loaded JSON list is
unioned into the runtime set and enforced by `is_chat_allowed()`.
Persistence races are closed: concurrent callers await the in-flight
load (a toggle can never persist a partial list over the persisted one)
and persist writes are serialized with an in-lock snapshot (the DB can
never end on an out-of-order stale value). Regression coverage:
`tests/test_65_ghost_seen_v2_restart_persistence.py`.

The table still has no `owner_id` (single-tenant assumption) and stores
a JSON blob where a relational representation is appropriate, but it
cannot be dropped until the allow-list is migrated to `ghost_chats`
(§23, §26, §22 item 8/9).

### 19.5 `ai_messages.tool_calls` — three-way mismatch

**Severity:** High

**Problem:** Three sources disagree about the `tool_calls` column:
- `MessageRecord` in `message_repository.py` defines it as a field.
- This document lists it as a column.
- The applied migration (`20260804145402`) does NOT create it.
- `persistence.py` does NOT write it.

**Impact:** If a Supabase-backed `MessageRepository` is ever wired up,
inserts will fail because the column does not exist in the database.

**Resolution [MIGRATION REQUIRED]:** A future migration must add
`tool_calls JSONB DEFAULT '[]'` to `ai_messages`. Code in
`persistence.py` should also be updated to populate it — but that is a
code fix, not a migration.

### 19.6 `ai_tool_history.result_data` — never written

**Severity:** Low

**Problem:** The `result_data` column exists in the migration and in
`ToolHistoryRecord`, but `persistence.py` never includes it in the
insert payload. It defaults to `'{}'` and is never populated.

**Resolution [CODE REQUIRED]:** `persistence.py` should include
`result_data` in its insert payload if available. This is a code fix,
not a migration.

### 19.7 `saved_items.short_code` / `saved_items.file_name` — dead columns

**Severity:** Low

**Problem:** Migration `20260718143752` added `short_code` and
`file_name` columns to `saved_items` and created 5 trigram GIN indexes
on them. No Python code ever reads or writes `short_code`. No Python
code ever writes `file_name` (the insert payload from `save_service.py`
does not include it). These columns and their dependent indexes are
dead weight.

**Resolution [MIGRATION REQUIRED]:** A future migration should drop
the trigram indexes and the dead columns. This must be done carefully —
dropping columns is a destructive operation that should only be
performed after confirming no data of value exists in them.

### 19.8 `ai_provider_stats` / `ai_usage` / `ai_preferences` — no migrations

**Severity:** Medium

**Problem:** Three AI tables have repository interfaces and in-memory
implementations but no migration has been applied for any of them.
The runtime operates entirely in-memory for these tables.

**Resolution [MIGRATION REQUIRED]:** The code now wires Supabase-backed
implementations for `ai_provider_stats` and `ai_usage` (via
`RepositoryManager` + `usage_recorder.py`); `ai_preferences` remains
interface + in-memory only. The runtime degrades to in-memory behavior
when Supabase is unavailable or the tables are missing. Migrations for
`ai_provider_stats` (`20260827000004`) and `ai_usage` (`20260827000003`)
have been generated and are created by part 1 of the one-paste setup (§31.3);
`ai_preferences` ([§14](#14-ai_preferences)) still has no migration
(see §22, item 6).

### 19.9 AI configuration persistence is non-deterministic

**Severity:** High

**Problem:** The AI configuration flow is:
1. User selects a provider → `config_store.save_config()` writes to DB.
2. If the DB write fails (table missing, column missing, network error),
   the error is caught, a warning is logged, and the in-memory fallback
   is updated.
3. On the next read, `config_store.get_config()` reads from the DB.
4. If the DB read fails, it falls back to the in-memory dict.
5. On restart, the in-memory dict is lost. The DB has no data. The
   user's configuration is gone.

This means configuration persistence depends on whether the database
is available and has the correct schema. If the schema is wrong, the
bot appears to work but does not persist anything.

**Resolution:** Resolve issues 19.1 and 19.3 (add missing columns via
migrations). After that, the configuration flow will be deterministic:
writes either succeed (data persists) or fail (error is visible).

### 19.10 `ai_messages.telegram_msg_id` — optional column for persistent reply resolution

**Severity:** Low (enhancement, not a bug)

**Problem:** The `ReplyResolver` (`backend/ai/context/reply_resolver.py`)
maps Telegram message IDs to full AI response content so that when the
owner replies to a previous AI message, the full untruncated AI text is
injected as high-priority context. Currently this mapping is stored
in-memory only (bounded LRU, 500 entries). On restart, all mappings are
lost — the owner can only get reply-aware context for AI messages
produced during the current process lifetime.

**Current behavior:** In-memory resolution works for active sessions.
This is the primary use case (the owner replies to a recent AI message
within the same session). The 200-character `text_preview` is used as
a fallback when the in-memory mapping is not found.

**Optional future schema change:** Add a `telegram_msg_id` column to
`ai_messages` so the resolver can fall back to a DB lookup when the
in-memory map misses. This would enable reply-aware context across
restarts.

**Required schema change (if implemented):**

| Table | Column | Type | Nullable | Default | Index | Purpose |
|---|---|---|---|---|---|---|
| `ai_messages` | `telegram_msg_id` | `bigint` | YES | `NULL` | `idx_ai_messages_tg_msg` (btree on `telegram_msg_id`) | Stores the Telegram message ID that contains the AI response. Enables the ReplyResolver to look up full AI content by Telegram message ID across restarts. |

**Why it is required:** Without this column, the in-memory resolver
cannot be backed by persistent storage. The column is nullable because
not all AI messages have a Telegram message ID (e.g. internal/system
messages). The index enables fast lookup by `telegram_msg_id` when
resolving a reply.

**Important:** This schema change is NOT required for the current
reply-aware context feature to work. The in-memory resolver is the
primary mechanism. This column would only add cross-restart persistence
as a fallback. Application code must NOT depend on this column existing —
the resolver must always handle the case where the column is absent.

### 19.11 `ai_database/manager.py` — partial Supabase wiring

**Severity:** Medium

**Problem:** `backend/ai/database/manager.py` wires Supabase-backed
implementations for **three** repositories when Supabase env vars are
present: `memory` (`SupabaseMemoryRepository` → `ai_memories`),
`provider_stats` (`SupabaseProviderStatsRepository` →
`ai_provider_stats`), and `usage` (`SupabaseUsageRepository` →
`ai_usage`). The remaining four (`session`, `message`, `preferences`,
`tool_history`) are still in-memory only. Separately, `persistence.py`
handles `ai_sessions`, `ai_messages`, `ai_tool_history` directly —
bypassing the repository pattern.

**Impact:** `ai_usage` and `ai_provider_stats` have **no applied
migration**, so their Supabase writes currently fail and degrade to
logged warnings (see §19.8). `ai_memories` has a live repository path
via the Engine, but nothing writes memories automatically (auto-memory
is off by default).

**Resolution [CODE REQUIRED]:** Either wire the remaining Supabase
implementations into the repository manager or remove the repository
abstraction.

### 19.12 `ghost_chats` — migrated table with no code consumer

**Severity:** High (schema hygiene + Ghost Seen correctness)

**Problem:** Migration `20260822090000` created `ghost_chats`
(`chat_id`, `display_name`, `last_preview`, `last_message_at`,
`unread_count`, timestamps) for the former "Ghost Room" design.
**No Python module reads or writes this table** — the only references
are skipped legacy tests in `tests/test_51_execution27.py`. The legacy
`backend/services/ghost_seen_service.py` that targeted it was removed
in the Ghost Seen v2 rebuild. The live Ghost Seen v2 feature persists
its per-chat privacy allow-list in `bot_settings` instead (§19.4).

**Impact:** Dead table today, and the allow-list lives in a legacy
key-value table without owner scoping.

**Resolution [MIGRATION + CODE REQUIRED]:** Repurpose `ghost_chats` as
the authoritative per-chat Ghost Seen state table (additive `owner_id`
+ `allowed` columns), migrate the `bot_settings` blob into it, then
drop `bot_settings`. See §23 and §26.

### 19.13 `ghost_seen_retention_seconds` — configured but unconsumed

**Severity:** Medium

**Problem:** The `panel_settings.ghost_seen_retention_seconds` column
(migration `20260823130000`, pending application) has **no accessor in
`settings_service.py`, no Glass UI panel, no retention job, and no code
consumer anywhere in `backend/`**. Only tests and this document
reference it. The legacy `ghost_seen_service.apply_retention` /
`delete_expired_rows` that would have consumed it was removed.

**Impact:** The setting is persisted but cannot be changed or read by
production code; no registry retention is enforced.

**Resolution:** Either wire the setting (accessor + Glass UI presets
already exist in tests) and implement a bounded retention job targeting
`ghost_chats` only (never Telegram RPC), or remove the column. The
schema is additive and correct as designed.

### 19.14 `panel_settings.update_stale_seconds` — migrated but never read

**Severity:** Low

**Problem:** Migration `20260730210551` added `update_stale_seconds`
(default 300). The heartbeat uses a hardcoded `_STALL_THRESHOLD = 90.0`
(`backend/runtime/heartbeat.py`) and never reads the setting; no other
module does either. The migration comment claiming "The watchdog reads
this value via settings_service on every tick" is false.

**Resolution [CODE REQUIRED]:** Either consume the setting in the
heartbeat invariant check or drop the column. Note the setting default
(300s) differs from the hardcoded threshold (90s) — wiring it changes
recovery behavior and must be tested.

### 19.15 `GHOST_SEEN_DESTINATION_CHAT_ID` / `_NAME` — defined, unused

**Severity:** Low

**Problem:** `backend/config.py` loads
`GHOST_SEEN_DESTINATION_CHAT_ID` / `GHOST_SEEN_DESTINATION_CHAT_NAME`
and `ghost_seen_v2.py` exposes `get_destination_chat_id()` /
`get_destination_chat_name()`. **No production code calls these
getters** — only tests. INVESTIGATION.md documents them as "for future
notification flows".

**Impact:** Dead environment configuration. Manual Reply and AI Reply
always deliver to the source private chat. If the destination flow is
never built, remove the env vars and getters; if it is built, it is
configuration (not database state) and must never override the source
chat as the AI Reply destination.

### 19.16 `dashboard_font` — backend 23-key list vs frontend 4-key list

**Severity:** Medium (UX, not schema)

**Problem:** The authoritative allow-list is `FONT_KEYS` (23 keys) in
`backend/helper/font_style.py`, enforced by `settings_service` and the
`panel_settings_dashboard_font_check` constraint. The web dashboard
(`src/App.tsx`) hardcodes 4 options (`default`, `system`, `mono`,
`serif`), of which `system` and `serif` are **not** valid backend keys
— the API rejects them, and any Glass-UI-selected key outside the 4
falls back to `default` in the dashboard.

**Impact:** The two surfaces can disagree about the active font after a
restart (dashboard shows its own fallback; Telegram panels keep the
persisted key).

**Resolution [CODE REQUIRED]:** Derive dashboard options from
`/api/settings` plus a shared key→CSS-stack map, or accept only backend
keys. Schema is correct; this is a frontend/backend contract fix.

### 19.17 `ai_preferences` — specified, in-memory only, no producer

**Severity:** Medium

**Problem:** `ai_preferences` has a full schema (§14) and an interface
+ `InMemoryPreferencesRepository`, but **no migration and no code path
that writes it**. `Dispatcher._load_preferences` reads
`preferences_repository.get_or_create(owner_id)` (in-memory only) and
falls back to `PreferencesContext()` defaults. No Glass UI or tool
writes preferences.

**Impact:** Personality/behavior preferences cannot persist across
restarts; every process start uses defaults.

**Resolution:** Either (a) add the migration + a Supabase-backed
repository + a Glass UI write path, or (b) mark the table speculative
and remove the interface until a producer exists.

### 19.18 `saved_items.save_code` — documentation drift (SV-NNNNNN → S####)

**Severity:** Low (documentation only)

**Problem:** §2 and the frontend type claimed codes like `SV-000001`.
The live generator `db/client.py::get_next_save_code` returns `S` + 4
characters (`S0001`, or a random `SXXXX` on collision) and writes only
`save_code` — the legacy `short_code` column (migration
`20260718143752`) is never written. Save type is always `'deep'`; the
`'forward'` value exists only for legacy rows and the CHECK constraint.

**Resolution:** §2 corrected in this revision. No schema change
required; `short_code`/`file_name` cleanup stays §19.7.

### 19.19 `ai_sessions` — primary-key drift between migration and spec

**Severity:** Low

**Problem:** The applied migration uses `id bigserial PRIMARY KEY` +
`session_id text UNIQUE`; this document (§8) and `persistence.py`
address rows by `session_id`. `ai_messages` / `ai_tool_history` /
`ai_usage` reference `session_id` logically (no FK).

**Resolution:** Acceptable as-is (unique `session_id` is the effective
key); optionally promote `session_id` to PK in a future cleanup
migration. No code change needed.

---

## 22. Migration Status — live audit 2026-11-11

This section records the connected project audit, not an assumption based on
migration filenames.

### Repository and remote migration history

- Repository contains **46 migration files** (**46** files: 44 schema migrations
  plus the two separately tracked post-setup privilege-hardening migrations;
  both Intelligent Reaction migrations — the enabled column and the
  probability column — are committed and not yet applied).
- Phase 3B's `20261114180758_create_history_schedules.sql` is **applied** to
  the connected project: the live migration history records version
  `20261114180758` (name `create_history_schedules`), and the repository
  filename matches that version. Live structure, constraints, RLS/grants,
  sequence privileges and a transactional CAS probe were verified; the probe
  was rolled back with no row left behind. The owner wizard and registered
  `scheduled_history` action are implemented; live scheduled execution remains
  unverified.
- Supabase migration history contains **4 records**, not 42. The live schema
  was evidently established through a mixture of canonical/manual setup and
  later tracked migrations. Do not invent the missing history rows.
- Live history records:
  - `20261109164548` — `20261109000000_add_panel_settings_appearance`.
    The history version differs from the repository filename prefix.
  - `20261111143543` — `harden_public_schema_privileges`.
  - `20261112000000` — `add_panel_settings_outbound_bandwidth`.
  - `20261114180758` — `create_history_schedules`.
    The repository filename was reconciled to this recorded version.
- The hardening migration is stored in the repository as
  `supabase/migrations/20261111143543_harden_public_schema_privileges.sql`.
  It has been applied and verified against the live project.
- The bandwidth migration is applied and verified. The singleton
  `panel_settings('global')` row contains `outbound_bandwidth_state = {}`
  and the column is `NOT NULL`, JSONB, with an object-type CHECK.
- The Appearance migration's history/file timestamp mismatch remains
  documented drift; no history rows were fabricated to conceal it.

### Live schema inventory

- **28** public application tables are present.
- All **179** expected core columns from the canonical bootstrap were found.
  The audited feature columns, including Appearance and outbound-bandwidth
  fields, are also present. No missing expected column was found.
- The six tables with zero RLS policies are
  `aed_archive_entries`, `aed_config`, `ai_preferences`,
  `api_credentials`, `private_message_config` and
  `private_message_senders`. Five are intentionally service-role-only;
  `ai_preferences` is non-canonical and unused.
- `api_credentials` and its Vault integration exist. `vault.secrets`
  currently contains zero rows; this is normal until the owner stores a
  credential. No secret was created by this audit.
- `ai_messages.tool_calls` and `ai_messages.telegram_msg_id` remain as
  legacy columns. Both were empty in the audit and have no current persistence
  consumer. They were **not dropped**.
- `saved_items.short_code` and `saved_items.file_name` remain documented
  compatibility columns and were not dropped.

### Security changes applied

Migration `20261111143543_harden_public_schema_privileges.sql`:

- Revoked client table write/DDL-adjacent privileges
  (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `REFERENCES`,
  `TRIGGER`) from `anon` and `authenticated` across `public`.
- Revoked their sequence privileges.
- Removed the same client write privileges from the `postgres` role's
  default ACLs for future public tables and sequences.
- Removed fourteen redundant/non-canonical RLS policies while retaining the
  22 canonical `anon_select_*` policies.
- Pinned `search_path = pg_catalog` on
  `panel_settings_updated_at()`, `set_updated_at()` and
  `update_ghost_chats_updated_at()`.
- Revoked direct EXECUTE on `rls_auto_enable()` from
  `PUBLIC`, `anon` and `authenticated`; the DDL event trigger remains
  enabled.

Post-migration verification returned: zero client table write grants, zero
client sequence grants, zero non-canonical policies, 22 canonical SELECT
policies, all 28 tables with RLS enabled, all three trigger search paths
pinned, and no client/PUBLIC EXECUTE on `rls_auto_enable()`.

### Remaining audit findings — not changed

1. **Public SELECT exposure:** the 22 canonical policies still use
   `USING (true)`. See §18. This is a real privacy exposure, not merely a
   linter warning. The repository indicates no current anon-key consumer, but
   revoking SELECT changes the documented access model and remains a separate
   decision.
2. **Unused indexes:** the performance advisor reports 22 indexes with no
   recorded usage. Low/unknown traffic makes usage counters insufficient
   evidence for deletion.
3. **Duplicate indexes:** the advisor reports four duplicate index pairs:
   `ai_sessions`, `bio_state`, `bot_logs` and `saved_items`. Their
   definitions and query plans must be reviewed before dropping one.
4. **Extension placement:** `pg_trgm` remains in `public`, matching the
   existing canonical bootstrap. Moving it requires a separate compatibility
   and index/operator review.
5. **Non-canonical table/columns:** `ai_preferences` is empty and unused;
   `ai_messages.tool_calls` and `telegram_msg_id` are empty legacy
   columns. They were not destructively removed in this audit.

No table, column, row or stored value was deleted or rewritten by the audit.
The only live DDL changes were the privilege, policy, function-configuration
and migration-history changes listed above.

---

## 23. Ghost Seen / Ghost PV (ghost_chats + bot_settings)

### 23.1 Current runtime state (source-verified)

Ghost Seen v2 (`backend/services/ghost_seen_v2.py` +
`backend/bot/handlers/ghost_seen_v2.py`) keeps the following state:

| State | Storage today | Survives restart? | Should it persist? |
|---|---|---|---|
| Per-chat privacy allow-list (`_allowed_chats`) | `bot_settings` key `ghost_seen_allowed_chats` (JSON array of chat IDs) | Yes (Supabase) / No (in-memory fallback) | **Yes** — authoritative per-chat permission |
| Message selection (`_selections`) | in-memory `dict[int, set[int]]` | No | No — transient UI state; never persisted (privacy) |
| Pending reply input (`_reply_states`) | in-memory `dict` | No | No — transient |
| AI Reply candidate state (`_ai_states` / `_ai_locks`, handler) | in-memory `dict` | No | No — transient |
| Manage directory cache (`_manage_directory`) | in-memory list + 60s TTL | No | No — cache |
| Browser/viewer page & query | lifecycle session nav stack | No | No — transient |
| `ghost_chats` registry rows | **unused table** | — | Designed for the corrected per-chat model (§26) |

The only durable Ghost Seen state is the allow-list. The `ghost_chats`
table exists in the live database but nothing writes it (§19.12). The
former `GHOST_ROOM_ID` output-routing env no longer exists anywhere in
the code; `GHOST_SEEN_DESTINATION_CHAT_ID/_NAME` are defined but unused
(§19.15).

### 23.2 Corrected table: `ghost_chats` — authoritative per-chat Ghost PV state

`ghost_chats` becomes the single authoritative table for per-chat Ghost
Seen state. The change is **additive-only** (no column is dropped):

| Column | Type | Nullable | Default | Purpose | Source requirement |
|---|---|---|---|---|---|
| `chat_id` | `bigint` | NO | — | Telegram chat ID (PK) | existing column |
| `owner_id` | `bigint` | NO | `0` | Owner scoping (single-tenant) | new — every other table carries `owner_id`; required for ownership consistency (§26) |
| `allowed` | `boolean` | NO | `false` | Ghost Seen opt-in permission for this chat | new — replaces the `bot_settings.ghost_seen_allowed_chats` JSON blob |
| `display_name` | `text` | NO | `''` | Last known display name | existing column |
| `last_preview` | `text` | NO | `''` | Last message preview (≤160 chars, PII-minimized) | existing column (write path optional — v2 currently renders live previews) |
| `last_message_at` | `timestamptz` | YES | — | Last activity | existing column |
| `unread_count` | `integer` | NO | `0` | Unread badge | existing column |
| `created_at` / `updated_at` | `timestamptz` | YES | `now()` | Timestamps | existing columns |

**Indexes:** keep `idx_ghost_chats_last_message`; add
`idx_ghost_chats_owner_allowed ON ghost_chats (owner_id) WHERE allowed`.

**RLS:** unchanged — single SELECT policy for `anon`, `authenticated`
USING `(true)`; all writes go through the service-role key.

**Migration path (one additive migration, see §22 items 8–9):**
`ADD COLUMN owner_id bigint NOT NULL DEFAULT 0`;
`ADD COLUMN allowed boolean NOT NULL DEFAULT false`; backfill from
`bot_settings.ghost_seen_allowed_chats`; index; afterwards drop
`bot_settings`. Paired code change (future, not part of this spec):
`ghost_seen_v2._ensure_allowed_loaded_async()` and
`_persist_allowed_to_db()` read/write this table instead of
`bot_settings`.

> **Proportionality note:** No per-message Ghost PV table is proposed.
> The feature processes messages but persists none of their content;
> selection/reply/AI-candidate state is explicitly transient. Message
> content never enters the database.

---

## 24. Migration Generation Rules

When generating new Supabase migrations from this document:

1. **This document is authoritative.** Every table, column, type,
   default, index, and constraint listed here must be created exactly
   as specified. If the code and this document disagree, this document
   wins — the code must be fixed to match.

2. **One migration per logical change.** Do not combine unrelated
   schema changes in a single migration. Each migration should address
   one item from the "Migrations That Must Be Generated" list in
   [§22](#22-migration-status).

3. **Always use `IF NOT EXISTS` / `IF EXISTS`.** Migrations must be
   idempotent — safe to re-run. Use `ADD COLUMN IF NOT EXISTS` (inside
   a `DO $$ ... END $$` block for older Postgres versions) and
   `DROP COLUMN IF EXISTS` / `DROP INDEX IF EXISTS`.

4. **Enable RLS on every new table.** Add one SELECT policy for
   `anon, authenticated` using `USING (true)` — this is a single-tenant
   self-bot, so all data is intentionally readable by the dashboard.

5. **Never use `DROP TABLE` or `DELETE` data** without explicit
   confirmation. The `bot_settings` drop and the dead-column drops in
   §19.7 are exceptions, documented and justified here.

6. **Never use `FOR ALL` in RLS policies.** Write separate policies per
   CRUD verb. For this project, only SELECT policies are needed (all
   writes go through the service-role key).

7. **Use `auth.uid()` for ownership checks** only in multi-user apps.
   This is a single-tenant self-bot — `USING (true)` is correct for
   SELECT policies.

8. **Test migrations against this document.** After generating a
   migration, verify every column, type, default, and index matches
   the specification in this document.

9. **Update this document before writing the migration.** If a schema
   change is needed, first update this document, then generate the
   migration from the updated spec. Never generate a migration that
   contradicts this document.

10. **Document the migration in §22.** After generating a migration,
    add it to the "Applied Migration Files" table with its file name,
    date, and a one-line description.

---

## 25. Self Bot Persistent State Inventory

Source-verified restart-survival matrix for every feature. "Storage"
is where the state lives today; "Must survive restart?" answers what
the actual source requires (not what would be nice).

| Feature | Persistent state | Storage today | Must survive restart? | Gap |
|---|---|---|---|---|
| Save / Deep Save | saved item metadata (code, origin, saved location, sender, media, tags, caption) | `saved_items` | **Yes** — retrieval/delete/discover/stats read it | none (schema drift only, §19.18) |
| Save codes | sequential counter + collision check | computed from `saved_items` count + unique check | **Yes** — codes must be stable | none |
| Bio automation | template, mood, custom_text, `is_active`, `last_bio` | `bio_state` | **Yes** — `ProfileEngine.updater` reads `is_active`/tokens from DB each minute | none |
| Username automation | template, mood, custom_text, `is_active`, `last_name` | `username_state` | **Yes** — same engine path | none |
| Profile scheduler runtime | active-engine flags, running task | in-memory (`profile/scheduler.py`) | No — restarted on boot from `BIO_UPDATE_ENABLED` / `USERNAME_UPDATE_ENABLED` + DB `is_active` rows | none |
| Panel / global settings | 20 typed settings (22 setting columns; `update_stale_seconds` and `ghost_seen_retention_seconds` have no accessor) | `panel_settings` (every column migrated; part 1 + parts 14/15/17) | **Yes** — settings must survive restart | no consumer for two columns (§19.13, §19.14) |
| Auto-Reaction | enabled flag + selected reaction emoji | `panel_settings` (part 14) | **Yes** | none |
| Intelligent Reaction | enabled flag for the AI-driven per-message reaction mode (AI probability + catalog reaction, independent random check) | `panel_settings` (part 17) | **Yes** | manual migration until applied; the fixed Auto-Reaction setting stays independent |
| Appearance header | global title + body + per-page overrides | `panel_settings` (part 15) | **Yes** — composed at the render boundary | none |
| Appearance preview switch | independent boolean; OFF renders text-only but keeps the stored image | `panel_settings` (part 15) | **Yes** | none |
| Appearance image gallery | 0–10 original images (PNG/JPEG/WebP) | Supabase Storage, dedicated private bucket named by `APPEARANCE_MEDIA_BUCKET`, prefix `appearance/preview/` | **Yes** (intended) — objects persist independently of the process | `APPEARANCE_MEDIA_BUCKET` must be configured; there is no gallery table by design (§35) |
| Appearance selected preview | the selected object's Storage KEY only | `panel_settings.appearance_preview_image_key` (part 15) | **Yes** | none — never bytes, signed URLs, file IDs or filenames (§35) |
| Appearance delivery state | composed panel text, built-page cache, image rendition/bytes, readiness probe (≤30 s) | in-memory (`appearance_service`) | **No** — cache/delivery only, rebuilt from the columns + Storage | none |
| Glass UI / dashboard font | selected font key | `panel_settings.dashboard_font` (CHECK on 23 keys) | **Yes** — persisted; key-surface mismatch §19.16 | §19.16 |
| Ghost Seen retention window | `ghost_seen_retention_seconds` | `panel_settings` column (migrated; part 1) | **Yes** (intended) — but no consumer exists | §19.13 |
| Heartbeat stall threshold | `update_stale_seconds` | `panel_settings` column (migrated; part 1) | No consumer | §19.14 |
| Ghost Seen allow-list | per-chat opt-in | `bot_settings.ghost_seen_allowed_chats` (JSON) | **Yes** — privacy permissions must survive restart | §19.4, §19.12 |
| Ghost Seen transient state | selections, reply input, AI candidate, page/query | in-memory | **No** — transient by design; never persisted | none |
| Ghost Seen registry rows | per-chat last-preview/unread metadata | `ghost_chats` (unused) | Only if the registry feature is built (retention setting implies intent) | §19.12, §26 |
| AI configuration | provider, model, temperature, max_tokens, system_prompt, history_budget, is_configured, triggers, show_question, STT, last-request stats | `ai_config` | **Yes** — restored on boot | none (trigger/show_question/STT columns delivered) |
| AI sessions / messages / tool history | conversation history + audit | `ai_sessions`, `ai_messages`, `ai_tool_history` | **Yes** (per design) — written by `ai/persistence.py` | §19.5 (`ai_messages.tool_calls` has no column), §19.6 (`result_data`) |
| AI memories | short/long/permanent tiers | `ai_memories` (Supabase repo wired; no automatic writer) | **Yes** (per design) — opt-in writes only | none |
| AI task scheduler | task definitions, schedules, actions, occurrence ledger | `ai_tasks`, `ai_task_occurrences` (part 1) | **Yes** — the scheduler resumes from them | none |
| Todo steps | ordered steps of ONE todo | `todo_steps` (part 8; manual) | **Yes** (when applied) | migration manual-only |
| AI usage + provider stats | per-request usage, per-provider aggregates | `ai_usage`, `ai_provider_stats` (own migrations, absorbed by part 1) | **Yes** (per design) | only that part 1 is applied |
| AI preferences | personality / behavior | in-memory only | **Yes** (per design) — no producer, no migration | §19.17 |
| AI reply context map | Telegram msg-id → full AI content | in-memory LRU (`reply_resolver.py`) | Optional enhancement (cross-restart reply resolution) | §19.10 |
| Emoji & Reaction | library, categories, mappings, global state, per-chat overrides | five dedicated tables (part 9; manual) | **Yes** (when applied) | migration manual-only; chat overrides implemented-not-approved (§32.6) |
| Private Message management | master config, access lists, action flags, per-sender counters | `private_message_config`, `private_message_senders` (parts 10/11/13; manual) | **Yes** | manual-only; the legacy `bot_settings` document is read once for import (§33) |
| Anti-Edit / Anti-Delete | config + bounded private-message archive | `aed_config`, `aed_archive_entries` (part 12; manual) | **Yes** (when applied) | manual-only; legacy `bot_settings` shards are the store until then (§34) |
| Test Modules snapshot | last validated provider/model results | `bot_settings` document `ai_test_snapshot:v1` (`settings_document_write`) | **Yes** — the panel restores it | none |
| API credential vault | credential METADATA only; secrets in Supabase Vault | `api_credentials` + `vault.secrets` (parts 2/3; manual) | **Yes** (when applied) | manual-only; deployment env keys remain the fallback (§29) |
| Structured logs | activity log | `bot_logs` | **Yes** (bounded by `log_retention_days`) | none |
| Runtime health telemetry | heartbeat/stats/diagnostics | in-memory (`health.py`, `diagnostics.py`) | No — by design | none |

Every "Yes" row is backed by a concrete source requirement; every
"No" row is transient UI/runtime state — or, for the Appearance delivery
state, a cache — that must NOT be persisted. A manual-only migration means the
SQL exists in `supabase/migrations/` but no setup has been applied to any
project by the coding agent; the feature then reports durable-store failures
honestly instead of claiming persistence.

---

## 26. Hermes Integration Boundary & Corrected Architecture

> **Scope note:** The supplied Hermes Runtime architecture document is
> NOT present in this repository (zero references to "hermes" exist in
> the tree). Hermes source was NOT inspected — nothing below claims it
> was. This section defines the boundary using the actual Telegram Self
> Bot source as the sole authority, and treats Hermes-owned persistence
> as a contract to be agreed with the Hermes side, not implemented here.

### A. Existing database architecture

See §1–§22. Summary: the migrations create **28 tables** — 6 core
(`saved_items`, `bio_state`, `username_state`, `bot_logs`, `panel_settings`,
`bot_settings`), 10 AI/automation (`ai_config`, `ai_sessions`, `ai_messages`,
`ai_memories`, `ai_tool_history`, `ai_usage`, `ai_provider_stats`, `ai_tasks`,
`ai_task_occurrences`, `todo_steps`) and 12 feature tables (`ghost_chats`,
five Emoji & Reaction tables, two Private Message tables, two Anti-Edit /
Anti-Delete tables, `api_credentials`, `history_schedules`). `ai_preferences` has **no migration and
no producer** (§14, §19.17). `bot_settings` is live (§19.4); `ghost_chats` has
no writer (§19.12). All access goes through the Supabase service-role key; the
generic tables keep SELECT-only RLS, while the Private Message and AED tables
use the restrictive service-role-only posture (§33.4, §34.7); in-memory
fallback applies wherever a repository finds no database.

### B. Existing Self Bot persistent state NOT correctly in the database

1. **Ghost Seen allow-list** — persisted, but in a legacy key-value
   table (`bot_settings`) with no owner scoping and a JSON blob
   (§19.4). Corrected representation: `ghost_chats` rows with
   `owner_id` + `allowed` (§23.2).
2. **Ghost Seen registry metadata** (`display_name`, `last_preview`,
   `last_message_at`, `unread_count`) — table exists, never written.
   Either write it (registry/retention feature) or keep it dormant;
   the retention setting (§19.13) implies the feature is intended.
3. **AI usage / provider stats / preferences** — usage and stats have
   repository code AND migrations (absorbed by part 1), but no setup has been
   applied to a live project; `ai_preferences` also has no migration and no
   producer (§19.8, §19.17).
4. **Settings columns without consumers** — `ghost_seen_retention_seconds`
   (§19.13), `update_stale_seconds` (§19.14).

### C. Proposed new persistent state (not yet delivered; each justified by source)

| Proposal | Source requirement | Table / column |
|---|---|---|
| `ghost_chats.owner_id` | owner scoping — every other table carries `owner_id` | new column |
| `ghost_chats.allowed` | replaces `bot_settings.ghost_seen_allowed_chats` JSON blob; the allow-list is per-chat relational state | new column |
| `ai_messages.tool_calls` | `MessageRecord` defines it; migration missing | new column (§19.5) |
| `ai_preferences` table | repository interface exists; no producer | create + producer (§19.17) |
| Verify `ai_config.trigger_en/fa` | Migration `20260827000002` exists and part 1 re-asserts them | no DDL proposed — confirm the applied schema (§19.1) |
| Verify the Appearance columns | Migration part 15 exists in this repository | no DDL proposed — apply part 15 (§6, §35) |

Nothing else is proposed. Specifically NOT proposed: per-message Ghost
PV storage, Telegram message content storage, execution/action logs
beyond `ai_tool_history`, provider credentials, session strings.

### D. Hermes-owned state (external contract — not implemented here)

Per the supplied architecture reference, Hermes may own: proposals,
durable task state, reasoning history, learning artifacts. None of
this exists in this repository and none is implemented here. Hermes
must NEVER own Telegram session/credentials or become the executor of
Telegram operations.

### E. Self-Bot-owned state

Everything in §A–§C: Telegram feature state, per-chat permissions,
save/profile/settings/AI configuration, execution history, audit logs.
The Self Bot is the sole authority on what actually happened on
Telegram (send/deliver results, message IDs, timestamps).

### F. Cross-system references / synchronization

- Join keys are **Telegram-native identifiers**: `owner_id` (bigint,
  Telegram user ID), `chat_id` (bigint), `message_id` (bigint).
- Hermes may reference Self Bot rows by these IDs; the Self Bot is
  authoritative for them. Hermes proposal IDs may reference back into
  Hermes-owned tables only.
- No bidirectional FK constraints; logical references only (existing
  convention).
- No synchronization daemon is proposed. If Hermes needs proposal
  state shared with the Self Bot, the Self Bot consumes it as read-only
  input and validates before any Telegram execution.

### G. Security boundaries

1. The Self Bot remains the **sole Telegram Execution Authority**. The
   database stores durable state and history only — it never executes
   Telegram actions, calls providers, or contains business logic.
2. Hermes/AI may reason, propose, classify, and return candidate
   actions, but cannot directly execute arbitrary Telegram operations.
3. **No credentials in the database**: no `SESSION_STRING`, `API_HASH`,
   provider API keys, `BOT_TOKEN`. AI/Telegram credentials stay in
   environment variables only.
   *Amended by §29 (API Credential Vault, PART 1):* provider API keys may
   additionally live in **Supabase Vault**, and the database then holds only
   non-secret credential METADATA (`api_credentials`). No table anywhere in
   this database stores a raw API key, and the column-level rule is
   unchanged.
4. **No AI SQL execution**: no shell executor, no arbitrary SQL
   executor, no Telegram method executor are added anywhere.
5. `is_owner` remains the single permission gate for every handler;
   the DB is never a trust boundary for Telegram actions.

### H. RLS / ownership

- Single-tenant self-bot: every table keeps exactly one SELECT policy
  for `anon, authenticated` USING `(true)`; all writes go through the
  service-role key (bypasses RLS).
- `owner_id` must exist on every table that holds owner-scoped data.
  `ghost_chats` gains it (§23.2); `bot_settings` is migrated away from;
  `panel_settings` is a global singleton (no `owner_id`, by design).
- No anon/authenticated write policies anywhere.

### I. Migration strategy

Follow §24 rules: doc-first, one logical change per migration,
idempotent (`IF NOT EXISTS`), RLS SELECT-only, log in §22. Priority
order: (1) §19.1 trigger columns + §19.3 panel_settings columns;
(2) `ai_usage` + `ai_provider_stats` (+ decide `ai_preferences`);
(3) `ghost_chats` correction + `bot_settings` drop (§22 items 8–9);
(4) §19.5/§19.6 column additions; (5) §19.7 dead-column cleanup.
Every migration is additive or explicitly documented destructive
(§19.7, §22 item 9) — never a surprise drop.

### J. Open decisions / unknowns

1. **`ai_preferences`**: wire fully (migration + producer + UI) or
   remove until a producer exists (§19.17).
2. **Ghost Seen registry**: is the dormant `ghost_chats` preview/unread
   metadata feature (and its retention setting) going to be built? If
   yes, the retention consumer (§19.13) is required; if no, drop the
   setting and keep the table as permission-only.
3. **`GHOST_SEEN_DESTINATION_CHAT_ID/_NAME`**: build the notification
   flow or remove (§19.15).
4. **`update_stale_seconds`**: wire into the heartbeat or drop (§19.14).
5. **Dashboard font surface**: align frontend options with the backend
   23-key allow-list (§19.16).
6. **`ai_sessions` PK** promotion to `session_id` (§19.19).
7. **`ai_messages.telegram_msg_id`** cross-restart reply resolution
   (§19.10) — optional enhancement, not required.
8. **Hermes-side schema** — cannot be verified from this repository;
   must be agreed with the Hermes repository owner.

### Per-table rationale for the corrected/proposed objects

Every column in §23.2 and §C answers "what actual source-code
requirement caused this field to exist?"; anything without a source
requirement is marked **REQUIRES SOURCE VERIFICATION** rather than
invented. The only schema object in this revision that is not yet
backed by a live writer is `ghost_chats.last_preview` / `unread_count`
— they are preserved (existing columns, no reason to drop) and flagged
under decision J.2.

---

## 27. Font System Persistence (current, verified)

### 27.1 What the font system actually is

The Glass UI font system is a **code-defined enumerated transform
registry**, not a database of font definitions:

- **Definitions:** `backend/helper/font_style.py` — `FontDef(key, label,
  convert, has_digit_glyphs)`; one authoritative allow-list `FONT_KEYS`
  (23 keys: `default`, `serif_bold`, `serif_italic`, `serif_bold_italic`,
  `sans`, `sans_bold`, `sans_italic`, `sans_bold_italic`, `script`,
  `script_bold`, `fraktur`, `fraktur_bold`, `double_struck`, `mono`,
  `small_caps`, `circled`, `circled_dark`, `fullwidth`, `parenthesized`,
  `underline`, `strikethrough`, `overline`, `wavy_underline`).
- **Identifier/slug:** the `key` string (e.g. `sans_bold`) IS the stable
  slug; there is no separate slug field.
- **Display name:** `FontDef.label` (e.g. "Sans Bold"), rendered
  self-demonstrating via `font_option_label()`.
- **Font definition:** a deterministic per-character Unicode transform;
  no external font resources, no CSS, no free-text input.
- **Enabled state:** every registry entry is always available; there is
  no per-font enable/disable state in the source.
- **Default selection:** the `default` key; `normalize_font_key()`
  falls back to it for any invalid key.
- **Ordering:** registry order (default first) — `FONT_KEYS` tuple order.
- **Metadata / versioning:** none. No version field, no custom fonts, no
  per-owner groupings.

### 27.2 What persists

Only ONE value is user-selected durable state: the active font key.

| Storage | Column / type | Constraint | Consumer |
|---|---|---|---|
| `panel_settings.dashboard_font` | `text NOT NULL DEFAULT 'default'` | CHECK against the 23-key allow-list (migration `20260823120000`) | Glass UI panel rendering (`helper/panel_render.py`), Bio/Username profile rendering (`profile/engine.py`), web dashboard (`src/App.tsx`) |

Read/write path: `settings_service.dashboard_font()` /
`set_dashboard_font()` → `panel_settings_repository` (write-through
cache). The dashboard maps the key to a fixed CSS stack; the Glass UI
maps it to the letter transform.

**Verified restart lifecycle (persistence audit):** selection
(`font_set` panel action or `PATCH /api/settings`) → validator
(`value in FONT_KEYS`) → `panel_settings_repository.update_field(
'dashboard_font', key)` (UPDATE … WHERE key = 'global') → on restart
`RuntimeSupervisor.start()` calls `settings_service.load_all()`
(`backend/runtime/supervisor.py`), hydrating the cache from
`panel_settings` before panels render → `dashboard_font()` serves the
restored key to `panel_render`, `profile/engine`, and
`GET /api/settings`. `load_all()` never writes defaults back to the DB,
so a restart cannot overwrite the persisted value. Caveat (pre-existing,
§19.3): if the DB write fails (e.g. migration not yet applied live),
`set_setting` degrades to the in-memory cache and still reports success
— the value sticks for the session only. Regression:
`tests/test_42_dashboard_font.py` (write-reaches-DB + restart restore +
startup-hydration guard).

### 27.3 Gaps / decisions

- **Frontend key-surface mismatch** — §19.16 (dashboard hardcodes 4
  keys; `system`/`serif` are rejected by backend validation).
- **PROPOSED:** none. No font table is needed; font definitions are
  code, and the single selected key is already a typed column. Adding a
  `fonts` table (slug/definition/order/version) would duplicate
  `font_style.py` with no source requirement.

---

## 28. Current vs Proposed Status Matrix

Legend: **CURRENT (verified)** = read/written by live code today.
**PROPOSED** = specified here; no migration applied and/or no live
producer yet.

| Domain / table | Status | Live writer/reader | Migration applied? |
|---|---|---|---|
| `saved_items` | CURRENT | `db/client.py`, `save_service`, retrieve/delete/discover/organize, `web/app` | Yes |
| `bio_state` | CURRENT | `db/client.py`, `profile/engine.py` (Bio) | Yes |
| `username_state` | CURRENT | `db/client.py`, `profile/engine.py` (Username) | Yes |
| `bot_logs` | CURRENT | `db/client.py::log` | Yes |
| `panel_settings` | CURRENT (12 accessors; 10 columns missing) | `settings_service` + `panel_settings_repository` | Partial — §19.3 |
| `ai_config` | CURRENT (trigger columns missing) | `config_store` | Partial — §19.1 |
| `ai_sessions` | CURRENT | `ai/persistence.py` | Yes |
| `ai_messages` | CURRENT (tool_calls col missing) | `ai/persistence.py` | Partial — §19.5 |
| `ai_memories` | CURRENT (repo wired; no auto writer) | `SupabaseMemoryRepository` via Engine | Yes |
| `ai_tool_history` | CURRENT | `ai/persistence.py`, `ai/tools/executor.py` | Yes |
| `bot_settings` | CURRENT (allow-list) | `ghost_seen_v2` | Yes |
| `ghost_chats` | **PROPOSED (corrected)** | no live writer today | Table exists; §23.2 correction not applied |
| `ai_usage` | **PROPOSED** | `SupabaseUsageRepository` + `usage_recorder` (wired; fails silently without table) | No |
| `ai_provider_stats` | **PROPOSED** | `SupabaseProviderStatsRepository` (wired) | No |
| `ai_preferences` | **PROPOSED** | interface + in-memory only; no producer | No |
| Ghost Seen allow-list | CURRENT (via `bot_settings`) → PROPOSED migration to `ghost_chats.allowed` | `ghost_seen_v2` | Backfill = §22 item 8 |
| Ghost Seen transient state | Intentionally NOT persisted (CURRENT design decision) | in-memory | n/a |
| Ghost Seen watermark / exclusions / delays | Do NOT exist in source; deliberately NOT added (would be REQUIRES SOURCE VERIFICATION) | — | n/a |
| Font definitions | CURRENT, code-only (`font_style.py`) | — | n/a |
| Font selection | CURRENT | `panel_settings.dashboard_font` | Yes |
| `ai_config.last_request_at` / `last_latency_ms` | CURRENT (resolved §19.2) | `config_store` | Yes (columns) |
| Scheduler active flags | CURRENT (runtime) + durable per-engine `is_active` in `bio_state` / `username_state` | `profile/scheduler.py` + engines | Yes |

---

---

## 29. API Credential Vault (PART 1)

> **Status: implemented in the repository; NOTHING was executed against
> Supabase.** The migration file exists, the application-side resolution
> boundary exists and is covered by tests, and the complete manual SQL is in
> §29.10–§29.11 below. The coding agent created **no table, no function, no
> extension, no schema change and no Vault secret**, and did not connect to
> Supabase. Every object in this section is pending an owner action.

**Migration file:** `supabase/migrations/20260919000001_create_api_credential_vault.sql`
— the executable statements in §29.10 are a byte-identical copy of that file's
statements.

### 29.1 Purpose — one generic secret architecture

Before this section the application had exactly one credential per provider, held
in a deployment environment variable. PART 1 adds the second source without
creating a second architecture:

```
ENV credentials            (unchanged — still the first credential)
        +
Supabase Vault credentials (new — additional, owner-managed)
        ↓
generic credential source         backend/ai/credential_source.py
        ↓
bounded credential pool           backend/services/stt_credential_pool.py (STT consumer)
        ↓
provider execution                the existing adapter for the current attempt
```

The design is deliberately **provider-agnostic**: the table and the RPC are keyed
by a free-form `provider` token, so today's Speech-to-Text providers (`gemini`,
`groq`, `speechmatics`) and a future Text-to-Speech provider (`openai`) reuse the
same table, the same RPC and the same application boundary. No `tts_*` secret
architecture is introduced anywhere.

### 29.2 `api_credentials` — credential metadata (contains NO secret)

| Column | PostgreSQL type | Nullability | Default | Notes |
|---|---|---|---|---|
| `credential_id` | `text` | NOT NULL | — | **PRIMARY KEY.** Stable, non-secret identifier, `^[A-Za-z0-9._-]{1,64}$` — the same alphabet and length the application refuses anything outside of. This is the only credential name that may appear in a log line. |
| `provider` | `text` | NOT NULL | — | Provider token shared with the runtime registry (`gemini`, `groq`, `speechmatics`, `openai`, …), `^[a-z0-9][a-z0-9._-]{0,31}$`. |
| `label` | `text` | NOT NULL | — | Non-secret display label for the owner; non-blank, ≤ 80 characters. |
| `owner_id` | `bigint` | NOT NULL | — | Owner scoping, consistent with every other owner-scoped table. `> 0`. |
| `enabled` | `boolean` | NOT NULL | `true` | A disabled credential is never returned by the RPC. |
| `priority` | `integer` | NOT NULL | `0` | Deterministic ordering; a **lower** value is tried first. `BETWEEN 0 AND 1000000`. |
| `vault_secret_id` | `uuid` | NOT NULL | — | **Foreign key** → `vault.secrets(id)` `ON DELETE CASCADE`. The only secret-bearing reference in the row. |
| `created_at` | `timestamptz` | NOT NULL | `now()` | Also the ordering tie-breaker after `priority`. |
| `updated_at` | `timestamptz` | NOT NULL | `now()` | Maintained by the writer, exactly like `ai_tasks` / `ai_task_occurrences` (this project has no `updated_at` trigger anywhere). |

**Does it contain secrets? NO.** There is no column of any name that can hold an
API key, token, password or session string — the schema has no `secret`,
`api_key`, `token`, `credential_secret` or equivalent column, and the test suite
asserts that the declared column list contains none. The raw key exists **only**
inside Supabase Vault; this table stores a *reference* to it.

Constraints

| Constraint | Kind | Definition |
|---|---|---|
| `api_credentials_pkey` | PRIMARY KEY | `(credential_id)` |
| `api_credentials_vault_secret_id_fkey` | FOREIGN KEY | `(vault_secret_id) REFERENCES vault.secrets(id) ON DELETE CASCADE` |
| `api_credentials_id_format` | CHECK | `credential_id ~ '^[A-Za-z0-9._-]{1,64}$'` |
| `api_credentials_provider_format` | CHECK | `provider ~ '^[a-z0-9][a-z0-9._-]{0,31}$'` |
| `api_credentials_label_not_blank` | CHECK | `length(btrim(label)) > 0 AND length(label) <= 80` |
| `api_credentials_owner_positive` | CHECK | `owner_id > 0` |
| `api_credentials_priority_range` | CHECK | `priority BETWEEN 0 AND 1000000` |

Indexes

| Index | Kind | Definition | Purpose |
|---|---|---|---|
| `api_credentials_pkey` | UNIQUE | `(credential_id)` | identity |
| `uq_api_credentials_vault_secret` | UNIQUE | `(vault_secret_id)` | **one Vault secret maps to exactly one credential.** A duplicate mapping would silently make rotation a no-op (the pool would "rotate" between two names for the same key), so it is refused at the schema level. |
| `idx_api_credentials_provider_order` | btree | `(provider, priority, created_at, credential_id)` | backs the single-provider resolution read |
| `idx_api_credentials_owner` | btree | `(owner_id, provider)` | backs the owner-scoped read |

RLS and grants

* `ALTER TABLE public.api_credentials ENABLE ROW LEVEL SECURITY;`
* **Policies: NONE.** Not one policy is created for `anon` or `authenticated`,
  and `REVOKE ALL … FROM PUBLIC, anon, authenticated` removes the default
  privileges. This is *deliberately different* from every other table in this
  document (which grant `anon` SELECT for the read-only dashboard): credential
  bookkeeping has no dashboard consumer, so it is exposed to nobody.
* `GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.api_credentials TO service_role;`
  — the backend's service-role client is the only writer/reader. (The service
  role also bypasses RLS, as for every other table.)

### 29.3 `api_credential_pool(p_provider text, p_owner_id bigint DEFAULT NULL)` — the ONE resolution boundary

| Property | Value |
|---|---|
| Args | `p_provider text` (required) · `p_owner_id bigint` (optional, default `NULL`) |
| Returns | `TABLE(credential_id text, secret text, priority integer, enabled boolean)` |
| Language / volatility | `sql`, `STABLE` |
| Security | `SECURITY DEFINER`, `SET search_path = ''` (hardened; the body is fully qualified) |
| Ownership | `OWNER TO postgres` — the role that owns `vault.decrypted_secrets` |
| Execute grants | `REVOKE ALL … FROM PUBLIC, anon, authenticated` then `GRANT EXECUTE … TO service_role` |
| Row ceiling | `LIMIT 8` (a fixed database-side bound; the application applies its own ceiling of 4 — `credential_source.MAX_CREDENTIALS_PER_PROVIDER`) |
| Ordering | `ORDER BY priority ASC, created_at ASC, credential_id ASC` — fully deterministic, no ties |
| Filters | `provider = p_provider AND enabled AND (p_owner_id IS NULL OR owner_id = p_owner_id)` |

It joins `api_credentials` to `vault.decrypted_secrets` on
`decrypted_secrets.id = api_credentials.vault_secret_id` and returns
`decrypted_secret AS secret`. **The application never reads `vault.*` directly**;
the SECURITY DEFINER function reads it on the backend's behalf, which keeps the
Vault schema, naming and access policy entirely the owner's.

The parameter shape is **the M2.4 contract unchanged**: the runtime calls
`db.rpc("api_credential_pool", {"p_provider": provider})`, and because
`p_owner_id` carries a default it is simply omitted. Owner scoping is available
at the database boundary for the phase that needs it (the credential-management
surface), without a second function.

What it deliberately is **not**: not a generic SQL endpoint, not a
`SECURITY INVOKER` function, not variadic, not a table-returning view of every
provider, and not callable by `anon`/`authenticated`.

### 29.4 `stt_credential_pool(p_provider text, p_owner_id bigint DEFAULT NULL)` — deprecated compatibility alias

The M2.4 documentation named this function, so the migration keeps it as a thin
alias (`SELECT * FROM public.api_credential_pool(p_provider, p_owner_id)`) with
the same signature, the same security posture, the same grants and the same
return shape. The application calls the generic name; the alias exists so an
installation that implemented the earlier name keeps working. It is marked
`@deprecated` in a `COMMENT ON FUNCTION` and is scheduled for removal in a later
phase once no deployment relies on it.

### 29.5 Supabase Vault architecture and the secret mapping

```
Supabase Vault                                  public schema
┌──────────────────────────┐                    ┌───────────────────────────────┐
│ vault.secrets (encrypted)│◄── FK (CASCADE) ───│ api_credentials.vault_secret_id│
└──────────┬───────────────┘                    │ provider / label / enabled /   │
           │ decrypted on read                  │ priority / owner_id            │
           ▼                                    └───────────────────────────────┘
   vault.decrypted_secrets  ──► api_credential_pool() ──► service role ──► credential_source
```

* The extension is `supabase_vault`, installed into the `vault` schema by
  `CREATE EXTENSION IF NOT EXISTS supabase_vault WITH SCHEMA vault;`. On a
  Supabase project where Vault has not been enabled yet, the owner may need to
  enable it from the dashboard (Database → Extensions) if the SQL role lacks the
  privilege; the statement is otherwise idempotent.
* **Mapping is deterministic and one-to-one:** one `vault.secrets` row → one
  `api_credentials` row (enforced by `uq_api_credentials_vault_secret`). The
  application never guesses a secret's name: it reads the row's
  `vault_secret_id`.
* The application knows nothing about Vault internals beyond the RPC's return
  shape — no table name, no key id, no nonce, no decryption key is referenced in
  Python.

### 29.6 Security model

| Boundary | Rule |
|---|---|
| Raw secret at rest | **only** inside `vault.secrets` (encrypted by Vault) |
| Raw secret in `public` | **never** — `api_credentials` has no secret column |
| Raw secret in application memory | only inside `credential_source.CredentialRecord.secret` for the attempt that needs it |
| Raw secret in logs | **never** — the only credential identifier logged is `credential_id` (a non-secret label the owner chose) |
| Raw secret to the AI layer / Telegram | **never** — the credential modules import nothing from `backend.bot` or Telethon, and no key is ever formatted into a message |
| Table access | service role only; RLS enabled with zero policies; `anon`/`authenticated` revoked |
| Function access | `EXECUTE` granted to `service_role` only; `PUBLIC`/`anon`/`authenticated` revoked |
| `search_path` hijack | impossible — `SECURITY DEFINER` + `SET search_path = ''` + fully qualified body |
| Owner scoping | `owner_id NOT NULL` plus the optional `p_owner_id` filter on the resolver |
| Arbitrary SQL | no dynamic SQL, no `EXECUTE`, no user-supplied identifier |

### 29.7 ENV compatibility (unchanged)

The deployment environment remains the **first** credential for every provider,
resolved through each provider adapter's *own declared* variable names
(`AI_GEMINI_API_KEY` → `GEMINI_API_KEY`, `AI_GROQ_API_KEY` → `GROQ_API_KEY`,
`AI_SPEECHMATICS_API_KEY`). There are no numbered `*_KEY_1`/`*_KEY_2` variables,
no environment scanning, and no automatic migration of an ENV secret into Vault.
Ordering is `(priority, source order)`, and the ENV credential is
`priority=0, order_index=0`, so an installation that configures no pool behaves
exactly as it did before this phase.

### 29.8 Failure behaviour and orphan handling

| Situation | Behaviour |
|---|---|
| Migration not applied / RPC missing | PostgREST answers with an error; the runtime logs one bounded warning (`STT_CREDENTIAL_VAULT_READ_FAILED provider=… error=…`) and keeps the ENV credential. Media processing is unaffected. |
| RPC refuses (permission / role) | same as above |
| Read exceeds the 5 s ceiling | `run_sync_db` times out, same bounded warning, ENV credential retained |
| Response is not a list, or a row is not an object | that row/response contributes nothing |
| Row has no `credential_id`, an id outside `[A-Za-z0-9._-]{1,64}`, or an empty `secret` | row contributes nothing (refused, never sanitized) |
| Row has `enabled: false` | row contributes nothing |
| Vault secret deleted | `ON DELETE CASCADE` removes the metadata row, so the credential disappears from the pool atomically and the table can never advertise an unresolvable credential |
| Metadata row deleted / disabled | the credential disappears from the pool; the Vault secret may remain as an **inert orphan** — the RPC only ever returns secrets anchored by a metadata row, so an orphan is never returned and never logged. Removing the orphan is an owner action in the Vault UI/SQL. |
| Credential is revoked but still configured | the runtime's credential health (process-local, M2.4) cools it down; `credential_source.mark_stale()` refreshes the snapshot at the next settings apply |

### 29.9 Application consumers

| Consumer | Role |
|---|---|
| `backend/ai/credential_source.py` | the **only** module that calls the RPC (`VAULT_RPC = "api_credential_pool"`; `LEGACY_VAULT_RPC` names the alias for reference). Resolves the ENV credential, merges the Vault rows, validates them, orders them and caches the bounded snapshot. |
| `backend/services/stt_credential_pool.py` | the STT consumer: rotation order, credential health/cooldown, credential-vs-provider failure classification. **Compatibility is unchanged** — it calls the same `credential_source.load()`, so switching the RPC name changed no STT behaviour. |
| a future TTS consumer | the same `credential_source.load(provider, env_var_names)` call with `provider="openai"` — no new module, table or RPC |

### 29.10 Manual Supabase SQL — NOT EXECUTED BY AI

This is the object contract for the Vault PART 1 migration. Its executable copy
is **part 2 of the ONE deployment block in §31.3** — apply that block in the
Supabase SQL Editor **as `postgres`**, not this snippet on its own. It is
idempotent (`IF NOT EXISTS` / `CREATE OR REPLACE`), has not been run by the
coding agent, and no Vault secret is created by it.

```sql
-- ============================================================================
-- 1. Supabase Vault — the ONLY place a raw secret may live
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS supabase_vault WITH SCHEMA vault;

-- ============================================================================
-- 2. api_credentials — credential METADATA. No secret column exists here.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.api_credentials (
    credential_id    text        PRIMARY KEY,
    provider         text        NOT NULL,
    label            text        NOT NULL,
    owner_id         bigint      NOT NULL,
    enabled          boolean     NOT NULL DEFAULT true,
    priority         integer     NOT NULL DEFAULT 0,
    vault_secret_id  uuid        NOT NULL
                                 REFERENCES vault.secrets(id) ON DELETE CASCADE,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT api_credentials_id_format
        CHECK (credential_id ~ '^[A-Za-z0-9._-]{1,64}$'),
    CONSTRAINT api_credentials_provider_format
        CHECK (provider ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    CONSTRAINT api_credentials_label_not_blank
        CHECK (length(btrim(label)) > 0 AND length(label) <= 80),
    CONSTRAINT api_credentials_owner_positive
        CHECK (owner_id > 0),
    CONSTRAINT api_credentials_priority_range
        CHECK (priority BETWEEN 0 AND 1000000)
);

CREATE INDEX IF NOT EXISTS idx_api_credentials_provider_order
    ON public.api_credentials (provider, priority, created_at, credential_id);
CREATE INDEX IF NOT EXISTS idx_api_credentials_owner
    ON public.api_credentials (owner_id, provider);
CREATE UNIQUE INDEX IF NOT EXISTS uq_api_credentials_vault_secret
    ON public.api_credentials (vault_secret_id);

ALTER TABLE public.api_credentials ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.api_credentials FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.api_credentials TO service_role;

COMMENT ON TABLE public.api_credentials IS
    'API credential METADATA for every provider. Stores NO secret: the key lives in Supabase Vault and is referenced by vault_secret_id. Service-role only.';
COMMENT ON COLUMN public.api_credentials.credential_id IS
    'Stable, non-secret identifier (1-64 chars, [A-Za-z0-9._-]). This is the only credential name that may appear in a log line.';
COMMENT ON COLUMN public.api_credentials.provider IS
    'Provider token shared with the runtime registry (e.g. gemini, groq, speechmatics, openai).';
COMMENT ON COLUMN public.api_credentials.label IS
    'Non-secret human label for the owner.';
COMMENT ON COLUMN public.api_credentials.priority IS
    'Deterministic ordering; a LOWER value is tried first. Ties fall back to created_at then credential_id.';
COMMENT ON COLUMN public.api_credentials.vault_secret_id IS
    'Reference to vault.secrets(id). The raw key exists only in Vault; deleting the secret cascades this metadata row.';

-- ============================================================================
-- 3. api_credential_pool — the ONE resolution boundary (provider-generic)
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_pool(
    p_provider text,
    p_owner_id bigint DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    secret        text,
    priority      integer,
    enabled       boolean
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT c.credential_id,
           d.decrypted_secret AS secret,
           c.priority,
           c.enabled
      FROM public.api_credentials AS c
      JOIN vault.decrypted_secrets AS d
        ON d.id = c.vault_secret_id
     WHERE c.provider = p_provider
       AND c.enabled
       AND (p_owner_id IS NULL OR c.owner_id = p_owner_id)
     ORDER BY c.priority ASC, c.created_at ASC, c.credential_id ASC
     LIMIT 8;
$$;

ALTER FUNCTION public.api_credential_pool(text, bigint) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_pool(text, bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_pool(text, bigint) TO service_role;

COMMENT ON FUNCTION public.api_credential_pool(text, bigint) IS
    'Returns the ordered, ENABLED credentials of ONE provider with each secret decrypted from Supabase Vault. At most 8 rows. Callable by service_role only.';

-- ============================================================================
-- 4. stt_credential_pool — deprecated alias of the same contract
-- ============================================================================

CREATE OR REPLACE FUNCTION public.stt_credential_pool(
    p_provider text,
    p_owner_id bigint DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    secret        text,
    priority      integer,
    enabled       boolean
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT * FROM public.api_credential_pool(p_provider, p_owner_id);
$$;

ALTER FUNCTION public.stt_credential_pool(text, bigint) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.stt_credential_pool(text, bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.stt_credential_pool(text, bigint) TO service_role;

COMMENT ON FUNCTION public.stt_credential_pool(text, bigint) IS
    'Deprecated compatibility alias of api_credential_pool. Use api_credential_pool.';

-- ============================================================================
-- 5. PostgREST schema cache
-- ============================================================================

NOTIFY pgrst, 'reload schema';
```

**Populating the pool (owner action, run once per credential).** The secret goes
into Vault; the table receives only its reference. Replace the placeholders — no
real key belongs in any file in this repository.

```sql
-- 1. Store the key in Vault (Vault encrypts it; this is the ONLY secret write).
SELECT vault.create_secret('<THE_API_KEY>', 'speechmatics-a', 'Speechmatics credential A');

-- 2. Map it into the pool. The metadata row holds no secret.
INSERT INTO public.api_credentials
    (credential_id, provider, label, owner_id, enabled, priority, vault_secret_id)
SELECT 'sm-a', 'speechmatics', 'Speechmatics A', <BOT_OWNER_ID>, true, 10, id
  FROM vault.secrets
 WHERE name = 'speechmatics-a'
ON CONFLICT (credential_id) DO NOTHING;

-- 3. Confirm what the runtime will resolve (never prints a secret here).
SELECT credential_id, provider, enabled, priority
  FROM public.api_credentials
 ORDER BY provider, priority, created_at;
```

### 29.11 Manual rollback SQL — NOT EXECUTED BY AI

Destructive: it removes the credential metadata and both functions. It does
**not** drop the shared `supabase_vault` extension and does **not** delete any
Vault secret — delete secrets explicitly in the Vault UI/SQL only when you are
certain nothing else uses them, because Vault holds no reference back to this
schema.

```sql
-- 1. Resolvers first (they depend on the table).
DROP FUNCTION IF EXISTS public.stt_credential_pool(text, bigint);
DROP FUNCTION IF EXISTS public.api_credential_pool(text, bigint);

-- 2. Then the metadata table (and, with it, every credential definition).
DROP TABLE IF EXISTS public.api_credentials;

-- 3. NOT dropped by this rollback, on purpose:
--    * EXTENSION supabase_vault — shared by the project, may serve other secrets;
--    * rows in vault.secrets     — owned by Vault; remove them explicitly:
--         SELECT id, name FROM vault.secrets ORDER BY name;
--         SELECT vault.delete_secret('<secret-id>');
--    * the ENV credentials on Render — untouched by design.
NOTIFY pgrst, 'reload schema';
```

### 29.13 API Credential Vault (PART 2) — owner-scoped credential management

> **Status: implemented in the repository; NOTHING was executed against
> Supabase.** Five SECURITY DEFINER functions are added by
> `supabase/migrations/20260919000002_credential_vault_management.sql`; the complete
> manual SQL is §29.14 and the reversal SQL is §29.15. The coding agent created **no
> function, no table, no column, no index, no policy, no schema change and no Vault
> secret**, deleted no key, and did not connect to Supabase.

**Migration file:** `supabase/migrations/20260919000002_credential_vault_management.sql`
— the executable statements in §29.14 are a byte-identical copy of that file.
**Depends on:** PART 1 (`20260919000001_create_api_credential_vault.sql`, §29.1–§29.12),
which must be applied first.

PART 1 made a credential *resolvable*; PART 2 makes it *manageable* from Telegram.
Neither half adds a second secret store:

```
Telegram owner
    ↓
AI → Media Analysis → API Credentials        backend/bot/handlers/ai_credentials.py
    ↓
credential management service                backend/services/credential_service.py
    ↓
the five functions of this section
    ├── public.api_credentials   (metadata only — still NO secret column)
    └── vault.secrets            (the raw key, written only through vault.create_secret)
    ↓
public.api_credential_pool  (PART 1, UNCHANGED)
    ↓
STT providers (gemini, groq, speechmatics)   ·   future TTS providers (openai)
```

#### 29.13.1 The five functions

| Function | Purpose | Touches a secret? | Return shape |
|---|---|---|---|
| `api_credential_list(p_owner_id bigint, p_provider text DEFAULT NULL)` | the owner's credential METADATA, optionally for one provider | **NO** — it never reads a secret column or view | 7-column metadata table, ≤ 64 rows |
| `api_credential_create(p_owner_id bigint, p_provider text, p_label text, p_secret text, p_priority integer DEFAULT 0, p_enabled boolean DEFAULT true)` | creates the Vault secret AND the metadata row referencing it | **WRITES** one (the argument is handed straight to `vault.create_secret`) | the metadata row |
| `api_credential_replace_secret(p_owner_id bigint, p_credential_id text, p_secret text)` | swaps in a NEW secret and removes the old one | **WRITES** one | the metadata row |
| `api_credential_update(p_owner_id bigint, p_credential_id text, p_label text DEFAULT NULL, p_enabled boolean DEFAULT NULL, p_priority integer DEFAULT NULL)` | metadata only: label / enabled / priority | **NO** — it cannot read or rotate a key | the metadata row |
| `api_credential_delete(p_owner_id bigint, p_credential_id text)` | removes the Vault secret and the metadata row | **DELETES** one (never returns it) | `boolean` |

All five live in `public`, are `CREATE OR REPLACE` (idempotent), return **metadata
only** — `credential_id, provider, label, enabled, priority, created_at,
updated_at` — and **no function can return a secret**: there is no return shape in
this migration that can hold one.

#### 29.13.2 Parameter and return contract

| Item | Value |
|---|---|
| `p_owner_id` | `bigint`, **required by every call**. `<= 0` raises `invalid_owner`. Every statement filters on it, so one owner can never read or modify another owner's credential. |
| `p_provider` | `text`, the free-form provider token shared with the runtime registry (`^[a-z0-9][a-z0-9._-](0, 31)$`, else `invalid_provider`). |
| `p_label` | `text`, non-blank and ≤ 80 characters (`invalid_label`). |
| `p_priority` | `integer`, `0 … 1000000` (`invalid_priority`); lower is tried first. |
| `p_enabled` | `boolean`; a disabled credential is never returned by `api_credential_pool`. |
| `p_credential_id` | `text`, `1 … 64` characters from `[A-Za-z0-9._-]` (`invalid_credential`); the same identity PART 1 declared. |
| `p_secret` | `text`, accepted **only** by create and replace: empty raises `empty_secret`, longer than 8192 characters raises `secret_too_long`. |
| Unknown credential | raises `credential_not_found` (except delete, which returns `false`). |
| Ordering (list) | `provider, priority, created_at, credential_id` — the same order `api_credential_pool` resolves in. |
| Row ceiling (list) | `LIMIT 64`. |

#### 29.13.3 Security model

| Concern | Value |
|---|---|
| Language / volatility | `api_credential_list` is `sql STABLE`; the four writers are `plpgsql VOLATILE`. |
| Security | **`SECURITY DEFINER`** on all five, so they read and write `vault.*` on the caller's behalf and the application never needs a privilege on the Vault schema. |
| `search_path` | **`SET search_path = ''`** on all five, with a fully qualified body — a caller cannot hijack resolution through the search path. |
| Ownership | `ALTER FUNCTION … OWNER TO postgres;` on all five. |
| Grants | `REVOKE ALL … FROM PUBLIC, anon, authenticated;` then `GRANT EXECUTE … TO service_role;` — `service_role` only, exactly like the PART 1 resolution function. |
| RLS | The PART 1 table already has RLS enabled with **no policy** and no grant to `anon`/`authenticated`; PART 2 does not alter it. Owner scoping is enforced inside each function by `p_owner_id`. |
| Dynamic SQL | **None.** No `EXECUTE format`, no string-built statement, no `SET LOCAL ROLE`: these are five fixed functions, not a query endpoint. |
| `usage` tokens | No function in this section calls `supabase_vault`, `usage` or any administrative helper. |

#### 29.13.4 Secret exposure boundary

| Where a raw secret may exist | Where it must NEVER appear |
|---|---|
| In `vault.secrets` (encrypted), written only by `vault.create_secret` from create/replace | `public.api_credentials` — it has no column that can hold one |
| In the argument and local variable of `api_credential_create` / `api_credential_replace_secret`, for the duration of that one call | any return shape, `COMMENT`, or `RAISE` message in this migration |
| In one in-flight request body inside the application (`credential_service.create_credential` / `replace_secret`) and one provider attempt | a log line, a Telegram message, callback data, `ai_config`, an error string returned to Telegram, or a test fixture |

None of the five functions reads a decrypted secret back out. `api_credential_list`
selects the metadata columns only, `api_credential_update` touches no secret at all,
and `api_credential_delete` removes the secret by id without ever selecting it.
There is deliberately **no "show key" operation** anywhere in the architecture.

#### 29.13.5 Deletion, replacement and orphan handling

| Operation | Order of operations | Guarantee |
|---|---|---|
| create | `vault.create_secret` → `INSERT` the metadata row (inside a nested `BEGIN … EXCEPTION` block) | if the metadata insert fails, the just-created secret is deleted and the error is re-raised: **a failed create leaves no unreferenced secret** |
| replace | read the mapping → `vault.create_secret` (new) → `UPDATE` the row to the new secret → `DELETE` the old secret | the old secret is removed **only after** the row points at the new one, because `vault_secret_id` is `ON DELETE CASCADE` and deleting it first would have cascaded the metadata row away; a failed `UPDATE` deletes the NEW secret instead |
| delete | read the mapping → `DELETE FROM vault.secrets` (the FK cascades the metadata row) → `DELETE` the metadata row explicitly | a success means **neither the secret nor the metadata remains**; both deletes happen in one transaction, so a refused secret removal aborts and is reported as a failure rather than a success |
| update | `UPDATE … SET label/enabled/priority, updated_at` | metadata only — it cannot orphan, rotate or disturb a secret |

Two honest exceptions, both documented rather than hidden:

* **A leftover old secret after a replace.** The final `DELETE` of the old secret is
  best-effort: if it fails, the swap still stands (the row points at the new secret
  and the runtime uses it) and an unreferenced row remains in `vault.secrets`. It is
  inert — nothing references it, nothing resolves it — and can be removed with
  `SELECT vault.delete_secret('<id>')`. Failing the whole swap instead would have
  left the caller unable to rotate a leaked key.
* **Uniqueness of the Vault name.** `vault.secrets.name` is UNIQUE, so create names
  its secret `api_credential:<credential_id>` and replace adds a random suffix to
  distinguish the new one from the one it is about to delete.

#### 29.13.6 Application consumers

| Layer | File | Responsibility |
|---|---|---|
| Telegram surface | `backend/bot/handlers/ai_credentials.py` | owner-only panels, actions and inputs; renders metadata and a bounded result; **no SQL, no database client, no secret-store call** |
| Management boundary | `backend/services/credential_service.py` | validation, the bounded reason vocabulary, the non-secret credential handle, the credential test, and the ONLY `db.rpc` calls to the five functions |
| Discovery | `stt_control_plane` + `tts_control_plane` (through `credential_service.registered_providers()`) | decides which providers the panel may offer, so no imaginary provider can be created |
| Pool refresh | `backend/services/stt_credential_pool.prepare()` | after every successful change, the affected provider's pool is reloaded, so a new key is in effect on the very next request |

#### 29.13.7 Failure behaviour and ENV compatibility

* A management failure never raises into Telegram: `credential_service` maps every
  outcome to a bounded class (`store_not_configured`, `store_unavailable`,
  `invalid_*`, `empty_secret`, `secret_too_long`, `secret_shape`,
  `credential_not_found`, `rejected`, `failed`) and logs **the class and at most a
  code — never the database's message**, which is what keeps a refused statement
  from echoing anything sensitive.
* **Not configured is its own honest state:** an absent function (PostgREST
  `PGRST202` / PostgreSQL `42883`) or an unconfigured client reports
  `store_not_configured`, and the panel says so. The runtime is unaffected.
* **No new environment variable and no ENV reading here.** The managed store is an
  *additional* source: `backend/ai/credential_source.py` still resolves the
  provider's own declared variable first (PART 1, unchanged), and PART 2 neither
  reads nor writes any environment variable.
* **No automatic migration of ENV keys into Vault.** Adding a managed credential is
  an explicit owner action.

#### 29.13.8 STT compatibility and future TTS compatibility

The store is generic by the `provider` token, which is why PART 2 adds no
`tts_credential_pool.py`, no `stt_credentials.py` and no second secret architecture:

* **STT** keeps resolving through `api_credential_pool` → the M2.4 credential pool →
  the M2.3 provider fallback. A credential added, enabled, disabled or deleted from
  the panel is picked up by that existing path on the next request; no provider
  selection, model choice or fallback rule changes.
* **TTS** (`openai`) is listed by the same panel and managed through the same
  functions. It has no bounded credential test in this phase, so its TEST action is
  reported as not supported rather than approximated.

### 29.14 Manual Supabase SQL — NOT EXECUTED BY AI

The block below is `supabase/migrations/20260919000002_credential_vault_management.sql`
verbatim (header comment included), reproduced here as the object contract. Its
executable copy is **part 3 of the ONE deployment block in §31.3** — apply that
block **as `postgres`** in the Supabase SQL Editor, after PART 1, not this snippet
on its own. It creates functions only: no table, no column, no index, no policy,
no extension and no secret.

```sql
/*
# API Credential Vault — PART 2 (owner-scoped management)

PART 1 created the credential METADATA table and the ONE resolution boundary.
This migration adds the MANAGEMENT boundary the owner-facing Telegram surface
calls: create, replace the secret, update metadata, delete, and list.

    Telegram owner
        ↓
    AI → Media Analysis → API Credentials        backend/bot/handlers/ai_credentials.py
        ↓
    credential management service                backend/services/credential_service.py
        ↓
    the SECURITY DEFINER functions below
        ├── public.api_credentials   (metadata only — no secret column exists)
        └── vault.secrets            (the raw key, via the vault.* API)

WHAT THIS MIGRATION IS NOT

* It is NOT a plaintext key store and it does NOT change the PART 1 table: no
  column is added, no column can hold a secret, and `api_credentials` is left
  exactly as PART 1 created it.
* It is NOT a generic SQL execution endpoint: five functions, a fixed parameter
  list, a fixed return shape (metadata only — never a secret) and a fixed row
  ceiling on the one function that lists.
* It is NOT STT- or TTS-specific: every function takes the free-form `provider`
  token, so the same five functions manage the credentials of a
  Speech-to-Text provider and of a Text-to-Speech provider.
* It does NOT read a secret back out. There is no "show key" function: the only
  statements that touch a secret are the ones that WRITE one (create/replace).

Objects created (all in `public`, all idempotent):

| Object | Type | Purpose |
|---|---|---|
| `api_credential_list(bigint, text)` | function | owner-scoped METADATA listing (no secret), deterministic order, ≤ 64 rows |
| `api_credential_create(bigint, text, text, text, integer, boolean)` | function | creates the Vault secret AND the metadata row pointing at it |
| `api_credential_replace_secret(bigint, text, text)` | function | swaps in a NEW Vault secret and removes the old one |
| `api_credential_update(bigint, text, text, boolean, integer)` | function | metadata only (label / enabled / priority) — never the secret |
| `api_credential_delete(bigint, text)` | function | removes the Vault secret first, then the metadata row |

SECURITY MODEL

* Every function is SECURITY DEFINER with `SET search_path = ''` and a fully
  qualified body, owned by `postgres`, and REVOKEd from PUBLIC/anon/authenticated
  and granted to `service_role` only — the same posture PART 1 established, and
  deliberately different from the dashboard-readable tables.
* `owner_id` is a REQUIRED parameter of every call and every statement filters on
  it, so one owner can never read or modify another owner's credential, whatever
  button a client sends.
* A raw secret is accepted ONLY by `api_credential_create` and
  `api_credential_replace_secret`, only as an argument, and is handed straight to
  `vault.create_secret` — it is never inserted into `public.api_credentials`,
  never returned, never placed in a comment and never in a log.
* No function returns a secret: every RETURNS TABLE shape is the metadata
  projection of `api_credentials` (`credential_id, provider, label, enabled,
  priority, created_at, updated_at`).

FAILURE AND ORPHAN HANDLING

The Vault API and this table cannot be joined into one atomic unit by anything
other than the surrounding transaction, and this migration does not claim
otherwise. Each write is therefore written to be recoverable:

* CREATE — the metadata insert runs inside a nested BEGIN/EXCEPTION block that
  deletes the Vault secret it just made if the insert fails, then re-raises, so a
  failed create can never leave an unreferenced secret.
* REPLACE — the new secret is created first and the row is switched to it; the
  OLD secret is deleted only AFTER the switch, because `vault_secret_id` carries
  `ON DELETE CASCADE` and deleting it first would have removed the very row being
  updated. A failed switch deletes the new secret instead.
* DELETE — the secret is removed FIRST (which cascades the metadata row) and the
  metadata row is then deleted explicitly as a fallback, so no metadata can
  outlive its secret. A failed secret delete raises, and the caller reports the
  failure instead of a success.
* UPDATE — touches metadata only, so it can never orphan a secret.

## MANUAL SUPABASE ACTION REQUIRED

This migration has NOT been executed and Supabase has NOT been modified.
`vault.secrets` is owned by the Vault extension, so applying this file is an
owner action in the Supabase SQL Editor (it must run as `postgres`). It depends
on PART 1 (`20260919000001_create_api_credential_vault.sql`) having been applied
first. The identical SQL, with rollback, is reproduced in
DATABASE_ARCHITECTURE.md §29.13–§29.17.

Rollback (destructive only to the objects created here):

    DROP FUNCTION IF EXISTS public.api_credential_delete(bigint, text);
    DROP FUNCTION IF EXISTS public.api_credential_update(bigint, text, text, boolean, integer);
    DROP FUNCTION IF EXISTS public.api_credential_replace_secret(bigint, text, text);
    DROP FUNCTION IF EXISTS public.api_credential_create(bigint, text, text, text, integer, boolean);
    DROP FUNCTION IF EXISTS public.api_credential_list(bigint, text);

    -- The PART 1 table, its resolution RPC, the supabase_vault extension and any
    -- Vault secret are NOT touched by this rollback. Dropping the functions stops
    -- all owner-facing management; credentials already configured keep resolving
    -- through api_credential_pool and the owner's Telegram panel reports the
    -- management boundary as unavailable.
*/

-- ============================================================================
-- 1. api_credential_list — owner-scoped METADATA read (never a secret)
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_list(
    p_owner_id bigint,
    p_provider text DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT c.credential_id,
           c.provider,
           c.label,
           c.enabled,
           c.priority,
           c.created_at,
           c.updated_at
      FROM public.api_credentials AS c
     WHERE c.owner_id = p_owner_id
       AND (p_provider IS NULL OR c.provider = p_provider)
     ORDER BY c.provider ASC, c.priority ASC, c.created_at ASC, c.credential_id ASC
     LIMIT 64;
$$;

ALTER FUNCTION public.api_credential_list(bigint, text) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_list(bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_list(bigint, text) TO service_role;

COMMENT ON FUNCTION public.api_credential_list(bigint, text) IS
    'Owner-scoped credential METADATA listing (no secret column is read or returned). Deterministic order: provider, priority, created_at, credential_id. At most 64 rows. Callable by service_role only.';

-- ============================================================================
-- 2. api_credential_create — Vault secret + metadata row, orphan-safe
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_create(
    p_owner_id bigint,
    p_provider text,
    p_label    text,
    p_secret   text,
    p_priority integer DEFAULT 0,
    p_enabled  boolean DEFAULT true
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_provider   text;
    v_label      text;
    v_secret     text;
    v_priority   integer;
    v_enabled    boolean;
    v_id         text;
    v_attempt    integer := 0;
    v_secret_id  uuid;
    v_row        public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_provider := btrim(coalesce(p_provider, ''));
    IF v_provider !~ '^[a-z0-9][a-z0-9._-]{0,31}$' THEN
        RAISE EXCEPTION 'invalid_provider' USING ERRCODE = '22023';
    END IF;

    v_label := btrim(coalesce(p_label, ''));
    IF length(v_label) = 0 OR length(v_label) > 80 THEN
        RAISE EXCEPTION 'invalid_label' USING ERRCODE = '22023';
    END IF;

    v_secret := coalesce(p_secret, '');
    IF length(v_secret) = 0 THEN
        RAISE EXCEPTION 'empty_secret' USING ERRCODE = '22023';
    END IF;
    IF length(v_secret) > 8192 THEN
        RAISE EXCEPTION 'secret_too_long' USING ERRCODE = '22023';
    END IF;

    v_priority := greatest(0, least(coalesce(p_priority, 0), 1000000));
    v_enabled  := coalesce(p_enabled, true);

    -- A short, non-secret identifier. Bounded retry: a 48-bit collision is
    -- astronomically unlikely, and the loop can never spin unbounded.
    LOOP
        v_attempt := v_attempt + 1;
        v_id := 'c' || substr(replace(gen_random_uuid()::text, '-', ''), 1, 12);
        EXIT WHEN NOT EXISTS (
            SELECT 1 FROM public.api_credentials AS c
             WHERE c.credential_id = v_id
        );
        IF v_attempt >= 3 THEN
            RAISE EXCEPTION 'credential_id_collision' USING ERRCODE = '23505';
        END IF;
    END LOOP;

    -- The ONLY statement in this repository that writes a raw secret, and it
    -- writes it into Vault. `vault.secrets.name` is UNIQUE, so the name is
    -- derived from the (already unique) credential id.
    v_secret_id := vault.create_secret(
        v_secret,
        'api_credential:' || v_id,
        'LifeOS API credential for provider ' || v_provider
    );

    BEGIN
        INSERT INTO public.api_credentials AS c (
            credential_id, provider, label, owner_id, enabled, priority, vault_secret_id
        ) VALUES (
            v_id, v_provider, v_label, p_owner_id, v_enabled, v_priority, v_secret_id
        )
        RETURNING * INTO v_row;
    EXCEPTION WHEN OTHERS THEN
        -- Never leave an unreferenced secret behind. This block runs in its own
        -- subtransaction, so it survives the failure it is cleaning up after.
        BEGIN
            DELETE FROM vault.secrets WHERE id = v_secret_id;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
        RAISE;
    END;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_create(bigint, text, text, text, integer, boolean) IS
    'Creates one Vault secret and the owner-scoped metadata row referencing it. Accepts a raw secret ONLY as an argument, stores it ONLY in Supabase Vault, and returns metadata only. Removes the just-created secret if the metadata insert fails. Callable by service_role only.';

-- ============================================================================
-- 3. api_credential_replace_secret — swap the key, never orphan the old one
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_replace_secret(
    p_owner_id bigint,
    p_credential_id text,
    p_secret text
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id        text;
    v_secret    text;
    v_old_id    uuid;
    v_new_id    uuid;
    v_row       public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    v_secret := coalesce(p_secret, '');
    IF length(v_secret) = 0 THEN
        RAISE EXCEPTION 'empty_secret' USING ERRCODE = '22023';
    END IF;
    IF length(v_secret) > 8192 THEN
        RAISE EXCEPTION 'secret_too_long' USING ERRCODE = '22023';
    END IF;

    SELECT c.vault_secret_id INTO v_old_id
      FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
       FOR UPDATE;

    IF v_old_id IS NULL THEN
        RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
    END IF;

    v_new_id := vault.create_secret(
        v_secret,
        'api_credential:' || v_id || ':' || substr(md5(gen_random_uuid()::text), 1, 8),
        'LifeOS API credential for provider (replaced)'
    );

    BEGIN
        UPDATE public.api_credentials AS c
           SET vault_secret_id = v_new_id,
               updated_at = now()
         WHERE c.credential_id = v_id
           AND c.owner_id = p_owner_id
        RETURNING * INTO v_row;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
        END IF;
    EXCEPTION WHEN OTHERS THEN
        BEGIN
            DELETE FROM vault.secrets WHERE id = v_new_id;
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
        RAISE;
    END;

    -- Only AFTER the row points at the new secret: deleting the old one first
    -- would have cascaded the row away (vault_secret_id is ON DELETE CASCADE).
    BEGIN
        DELETE FROM vault.secrets WHERE id = v_old_id;
    EXCEPTION WHEN OTHERS THEN
        -- The new secret is live and the row is correct; a leftover old secret
        -- is inert because nothing references it any more. Reported honestly in
        -- DATABASE_ARCHITECTURE.md §29.16 rather than failing the swap.
        NULL;
    END;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_replace_secret(bigint, text, text)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_replace_secret(bigint, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_replace_secret(bigint, text, text)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_replace_secret(bigint, text, text) IS
    'Replaces the Vault secret of ONE owner-scoped credential. Never returns the old or the new secret and never changes label/enabled/priority. Callable by service_role only.';

-- ============================================================================
-- 4. api_credential_update — metadata only, never the secret
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_update(
    p_owner_id bigint,
    p_credential_id text,
    p_label text DEFAULT NULL,
    p_enabled boolean DEFAULT NULL,
    p_priority integer DEFAULT NULL
)
RETURNS TABLE (
    credential_id text,
    provider      text,
    label         text,
    enabled       boolean,
    priority      integer,
    created_at    timestamptz,
    updated_at    timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id      text;
    v_label   text;
    v_row     public.api_credentials%ROWTYPE;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    IF p_label IS NOT NULL THEN
        v_label := btrim(p_label);
        IF length(v_label) = 0 OR length(v_label) > 80 THEN
            RAISE EXCEPTION 'invalid_label' USING ERRCODE = '22023';
        END IF;
    END IF;

    IF p_priority IS NOT NULL AND (p_priority < 0 OR p_priority > 1000000) THEN
        RAISE EXCEPTION 'invalid_priority' USING ERRCODE = '22023';
    END IF;

    UPDATE public.api_credentials AS c
       SET label      = coalesce(v_label, c.label),
           enabled    = coalesce(p_enabled, c.enabled),
           priority   = coalesce(p_priority, c.priority),
           updated_at = now()
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
    RETURNING * INTO v_row;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'credential_not_found' USING ERRCODE = 'P0002';
    END IF;

    credential_id := v_row.credential_id;
    provider      := v_row.provider;
    label         := v_row.label;
    enabled       := v_row.enabled;
    priority      := v_row.priority;
    created_at    := v_row.created_at;
    updated_at    := v_row.updated_at;
    RETURN NEXT;
    RETURN;
END;
$$;

ALTER FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer)
    TO service_role;

COMMENT ON FUNCTION public.api_credential_update(bigint, text, text, boolean, integer) IS
    'Updates the owner-scoped METADATA of ONE credential (label / enabled / priority). A NULL argument leaves that field unchanged. Reads and writes no secret. Callable by service_role only.';

-- ============================================================================
-- 5. api_credential_delete — secret first (it cascades), row as a fallback
-- ============================================================================

CREATE OR REPLACE FUNCTION public.api_credential_delete(
    p_owner_id bigint,
    p_credential_id text
)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id        text;
    v_secret_id uuid;
BEGIN
    IF p_owner_id IS NULL OR p_owner_id <= 0 THEN
        RAISE EXCEPTION 'invalid_owner' USING ERRCODE = '22023';
    END IF;

    v_id := btrim(coalesce(p_credential_id, ''));
    IF length(v_id) = 0 OR length(v_id) > 64 THEN
        RAISE EXCEPTION 'invalid_credential' USING ERRCODE = '22023';
    END IF;

    SELECT c.vault_secret_id INTO v_secret_id
      FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id
       FOR UPDATE;

    IF v_secret_id IS NULL THEN
        -- Nothing of the owner's matches: an honest "not found", not an error.
        RETURN false;
    END IF;

    -- Removing the secret is what makes this a real deletion. If it fails the
    -- function raises and the caller must NOT report success.
    DELETE FROM vault.secrets WHERE id = v_secret_id;

    -- The foreign key cascades the metadata row; this explicit delete only does
    -- anything on a deployment whose constraint is missing, and it guarantees no
    -- metadata outlives its secret either way.
    DELETE FROM public.api_credentials AS c
     WHERE c.credential_id = v_id
       AND c.owner_id = p_owner_id;

    RETURN true;
END;
$$;

ALTER FUNCTION public.api_credential_delete(bigint, text) OWNER TO postgres;

REVOKE ALL ON FUNCTION public.api_credential_delete(bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.api_credential_delete(bigint, text) TO service_role;

COMMENT ON FUNCTION public.api_credential_delete(bigint, text) IS
    'Deletes ONE owner-scoped credential: the Vault secret first (which cascades the metadata row), then the metadata row. Returns false when the owner has no such credential. Callable by service_role only.';

-- ============================================================================
-- 6. PostgREST schema cache
-- ============================================================================

NOTIFY pgrst, 'reload schema';
```

### 29.15 Manual reversal SQL — NOT EXECUTED BY AI

Destructive only to the five functions created by §29.14. It does **not** drop the
PART 1 table or its resolution function, does **not** drop the shared
`supabase_vault` extension, and does **not** delete any stored key — removing the
panel must not destroy credentials the runtime still resolves.

```sql
-- 1. The five PART 2 management functions (they depend on the PART 1 table).
DROP FUNCTION IF EXISTS public.api_credential_delete(bigint, text);
DROP FUNCTION IF EXISTS public.api_credential_update(bigint, text, text, boolean, integer);
DROP FUNCTION IF EXISTS public.api_credential_replace_secret(bigint, text, text);
DROP FUNCTION IF EXISTS public.api_credential_create(bigint, text, text, text, integer, boolean);
DROP FUNCTION IF EXISTS public.api_credential_list(bigint, text);

-- 2. Deliberately NOT dropped by this reversal:
--    * public.api_credentials, its three indexes, public.api_credential_pool and
--      the stt_credential_pool alias — they belong to PART 1 and are reversed by
--      §29.11, not here;
--    * EXTENSION supabase_vault — a shared Supabase extension;
--    * rows in vault.secrets — a management rollback must NOT destroy the owner's
--      keys, because removing the panel does not remove the credentials the runtime
--      still resolves through public.api_credential_pool. Remove them explicitly,
--      in the Vault UI/SQL, only when you are certain nothing uses them:
--          SELECT id, name FROM vault.secrets ORDER BY name;
--    * the ENV credentials on the deployment;
--    * the credential METADATA rows (they are inert without the panel).
NOTIFY pgrst, 'reload schema';
```

### 29.16 Orphan-secret handling (summary)

| Situation | Outcome | Recovery |
|---|---|---|
| create fails after the secret was made | the secret is deleted before the error leaves the function | none needed |
| replace fails while switching the row | the NEW secret is deleted; the old key and the row are untouched | none needed |
| replace succeeds but the old secret cannot be removed | the row points at the new key; one unreferenced secret remains | `SELECT vault.delete_secret('<id>')` at your discretion |
| delete cannot remove the secret | the transaction aborts; the row and the key both remain | retry, or fix the privilege and retry |
| metadata row deleted in the Vault UI instead | the FK would already have cascaded the row; nothing to do | none |
| a key deleted directly in the Vault UI | the metadata row cascades away | the panel simply no longer lists it |

### 29.17 Owner-facing surface added by PART 2

| Panel / action | What it does | Secret handling |
|---|---|---|
| `AI → Media Analysis → API Credentials` | lists the registered providers and how many managed keys each has | counts only |
| one provider | lists that provider's credentials (label, enabled, priority, last test), and whether a deployment key exists | metadata only; the deployment key is reported as present/not present, never named or shown |
| one credential | enable/disable, rename, move earlier/later, set priority, replace key, test, delete | only "replace key" collects a value |
| add / replace input | asks for ONE message containing the key, stores it, then **deletes that message** and reports honestly if it could not | the key is never rendered, logged, echoed back or put in callback data |
| delete | asks for confirmation first, then removes the key and the metadata together | a failure is reported as a failure |

Credential addresses in callback data are short non-secret handles derived from the
credential id (SHA-256 prefix), so a payload never carries a value and a button is
never longer than Telegram's 64-byte callback limit.

### 29.18 PART 2 manual configuration still required

1. Apply §29.14 (identical to the migration) as `postgres`, after §29.10.
2. Nothing else: no table to create, no row to seed, no environment variable to add,
   no Render setting to change. Keys are added from the panel.
3. Optional verification, read-only:

```sql
SELECT credential_id, provider, label, enabled, priority, created_at
  FROM public.api_credentials
 ORDER BY provider, priority, created_at, credential_id;
```

4. Reversal, if ever needed, is §29.15 (management functions only) or §29.11
   (PART 1 objects).

### 29.19 What PART 2 deliberately does not do

* No second secret store, no per-capability credential table, no `tts_credentials.py`.
* No SQL execution, no Supabase connection, no secret creation or deletion by the
  coding agent — every object above is pending an owner action.
* No display of a raw key: there is no show, reveal, copy or export operation.
* No credential-management UI beyond the three panel levels described in §29.17, and
  no credential health claim: credential existence is never presented as provider
  health.
* No TTS control-plane change: the TTS provider's credentials are manageable, its
  model/voice selection and provider fallback remain deferred.
* No environment-variable scan and no numbered `*_KEY_1/2/3` variable scheme.

### 29.20 Migration status and next steps

| Item | Value |
|---|---|
| Applied by the coding agent | **NO** — no SQL was executed, Supabase was not modified, no Vault secret was created |
| Objects pending owner action | `api_credentials`, its 3 indexes, RLS+grants, `api_credential_pool`, `stt_credential_pool` |
| Application behaviour without it | unchanged from M2.4/M3.0 — the ENV credential keeps every provider working and the RPC failure is a bounded warning |
| Live Supabase verification | **NOT PERFORMED** — the RPC path was exercised only against a fake secret backend in `tests/test_credential_vault.py` |
| Applied by the coding agent (PART 2) | **NO** — no SQL was executed, Supabase was not modified, no Vault secret was created and no existing key was deleted |
| Objects pending owner action (PART 2) | the five management functions of §29.13 (grants and comments included) |
| PART 2 panel behaviour without it | the panel reports the credential store as not configured and changes nothing; every provider keeps resolving its credentials exactly as before |
| Live verification (PART 2) | **NOT PERFORMED** — the management path was exercised only against a fake store in `tests/test_credential_management.py`; no real provider request, no Telegram session and no Supabase project was used |
| Next after PART 2 | live verification of the panel against the owner's own Supabase project, then the deferred TTS provider fallback and its credential pool |

## Final Canonical Contract

The canonical database consists of **16** public-schema tables: `saved_items`, `bio_state`, `username_state`, `bot_logs`, `panel_settings`, `bot_settings`, `ai_config`, `ai_sessions`, `ai_messages`, `ai_memories`, `ai_tool_history`, `ai_usage`, `ai_provider_stats`, `ai_tasks`, `ai_task_occurrences`, and the compatibility-preserved legacy table `ghost_chats`. Ten SUCCESSOR tables are added after the snapshot by their own additive migrations and are carried as later parts of the same §31.3 block: `todo_steps` (part 8, §15), the five Emoji & Reaction tables (part 9, §32), `private_message_config` / `private_message_senders` (part 10, §33 — the counter-reset columns those two gain arrive in part 11, and their service-role-only access posture arrives in part 13, which creates no table) and `aed_config` / `aed_archive_entries` (part 12, §34). The complete definitions, defaults, constraints, indexes, RLS policies, seeds, existing-database reconciliation and drift report are in the single SQL block in the next section — and the same text is the repository migration `supabase/migrations/20260920000001_reconcile_canonical_schema.sql` (see §30).

All tables use RLS. `anon` and `authenticated` have SELECT-only policies with `USING (true)`; they have no INSERT, UPDATE, or DELETE policies. Backend writes use the service-role client. No foreign keys are required: identifier relationships are intentionally application-level.

### Persistent state contract

| State | Storage | Durable behavior |
|---|---|---|
| Saved item metadata | `saved_items` | Inserted after Deep Save and read by retrieval, search, delete, and dashboard paths |
| Bio automation | `bio_state` keyed by `owner_id` | Loaded/updated by the ProfileEngine |
| Username automation | `username_state` keyed by `owner_id` | Loaded/updated by the ProfileEngine |
| Global settings | `panel_settings` row `key='global'` | Required singleton is seeded; dashboard font is `dashboard_font text NOT NULL DEFAULT 'default'` with the 23-key CHECK |
| Ghost Seen enabled chats | `bot_settings` row `key='ghost_seen_allowed_chats'`, `value text` | JSON array of integer Telegram chat IDs; loaded at startup and consumed by `is_chat_allowed()` |
| AI configuration | `ai_config` keyed by `owner_id` | Provider/configuration and trigger fields persist across startup |
| AI sessions/messages/memories/tool history | respective AI tables | Persisted where current repositories write/read them |
| AI usage/provider aggregates | `ai_usage`, `ai_provider_stats` | Per-request telemetry and `(provider_name, owner_id)` aggregate upsert |

Ghost Seen does not persist messages, selections, reply state, pagination, locks, or temporary viewer state. `ghost_chats` is legacy compatibility storage and is not the Ghost Seen allow-list source.

### Required seeds

`panel_settings(key='global')` is required. The canonical SQL inserts it with `ON CONFLICT DO NOTHING`. Five legacy `bot_settings` compatibility rows are also inserted. The Ghost Seen allow-list row is intentionally not seeded: the first toggle creates it, and its initial logical value is an empty list. No historical application data or credentials are fabricated.

## Canonical Supabase Bootstrap SQL (Full Database Contract Audit)

**Audited revision:** `30bb3a426c2ec419be9d8f43373d85ce27d77099` (`origin/main`).

**Method:** repository-wide enumeration of every Supabase/PostgREST access
(`git grep` across `backend/`, `tests/`, `src/`: **60 `.table()` call sites,
zero `.rpc()` calls**), then payload-level tracing of every writer/reader into
the 16 chronological migrations under `supabase/migrations/`. The current
source code — not this document's earlier prose, not migration comments, and
not prior reports — is the authority this script was derived from.

> **Audit-scope note (§29):** the enumeration above was taken at the audited
> revision `30bb3a4` and is preserved as the basis of the bootstrap script.
> Since then exactly ONE `.rpc()` call site exists —
> `backend/ai/credential_source.py::_vault_rows_sync` calling
> `api_credential_pool` — and it is a **separate, optional** object documented
> in §29, deliberately NOT folded into the canonical public-schema bootstrap
> below (that script establishes the tables the core app requires; the vault
> RPC is an owner-configured secret path).

### Application ↔ database contract matrix

| Table | Live code path (evidence) | Operations | Status |
|---|---|---|---|
| `saved_items` | `backend/db/client.py` (insert/query/list/search/delete/count/stats); payload built in `backend/services/save_service.py` | INSERT; SELECT `*`/projected; DELETE; COUNT; filters `owner_id`, `save_code`, `id IN (…)`; ORDER `created_at DESC`; range pagination | CURRENT |
| `bio_state` | `backend/db/client.py` (`get_or_create_bio_state`/`update_bio_state`/`get_bio_state`) | SELECT/INSERT/UPDATE keyed by `owner_id` | CURRENT |
| `username_state` | `backend/db/client.py` (`get_or_create_username_state`/…); migration `20260801215007` | SELECT/INSERT/UPDATE keyed by `owner_id` | CURRENT |
| `bot_logs` | `backend/db/client.py` `log`/`list_logs`/`count_logs`/`clean_logs`; `backend/runtime/startup_check.py` (dormant) | INSERT; SELECT/COUNT/DELETE by `owner_id` + `created_at` cutoff | CURRENT |
| `panel_settings` | `backend/services/panel_settings_repository.py` (sole accessor) | SELECT/UPDATE where `key='global'` | CURRENT |
| `bot_settings` | `backend/services/ghost_seen_v2.py` (`ghost_seen_allowed_chats` KV) | SELECT/INSERT/UPDATE by `key` | CURRENT |
| `ai_config` | `backend/ai/config_store.py` | SELECT/INSERT/UPDATE keyed by `owner_id` (manual upsert flow) | CURRENT |
| `ai_sessions` | `backend/ai/persistence.py` (create/update/get session) | INSERT/UPDATE/SELECT keyed by `session_id` | CURRENT |
| `ai_messages` | `backend/ai/persistence.py` (`add_message`/`get_messages`) | INSERT; SELECT by `session_id` ORDER `created_at` ASC | CURRENT |
| `ai_memories` | `backend/ai/persistence.py` (save/query/delete/delete_expired/count) | INSERT/SELECT/DELETE/COUNT; filters `owner_id`/`tier`/`category`/`importance` | CURRENT |
| `ai_tool_history` | `backend/ai/persistence.py::record_tool_call` | INSERT only | CURRENT |
| `ai_usage` | `backend/ai/database/usage_repository.py::SupabaseUsageRepository` | INSERT/SELECT/COUNT; filters `owner_id`, `created_at` range | CURRENT |
| `ai_provider_stats` | `backend/ai/database/provider_stats_repository.py::SupabaseProviderStatsRepository` | UPSERT `on_conflict="provider_name,owner_id"`; SELECT; COUNT | CURRENT |
| `ghost_chats` | **none** — zero `.table("ghost_chats")` references in `backend/`, `tests/`, `src/` | — | LEGACY (owner-gated drop) |

### Migration-history reconciliation applied by the canonical script

1. **Duplicate first migration superseded.** `20260712234229_lifeos_schema.sql`
   and `20260714111706_create_lifeos_tables.sql` both create
   `saved_items`/`bio_state`/`bot_logs`. The later file is authoritative: it
   removes the `save_type IN ('forward','deep')` CHECK, the
   `bot_logs.level IN ('INFO','WARN','ERROR')` CHECK, and the broad anon
   INSERT/UPDATE/DELETE policies. A raw chronological replay leaves
   `anon_update_bot_logs` alive (the later file never drops it). The canonical
   script follows the later intent and explicitly drops all anon write
   policies on every table.
2. **`ghost_seen_retention_days` is transient.** Created by `20260823120000`,
   then dropped by `20260823130000` (a destructive `DROP COLUMN` inside a
   conditional DO block). The canonical script establishes only the final
   state (`ghost_seen_retention_seconds`) and never replays the drop.
3. **Legacy columns preserved additively (no live writer in current code):**
   `saved_items.file_name` and `saved_items.short_code` (the current Deep-Save
   payload in `save_service.py` writes neither),
   `panel_settings.update_stale_seconds` (its migration comment claims a
   watchdog consumer; none exists in code),
   `panel_settings.ghost_seen_retention_seconds` (zero Python consumers), and
   `ai_tool_history.result_data` (never inserted). All are kept so historical
   rows and rollback paths stay valid; removal remains owner-gated.
4. **`username_state` is fully migrated** (`20260801215007`). An earlier audit
   note claiming it was migration-less was an indexing artifact; corrected here.
5. **Seeds.** The only row current code *requires* is the `panel_settings`
   singleton (`key='global'` — repository updates target it and silently
   no-op without it). The five `bot_settings` default rows from
   `20260729213959` are consumed by no current reader; they are retained
   verbatim (`ON CONFLICT DO NOTHING`) for migration fidelity and classified
   legacy. `ghost_seen_allowed_chats` is created at runtime by
   `ghost_seen_v2` and is deliberately NOT seeded.
6. **No functions, triggers, or RPC endpoints are required** — as of the
   audited revision the codebase contained zero `.rpc(` calls. The optional
   `api_credential_pool` Vault RPC in §29 is outside this bootstrap and is not
   required for the application to run.
7. **Extension.** `pg_trgm` is required by the `saved_items` trigram indexes
   backing the `search_saves` ILIKE paths.
8. **`CREATE TABLE IF NOT EXISTS` is never the only reconciliation
   mechanism.** Every canonical column is re-asserted explicitly after every
   CREATE; this is the fix for the 42703 failure class documented in §30.
9. **Constraint and index additions are data-guarded.** `panel_settings`'s
   eight CHECKs, the `ai_config`/`ai_memories`/`ai_sessions`/`ai_tasks`/
   `ai_task_occurrences` CHECKs, the `ai_task_occurrences` foreign key, the
   two data-dependent unique indexes and the consolidated identity block
   (primary keys + UNIQUEs) are each applied only when the existing rows can
   satisfy them; otherwise the script raises a WARNING that names the table,
   the constraint and the offending row count, and continues.
10. **`ai_tasks` / `ai_task_occurrences` were missing from the canonical
    contract** even though live code depends on them; they are now part of
    it. `ai_preferences` (no migration, in-memory only) and
    `ai_messages.tool_calls` (no reader/writer) are deliberately still NOT
    canonical — see §19.5, §19.17 and §30.2.

The canonical script is kept **byte-identical** in exactly two repository files —
`supabase/migrations/20260920000001_reconcile_canonical_schema.sql` (the
repository migration for the §30 repair) and `supabase/canonical_bootstrap.sql`
(the convenience copy) — enforced by
`tests/test_canonical_schema_reconciliation.py`. Its executable statements are
also embedded, with the migrations' prose comments dropped, as **part 1 of the ONE
deployment block in §31.3**; that block, not this section, is the SQL the owner
pastes into the Supabase SQL Editor, so a reader never has to decide which
fragments to combine. There is therefore exactly ONE reconciled definition of the
schema and exactly ONE complete deployment artifact; the historical migration
files stay untouched as history.

### Script boundaries & uncertainty

- **Derived from current code**, not from this document's earlier prose
  (which the script supersedes where the two disagree).
- **Safe on a fresh database, on an older/partially-migrated one, and on
  itself (re-running it is a no-op).** Every canonical column is re-asserted
  with `ADD COLUMN IF NOT EXISTS`, so a legacy table shape — including one
  whose `bot_settings` predates `value_type` — can no longer produce
  42703. The script ends with a drift report: zero rows returned means the
  database now matches the canonical contract.
- **Live Supabase state was NOT inspected** (no authenticated live access in
  the audit environment) and **the script has NOT been executed against any
  database** — not against a local PostgreSQL either (none is available in
  the build environment). Validation is: a contract cross-check against every
  `.table()` call site; a statement simulator that parses the shipped SQL,
  applies it to synthetic empty/legacy/idempotency schemas and fails on any
  column reference it cannot resolve (`tests/test_canonical_schema_reconciliation.py`);
  the byte-identity test between the two repository copies of the snapshot (and
  the statement-identity of its §31.3 embed); the internal-consistency test that every
  table's CREATE column set equals its `ADD COLUMN` set equals its drift-report
  set; plus the full repository test suite. See §30.8 for the exact commands
  and their results — and §30.12 for what this validation does NOT prove.
- **No historical/user data is fabricated.** Only the deterministic
  `panel_settings('global')` singleton and the five legacy `bot_settings`
  default rows are seeded.
- **Owner-gated legacy decisions remain unchanged:** dropping `ghost_chats`,
  dropping `saved_items.short_code`/`file_name`, dropping the orphan
  `panel_settings` columns, implementing `ai_preferences`, AI-table retention
  policy, and live RLS-posture verification.
- The five legacy `bot_settings` seed rows are consumed by no current reader
  (retained for migration fidelity, not invention).

---

## 30. Canonical Schema Reconciliation & Drift Repair

**Status:** repository-side repair COMPLETE · the canonical SQL is **NOT
APPLIED** and was **NOT EXECUTED by the coding agent** · owner action required
(§30.11).

### 30.1 The defect

`CREATE TABLE IF NOT EXISTS` is a **silent NO-OP when the table already
exists**. Every earlier revision of the canonical script — and the historical
migration files it was derived from — used it as the *only* mechanism that
established a table's shape, then immediately ran statements that referenced
columns. On a database whose table predates one of those columns the CREATE
does nothing and the next statement fails.

The observed production error was:

```
ERROR:  42703
column "value_type" of relation "bot_settings" does not exist
INSERT INTO bot_settings (key, value, value_type) VALUES ...
```

**Root cause:** schema *reconciliation* was delegated to `IF NOT EXISTS`
instead of being performed explicitly. The failing statement is only the
symptom; the cause is that the script had no reconciliation phase at all.

This is a **class**, not an incident. Every canonical column that a legacy table
happens to lack produces the same 42703 — or, for a statement nested inside a
`DO $$ … $$` body, an error raised while planning the block. The audit below
lists every instance found in this repository.

### 30.2 Drift audit — every instance of the class

| # | Object | What a legacy shape can lack | How the old script failed | Status |
|---|---|---|---|---|
| 1 | `bot_settings` | `value_type` | `INSERT … (key, value, value_type)` → **the reported 42703** | **FIXED** — reconciled before the INSERT |
| 2 | `panel_settings` | 13 later columns (`auto_close_delay` … `ghost_seen_retention_seconds`); `20260726143924` created only `(key, auto_close_enabled, updated_at)` | the eight `CHECK` blocks reference those columns, so the whole `DO $$` body failed to plan | **FIXED** — reconciled before the CHECKs |
| 3 | `saved_items` | `short_code`, `file_name` (added by `20260718143752`) | `CREATE UNIQUE INDEX … (short_code)` and two trigram GIN indexes | **FIXED** — reconciled before the indexes |
| 4 | `ai_config` | `trigger_en`, `trigger_fa`, `show_question`, `stt_model`, `stt_language`, `stt_passes` | the columns were **absent from the canonical script entirely**, so a database built from it rejected *every* `config_store` upsert and silently lost AI settings on restart (§19.1, §19.2a, §19.2b) | **FIXED** — added to the canonical contract |
| 5 | `ai_task_occurrences` | `preparation_metadata` | already repaired once by `20260912000001_add_ai_task_occurrences_preparation_metadata.sql`, whose own comment names this exact class | **FIXED** — generalized |
| 6 | `ai_tasks` | the whole table | absent from the canonical script although `backend/ai/task_scheduler.py` and `task_execution.py` depend on it | **FIXED** — added to the canonical contract |
| 7 | `ai_messages` | `tool_calls` | no current reader or writer exists (§19.5) | **DOCUMENTED** — deliberately NOT canonical |
| 8 | `ai_preferences` | the whole table | no migration exists and every implementation is in-memory (§14, §19.17) | **DOCUMENTED** — deliberately NOT canonical |
| 9 | identity constraints | a missing `PRIMARY KEY` / `UNIQUE` | a targetless-less `ON CONFLICT (key)` cannot resolve without a unique index on `key` | **FIXED** — targetless `ON CONFLICT DO NOTHING` + guarded identity reconciliation |

### 30.3 The reconciliation contract

Every canonical table is established by the same fixed sequence:

```
CREATE TABLE IF NOT EXISTS <t> ( … canonical definition … )

ALTER TABLE <t> ADD COLUMN IF NOT EXISTS <col> <type> [DEFAULT <d>]      per column
UPDATE <t> SET <col> = <deterministic value> WHERE <col> IS NULL         per NOT NULL column
ALTER TABLE <t> ALTER COLUMN <col> SET DEFAULT <d>                       per defaulted column
ALTER TABLE <t> ALTER COLUMN <col> SET NOT NULL                          per NOT NULL column

CREATE INDEX IF NOT EXISTS … / DO $$ … data-guarded constraint scripts … $$
```

**New-column safety (the rule that must never be broken again).** When a
required column is missing, the script does not write
`ADD COLUMN … NOT NULL` blindly. It:

1. adds the column (carrying `DEFAULT` only when the canonical definition has
   one, which is safe on an existing table because PostgreSQL seeds existing
   rows from the default);
2. **backfills every remaining NULL deterministically** before any NOT NULL is
   enforced — text → `''` (or a named sentinel such as `'recovered'`,
   `'unknown'`, `'S' || lpad(id::text,4,'0')` where a non-blank CHECK requires
   it), numbers → `0`/canonical value, booleans → `false`, timestamps →
   `now()`, jsonb → `'{}'`, arrays → `'{}'`/`'[]'`;
3. enforces the final `DEFAULT` and `NOT NULL`.

Because step 2 runs for *every* NOT NULL column — not only the newly added ones
— a legacy table that was created with a nullable column which canonical says is
NOT NULL is also converged, and `SET NOT NULL` cannot fail. Verified by
`tests/test_canonical_schema_reconciliation.py`
(`test_legacy_*`, `test_the_worst_case_legacy_database_converges_*`).

**Guarded additions.** Anything that existing data could reject is applied only
when the data permits it, and is otherwise skipped with a `RAISE WARNING` that
names the table, the constraint and the offending row count — the script never
aborts because of pre-existing data:

* the 8 `panel_settings` CHECKs, the `ai_config` `stt_passes` range, the
  `ai_sessions` status CHECK, the `ai_memories` tier/category CHECKs, the
  `ai_tasks` CHECKs, the `ai_task_occurrences` CHECKs and its task foreign key;
* `idx_saved_items_short_code` and `uq_ai_task_occurrences_task_key` (both
  unique, both data-dependent);
* the consolidated **identity block** (§30.3.1).

`CREATE TABLE`, `ENABLE ROW LEVEL SECURITY`, `DROP POLICY IF EXISTS` /
`CREATE POLICY`, the `GRANT SELECT` restatements and the rest of the indexes are
unconditionally idempotent and need no guard.

#### 30.3.1 Identity-constraint reconciliation

PostgreSQL allows only one primary key per table, and both PRIMARY KEY and
UNIQUE require rows that satisfy them. So the script asserts them **after every
column exists**, from one static list, applying each only when the current rows
have no NULL and no duplicate in the constrained columns:

* `p` = PRIMARY KEY — existence is tested as "any PK on this table" (a legacy
  table may carry the same PK under a different name);
* `u` = UNIQUE — existence is tested by constraint name;
* the predicate is the generic `count(*) = count(cols) AND count(DISTINCT cols) = count(*)`.

21 constraints cover all 16 tables (each table has a PK; five carry a UNIQUE).
A redundant UNIQUE would be harmless, a duplicate PK is impossible, and a
constraint that the data cannot satisfy is reported instead of attempted.

### 30.4 Canonical column inventory

**181 `ADD COLUMN IF NOT EXISTS` statements** re-assert the **181 canonical
columns**; `tests/test_canonical_schema_reconciliation.py` proves that the
CREATE column set, the `ADD COLUMN` set and the drift-report set are identical
for every table, so no canonical column can be established by a silent no-op
alone.

| Table | Columns | Column list |
|---|---|---|
| `saved_items` | 20 | id, save_code, save_type, origin_chat_id, origin_msg_id, saved_chat_id, saved_msg_id, sender_name, sender_id, mime_type, file_id, file_size, media_type, tags, caption, file_name, display_name, short_code, owner_id, created_at |
| `bio_state` | 8 | id, owner_id, template, mood, custom_text, is_active, last_bio, updated_at |
| `username_state` | 8 | id, owner_id, template, mood, custom_text, is_active, last_name, updated_at |
| `bot_logs` | 6 | id, owner_id, level, message, context, created_at |
| `panel_settings` | 16 | key, auto_close_enabled, auto_close_delay, max_deep_save_mb, delete_batch_size, log_retention_days, panel_timeout_seconds, allow_multiple_panels, reuse_existing_panel, language, debug_callbacks, owner_only, dashboard_font, update_stale_seconds, ghost_seen_retention_seconds, updated_at |
| `bot_settings` | 4 | key, value, value_type, updated_at |
| `ai_config` | 22 | id, owner_id, provider, model, temperature, max_tokens, system_prompt, history_budget, is_configured, trigger_en, trigger_fa, show_question, stt_model, stt_language, stt_passes, tts_provider, tts_model, tts_voice, last_request_at, last_latency_ms, created_at, updated_at |
| `ai_sessions` | 10 | id, session_id, owner_id, provider, model, status, total_tokens, message_count, created_at, updated_at |
| `ai_messages` | 9 | id, session_id, owner_id, role, content, token_count, provider, model, created_at |
| `ai_memories` | 9 | id, owner_id, tier, category, content, importance, expires_at, metadata, created_at |
| `ai_tool_history` | 10 | id, owner_id, session_id, tool_name, arguments, result_success, result_message, result_data, latency_ms, created_at |
| `ai_usage` | 11 | id, owner_id, session_id, provider, model, prompt_tokens, completion_tokens, total_tokens, latency_ms, token_source, created_at |
| `ai_provider_stats` | 10 | provider_name, owner_id, total_requests, successful_requests, failed_requests, total_prompt_tokens, total_completion_tokens, avg_latency_ms, last_request_at, updated_at |
| `ghost_chats` | 7 | chat_id, display_name, last_preview, last_message_at, unread_count, created_at, updated_at |
| `ai_tasks` | 15 | id, owner_id, label, status, version, schedule_type, schedule, timezone, next_run_at, actions, notification_destination, ai_instruction, created_at, updated_at, terminal_at |
| `ai_task_occurrences` | 18 | id, task_id, owner_id, occurrence_key, definition_version, action_snapshot, scheduled_for, attempt, status, claimed_at, started_at, finished_at, retry_at, error_metadata, result_metadata, preparation_metadata, created_at, updated_at |

`saved_items.display_name` is deliberately **not** in this inventory: the
column did not exist when the reconciliation snapshot was written and it is
added afterwards by the additive migration
`20260921000001_add_saved_items_display_name.sql` (§2, §22 row 16), together
with the resolver's two search indexes
(`20260922000001_add_saved_items_search_indexes.sql`, §22 row 17). The
current contract for `saved_items` is therefore this snapshot **plus** those
additive successors — the snapshot itself is never regenerated to contain
them.

`ai_preferences` is **not** in this inventory: it has no migration and no
producer (see §14, §19.17). `ai_messages.tool_calls` is **not** in it either:
nothing reads or writes it (§19.5). Adding either would invent a contract the
code does not have.

### 30.5 The reconciliation migration

`supabase/migrations/20260920000001_reconcile_canonical_schema.sql` is the
forward-only repair. It is **not** a rewrite of any historical migration — every
`202607…`–`20260919…` file is byte-untouched, and the repair is followed in
`supabase/migrations/` only by additive successors (the newest is
`20260927000001_add_todo_steps.sql`, §15).

It contains the **complete** canonical script rather than a narrow
`ALTER TABLE bot_settings ADD COLUMN value_type`, because a database may be
missing any of the objects the earlier migrations introduce (several of them are
explicitly pending, §20). One idempotent script converges all of them.

The canonical script is byte-identical in two repository files —
`supabase/canonical_bootstrap.sql` and the migration file itself (a test enforces
it) — and its executable statements are embedded, with the migrations' prose
comments dropped, as part 1 of the ONE deployment block in **§31.3**; the
additive successors that follow the snapshot (the Vault parts, the Save V2
parts, TTS, and the two Todo parts) are embedded the same way, newest last. That single
block is the only executable canonical SQL in this document; nothing in §30 is
meant to be pasted on its own.

The script is the reconciliation **snapshot**, not a living file. A later
schema change arrives as its own additive migration — the newest is
`20260927000001_add_todo_steps.sql` (§15) — and the snapshot,
the convenience copy are never edited to absorb it; the successor is appended
to the §31.3 block as its own part instead. The
tests enforce both halves: the two byte-identical repository copies stay
byte-identical (and the §31.3 embed stays statement-identical to the migration),
and every migration newer than the snapshot is additive-only (no `DROP TABLE`,
`TRUNCATE`, `DELETE FROM` or `DROP COLUMN` statement).

### 30.6 Verification: the drift report

The script ends with a query that runs **after `COMMIT`** (so it always reports
the real state) and lists every canonical `(table, column)` that does not exist:

```sql
SELECT v.tbl || '.' || v.col AS missing_canonical_column
FROM (VALUES …) AS v(tbl, col)
LEFT JOIN information_schema.columns c
    ON c.table_schema = 'public' AND c.table_name = v.tbl AND c.column_name = v.col
WHERE c.column_name IS NULL
ORDER BY 1;
```

**Zero rows returned means the database now matches the canonical contract.** A
non-empty result names exactly what still needs manual attention. Any
`RAISE WARNING` printed earlier in the run names the constraints that were
deliberately skipped and the row counts that blocked them.

### 30.7 Safety rules the script obeys

1. **Non-destructive by default.** The canonical script contains no `DROP
   TABLE`, no `DROP COLUMN`, no `TRUNCATE` and no `DELETE FROM`. The only
   `DROP`s are `DROP POLICY IF EXISTS` (stale anon **write** policies the
   documented model forbids) and `DROP CONSTRAINT IF EXISTS` inside a data
   guard, where the constraint is immediately recreated with the canonical
   definition.
2. **Existing rows are never rewritten except by a deterministic backfill of a
   column that was just added or was NULL** — the exact transition the NOT NULL
   contract requires.
3. **Constraint/index additions are validated first** (§30.3, §30.3.1). A
   constraint that existing data rejects is reported, not forced.
4. **The security model is restated, not relaxed:** RLS is enabled on all 16
   tables, `anon`/`authenticated` keep SELECT-only, and no anon INSERT/UPDATE/
   DELETE policy exists. No `FOR ALL`, no `TO PUBLIC`, no
   `DISABLE ROW LEVEL SECURITY`.
5. **Nothing outside the public canonical schema is touched.** The Supabase
   Vault credential objects of §29 (`api_credentials`, `api_credential_pool`,
   the five management functions) are intentionally *not* in this script; the
   reconciliation must never be able to read, move or delete a secret. No
   `vault.*` reference appears anywhere in it.
6. **No behavioural setting is invented.** The script writes no application
   configuration; the only rows it inserts are the pre-existing deterministic
   seeds (`panel_settings('global')` and the five legacy `bot_settings` rows).

### 30.8 Validation performed

Everything below was executed locally against the repository. **No database was
touched — no Supabase connection, no SQL execution, no Vault secret.**

| Command | Result |
|---|---|
| `python -m pytest tests/test_canonical_schema_reconciliation.py -q` | **32 passed** |
| `python -m pytest tests/test_credential_vault.py tests/test_stt_credential_pool.py -q` | see §30.8 note — run in the same batch as the regression suites |
| `python -m pytest tests/ -q` (full suite) | see IMPLEMENTATION_REPORT.md for the exact totals |
| `python -m py_compile` on every changed Python file | clean |
| `git diff --check` | clean |

The three kinds of evidence, and what each one does and does not prove:

1. **Static identity** — `test_the_three_copies_of_the_canonical_script_are_byte_identical`
   proves the migration, the convenience copy and the §30 block are the same
   text, so there is exactly one reconciled definition.
2. **Internal consistency** — `test_every_table_declares_adds_and_verifies_exactly_the_same_columns`
   and `test_no_canonical_column_is_established_by_create_table_alone` prove
   that all 181 canonical columns are re-asserted explicitly. This is the
   property whose absence caused the production failure.
3. **Simulated execution** — `apply_script()` parses the real statements of the
   shipped script and applies them with PostgreSQL's semantics to (a) an empty
   schema, (b) the worst-case legacy schema (all nine drift items of §30.2 at
   once) and (c) an already-canonical schema:
   * `test_the_reported_production_failure_is_reproducible_and_fixed` first
     reproduces the 42703 by applying the *old* pattern (CREATE IF NOT EXISTS +
     `INSERT … (key, value, value_type)`) to a `bot_settings` that has no
     `value_type`, asserting the failure, and then proves the shipped script
     converges instead, backfills `value_type = 'str'`, preserves the three
     pre-existing rows and adds the five seeds;
   * `test_a_fresh_database_reaches_the_full_canonical_contract` and
     `test_the_worst_case_legacy_database_converges_and_reports_no_drift`
     assert the final column set equals the canonical set for all 16 tables and
     that the drift report comes back **empty**;
   * `test_applying_the_script_twice_changes_nothing`,
     `test_applying_twice_to_a_legacy_database_changes_nothing_the_second_time`
     and `test_applying_to_an_already_canonical_database_is_a_no_op` prove
     repeat-safety;
   * the simulator **refuses to skip a statement form it does not understand**
     and fails on any unresolved table/column reference, so coverage cannot
     silently regress.

### 30.9 Rollback

**There is no safe rollback of the data-level part of this repair, and none is
needed — it is irreversible in that sense, by design.** The script is additive:
it creates missing columns, tables, indexes and constraints, and backfills only
values that were previously absent. A database that has already run it is a
superset of the pre-repair state, so no application-visible behaviour has to be
reversed. The deterministic backfills (for example a legacy `owner_id` becoming
`0`) cannot afterwards be told apart from real values, which is exactly why they
must be reviewed on a backup if reversibility matters.

Three distinct reversals exist; do not confuse them:

**(a) Reversing the constraints/indexes it added — no row is modified.**
Every constraint in the list below was *absent* before the repair (the identity
block only adds what the catalog said was missing), so dropping it restores the
pre-repair schema exactly. Row data is untouched.

```sql
-- Manual Supabase SQL — NOT EXECUTED BY AI. Reverses ONLY objects this repair
-- may have added. No row is modified. Owner decision only.
DROP INDEX IF EXISTS idx_saved_items_short_code;
DROP INDEX IF EXISTS uq_ai_task_occurrences_task_key;

ALTER TABLE saved_items         DROP CONSTRAINT IF EXISTS saved_items_save_code_key;
ALTER TABLE bio_state           DROP CONSTRAINT IF EXISTS bio_state_owner_id_key;
ALTER TABLE username_state      DROP CONSTRAINT IF EXISTS username_state_owner_id_key;
ALTER TABLE panel_settings      DROP CONSTRAINT IF EXISTS panel_settings_pkey;
ALTER TABLE bot_settings        DROP CONSTRAINT IF EXISTS bot_settings_pkey;
ALTER TABLE ai_config           DROP CONSTRAINT IF EXISTS ai_config_owner_id_key;
ALTER TABLE ai_sessions         DROP CONSTRAINT IF EXISTS ai_sessions_session_id_key;
ALTER TABLE ai_provider_stats   DROP CONSTRAINT IF EXISTS ai_provider_stats_pkey;
ALTER TABLE ghost_chats         DROP CONSTRAINT IF EXISTS ghost_chats_pkey;
ALTER TABLE ai_tasks            DROP CONSTRAINT IF EXISTS ai_tasks_pkey;
ALTER TABLE ai_task_occurrences DROP CONSTRAINT IF EXISTS ai_task_occurrences_task_id_fkey;
ALTER TABLE ai_task_occurrences DROP CONSTRAINT IF EXISTS ai_task_occurrences_pkey;
```

(Only drop a PRIMARY KEY if the pre-repair table had none — that is the only
state in which this repair would have created it. Dropping a PK that the
application relies on for `ON CONFLICT` will break its upserts.)

**(b) Reversing the columns this repair added to the canonical contract —
DATA-LOSING, one column at a time, owner-gated.** All six of the following are
columns live code writes; dropping them re-breaks the `ai_config` upsert and the
occurrence prepare-ahead path (§30.2 items 4–5). Only appropriate if the value
is unwanted.

```sql
-- Manual Supabase SQL — NOT EXECUTED BY AI. DESTRUCTIVE: each DROP COLUMN
-- discards the stored values for that column. Take a backup first.
ALTER TABLE ai_config           DROP COLUMN IF EXISTS show_question;
ALTER TABLE ai_config           DROP COLUMN IF EXISTS stt_model;
ALTER TABLE ai_config           DROP COLUMN IF EXISTS stt_language;
ALTER TABLE ai_config           DROP COLUMN IF EXISTS stt_passes;
ALTER TABLE ai_task_occurrences DROP COLUMN IF EXISTS preparation_metadata;
```

The same statement shape reverses any column this script created on a legacy
table (`ALTER TABLE <t> DROP COLUMN IF EXISTS <col>`) — but a column that
already existed on the live table before the repair cannot be distinguished
afterwards from one the repair added, and doing this loses data. **If you need
reversibility, take a Supabase backup before applying the script**; that is the
only contract that can be honoured for a schema that must converge.

**(c) Reversing the seeds — DATA-LOSING.**

```sql
-- Manual Supabase SQL — NOT EXECUTED BY AI. DESTRUCTIVE and NOT RECOMMENDED:
-- panel_settings('global') is REQUIRED (repository updates silently no-op
-- without it) and the five bot_settings rows are migration fidelity.
DELETE FROM bot_settings
 WHERE key IN ('auto_close_enabled', 'panel_auto_close_seconds',
               'max_deep_save_mb', 'delete_batch_size', 'log_cleanup_days');
-- DELETE FROM panel_settings WHERE key = 'global';   -- breaks the settings repository
```

Dropping the two tables this repair added to the canonical contract
(`ai_tasks`, `ai_task_occurrences`) is also possible, but they are created by
`20260829000001`, they hold the durable task system's state, and the
occurrence table has an `ON DELETE RESTRICT` foreign key — a plain
`DROP TABLE` will therefore fail while occurrences exist, and
`DROP TABLE … CASCADE` would discard them. Not provided.

### 30.10 Optional cleanup — separate from the reconciliation path

The following are the §22 removal proposals. They are **NOT part of the
canonical script**, they are **destructive**, and they remain owner-gated on a
live-data check. They are listed here so that "the canonical script" and
"proposed cleanup" cannot be confused with each other.

```sql
-- Manual Supabase SQL — NOT EXECUTED BY AI. OPTIONAL and DESTRUCTIVE.
-- Run only after confirming no row of value exists. Back up first.

-- Pre-check (read-only): is anything actually stored here?
SELECT count(*) AS legacy_ghost_chats_rows FROM ghost_chats;
SELECT count(*) AS rows_with_short_code FROM saved_items WHERE short_code IS NOT NULL;
SELECT count(*) AS rows_with_file_name  FROM saved_items WHERE file_name  IS NOT NULL;

-- §22 item 7 — dead saved_items columns and their indexes (no live writer).
DROP INDEX IF EXISTS idx_saved_items_short_code;
DROP INDEX IF EXISTS idx_saved_items_short_code_trgm;
DROP INDEX IF EXISTS idx_saved_items_file_name_trgm;
ALTER TABLE saved_items DROP COLUMN IF EXISTS short_code;
ALTER TABLE saved_items DROP COLUMN IF EXISTS file_name;

-- §19.14 / §19.13 — orphan panel_settings columns with no consumer.
ALTER TABLE panel_settings DROP COLUMN IF EXISTS update_stale_seconds;
ALTER TABLE panel_settings DROP COLUMN IF EXISTS ghost_seen_retention_seconds;

-- §19.12 — legacy table with zero code consumers.
DROP TABLE IF EXISTS ghost_chats;
```

`ai_messages.tool_calls` is intentionally **not** here: it does not exist in
this database (§19.5), and creating then dropping it would be pointless churn.

### 30.11 Manual Supabase action still required

Nothing in this document has been executed against Supabase by the coding
agent.

1. Open the Supabase **SQL Editor** as `postgres` and run the ONE complete setup
   script in **§31.3** — a single fenced block that begins with the canonical
   reconciliation snapshot (part 1) and continues, in order, with the sixteen
   later additive migrations, parts 2–18:
   `20260919000001_create_api_credential_vault.sql` (part 2, Vault PART 1),
   `20260919000002_credential_vault_management.sql` (part 3, Vault PART 2),
   `20260921000001_add_saved_items_display_name.sql` (part 4),
   `20260922000001_add_saved_items_search_indexes.sql` (part 5),
   `20260923000001_add_ai_config_tts_settings.sql` (part 6),
   `20260926000001_add_todo_schedule_type.sql` (part 7),
   `20260927000001_add_todo_steps.sql` (part 8),
   `20260928000001_create_emoji_reaction_tables.sql` (part 9),
   `20260929000001_create_private_message_tables.sql` (part 10),
   `20261016000001_add_private_message_counter_reset.sql` (part 11),
   `20261017000001_create_anti_edit_delete_tables.sql` (part 12),
   `20261020144423_harden_private_message_table_access.sql` (part 13) and
   `20261020160000_add_panel_settings_auto_reaction_settings.sql` (part 14),
   `20261109000000_add_panel_settings_appearance.sql` (part 15),
   `20261112000000_add_panel_settings_outbound_bandwidth.sql` (part 16) and
   `20261112140000_add_panel_settings_intelligent_reaction.sql` (part 17) and
   `20261114180758_create_history_schedules.sql` (part 18). It
   is one transaction-safe, re-runnable statement batch.
   (`supabase/canonical_bootstrap.sql` and the migration file remain the
   byte-identical convenience copies of the snapshot part.)
2. Read the output:
   * `WARNING` lines name any constraint that a pre-existing row blocked. Fix
     the named rows and re-run — the guard will then apply the constraint.
   * the final `missing_canonical_column` result set must be **empty**. Any row
     in it is a column the script could not create (see §30.12).
   * `NOTIFY pgrst, 'reload schema'` has already asked PostgREST to drop its
     stale schema cache, so the API sees the new columns immediately.
3. Nineteen migrations are newer than the snapshot. Seventeen are embedded
   verbatim as parts 2–18 (named in item 1); `20260927020000_add_waiting_answer_status.sql`
   needs no part of its own because part 1 already re-adds
   `ai_task_occurrences_status_check` with `waiting_answer` in the enum; and
   `20261112160000_add_panel_settings_intelligent_reaction_probability.sql` is
   the deliberately unembedded post-reconciliation column documented in §31.1.
   The snapshot is never regenerated, so its byte-identical repository copies
   stay byte-identical.
4. Nothing else is required for the schema: no new table, column, index,
   function, policy or grant to create by hand, no env var, no Render setting, no
   Supabase Vault secret. The Auto-Reaction columns are part 14, the Intelligent Reaction column is part
   17 and the Scheduled History state is part 18 of the SAME block, so none needs
   a separate snippet any more (§6, §16.1). Vault itself is the
   only extension dependency — if the `postgres` role cannot create
   `supabase_vault` on the project, enable Vault from the dashboard once
   (§29.5).
5. §29 (the API Credential Vault) is documented separately, but its two
   migrations are also part 2 and part 3 of the §31.3 block, so the one paste
   establishes them too — without it applied, the credential panel reports the
   store as not configured and every provider keeps its deployment key.

### 30.12 Limitations — what this validation does NOT prove

* **No PostgreSQL server was available** in the build environment and **no
  database was contacted**. The execution evidence of §30.8 is a faithful
  *simulation* of the statement semantics relevant to this defect (silent no-op
  CREATE, unresolved column reference, NOT NULL enforcement, ON CONFLICT
  skipping), not the real planner. Statements whose effects the simulator
  models statically — the `DO $$ … $$` guards, `CREATE POLICY`, `GRANT`,
  `NOTIFY` — are validated for identifiers and text, not executed.
* **Column types, defaults and nullability are not compared against the live
  database.** The drift report checks column *existence*. If a legacy column
  exists with an incompatible type (e.g. `bot_settings.value` as `integer`),
  the script cannot reconcile it safely and will neither alter nor report it.
  Types are only ever set by the CREATE, so a type conflict means the table is
  not this table; that case needs manual review.
* **RLS posture and the PostgREST schema cache are restated, not verified**
  against the live project.
* **Live Supabase state was NOT inspected** — the audit was performed on the
  repository's migration history, the canonical specification and the
  application's `.table()` call sites.
* **No application behaviour changed.** This repair touches schema
  reconciliation and documentation only: no Python module, no provider, no
  handler, no service, no dependency, no environment variable and no Supabase
  Vault object was modified.
