# Database Monitoring Dashboard

A Python monitoring dashboard for SQL Server, Snowflake, PostgreSQL, and DNS endpoints across development, QA, and production environments. It generates a portable HTML report for scheduled, read-only monitoring jobs.

This application is not an MCP server. Existing `mcp_dashboard_*.py` filenames
are retained for compatibility with current installations and scripts.

## Supported targets

- SQL Server sessions, storage, performance counters, and index health
- Snowflake warehouse activity, credit usage, storage, spills, and active queries
- PostgreSQL connections, cache hit ratio, long-running queries, and replica lag
- DNS/NSLookup resolution and IP change detection
- Docker container states and Kubernetes pod/container states using local CLI contexts

## Requirements

- Python 3.9 or newer
- ODBC Driver 17 for SQL Server
- PostgreSQL client libraries, only if using PostgreSQL targets
- Network access and read-only service accounts for each target

## Installation

```bash
python -m venv .venv

# Linux/macOS
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -r requirements_monitoring.txt
python mcp_dashboard_multi.py --help
```

## Configuration

Edit `monitoring_environments.yaml` for target hosts, databases, environment names, output location, and thresholds.

### Discover SQL Server user databases

`monitoring_wondi.yaml` monitors the local `WONDI` instance with Windows Authentication,
using `AdminDB` as the initial connection database. Run this SQL-only configuration
on the Windows machine as the monitoring account:

```powershell
python mcp_dashboard_multi.py --config monitoring_wondi.yaml --env dev --no-browser
```

For another local or remote instance, add a SQL Server target with
`discover_databases: true`, its server name, and a database the account can connect
to initially. Use `auth: windows` for an appropriately configured Windows identity,
or `auth: sql` with `username` and a password environment-variable reference.
Existing targets without the flag continue monitoring only their configured database.

Discovery runs on every collection and covers user databases visible to the account;
system databases are excluded. Grant `VIEW ANY DATABASE` for discovery, access to
each user database, and the SQL Server permissions required for the queried DMVs
(for example `VIEW SERVER STATE`, or `VIEW SERVER PERFORMANCE STATE` on SQL Server
2022 and later). Validate the exact least-privilege grants for your server version.
Offline or inaccessible discovered databases and collection errors appear as errors
and cause a non-zero exit. Sessions and performance counters are instance-wide and
therefore repeat on each database card; storage and query metrics are database-specific.
Storage sums the database's data files. Run the command on a schedule to refresh the generated report.
Remote use additionally requires network access, a supported ODBC driver, and
appropriate authentication. Set `encrypt: true` for TLS with certificate verification;
the server name must match a certificate trusted by the monitoring machine. Windows
Authentication to a remote server also requires a suitable Windows/domain identity.

Password values should use environment-variable references:

```yaml
password: "${SQL_PROD_PASSWORD}"
```

Set credentials in the current shell:

```bash
export SQL_PROD_PASSWORD='...'
export SNOWFLAKE_PROD_PASSWORD='...'
export POSTGRES_PROD_PASSWORD='...'
```

PowerShell:

```powershell
$env:SQL_PROD_PASSWORD = '...'
$env:SNOWFLAKE_PROD_PASSWORD = '...'
$env:POSTGRES_PROD_PASSWORD = '...'
```

Use a secret manager or workload identity for production where available. Never commit populated `.env` files or credentials.

## Run

```bash
python mcp_dashboard_multi.py --env prod --no-browser
python mcp_dashboard_multi.py --env dev,qa --no-browser
python mcp_dashboard_multi.py --env all --no-browser
```

The HTML report is written to `monitoring_dashboard.html` by default. Use `--config <path>` to select another YAML file and `--debug` for verbose logging.

Use the **Category** selector to filter configured monitor results by database type.
Select a database card to view its collected details. An empty category means no
results were collected for that type; configure a target and rerun the monitor to
add it. Reopening or reloading the HTML alone does not collect new metrics.

