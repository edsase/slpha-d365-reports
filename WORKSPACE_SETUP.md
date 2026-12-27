# Business Central finance sync handover

The existing SLPHA workspace and native Users login remain the app entry point. Open **Data refresh** for Refresh and History. **Administration** opens worker diagnostics and cancellation for authorized administrators. The **General ledger movements** report reads the reconciled reporting snapshot. **Load latest snapshot** updates the workspace to the latest successful publication.

## One-time setup

1. In Anvil App Secrets, set `bc_sync_worker_token` to the **existing Windows worker's shared token**, at least 32 characters. A blank placeholder has been created. Keep the value out of source, chat, logs and browser code.
2. Enable Client Uplink for the target deployment. Use that deployment's Client Uplink key on the existing worker. Keep its existing source `BC_PRODUCTION`, finance profile and 24-month window.
3. Create approved accounts through Users. Set `enabled` and the required permission flags. Signup and direct Users table writes are disabled. No accounts or grants were created in the owner's database.
4. Sign in with `can_sync_finance` and select **Data refresh → Initialize sync**. This idempotent operation appears while the state row is missing.
5. The app manifest now contains the hourly `bc_scheduled_refresh` entry at minute 0 in UTC. Confirm the entry and its activation for the intended deployment in **Scheduled Tasks**. It has zero arguments and requires no browser. Do not configure a second schedule for the same purpose.
6. Publish the intended app version through the Anvil Editor and run the real-worker acceptance checklist below. This implementation was exercised in the agent's temporary environment, with simulated exports and real Data Tables/background tasks.

## Permissions

| Flag | Access |
| --- | --- |
| `can_view_finance_exports` | Refresh status, sanitized history/detail and loaded finance reporting |
| `can_sync_finance` | All viewing above, initialization and refresh requests |
| `can_admin_finance_sync` | Worker diagnostics and active-job cancellation |

Flags default to false/null and require an explicit true value. All accounts must be enabled. An administrator who also needs status/history/reporting needs the view or sync flag. A diagnostics-only administrator can use the Administration page. These flags grant access to all companies under the configured source. Additional company/department restrictions require a server-side scope policy before narrower accounts are provisioned.

Every browser-callable function is declared with `require_user=True`. `fw_session` returns only the signed-in user's email and navigation permissions and rejects accounts with no finance flags. The signed-out sign-in screen uses the Users service without calling finance endpoints. Each operation checks permissions server-side. Users cannot edit their own permission columns.

## Data Tables

All tables below have **Forms access No access** and server access Full. Exact column definitions are in `anvil_table_schema.csv`. Existing Users columns are preserved.

| Table | Columns |
| --- | --- |
| `users` | Added `can_admin_finance_sync` (bool). Existing login and permission columns retained |
| `bc_sync_state` | `source_id`, `active_job_id`, `latest_job_id`, `last_job_id`, `worker_id`, `worker_seen_at`, `last_schedule_slot` |
| `bc_sync_jobs` | `job_id`, `source_id`, `profile`, `refresh_months`, `trigger`, `requested_by` (Users link), `status`, `requested_at`, `started_at`, `finished_at`, `heartbeat_at`, `worker_id`, `lease_token`, `step`, `manifest`, `manifest_sha256`, `files_total`, `files_verified`, `bytes_total`, `bytes_uploaded`, `verify_task_id`, `verify_dispatch_at`, `verify_owner`, `report_index`, `error` |
| `bc_sync_files` | `job_id`, `file_key`, `path`, `size`, `sha256`, `chunks`, `verified`, `reconciled`, `partition_id`, `row_count`, `totals` |
| `bc_sync_chunks` | `job_id`, `file_key`, `chunk_index`, `sha256`, `size`, `data` (Media, server-only) |
| `bc_finance_rows` | `partition_id`, `row_key`, `business_date`, `payload` |

