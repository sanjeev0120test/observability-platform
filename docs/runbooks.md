# Runbooks

Every alert carries a `runbook_url` annotation that points at a section of this file and a
`dashboard_url` that points at the dashboard which explains it. The dashboard generator fails
if an alert links to a section or a dashboard that does not exist, so the links cannot rot.

Each runbook has the same shape: **what it means**, **confirm**, **act**.

| Alert | Severity | Runbook |
|---|---|---|
| `SLOErrorBudgetFastBurn`, `SLOErrorBudgetBurn` | page | [SLO error budget burn](#slo-error-budget-burn) |
| `SLOErrorBudgetSlowBurn` | ticket | [SLO error budget burn](#slo-error-budget-burn) |
| `SnipDown`, `SnipCrashLooping` | page | [Snip down](#snip-down) |
| `SnipProbeSlow` | ticket | [Snip down](#snip-down) |
| `SnipNoTraffic` | ticket | [Snip no traffic](#snip-no-traffic) |
| `SnipTelemetryMissing` | ticket | [Telemetry missing](#telemetry-missing) |
| `SnipHandlerPanics` | ticket | [Handler panics](#handler-panics) |
| `SnipStoreErrors` | info | [Store errors](#store-errors) |
| `SnipChaosExperimentActive` | info | [Chaos experiments](#chaos-experiments) |
| `SnipGoroutineLeak`, `SnipFileDescriptorsNearLimit`, `SnipStoreNearCapacity`, `SnipCacheNearCapacity` | ticket | [Saturation](#saturation) |
| `Watchdog` | none | [Watchdog](#watchdog) |
| `ObservabilityTargetDown`, `ObservabilityProbeFailing`, `PrometheusRuleEvaluationFailures`, `PrometheusRuleGroupMissedEvaluations`, `PrometheusAlertmanagerUnreachable`, `AlertmanagerNotificationsFailing` | ticket | [Observability stack](#observability-stack) |
| `CollectorRefusingTelemetry`, `CollectorExportFailing`, `CollectorExportQueueFilling`, `CollectorConfigInvalid`, `LogPipelineDroppingEntries`, `TracesDiscarded`, `LogsDiscarded` | ticket | [Telemetry pipeline](#telemetry-pipeline) |
| `MetricCardinalityHigh` | ticket | [Cardinality](#cardinality) |
| `HostMemoryLow`, `HostDiskFillingUp` | ticket | [Host](#host) |
| `HostClockUnstable` | ticket | [Host clock](#host-clock) |

Severity decides urgency: a **page** needs a human now, a **ticket** can wait for working
hours, **info** never notifies and exists to shorten diagnosis, **none** is machinery.

Grafana is at <http://localhost:3000>. Dashboards are referred to by title; the
[catalogue](dashboards.md) has the link for each.

---

## SLO error budget burn

Alerts: `SLOErrorBudgetFastBurn` (page, 14.4x over 1h and 5m), `SLOErrorBudgetBurn` (page, 6x
over 6h and 30m), `SLOErrorBudgetSlowBurn` (ticket, 3x over 1d and 2h, or 1x over 3d and 6h).
The `service` and `slo` labels say which objective; the alert's `dashboard_url` opens
**SLO / Detail** with both already selected.

**What it means.** Bad events are arriving faster than the objective allows. At 14.4x a 30-day
budget is gone in about two days; at 1x it is gone exactly at the end of the period.

**Confirm.**

1. **SLO / Detail**, *Burn rate by window*. If the 5m line is still above the threshold the
   incident is ongoing. If it has dropped while the long window decays, the incident is over
   and the alert will resolve by itself.
2. Check the purple *Chaos experiments* annotation and the `SnipChaosExperimentActive` alert.
   An incident inside an experiment is intentional: see [Chaos experiments](#chaos-experiments).
3. *Bad-event ratio against the budget* shows how far above the allowed ratio the service is.

**Localise**, for the `snip` objectives.

| SLO | Where to look |
|---|---|
| `availability` | **Snip / Errors**: which route and which error type. Then open a failed trace from the same dashboard and find the deepest span with an error status. |
| `latency` | **Snip / Command Center**: click an exemplar on the latency panel to open a slow trace and see which span holds the time. **Snip / Dependencies** shows whether the store is the slow part. |
| `journeys` | **Synthetic Monitoring**: the client's view. If the server-side SLIs are healthy and this one is not, requests are failing before they reach the service (network, DNS, connection limits) or timing out. |
| `uptime` | [Snip down](#snip-down). |

For the platform objectives (`telemetry-pipeline/*`, `prometheus/query-availability`,
`grafana/availability`) follow [Telemetry pipeline](#telemetry-pipeline) or
[Observability stack](#observability-stack).

**Act.** If the burn began at a *Restarts* annotation, roll back the release
(**Releases & Change** compares behaviour per version). If the store is failing, treat the store
as the incident. Stop an accidental chaos experiment with
`curl -X DELETE http://localhost:8080/admin/chaos`. For a slow-burn ticket there is no
emergency: find the chronic cause before the budget runs out.

---

## Snip down

Alerts: `SnipDown` (page): the black-box probe of `/readyz` has failed for a minute.
`SnipCrashLooping` (page): the process restarted more than twice in 15 minutes.
`SnipProbeSlow` (ticket): the same probe succeeds, but takes more than a second.

**What it means.** The service is not answering. Application metrics are pushed, so there is
no `up` series for it and no error ratio either: with no requests served, burn-rate alerts
are silent. The probe is the only signal that works while the service is down.

**Confirm.**

```bash
docker compose ps snip
curl -i http://localhost:8080/readyz
```

**Synthetic Monitoring** shows whether only `snip` is failing its probe or other targets are
too (in which case suspect the host or the network, not the service).

**Act.** `docker compose logs --tail 100 snip` shows why it exited; the same records are in
**Snip / Logs**. For a crash loop, **Releases & Change** shows whether the restarts began with a
new version: roll back. `docker compose up -d snip` restarts it.

---

## Snip no traffic

Alert: `SnipNoTraffic` (ticket). No requests for five minutes.

**What it means.** With no traffic every request-based SLI is undefined, so a service nobody
can reach looks perfectly healthy. This alert covers that blind spot.

**Confirm.** **Snip / Command Center**, *Throughput*. Is the load generator running
(`docker compose ps loadgen`)? Does `curl http://localhost:8080/` answer from the host?

**Act.** Fix the path to the service or restart the traffic source
(`docker compose up -d loadgen`).

---

## Telemetry missing

Alert: `SnipTelemetryMissing` (ticket). The readiness probe succeeds but Prometheus has no
`target_info` for the service.

**What it means.** The service is up and its telemetry is not arriving. Every dashboard and
every ratio-based alert for it is blind.

**Confirm.** Walk the path on **Platform / OpenTelemetry Pipeline**, left to right:

1. Is the collector receiving anything? If not, the SDK cannot reach it: check
   `OTEL_EXPORTER_OTLP_ENDPOINT` and `docker compose logs snip | grep "opentelemetry sdk error"`.
2. Is it refusing data (memory limiter) or failing to export?
3. Is Prometheus rejecting the writes? `docker compose logs --tail 50 prometheus`.

**Act.** Fix the first broken hop. See [Telemetry pipeline](#telemetry-pipeline).

---

## Handler panics

Alert: `SnipHandlerPanics` (ticket). A request handler panicked; the middleware recovered,
answered 500 and counted it in `snip_http_panics_total`.

**Confirm.** **Snip / Errors**, or in **Snip / Logs** search for `handler panic`. The record
carries the route, the panic value and a trace ID.

**Act.** A panic is always a bug. Open the trace, reproduce, fix.

---

## Store errors

Alert: `SnipStoreErrors` (info, never notifies). More than 1% of store operations fail.

**What it means.** A cause, not a symptom. It exists so that when an availability alert fires,
the firing alerts already name the dependency responsible.

**Confirm.** **Snip / Dependencies**: store operations by result, and store latency.

**Act.** Treat the store as the incident. During a chaos experiment this is expected.

---

## Chaos experiments

Alert: `SnipChaosExperimentActive` (info). Faults are being injected on purpose.

The load generator starts a short experiment every `CHAOS_INTERVAL` (15 minutes by default)
so the SLO and alerting dashboards always show real incidents. The default experiment is
sized to spend about half of the availability and latency budgets, so it does not raise
alerts. Experiments expire on their own and are drawn on every time series as a purple
annotation.

```bash
# A real incident: 30% of store calls fail and 40% are slowed by about 500ms, for 3 minutes.
curl -X POST http://localhost:8080/admin/chaos \
  -d '{"error_rate":0.3,"latency_ms":500,"latency_rate":0.4,"duration_s":180}'

curl http://localhost:8080/admin/chaos             # current state
curl -X DELETE http://localhost:8080/admin/chaos   # stop now
```

Turn the schedule off with `CHAOS_INTERVAL=0 docker compose up -d loadgen`.

---

## Saturation

Alerts: `SnipGoroutineLeak`, `SnipFileDescriptorsNearLimit`, `SnipStoreNearCapacity`,
`SnipCacheNearCapacity` (ticket).

**What it means.** A finite resource is close to its limit. Saturation is the leading
indicator: latency and errors follow.

**Confirm.** **Snip / Runtime & Resources** for goroutines and file descriptors (both should be
flat under steady load). **Capacity & Saturation** for the link store and its forecast.

**Act.**

* Goroutine leak: capture the evidence before restarting. The collector stores a goroutine
  profile every 15 seconds; open it in Explore with the Pyroscope datasource (profile type
  `goroutine`, `service_name="snip"`) to see where they are parked. It is almost always a
  missing timeout or an unclosed response body.
* File descriptors: usually the same leak seen from the other side.
* Store near capacity: the alert compares `snip_links_stored` with `snip_links_limit`. At the
  limit, creation fails with 507. Raise `MAX_LINKS` or expire old links.
* Cache near capacity: the alert compares `snip_cache_entries` with `snip_cache_limit`. A full
  cache evicts live entries, so hot redirects start paying the store latency again. Raise
  `CACHE_LIMIT` or shorten `CACHE_TTL`.

---

## Watchdog

Alert: `Watchdog` (severity `none`). It always fires.

**What it means.** Nothing is wrong while it is firing. It is a dead man's switch: route it
to a heartbeat monitor that pages when the alert **stops** arriving, because that means
Prometheus, Alertmanager or the path between them is broken and no other alert can be
delivered.

**Confirm.** **Alerts & On-call**: the *Watchdog* panel reads `alive`, and Alertmanager is
connected.

**Act.** If it is silent: `docker compose ps prometheus alertmanager`, then
[Observability stack](#observability-stack).

---

## Observability stack

Alerts: `ObservabilityTargetDown`, `ObservabilityProbeFailing`,
`PrometheusRuleEvaluationFailures`, `PrometheusRuleGroupMissedEvaluations`,
`PrometheusAlertmanagerUnreachable`, `AlertmanagerNotificationsFailing` (ticket).

**What it means.** The monitoring is degraded. Until it is fixed, an empty graph may mean
"nothing was collected" rather than "nothing happened".

**Confirm.** **Platform / Stack Health**: *Scrape health* and *Components* show which
component is down; *Platform warnings and errors* shows what it is saying. Each backend has
its own dashboard under Platform.

**Act.**

| Alert | Action |
|---|---|
| Target down, probe failing | `docker compose logs --tail 100 <component>`, then `docker compose up -d <component>`. |
| Rule evaluation failures | A rule is broken; SLO series may be stale. <http://localhost:9090/rules> shows the error. Run `promtool check rules`. |
| Rule group missed evaluations | The group takes longer than its interval, or the host stalled. **Platform / Prometheus** shows evaluation duration per group. If `HostClockUnstable` is firing, that is the cause: see [Host clock](#host-clock). |
| Alertmanager unreachable | No alert is being delivered. Restart Alertmanager and check the `alerting` block of `prometheus.yml`. |
| Notifications failing | A receiver integration is failing. `docker compose logs alertmanager` names it. |

---

## Telemetry pipeline

Alerts: `CollectorRefusingTelemetry`, `CollectorExportFailing`, `CollectorExportQueueFilling`,
`CollectorConfigInvalid`, `LogPipelineDroppingEntries`, `TracesDiscarded`, `LogsDiscarded`
(ticket). Sustained loss also burns the `telemetry-pipeline` delivery SLOs.

**What it means.** Telemetry is being lost or delayed between the SDK and a backend.

**Confirm.** **Platform / OpenTelemetry Pipeline** follows each signal through the collector:
received, refused, exported, failed, queued.

**Act.**

| Symptom | Cause and action |
|---|---|
| Refusing | The memory limiter is applying back-pressure. Clients retry, so short bursts lose nothing. Sustained: raise the limit in `config.alloy` or reduce volume (sampling). |
| Export failing | The backend named in the `exporter` label is down or rejecting data. Check that backend's dashboard and logs. Prometheus answers 400 to samples that are out of order: if `HostClockUnstable` is firing, see [Host clock](#host-clock). |
| Queue filling | The backend is slower than the incoming rate. The queue absorbs it until it is full, then data is dropped. |
| Config invalid | Alloy rejected a new configuration and keeps running the previous one. `docker compose logs alloy`; validate with `alloy validate`. |
| Discarded by Loki or Tempo | The `reason` label says which limit was hit (rate, size, age). Adjust the limit or the producer. |

---

## Cardinality

Alert: `MetricCardinalityHigh` (ticket). Prometheus holds more than 500,000 active series.

**What it means.** Memory use grows with the number of series. Unchecked, this ends as an
out-of-memory restart of the metrics backend.

**Confirm.** **Platform / Telemetry Volume & Cardinality** ranks metrics and jobs by series
count and shows churn.

**Act.** Find the label with unbounded values (an ID, a path, an address) and remove it at the
source. Unbounded dimensions belong on spans and log records. The service's telemetry contract
test (`TestTelemetryContract`) fails the build when a metric gains an attribute that is not on
its allow-list.

---

## Host

Alerts: `HostMemoryLow`, `HostDiskFillingUp` (ticket).

**Confirm.** **Platform / Host (USE)**. On Docker Desktop the "host" is the Linux VM.

**Act.** Memory: **Platform / Stack Health** shows memory by component. Disk: the volumes of
Prometheus, Loki and Tempo grow with retention; shorten retention or grow the disk.
`docker system df -v` shows what holds the space.

---

## Host clock

Alert: `HostClockUnstable` (ticket). The wall clock of the machine running the stack was
stepped more than twice in 15 minutes.

**What it means.** The kernel derives boot time from the wall clock, so
`node_boot_time_seconds` moves only when the clock jumps. A healthy clock is slewed by NTP and
never steps. Repeated steps mean two time sources disagree and take turns setting the clock.

Every timestamp in the stack comes from that clock, so the consequences are wide:

* Samples arrive with timestamps older than ones already stored. Prometheus rejects them
  (out-of-order ingestion is off by design, see the README), the collector reports failed
  exports, and the `telemetry-pipeline/metric-delivery` SLO burns.
* Rule groups skip or repeat evaluations, which raises
  `PrometheusRuleGroupMissedEvaluations`.
* Graphs show short gaps.

Alertmanager inhibits `PrometheusRuleGroupMissedEvaluations` and `CollectorExportFailing`
while this alert fires, so the cause is notified once.

**Confirm.** **Platform / Host (USE)**, *Clock steps (15m)*. Compare the clock inside the
stack with the machine's:

```bash
docker compose exec prometheus date -u; date -u
```

**Act.** Make the machine keep time from one source.

* Docker Desktop on Windows: the Linux VM follows the Windows clock. If Windows is not
  synchronised (`w32tm /query /status` reports the local CMOS clock as its source), the VM
  alternates between Windows time and real time. From an elevated prompt run
  `w32tm /resync`, or turn on *Set time automatically* in Windows settings.
* Linux: run exactly one of chrony, systemd-timesyncd or ntpd.