The environment heading counts monitor cards, not the databases contained in a
Snowflake account. A Snowflake card displays the count and names of databases
visible to the active role using `SHOW DATABASES`; select the card to see the
list, database kind and current-database indicator. The list is limited by role
visibility and does not guarantee access to the data. A failed discovery is
reported as unavailable and makes validation partial, rather than reporting
zero. Snowflake reports an error for more than 10,000 rows without pagination;
the dashboard reports this error rather than showing a truncated count.
Warehouse metrics remain account-wide and table clustering remains limited to
the current database; the list is not per-database performance monitoring.

### Live validation and graphs

Each database collection opens a fresh connection and runs the monitoring queries.
The card's **Live validation** result and its detail section show the UTC check
time, connection result, core collection result, and optional Query Store or
Snowflake diagnostic availability. **Partial** means core collection succeeded
but an optional check failed or is disabled; open the card for the reason.
This tests only the queries actually run, not all possible privileges or the
accuracy of the database's reported data. For discovery failures before an
individual connection, the card displays the collection error instead.

The interactive app's **Refresh metrics & validate** button reruns these checks
using the configured targets and in-memory credentials. It does not poll
continuously. Report cards show measured snapshots: SQL Server data-file
used/free space, PostgreSQL connection capacity, and Snowflake top warehouse
credits and longest query execution times. Open the card for available 24-hour
trend graphs. Snowflake historical metrics are delayed and account-wide, not
live activity; warehouse metadata from `SHOW WAREHOUSES` is limited to the
current role's visibility. Empty charts mean no measurements, not zero activity.
Configure a Snowflake database (or a role default database) for table clustering
checks; without a current database, the dashboard reports **Table clustering**
as unavailable and validation as **Partial**. This concerns table clustering keys,
not warehouse multi-cluster settings. Warehouse size and minimum/maximum cluster
configuration are collected separately with `SHOW WAREHOUSES` and do not require
a current database. Open the card to see validation reasons and warehouse
configuration at the top; access to other optional checks can also cause Partial.
To enable table clustering diagnostics, set the monitor's `database` to an
accessible Snowflake database (or use a role with a current default database),
then refresh. Configure the relevant `ACCOUNT_USAGE` permissions as needed.

The Snowflake card lists each unavailable optional check and its reason directly
under **Partial**. “No configured performance signals triggered” is a separate
statement about thresholds; it does not explain validation status.

Snowflake extended details include up to 30 largest table-storage records with
active, Time Travel, Fail-safe and clone-retained bytes and the retained-to-active
ratio (unavailable when active bytes are zero). Dropped versions can still incur
storage costs. The ratio is a snapshot, not an actual churn rate. Replication
shows up to 50 refresh phases from the last seven days on the secondary account,
including job IDs and errors; account usage may lag by up to three hours and an
empty history does not prove replication is healthy. Cache analysis shows the
bytes-scanned-weighted local disk cache fraction for warehouses with data scans in
the last 24 hours, not the result-cache hit rate. Review representative query
profiles and warehouse suspend/resume patterns before drawing conclusions.
An informational cache lead is shown for a warehouse below 20% when at least
1 GiB and five data-scanning queries were observed; this is a heuristic, not a
failure or a universal target.
Storage and query-history views also have ingestion delay. Snowpark Container
Services information is limited to 100 compute pools and services visible to the
current role; empty lists do not prove none exist. The checks require access to
the relevant `SNOWFLAKE.ACCOUNT_USAGE` views and SHOW commands. No resources are
created, modified or restarted.

The **Daily warehouse workload (UTC)** section separates warehouses over the
rolling last seven days; the first and current UTC dates may be partial. It
graphs SSD local-disk cache as the scanned-byte-weighted fraction for queries
with positive scanned bytes and a reported cache fraction (not result-cache
hits), local and remote spill in GiB, and total overload and provisioning queue
time in seconds. Daily query details include the scan sample count and bytes.
No eligible cache sample is unavailable, not 0%.