Money remains exact text inside `payload` and `totals` simple objects. Counts and byte sizes use Number columns. Server-side aggregation uses `Decimal` with precision 100 and bounded finite inputs. All server timestamps are timezone-aware UTC. Business dates remain calendar strings.

## Browser-callable API

Every job response uses the explicit public allow-list of job ID, profile, status, trigger, timestamps, step, file counts, byte counts and sanitized error. No job response includes worker ID, leases, task IDs, manifest hashes, rows or Media. Worker ID appears only in the administrator diagnostics response.

| Callable | Permission | Return |
| --- | --- | --- |
| `bc_initialize_sync()` | Sync | Initialization message string |
| `bc_request_refresh(profile='finance')` | Sync | `{created, job}` |
| `bc_refresh_status()` | View or sync | `{active, latest, recent, worker_online, worker_seen_at, can_start, can_admin, can_initialize, initialized}` |
| `bc_job_history(limit=25, status=None, page=0)` | View or sync | Newest-first list of up to 100 public jobs, with `refresh_months`, requester email and `duration_seconds` |
| `bc_job_detail(job_id)` | View or sync | Public job plus sanitized `manifest` summary and `files` with company, dataset, partition, range, rows, operation, exact totals, bytes, verified and reconciled |
| `bc_latest_export()` | View or sync | Latest sanitized job detail or `None` |
| `bc_admin_cancel_active(reason)` | Sync admin | Failed public job or `None` if idle |
| `bc_admin_worker_status()` | Sync admin | Worker ID, last seen, age, online flag, active heartbeat/step, last schedule slot |
| `fw_session()` | Any finance flag | Email, capability flags and state |
| `fw_refresh(action='status')` | View/sync for status, sync for request | Compatibility wrapper returning `{state: 'ready', ...status_or_request}` |
| `fin_context(company=None)` | View or sync | Companies, loaded years/months, default reporting month (latest complete month), snapshot details |
| `fin_report(key, company, year, month)` | View or sync | Plotly blocks (tables and charts) for one director report, or `exco` for the EXCO summary with commentary points |
| `fin_checks(company, year, month)` | View or sync | Data exceptions list with samples |
| `fin_download(kind, company, year, month, report=None)` | View or sync | Excel workbook (`xlsx`, all reports or one) or EXCO slide deck (`pptx`) as Media |
| `fin_mapping_groups()`, `fin_mapping_rows`, `fin_mapping_prefill`, `fin_mapping_save` | Sync | Account mapping maintenance |

`published_file_chunks(job_id, path)` is a trusted server helper, never a callable. There is no browser raw-file download endpoint. `bc_latest_export` deliberately returns sanitized metadata instead of raw manifest internals.

## Worker interface

All seven required names and positional orders are implemented. The contract remains `BC_PRODUCTION`, profiles core/finance/extended, refresh_months 24, 32-character lowercase hexadecimal job IDs and leases, 2 MiB chunks and `file_key = sha256(path)`. Heartbeat and finish return the job status string. Begin-upload returns `{status, chunk_bytes, files}` with path, file_key, bytes, sha256 and chunks for every file.

Every worker call requires a Client Uplink caller and a constant-time match against the App Secret. Current Anvil documentation confirms `anvil.server.context.remote_caller.type == 'client_uplink'`. Browser, HTTP, Server Uplink, server-module and background-task callers are rejected by the worker API. Server ingestion helpers are separate trusted functions.

A resumed poll returns the same lease to the owning worker. Another worker cannot take over. Repeated chunks with identical contents do not increase byte counts. Permanent manifest/chunk faults mark the job failed, allowing the worker to stop. Incomplete finish remains retryable. Verification dispatch uses a transactional reservation and task ID, and never launches a background task inside a transaction. A crashed dispatch can be retried after 60 seconds. Old verification owners cannot fail a replacement verifier.

Worker interface compatibility was checked against the supplied Python module and the latest brief. The implementation is extended internally for ingestion, retry reservations and sanitized browser metadata. It is not a byte-for-byte copy of the supplied module.

