# Platform Operations

Platform operations adds organisation control, approvals, teamwork, documents, data movement, data quality, search, usage control, retention and audit export to StockVault. Every record belongs to one organisation. Every route checks the signed in role and token scope through the core application. Every mutation writes its audit entry, activity entry and notifications inside the same database transaction as the change itself.

## Integration

The module contract is small and stable.

1. `SCHEMA` holds idempotent table definitions owned by this module.
2. `PlatformOpsService(app)` binds to the core application and applies the schema.
3. `handle(method, path, query, body, ctx)` returns a status and data pair for paths under `/api/platformops`.
4. `handle` returns `None` for paths owned by the core router, so the core router can fall through.
5. `ctx` is the context built by core authentication. A WSGI environ may be passed instead of `ctx`.
6. Errors use the core `ApiError` class, and text and number validation use the core `clean_text` and `clean_int` helpers.

The core application can wire the service after authentication with a few lines.

```python
result = self.platformops.handle(method, path, query, body, ctx)
if result is not None:
    return result
```

## Organisation Settings And Feature Flags

`GET /api/platformops/settings` returns the organisation profile, every known setting with defaults applied, and update metadata for stored settings. `PATCH /api/platformops/settings` accepts a settings object and updates it atomically. Unknown keys and invalid values reject the whole request. Settings cover timezone, locale, date format, fiscal year start, document prefixes, currency symbol, tax label, company contact details, terms text, low stock threshold, approval threshold, approval switches, negative stock switch, default warehouse, digest hour and document footer.

`PATCH /api/platformops/settings/organisation` updates organisation name, currency and tax basis points. Only admins and owners can change settings or the organisation profile.

Feature flags live at `/api/platformops/feature_flags`. A flag has a key, name, description, enabled switch, rollout basis points and an optional role list. Evaluation is deterministic for each user, so the same user keeps the same answer while rollout stays unchanged. `GET /api/platformops/feature_flags/evaluate` accepts a key query value and explains the answer. Unknown flags evaluate as off.

## Approval Workflows

Workflows live at `/api/platformops/approval_workflows`. A workflow has ordered steps. Each step names an approver role, an optional named approver, the number of distinct approvals required, a service level in hours, and an optional escalation role or named escalation user. Steps cannot change while requests are pending.

Requests live at `/api/platformops/approvals`. Creating a request snapshots the workflow steps, so later workflow edits never rewrite a live decision. The requester can never approve their own request. Actions are approve, reject, request changes, cancel, resubmit, delegate and escalate. Resubmission starts a new round at the first step. `POST /api/platformops/approvals/escalate_overdue` moves every overdue active step to its escalation target and restarts its deadline.

Standing delegations live at `/api/platformops/delegations`. A delegation covers one workflow or every workflow, inside a start and end time. A delegate acting under a standing delegation is recorded with the original approver noted on the action. A single step can also be delegated directly through the delegate action.

## Tasks Comments Mentions And Activity

Tasks live at `/api/platformops/tasks`. A task has title, description, status, priority, assignee, optional linked record, due time and version. Status moves follow a fixed path. Open work can move to in progress, blocked, done or cancelled. Done and cancelled work can reopen. Only the creator, the assignee or a manager can change a task. Lists filter by status, priority, assignee, linked record type, overdue state and search text.

Comments live under each task and also at `/api/platformops/comments` for any linked record. Mentions use an email address, an email name part, a member name without spaces, or explicit mention user identifiers. Mentioned members receive a notification and an entry at `/api/platformops/mentions`.

`GET /api/platformops/activity` returns the platform activity feed. The source query value can be platform, audit or all. The combined feed merges platform activity with core audit events while avoiding duplicate platform entries.

## Notifications Preferences And Digests

`GET /api/platformops/notifications` returns the signed in member inbox with an unread count. Notifications can be marked read one at a time or all at once. A member can only read or mark their own notifications.

Preferences live at `/api/platformops/notification_preferences`. Each kind can control inbox delivery, email preference, digest mode and quiet hours. Turning inbox delivery off suppresses that kind. Digest modes are immediate, daily and weekly.

Digest rules live at `/api/platformops/digest_rules`. Running a rule collects undigested notifications for its kind, creates one digest notification, marks the collected items as digested and sets the next run time. `POST /api/platformops/digests/run_due` runs every due rule in the organisation and needs a manager.

## Document Templates And Documents

Templates live at `/api/platformops/templates`. Kinds are invoice, delivery, purchase, generic, email and receipt. Variables use double braces, such as `{{ customer_name }}`. Filters can chain, such as `{{ total_cents | money }}`. Supported filters are money, number, date, upper, lower, title and default. There is no raw filter. Every rendered variable value is escaped before it enters the output, so customer text can never inject markup into a document.

`POST /api/platformops/templates/validate` checks syntax, lists variables, lists missing required variables and previews rendering when values are supplied. Variables with a default filter are not required.

Documents live at `/api/platformops/documents`. Invoice and delivery documents read a sales order. Purchase documents read a purchase order. The service builds organisation values, customer or supplier values, warehouse values, line text, totals, balance and a document number from the configured prefix. Issued documents store the rendered subject, rendered body, variables and a checksum. Managers can void a document. A template used by issued documents is deactivated instead of deleted.

## Import Jobs

Imports live at `/api/platformops/imports` and need a manager. Kinds are customers, suppliers, products and opening balances. The stock kind is accepted as an opening balances alias. Input is either a rows list or CSV text with a header row. A mapping object connects each target field to a source column. Optional target fields may be absent from the file.