Daily concurrency and queue load come from `WAREHOUSE_LOAD_HISTORY`: the daily
average and highest observed five-minute interval average are not instantaneous
peak concurrent query counts. The details include the number of observed
intervals; missing intervals are not filled with zero. `WAREHOUSE_EVENTS_HISTORY`
counts started warehouse suspend/resume and cluster spinup/spindown events, not
both start and completion. Cluster events can also occur during warehouse
resume or suspend, so they do not exclusively represent workload-driven scaling.
The minimum and maximum cluster counts in the
details are observations from completed `WAREHOUSE_CONSISTENT` events, not a
continuous cluster utilization history. Missing dates and empty history do not
establish zero activity. Query history may lag up to 45 minutes; load and event
history may lag up to three hours. Each source is checked independently, and
missing access is reported as partial validation. Compare queueing, spill and
churn with query profiles and workload needs before changing warehouse size,
scaling policy or auto-suspend.

To monitor external containers, select **Docker** or **Kubernetes** and add a
monitor in the interactive app. Docker uses `docker ps -a` with the app user's
current Docker context; Kubernetes uses `kubectl get pods --all-namespaces` with
the current Kubernetes context. The app machine needs the CLI, configured access,
and Kubernetes permission to list pods across namespaces. This is a snapshot of
states, readiness and restart counts; Docker `stats --no-stream` or Kubernetes
`top pods` adds point-in-time CPU and memory where available. Kubernetes resource
metrics require Metrics Server and access to its metrics API; failures are shown
separately. This is not a full cluster health check or continuous monitoring and
does not collect logs. Accessing a Docker daemon is highly privileged; run the
dashboard only as a trusted user and restrict access. `kubectl` authentication
plugins configured on that machine may execute when connecting.

### Performance troubleshooting

Database cards show the number of performance findings; open a card for the
observations, thresholds, suggested investigation steps, and collected details.
These are investigation leads, not confirmed root causes. They use the SQL Server
blocked-session and page-life thresholds, PostgreSQL connection, cache and long-query
thresholds, and Snowflake spill and queue thresholds in the YAML configuration.
Cards highlight the highest-severity finding; open one for evidence and suggested
next steps. Snowflake query-duration findings use `query_execution_warning_sec`
(default 60 seconds) and only the 10 longest sampled queries; SQL Server Query Store
uses `query_store_avg_duration_warning_ms` (default 1000 ms) across the top 10 plans
ranked by total duration. Findings are based on the last 24 hours, not necessarily
current activity. Credit usage uses `credit_daily_max`, and replica-time findings
must be checked against primary write activity because an idle primary can cause
the replay timestamp to age. Optional diagnostic failures also include guidance.
Validate any proposed change against workload, permissions, risk and cost; the
dashboard never applies fixes.
Missing measurements are not treated as healthy; a collection error makes diagnosis
unavailable. The report is a snapshot, not continuous monitoring.

SQL Server blocking counts and page life are instance-wide; up to 10 blocked
requests for the connected database include session IDs, blocker IDs and wait types.
Cached top-query CPU, elapsed time and reads are cumulative, not per-second rates.
When Query Store is enabled, the report also shows its top 10 queries by total
duration, plan IDs, executions, average/maximum duration, CPU, logical reads, and
hourly execution, duration, and CPU graphs for the last 24 hours. If it is disabled, the
dashboard reports that state rather than failing the monitor. Enable Query Store
and grant the monitoring login the database-state permissions required for your
SQL Server version to populate this section.
PostgreSQL shows up to 10 long-running queries in the connected database, including
wait events and blocking PIDs; the configured warning threshold sets the minimum
duration. Full activity details for other users require appropriate PostgreSQL
monitoring privileges, such as `pg_read_all_stats`. An unavailable cache ratio
means no cache sample, not a 0% hit rate.