## Ingestion and reporting

Compressed files are streamed from immutable chunks, checking each chunk and whole-file SHA-256 and size. Rows are staged in batches. File record counts and exact control totals are reconciled both while reading and against stored staged rows. The reporting index is published in the same transaction that marks the job completed and updates latest_job_id. Cancellation, checksum/reconciliation failures and older exports preserve the old snapshot.

- `replace_dataset` switches the entire company/dataset to its staged partition.
- `replace_range` replaces a complete calendar month. Empty files replace that month with an empty partition. Other loaded months remain referenced.
- `upsert_changes` is explicitly rejected. Cloud jobs currently do not emit it.
- Export completion time must advance. Repeated or older completion timestamps cannot replace a newer snapshot.
- Record scope and key fields are validated. Duplicate keys across retained and refreshed partitions fail validation instead of being counted twice.
- Rows from different companies are never joined. Global dimension filters use dimension 1 for department and dimension 2 for project, which must match the owner's BC configuration.
- Pinned snapshots remain immutable for consistent dashboard, report and drill-down reads. Use Load latest snapshot after a refresh to move to the newest publication.

## Finance reports

The workspace opens on the **EXCO summary** and offers nine director reports (income statement, balance sheet, cash flow and bank balances, revenue, expenditure, staff cost, working capital, fixed assets, exchange gains and losses), **Data checks**, **Downloads** and **Mappings**. Calculations are in `FinanceModel.py`; every figure is either a static value from a supporting ledger or a sum of general ledger rows. The Excel workbook writes the same sums as `SUMIFS` formulas over its `GL_Data` and `Budget_Data` sheets, so the screen and the workbook agree (checked formula by formula in development). Charts use Plotly, tables are Plotly tables, and the workbook and deck use openpyxl and python-pptx (`server_code/requirements.txt`).