Creating an import stages every row, applies the mapping and validates every row before anything is committed. Row states are valid, warning and error. Warnings cover records that already exist and will be skipped. Errors cover missing required values, bad emails, bad dates, bad numbers, duplicate identities inside the file, unknown stock keeping units and unknown warehouses. Mapping can be corrected and rows revalidated before commit.

Commit runs in one transaction. With all or nothing set, any error row rejects the whole commit. Without it, valid rows commit and error or existing rows are skipped. Opening balances create or reuse a batch and write a stock ledger movement with the import job as its reference.

Rollback also runs in one transaction. Imported customers, suppliers and products are deactivated rather than erased. Opening balances write a compensating ledger movement, because the stock ledger is immutable. Rollback refuses when imported stock has already been used or reserved, and the job stays committed in that case.

## Export Jobs

Exports live at `/api/platformops/exports` and need a manager. Kinds are customers, suppliers, products, warehouses, sales orders, purchase orders, tasks, notifications, audit and stock. Formats are CSV and JSON. Filters are limited to known columns. CSV cells that could be read as spreadsheet formulas are prefixed for safety. Each export stores row count, checksum and an expiry time seven days ahead. Download verifies the checksum before returning content. Expired export content can be purged by an admin.

## Backup Manifest And Restore Dry Run

Backups live at `/api/platformops/backups` and need an admin. A backup is a manifest, not a data dump. It records table names, columns, row counts and a checksum per table for business data owned by the organisation, plus one checksum for the whole manifest. Sessions, API tokens, password hashes, webhook secrets, audit history, activity, notifications and API usage are excluded.

`POST /api/platformops/backups/{id}/verify` recomputes the manifest and reports matched tables and drifted tables. `POST /api/platformops/backups/verify_manifest` checks a supplied manifest and refuses a manifest whose checksum does not match its content. `POST /api/platformops/backups/{id}/restore_dry_run` returns a table by table plan and warnings. A dry run changes no business data. Restore would never overwrite audit history and never restores credentials.

## Data Quality

Rules live at `/api/platformops/quality_rules`. A rule targets one entity and one field. Rule types are required, email, duplicate, minimum, maximum, not expired and pattern. Severity is info, warning or error.

`POST /api/platformops/quality_scans` runs every active rule. On the first scan it seeds sensible default rules covering missing barcodes, missing categories, missing and invalid customer and supplier emails, duplicate customer emails and expired batches with stock remaining. Open issues are refreshed rather than duplicated. Issues live at `/api/platformops/quality_issues` and can be resolved or ignored.

## Search And Saved Views

`GET /api/platformops/search` searches products, customers, suppliers, warehouses, tasks, documents, templates, approvals, sales orders, purchase orders and members inside the signed in organisation only. Results are grouped by type and ranked with exact title matches first. Search text is escaped before it reaches the database, so wildcard characters search literally. A types query value limits the search, and a limit query value caps results per type.

Saved views live at `/api/platformops/saved_views`. A view stores name, entity type, filters, columns, sort and a shared switch. Private views belong to their owner. Shared views can be read by the organisation but only changed by their owner. Column and sort names are validated before storage.

## Usage Metering And Rate Limits

Every platform operations request is metered with method, route, status and units, including refused requests. `POST /api/platformops/usage/record` lets an admin record usage from other parts of the API. `GET /api/platformops/usage/summary` reports totals, errors, warnings, usage by route, usage by day and usage by member.

Rate limit policies live at `/api/platformops/rate_policies`. A policy matches a route pattern and method, with a limit inside a rolling window. Route patterns are exact paths, a trailing star for a path prefix, or a single star for every route. The action is block or warn. Blocked requests return status 429. Warned requests succeed and carry rate warnings in the response. Policy and usage routes are exempt from enforcement so an admin can always raise a limit that is blocking work. `POST /api/platformops/rate_policies/evaluate` reports used and remaining counts without consuming quota, and can evaluate for a named member.

## Retention And Audit Export

Retention policies live at `/api/platformops/retention_policies` and need an admin. Targets are notifications, activity, API usage, export jobs, import jobs, quality issues, mentions and audit log. Preview reports the cutoff and eligible row count without deleting anything. Running a policy deletes only rows that pass the target safety guard, such as read notifications or closed quality issues. Export retention expires content instead of deleting the job record. Audit retention is always archive only, because audit history is never deleted.

`GET` or `POST /api/platformops/audit/export` exports audit entries as JSON or CSV with filters for action, entity and time range. Each entry is checked against its stored payload hash, and the response reports checked entries, valid entries and any broken entry identifiers. The export event itself is recorded after the export is built, so the export never contains its own event.

## Dashboard And Static Panel

`GET /api/platformops/dashboard` returns settings, enabled flag count, pending and overdue approvals, open and overdue tasks, tasks assigned to the signed in member, unread notifications, unseen mentions, waiting imports, open quality issues, issued documents, usage today, the latest backup and recent activity.

The static panel in `static/platform.js` and `static/platform.css` mounts a light interface into any page element. It shows dashboard counts, search, open tasks, unread notifications and key settings. All rendered text is inserted as text content, never as markup.

## Access Summary

Viewers read settings, flags, workflows, approvals, tasks, comments, activity, templates, documents, quality results, search and shared saved views. Staff create approvals, tasks, comments, documents and quality scans. Managers own workflows, templates, imports and exports. Admins own settings, flags, backups, usage, rate limits, retention and audit export. Token scopes apply on top of roles, so a read only token cannot mutate even for an owner.