Snowflake details include warehouse size, type, multi-cluster range, scaling policy,
auto-suspend/resume, owner, 24-hour query/queue statistics, and credit consumption.
Up to 10 longest queries in the last 24 hours include query IDs/text, execution,
compilation and overload-queue time, scan/partition counts, and spill. The report
graphs hourly query volume, average duration, queue time, local/remote spill, and
credits. It also lists the 20
largest current-database tables with row count, size, clustering key, and automatic
clustering credits/bytes over 7 days. A large unclustered table is only a candidate
for investigation—not a recommendation to add a key by size alone. Use query
profiles and `SYSTEM$CLUSTERING_INFORMATION` to validate filter columns and pruning
before changing clustering; reclustering adds cost.
Snowflake `ACCOUNT_USAGE` views are account-wide and can be delayed, so these are
not real-time measurements; the monitoring role needs access to those views.
Review the corresponding database permissions and restrict report access: query
previews and operational identifiers may contain sensitive information.

### Interactive local setup

On the machine running the monitors, start the local app:

```powershell
python mcp_dashboard_app.py --config monitoring_wondi.yaml --env dev
```

If the dashboard still shows the old design or a **Refresh metrics** button
without **& validate**, the running app is using an older copy of the code.
Stop it with Ctrl+C, update the checkout, and start it again:

```powershell
git status --short
git pull --ff-only origin main
python mcp_dashboard_app.py --config monitoring_wondi.yaml --env dev
```

Run these commands in the repository directory on the dashboard machine, and
use your own configuration path and environment if different. Resolve any
local changes before pulling; do not overwrite them. Restarting clears
monitors and credentials added through the form, so add them again. Open the
new URL printed by the app. A browser refresh alone does not update the Python
code running on the server.

Select a category and enter the requested connection information to add a monitor.
Use **Add monitor** to add another target and **Refresh metrics & validate** to collect again.
Windows Authentication uses the Windows account running the app; SQL Authentication
requires a username and password. SQL Server TLS verification is selected by default;
the server must have a trusted certificate matching its hostname. Added monitors and entered credentials exist only
in memory and must be entered again after stopping the app with Ctrl+C. Initial
targets from the YAML file remain unchanged. The app binds only to `127.0.0.1`,
but other processes and users on the same machine may be able to access it; run it
only on a trusted machine. Browser password-manager and OS memory policies are
outside the app's control.

For scheduled execution, keep the working directory stable and ensure the service account can write the output file and log directory.

### Lower-environment demo and production handoff

The current lower-environment demo verifies that the configured Snowflake
account can authenticate and collect monitoring metrics. One development run
also wrote a `SUCCESS` snapshot to SQL Server `AdminDB`. The SQL history test
used `TrustServerCertificate=yes` because the local SQL Server certificate is
not trusted; this encrypts traffic but does **not** verify the server identity.
Treat that run as a development-only smoke test, not production evidence.

To demo Snowflake collection without writing SQL history or sending alerts:

1. Pull the approved changes, activate the repository virtual environment, and
   install dependencies using the setup steps above.
2. Keep the Snowflake password in a local, Git-ignored `.env` file:

   ```text
   SNOWFLAKE_MONITOR_PASSWORD=<rotated development password>
   ```

   Never commit, email, screen-share, or paste this value. The local
   `snowflake-production.yaml` must use
   `password: "${SNOWFLAKE_MONITOR_PASSWORD}"`.
3. Configure that YAML with the non-production Snowflake account, warehouse,
   accessible database, and a dedicated monitoring role. Do not use
   `ACCOUNTADMIN` beyond a temporary, supervised smoke test.
4. Run from PowerShell in the repository directory with `(.venv)` active:

   ```powershell
   python snowflake_production_monitor.py --config "$env:LOCALAPPDATA\DatabaseMonitoring\snowflake-production.yaml" --test-without-alerts --skip-history
   ```

   A `Snowflake target <name>: SUCCESS` line confirms collection for that run.
   `PARTIAL` or `ERROR` returns a nonzero exit code; review redacted check
   details and correct access/configuration. This command neither connects to
   SQL Server nor persists history nor sends alerts.