- The refresh window is 24 months (`REFRESH_MONTHS`) so the current and prior year are loaded. Unchanged monthly files are not reloaded. History before the window is not available, so balance sheet balances are complete only if the ledger's opening entries are inside the loaded data; Data checks reports whether the ledger balances.
- **Mappings** (sync permission) assign accounts to revenue streams, staff cost types, working capital and statutory balances, cash flow classes, fixed asset roles, exchange gain/loss accounts and catch-all accounts, by six-digit natural account. Pre-filled suggestions come from account names and stay unconfirmed until saved. Unmapped income appears as `(unmapped)`.
- The Chart of Accounts is read from `gl_accounts` (Income_Balance, Account_Category, Account_Subcategory_Descript, Account_Type). Optional exports unlock further reports: `gl_budget_entries`, `bank_ledger_entries` and `bank_accounts`, `customer_ledger_entries` and `vendor_ledger_entries` (Due_Date, Remaining_Amount, Currency_Code), `fa_ledger_entries` and `fixed_assets`, `currency_exchange_rates`. Missing exports are listed under Data checks and noted on the affected report.
- **AI reports** (`FinanceAI.py`, `PowerBIData.py`, `uplink/excel_uplink.py`) use Claude (`claude-opus-5-5`, adaptive thinking) on the **EXCO summary**, **Director reports** and **AI analysis** pages. The raw data is the Excel workbooks (`.xlsx`/`.xlsm`) on a device that runs the **Excel uplink** script; the app pulls them through an Anvil Uplink from a background task. Each worksheet is a table (first non-empty row is the header; formulas use their last saved values). The device drops rows older than the window while paging them out; the server then detects each table's date column (ignoring row-audit columns such as `SystemCreatedAt`) and keeps the last three calendar months, ending with the month of the latest record (never later than today). Tables with no date column are sent whole (first 300 rows); oversized tables are summarised by month and category, then truncated. The EXCO and report pages generate their Claude text when opened (and on Regenerate); AI analysis runs when Analyse is pressed. Analyses run in a background task and stream into the page. Callables: `fin_ai_start(preset, question, report, history)`, `fin_ai_poll` (view or sync permission; a user can only poll their own analysis).
- **Excel uplink setup.** (1) Set the App Secrets `anthropic_api_key` and `excel_uplink_token` (any random value of at least 16 characters; the same value goes on the device). (2) On the device that holds the Excel files: `pip install anvil-uplink openpyxl`, set `ANVIL_UPLINK_KEY` (the app's Server Uplink key from the Anvil editor, Settings > Uplink) and `EXCEL_UPLINK_TOKEN` (= `excel_uplink_token`), then `python uplink/excel_uplink.py "<folder>"`. Keep it running; the app reports "The Excel uplink is not connected" when it is not. The uplink functions `excel_uplink_manifest` and `excel_uplink_rows` are callables that browsers could also name, so every call must carry the token, and only workbooks inside the folder can be read.
- **Power BI** (`PowerBI.py`, `PowerBIReport` form): embeds one report for signed-in finance users ("app owns data": a service principal, not the viewer's Power BI licence). The server signs in to Azure with `msal`, reads the report and requests an embed token from the Power BI REST API; the browser embeds it with `powerbi-client` (loaded from jsDelivr via Native Libraries in `anvil.yaml`). Set the App Secrets `pbi_tenant_id`, `pbi_client_id`, `pbi_client_secret`, `pbi_workspace_id` and `pbi_report_id`. The service principal must be a member of the workspace, the tenant must allow service principals to use Power BI APIs, and the workspace needs an embedded capacity. The app no longer uses the Power BI Embedding dependency.
- After each publication the verification task stores a compact copy of the ledger in `bc_ledger_cache` (latest snapshot only), and the account mappings are in `bc_account_map`.


Operational limits are 128 files, 2 GiB compressed per file, 10 GiB per batch, 4 MiB manifests, 250,000 rows and 512 MiB decompressed per file, 4 MiB per JSON line and 100,000 rows per interactive report scope. Limits fail closed with the last successful snapshot retained. Immutable snapshots and abandoned staging rows are retained. Define an owner-approved retention policy before sustained production operation on a storage-limited plan.

## Verification and remaining acceptance checks

The server suite uses real temporary Data Tables, uploaded gzip/JSONL fixtures and actual verification Background Tasks. Worker transport authentication is substituted only in ingestion fixtures and is tested separately for caller types and shared-secret matches. Tests cover resumable uploads, duplicate chunks, empty/replaced ranges, retained months, master replacements, exact totals, tampering, older batches, sanitized responses, no-flag/disabled users, offline queueing, lease ownership, cancellation, GL filters/drill-down/pagination/closing dates, and independent scheduled requests alongside button requests.

The published deployment and Windows worker have not been exercised from this environment. After the one-time setup, perform these checks there.

1. Click Refresh twice and invoke the scheduled task. Active requests share one job.
2. Watch running, uploading, verifying and completed. Compare files, row counts and exact totals with the source manifest.
3. Refresh the overlapping months again and compare GL totals. They must remain unchanged when source rows are unchanged.
4. Cancel during export. Check the Windows log for stopped work within about 30 seconds and confirm the previous published snapshot remains selected.
5. Stop the worker, wait beyond 120 seconds, queue a refresh, then restart it. The UI should show offline, queued, then running.
6. Call every worker function from a browser console. Every call must be denied. A user with no flags must be denied finance data and operations.
7. Inspect browser responses for absence of lease tokens, secrets, task IDs, raw payloads, table rows and Media. Worker ID is limited to administrator diagnostics.
8. Check keyboard focus, login cancellation, view-only versus sync/admin navigation, small-screen table scrolling and timer shutdown when navigating away.

Static validation is separate from runtime and browser verification. The Anvil environment has no browser automation facility. Form interaction and published-worker checks remain manual.

Final verification result: whole-app validation passed for 33 supported files with no warnings. The server suite passed 26 tests. Browser interaction and the published Windows-worker acceptance checks remain unverified.
