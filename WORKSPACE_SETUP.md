# Finance Workspace setup

The app opens Form1 from the Anvil Run button. The workspace uses the SLPHA identity already present in app metadata. Company, currency and fiscal period selectors are populated exclusively by reporting metadata.

## Current integration status

The supplied checkout contained no Business_Central_Anvil_Uplink_Sync.zip, SETUP.md, bc_cloud_sync.py, synchronization Server Modules or reporting APIs. The Windows downloader could not be inspected. Supply that ZIP before connecting the synchronization backend. The workspace does not change or replace the downloader, upload protocol, refresh jobs or financial ingestion process.

The refresh adapter invokes bc_refresh_status and bc_request_refresh('finance') on the server. Missing endpoints produce a connection state. Existing endpoints must continue enforcing their own permissions and atomic duplicate-job protection, including concurrent requests. The adapter removes fields outside the documented job summary. Retain synchronization tables with client access disabled.

## Accounts

Users Service is enabled with signup disabled. Create accounts through the Users service and set enabled and the relevant permissions. can_view_finance_exports permits workspace reporting. can_sync_finance permits refresh status and queueing. The new finance_admin flag additionally permits administration. Permissions default to denied. Set flags only for approved users.

## ReportService provider contracts

Register reviewed Python functions in server ReportService.PROVIDERS, keyed by operation. Providers receive user, filters, page, page_size, search, sort, question and artifact_id. Page size is fixed at 25. Each provider must independently enforce company and department restrictions before querying, validate all requested metadata IDs and snapshot membership, use bounded queries, and authorize artifact ownership on every status and download request. Never return unrestricted Data Table rows or private worker fields. Registration is server code only.

Every response includes state, one of ready, not_connected, insufficient_history, validation_failed or permission_denied, and a user-facing message where appropriate. Unexpected errors propagate. No provider is registered by default.

- metadata returns companies, periods and currencies as lists of objects with id and name, plus snapshot, cutoff and uploaded_at. Return only permitted choices. Fiscal periods must come from the approved calendar.
- dashboard returns metrics as name, value and detail objects with server-formatted amounts, charts as Plotly trace arrays keyed by trend, budget, departments and ageing, and snapshot, cutoff and uploaded_at. All cards and traces must share the returned snapshot. Missing individual measures must be an em dash with a reason. Commentary must contain evidence references when available.
- report and drilldown return rows with id, name, actual, comparison and variance, plus has_more. Rows are paginated before return. Report IDs are pl, balance_sheet, trial_balance, expenditure, cash, receivables and payables. commitments, inventory and fixed_assets remain unavailable until supported. account identifies the drill-down parent. Include transaction or document IDs in leaf names. Honor comparison, department, project, search and sort. Sort choices are name and amount_desc.
- ask calls the authorized server-side AI integration. Return answer containing applied filters, snapshot, cutoff, supporting figures and evidence, plus an optional report ID for navigation. Return clarification text when the request is ambiguous. Identify observations, possible explanations and forecasts explicitly. Keep prompts containing raw data and model credentials server-side.
- artifact_templates returns templates with id, name and formats. Only expose implemented templates and formats.
- artifact_start validates template, format and filter scope, starts a real asynchronous task, and returns artifact_id and status queued. Suggested templates are monthly management pack, budget variance review, collections report and board briefing.
- artifact_status returns queued, running, completed or failed. Check the requesting user's ownership and current permissions every time.
- artifact_download reauthorizes ownership and returns a protected Anvil Media object as media only after completion. Do not return public storage URLs. A completed artifact can be opened through the download link using the browser's supported preview for its real format.
- admin returns a bounded, sanitized summary of source information, coverage and refresh history. A dedicated history provider can be added when the actual synchronization schema is available. The status endpoint alone cannot establish the most recent historical failure.

No raw export ingestion or financial calculations are implemented in this UI adapter. bc_latest_export is not a report database. Before registering financial providers, apply manifest replacement/update operations atomically, preserve the last valid snapshot on failure, and use Decimal or SQL DECIMAL with approved mappings, sign and variance conventions, currency treatment, closing dates and deduplication across dimensions. Require opening balances and sufficient history for balance sheet and historical ageing. Never infer missing balances as zero.

A changed selector invalidates the current snapshot. Providers must resolve a matching immutable snapshot for the new filters and reject inconsistent requests. Add provider-specific tests with real financial fixtures before integration.

## Scheduling

Schedule configuration remains unverified. Confirm bc_scheduled_refresh in Anvil Scheduled Tasks against the existing backend. Expected cadence is hourly in UTC. The UI Timer polls status every five seconds while the refresh or artifact view is active.

## Verification

Server tests cover anonymous and denied access, independent permissions, sequential duplicate joining, offline queueing, field sanitization, verification at 100 percent upload, preservation of previous success in status after failure, bounded input and missing reporting/artifact services. These tests substitute the documented sync interface. They do not establish behavior of the missing Windows worker, actual concurrent enqueueing or financial retention in the backend.

Run the app in the Anvil Editor and check navigation and keyboard focus, sidebar collapse, tablet/mobile widths, login cancellation, unavailable metadata, blank questions, denied refresh, offline queue acknowledgement, active refresh disabled state and verification progress. Once providers exist, test real filters, drill-down, pagination, report consistency, artifact generation and cross-user artifact access end to end.