5. To demonstrate SQL history, connect with the normal collector only after
   SQL certificate verification succeeds. The existing development history
   snapshot was written using a temporary certificate-verification bypass and
   proves neither trusted TLS nor production readiness. Do not add that bypass
   to the collector or use it for production.

**Production handoff — still outstanding:** configure a trusted SQL Server TLS
certificate matching the server name and confirm verified connectivity; replace
`ACCOUNTADMIN` with a least-privilege Snowflake role; obtain an organization-
approved alert service (Teams workflow or supported email relay); run the
scheduled task under a dedicated Windows service account with centrally
managed secrets; and test failure, recovery, alert delivery, backups, history
retention, and stale-task monitoring end to end. Personal Teams webhooks were
unavailable, SMTP has not been configured, and no alert delivery has been
validated. Do not schedule the no-alert test command as production monitoring.

To create a shareable, credential-free demo ZIP from the latest merged `main`,
pull the branch first, then run this in PowerShell from the repository directory:

```powershell
git switch main
git pull --ff-only origin main
.\build_demo_package.ps1
```

The script requires local `main` to match `origin/main`, packages an explicit
allowlist of source, tests and setup documentation, and writes a commit-named
ZIP plus SHA-256 file under `dist`. The output directory is Git-ignored. The
package includes only `.env.example`, never the local `.env`, YAML files outside
the allowlist, or uncommitted changes. Share the ZIP and checksum only through
an organization-approved channel. The included sample configurations contain
environment identifiers and must be reviewed and customized before use or
distribution. This is a demo source bundle, not a signed installer or a
production release.

### Snowflake production collection (Windows, SQL Server and Teams)

The separate `snowflake_production_monitor.py` is an initial scheduled-collection
component, not yet a full enterprise platform or a replacement for the interactive
dashboard. It collects each configured Snowflake target once per invocation,
stores aggregate snapshots and validation statuses in SQL Server, and sends
failure, partial-check and recovery notifications to a Teams workflow webhook.
The existing dashboard does **not** yet read the stored history.

For a **manual test only** when alerts are not yet available, use
`--test-without-alerts`. This explicitly disables notifications for the run,
but still writes SQL history and requires a trusted SQL Server certificate.
It does not update notification state or delete expired history. To test Snowflake alone while SQL
Server certificate setup is pending, add `--skip-history`; this does not
connect to SQL Server or store history:

```powershell
python snowflake_production_monitor.py --config "$env:LOCALAPPDATA\DatabaseMonitoring\snowflake-production.yaml" --test-without-alerts --skip-history
```

The Snowflake password must be available through the environment-variable
reference in the YAML. A partial or failed check returns a nonzero exit code.
Neither test mode sends failure or recovery notifications, so do not schedule
it for production. The default mode still requires a Teams webhook. Email
delivery is not implemented.

1. On a dedicated Windows server, install Python, the packages in
   `requirements_monitoring.txt`, and ODBC Driver 17 for SQL Server. Use a
   dedicated Windows service account for the scheduled task and restrict access
   to its files and logs.
2. Create a dedicated SQL Server monitoring database and run
   `snowflake_monitoring_schema.sql` once as a database administrator. Grant the
   task identity `SELECT`, `INSERT` and `DELETE` on
   `dbo.SnowflakeMonitorHistory`, and `SELECT`, `INSERT` and `UPDATE` on
   `dbo.SnowflakeMonitorAlertState`. The task uses Windows authentication,
   encrypted SQL connections with certificate verification, and a session-owned
   application lock to prevent overlapping runs in that database. The SQL
   Server certificate must match the configured server name and be trusted.
3. Give the Snowflake monitoring identity least-privilege access to its warehouse
   and to the `ACCOUNT_USAGE` views used by the enabled checks. If table
   clustering is required, set an accessible current database. An unavailable
   optional check is **PARTIAL**, not a pass. Review the existing Snowflake
   permissions guidance above and validate grants in your account.
4. Copy `snowflake_production.example.yaml` to a protected location outside the
   repository and configure the SQL Server and Snowflake targets. Names are
   stable identifiers in history and must be unique; changing one starts a new
   alert history. The `password` must reference an environment variable.
5. Configure a Teams/Power Automate workflow that receives an HTTP webhook and
   posts the incoming Adaptive Card attachment to the intended channel. Supply
   its HTTPS URL in `SNOWFLAKE_TEAMS_WEBHOOK_URL` and the Snowflake password in
   the variable referenced by the target. Treat the signed webhook URL as a
   credential. Have your approved secret-injection mechanism provide variables
   to the task process; do not put their values in YAML, task arguments,
   scripts, or logs. Environment variables can be read by processes running
   under the same identity and are not a substitute for a secret manager.
   The workflow endpoint must accept this collector's unauthenticated HTTPS
   POST; validate that this meets your organization's policy. Redirects are
   rejected.
6. In Windows Task Scheduler, configure the service identity to run the Python
   interpreter with arguments `snowflake_production_monitor.py --config
   C:\\secure\\snowflake-production.yaml` every **15 minutes**, set **Start in**
   to the repository directory, and choose **Do not start a new instance**.
   Capture standard output and error in ACL-protected, rotated logs through your
   approved task launcher. Verify the task actually receives its environment;
   an interactive user's environment is not necessarily available to a
   scheduled service account.
7. Test a successful run, a deliberately unavailable optional check, a failed
   connection, recovery, failed webhook delivery and SQL Server unavailability.
   Inspect the task exit code, logs, SQL rows and Teams channel; remove test
   conditions afterward. Alert separately on a stale
   `MAX(collected_at_utc)` for each target using an independent scheduler or
   monitoring system: a stopped task cannot alert on itself.

History is retained for 90 days and deleted on later successful starts. It
contains warehouse aggregates and check statuses, not query text, query IDs,
credentials or error details. Access should still be restricted because
warehouse names and operational data are sensitive. Query the history table by
`target_id` and `collected_at_utc`; `metrics_json` contains the stored snapshot.
SQL backups, retention validation and capacity planning remain the operator's
responsibility. Snapshots contain overlapping rolling-window aggregates; use the
latest snapshot for a period rather than summing repeated snapshots. Size the
database for your warehouse count and verify growth before production rollout.

Notifications are sent on transition to **ERROR** or **PARTIAL**, every 60
minutes while that status continues, and on recovery to **SUCCESS**. A failed
webhook is retried on the next run; notifications are at-least-once, so a crash
after delivery may cause a duplicate. SQL failure prevents durable alert
deduplication and can produce an alert on each run. A nonzero exit indicates
partial or failed collection, persistence or delivery. If SQL Server, the
network or the webhook is down, delivery cannot be guaranteed; use independent
task and data-freshness monitoring. Snowflake historical views remain delayed.

## Legacy single-dashboard script

`mcp_dashboard_web.py` is a SQL Server and Snowflake-only report generator retained for compatibility. It requires:

```text
SNOWFLAKE_ACCOUNT
SNOWFLAKE_USER
SNOWFLAKE_PASSWORD
SNOWFLAKE_WAREHOUSE
```

Run it with:

```bash
python mcp_dashboard_web.py
```

## Security and operations

- Use read-only monitoring accounts with no interactive or administrative rights.
- Restrict YAML and report access to authorized operators.
- Use TLS/SSL for database connections; production PostgreSQL should use `verify-full`.
- Encrypt and centrally manage secrets; rotate credentials after exposure.
- Monitor collection failures rather than assuming a missing metric means success.
- Test connectivity, permissions, output writes, and scheduled execution in QA before production.

## Validation

```bash
python -m unittest discover -s tests -v
```

Before a release, run secret scanning and remove any findings. The exposed credential documented in historical Git commits must be rotated and removed from repository history.
