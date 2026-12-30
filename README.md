# observability-platform

Observability platform for service: OpenTelemetry-native
instrumentation, a single collector, four correlated signals (metrics, logs, traces, profiles),
SLOs and alerts generated from one definition file, and 27 Grafana dashboards generated from
code. The whole thing starts with one command and proves itself with one script.

The service (`snip`, a URL shortener) is deliberately tiny. The repository is about everything
around it.

```bash
docker compose up -d --build            # service, load generator and the full stack (10 containers)
python scripts/smoke.py --wait 240      # prove it: every component, rule, dashboard query and correlation
```

## Contents

1. [Scope](#scope)
2. [Architecture](#architecture)
3. [Telemetry model](#telemetry-model)
4. [Dashboards](#dashboards)
5. [Service level objectives](#service-level-objectives)
6. [Alerting](#alerting)
7. [Verification](#verification)
8. [Continuous integration](#continuous-integration)
9. [Operating the stack](#operating-the-stack)
10. [Design decisions](#design-decisions)
11. [Known limitations](#known-limitations)
12. [Production hardening](#production-hardening)
13. [Repository layout](#repository-layout)

Related documents: [dashboard catalogue](docs/dashboards.md) (generated) and
[runbooks](docs/runbooks.md) (one section per alert).

## Scope

**Goals**

* Show what complete observability of a service looks like when it is built on OpenTelemetry
  end to end, with nothing proprietary between the application and the backends.
* Treat every artefact an on-call engineer relies on (dashboards, SLO rules, alerts, runbook
  links) as code that is generated, validated and tested in CI.
* Make the platform observe itself, so that an empty graph is never mistaken for a quiet system.
* Stay small enough to read in an afternoon and run on a laptop.

**Non-goals**

* High availability, multi-tenancy and long-term storage. Every backend runs as a single
  process with local disk. [Production hardening](#production-hardening) lists what changes.
* Being a product. `snip` keeps its data in memory and exists to be observed and broken.

## Architecture

```mermaid
flowchart LR
    subgraph workload [Workload]
        loadgen["loadgen<br/>synthetic users + scheduled chaos"]
        snip["snip<br/>URL shortener"]
        loadgen -->|"HTTP + W3C traceparent"| snip
    end

    subgraph collect [Collection]
        alloy["Grafana Alloy<br/>the only collector"]
        blackbox["blackbox exporter"]
    end

    subgraph store [Backends]
        prometheus[("Prometheus<br/>metrics, rules, exemplars")]
        loki[("Loki<br/>logs")]
        tempo[("Tempo<br/>traces")]
        pyroscope[("Pyroscope<br/>profiles")]
    end

    snip -->|"OTLP/HTTP: traces, metrics, logs"| alloy
    loadgen -->|"OTLP/HTTP: traces, metrics, logs"| alloy
    alloy -. "pprof scrape" .-> snip

    alloy -->|"OTLP/HTTP"| prometheus
    alloy -->|"OTLP/HTTP"| loki
    alloy -->|"OTLP/gRPC"| tempo
    alloy -->|"profiles"| pyroscope
    alloy -->|"host metrics, remote write"| prometheus
    alloy -->|"container logs of the stack"| loki

    tempo -->|"span metrics + service graph<br/>remote write, with exemplars"| prometheus
    prometheus -. "probe" .-> blackbox
    blackbox -. "HTTP readiness" .-> snip
    prometheus -->|alerts| alertmanager["Alertmanager"]

    grafana["Grafana"] --> prometheus & loki & tempo & pyroscope & alertmanager
```

The workloads know one address, `alloy:4318`. Backends can be replaced, duplicated or sampled
in the collector without touching application code.

### Components

Every image is pinned to an exact version. CI validates each configuration file with the
binary of the same version the stack runs.

| Component | Version | Role | Local address |
|---|---|---|---|
| snip | this repo | The service. Go, OpenTelemetry SDK, distroless image, non-root. | <http://localhost:8080> |
| loadgen | this repo | Open-loop synthetic traffic, client-side SLI, scheduled chaos. Same image as snip. | - |
| Grafana Alloy | v1.22.0 | OTLP gateway, container log tailer, pprof scraper, host metrics agent. | <http://localhost:12345> |
| Prometheus | v3.16.0 | Metrics over OTLP, remote write and scrape. Recording rules, alert rules, exemplars. | <http://localhost:9090> |
| Alertmanager | v0.28.1 | Routing by severity and tier, grouping, inhibition. | <http://localhost:9093> |
| Loki | 3.7.11 | Logs over OTLP with structured metadata. | `localhost:3100` |
| Tempo | 3.1.1 | Traces. Its metrics generator derives span metrics and the service graph. | `localhost:3200` |
| Pyroscope | 2.5.1 | Continuous profiles of every Go process in the stack. | <http://localhost:4040> |
| blackbox exporter | v0.30.0 | Readiness probes of the service and of every platform component. | not published |
| Grafana | 13.3.2 | Dashboards and Explore. Datasources and dashboards are provisioned from files. | <http://localhost:3000> |

All published ports bind to `127.0.0.1`. Grafana allows anonymous admin access so that there is
no login step; do not expose this configuration beyond your machine.

## Telemetry model

### One SDK, one protocol, one identity

Both binaries call one function, [`telemetry.Setup`](app/internal/telemetry/telemetry.go),
which configures the OpenTelemetry SDK for all three signals and exports them over OTLP/HTTP.
Configuration is read from the standard OpenTelemetry environment variables
([`docker-compose.yml`](docker-compose.yml), `x-otel`), so nothing about tuning telemetry is
specific to this project:

| Variable | Value | Effect |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://alloy:4318` | Where every signal goes. Unset means nothing is exported and the process still runs. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` | |
| `OTEL_RESOURCE_ATTRIBUTES` | `deployment.environment.name=local` | Added to the resource of every signal. |
| `OTEL_TRACES_SAMPLER` | `parentbased_traceidratio` | Head sampling that respects the caller's decision. |
| `OTEL_TRACES_SAMPLER_ARG` | `1.0` (`TRACE_SAMPLE_RATIO`) | Everything is sampled by default. |
| `OTEL_METRIC_EXPORT_INTERVAL` | `15000` | Same resolution as the scrape interval, so pushed and scraped series behave alike under `rate()`. |

All signals describe the same resource: `service.name`, `service.version`,
`service.instance.id`, `deployment.environment.name`, `vcs.ref.head.revision`, plus host and SDK
attributes. Each backend surfaces that identity under its own name:

| Backend | The service is | The instance is | Other resource attributes |
|---|---|---|---|
| Prometheus | `job` | `instance` | `service_version`, `deployment_environment_name` promoted to labels; the rest on `target_info` |
| Loki | `service_name` (index label) | structured metadata | `deployment_environment_name` is the only other index label |
| Tempo | `resource.service.name` | `resource.service.instance.id` | all queryable in TraceQL |
| Pyroscope | `service_name` | `instance` | - |

### Signal paths

| Signal | Path | Notes |
|---|---|---|
| Traces | SDK → OTLP → Alloy → Tempo (OTLP/gRPC) | W3C Trace Context and Baggage propagation. |
| Metrics | SDK → OTLP → Alloy → Prometheus OTLP receiver | Cumulative temporality, explicit-bucket histograms, exemplars. Prometheus translates names (`http.server.request.duration` in seconds becomes `http_server_request_duration_seconds`). |
| Logs | `slog` → OTel log bridge → OTLP → Alloy → Loki OTLP endpoint | Trace context is attached by the SDK, not parsed out of text. The same records also go to stdout as JSON. |
| Profiles | Alloy scrapes `net/http/pprof` → Pyroscope | CPU, memory and goroutine profiles every 15 seconds for snip, Prometheus, Loki, Tempo and Alloy. |
| Span metrics, service graph | Tempo metrics generator → Prometheus remote write | RED per span name and per dependency edge, with exemplars, and no extra instrumentation. |
| Platform metrics | Prometheus scrapes each component | The stack observes itself. |
| Platform logs | Alloy tails container stdout → Loki | Only containers of this compose project. snip and loadgen are excluded because their logs arrive over OTLP. |
| Host metrics | Alloy's embedded node exporter → Prometheus remote write | On Docker Desktop this is the Linux VM. |
| Probes | Prometheus → blackbox exporter → readiness endpoints | The only signal that keeps working while a pushed-metrics service is down. |

The collector pipeline is `otlp receiver → memory_limiter → batch → exporter` per signal
([`config.alloy`](observability/alloy/config.alloy)). The memory limiter is first so that under
pressure the collector refuses data and clients retry, instead of being killed with everything
it had buffered.

### Metrics

HTTP, database, process and runtime metrics use OpenTelemetry semantic-convention names.
Application metrics are namespaced `snip.` and `loadgen.`. Names below are as stored in
Prometheus.

| Metric | Type | Dimensions | Source |
|---|---|---|---|
| `http_server_request_duration_seconds` | histogram | `http_request_method`, `http_route`, `http_response_status_code` | `otelhttp` |
| `http_server_active_requests` | gauge | - | snip |
| `http_server_response_body_size_bytes` | histogram | method, route, status | snip |
| `http_server_request_body_size_bytes` | histogram | method, route, status | snip |
| `db_client_operation_duration_seconds` | histogram | `db_operation_name`, `snip_store_result`, `error_type` | snip |
| `snip_links_created_total` | counter | - | snip |
| `snip_redirects_total` | counter | `snip_redirect_result` | snip |
| `snip_cache_requests_total` | counter | `snip_cache_result` | snip |
| `snip_url_validation_failures_total` | counter | `snip_validation_reason` | snip |
| `snip_http_panics_total` | counter | - | snip |
| `snip_links_stored`, `snip_links_limit` | gauge | - | snip |
| `snip_cache_entries`, `snip_cache_limit` | gauge | - | snip |
| `snip_chaos_active`, `snip_chaos_error_rate`, `snip_chaos_latency_seconds` | gauge | - | snip |
| `loadgen_requests_total` | counter | `loadgen_scenario`, `loadgen_outcome` | loadgen |
| `loadgen_request_duration_seconds` | histogram | `loadgen_scenario` | loadgen |
| `http_client_request_duration_seconds` | histogram | method, status | `otelhttp` client transport |
| `process_cpu_time_seconds_total`, `process_memory_usage_bytes`, `process_open_file_descriptor_count`, `process_open_file_descriptor_limit`, `process_uptime_seconds` | | - | both |
| `go_goroutine_count`, `go_memory_used_bytes`, `go_memory_allocated_bytes_total`, ... | | - | OTel Go runtime instrumentation |
| `traces_spanmetrics_*`, `traces_service_graph_*` | | `service`, `span_name`, `span_kind`, `status_code` | Tempo |

Rules the instrumentation follows:

* **Every metric dimension is bounded.** `http_route` is the mux pattern (`/r/{code}`), never
  the path. Short codes, destination hosts, client addresses and trace IDs live on spans and
  log records. The Business and Client Behaviour dashboards chart those from Loki instead.
* **Latency histograms share explicit buckets** that include `0.25`, so the latency SLO
  ("within 250ms") is an exact bucket count rather than an interpolation.
* **Exemplars** are attached by the SDK whenever a measurement is recorded inside a sampled
  span. That is what turns a dot on a latency graph into the trace of that request.
* **The contract is tested.** [`TestTelemetryContract`](app/cmd/snip/app_test.go) drives the
  service and asserts on the metric names, their attributes, the cardinality bound and the
  span names it emits. Renaming a metric that dashboards and SLOs depend on fails the build.

### Traces and logs

A request produces a `loadgen <scenario>` span and an HTTP client span in the load generator, a
server span in snip named after the route (`GET /r/{code}`), and a client span per store
operation (`get links`, `put links`) carrying `db.system.name`, from which Tempo draws the
store as a node in the service map.

Every request also produces one log record, `http request`, with the method, route, status,
duration and client address as attributes: level `error` for 5xx, `warn` for 4xx. In Loki,
`service_name` and `deployment_environment_name` are the only index labels. Everything else,
including `trace_id`, `span_id` and the severity (`detected_level`), is structured metadata:
filterable, but without creating a stream per value.

### Correlation

Datasources are provisioned with fixed UIDs and linked to each other
([`datasources.yml`](observability/grafana/provisioning/datasources/datasources.yml)), so each
signal leads to the next:

| From | To | How |
|---|---|---|
| Metric | Trace | Exemplars on latency panels: click a dot, then *View trace*. |
| Trace | Logs | *Logs for this span*: Loki query by `service_name` and `trace_id`. |
| Logs | Trace | Expand a log line: *View trace* on the `trace_id` field. |
| Trace | Metrics | Request rate, error rate and p95 of the span's operation, from span metrics. |
| Trace | Profile | CPU profile of the service the span belongs to. |
| Alert | Dashboard, runbook | `dashboard_url` and `runbook_url` annotations on every alert. |

The smoke test proves the chain on a live stack: it takes a `trace_id` from a log record and
resolves it in Tempo, and checks that the latency histogram carries exemplars.

## Dashboards

27 dashboards and 470 panels in four folders. The [catalogue](docs/dashboards.md) lists each
with its UID, variables and purpose.

| Folder | Dashboards | Question |
|---|---|---|
| Home | SRE Home | What is the state of everything, and where do I go next? |
| Service | Command Center, Endpoint Drilldown, Errors, Dependencies, Traces, Logs, Runtime & Resources, Continuous Profiling, Business KPIs, Client Behaviour & Abuse Signals | Is the service working for its users, and if not, where and why? |
| Reliability | SLO Scorecard, SLO Detail, Alerts & On-call, Synthetic Monitoring, Releases & Change, Capacity & Saturation | Are we keeping our promises, what changed, and what runs out next? |
| Platform | Stack Health, OpenTelemetry Pipeline, Prometheus, Loki, Tempo, Pyroscope, Grafana, Telemetry Volume & Cardinality, Host (USE), Component Runtime | Can the telemetry be trusted, and what does it cost? |

The methods are the standard ones, applied where each fits: **RED** (rate, errors, duration)
for request-driven views, **USE** (utilisation, saturation, errors) for resources, and the
**four golden signals** on the Command Center.

### Conventions

Every dashboard is built from the same small library, so these hold across all 470 panels:

* **Navigation.** A link bar on every dashboard (SRE Home, and a dropdown per folder) that
  keeps the time range.
* **Annotations.** Chaos experiments (purple), paging alerts (red) and process restarts (blue)
  are drawn on every time series, each with a toggle. "What changed?" is answered on the graph.
* **Colour means something.** Green, yellow, orange and red are reserved for state against a
  threshold. Values with no good or bad are blue.
* **Every panel has a description** that says what it shows and how to read it.
* **Units and rate windows** are set per panel; rates use `$__rate_interval`.
* **Drill-down.** Routes link to the Endpoint Drilldown, SLO rows to SLO Detail, components to
  their own dashboard, and log and trace panels sit next to the metrics they explain.
* **Healthy means empty, by design, in a few places.** Tables of firing alerts or failed
  requests are empty when nothing is wrong. The smoke test knows which panels those are and
  reports any other empty panel.

### A walk through an incident

1. **SRE Home** shows a page firing and which SLO is burning.
2. **SLO / Detail** (the alert links there with the SLO selected) shows whether the burn is
   still happening and how much budget it has cost.
3. **Snip / Command Center** shows which route, and whether the store moved with the symptom.
4. An exemplar on the latency panel opens the trace of a slow request; *Logs for this span*
   shows what that request logged; the span links to the CPU profile of the service.
5. **Releases & Change** shows whether a new version started just before.

### Dashboards as code

Dashboards are never edited in the UI. They are written in Python
([`dashboards/suite/`](dashboards/suite)) on top of a dependency-free library
([`dashboards/lib.py`](dashboards/lib.py)):

```python
d.add(timeseries("Latency percentiles", [
    prom(quantile(0.5), "p50"),
    prom(quantile(0.99), "p99", exemplar=True)],
    "s", "Server-side latency. Dots are exemplars: click one to open the trace."), 8, 8)
```

```bash
python dashboards/generate.py           # write observability/grafana/dashboards/** and docs/dashboards.md
python dashboards/generate.py --check   # what CI runs: fail if anything committed is stale
```

The generator validates what it writes: unique UIDs and paths, the panel grid, a description
on every panel, and that every dashboard link and every alert's `dashboard_url` and
`runbook_url` points at something that exists. Grafana loads the JSON from disk through file
provisioning; the repository is the source of truth in both directions, so a dashboard deleted
from the repository disappears from Grafana.

## Service level objectives

[`slo/definitions.py`](slo/definitions.py) is the single source of truth. From it,
[`slo/generate.py`](slo/generate.py) writes the recording rules and burn-rate alerts
([`slo.rules.yml`](observability/prometheus/rules/slo.rules.yml): 88 recording rules, 3 alerts)
and the dashboard generator builds the Scorecard and Detail dashboards. An objective, its
alert thresholds and its dashboards cannot drift apart. Adding an SLO is one entry in that
file.

| Service | SLO | Objective | A bad event is |
|---|---|---|---|
| snip | availability | 99.9% | a response with a 5xx status (4xx is the caller's fault) |
| snip | latency | 99% | a request slower than 250ms at the server |
| snip | journeys | 99.5% | a synthetic request that got a 5xx, an unexpected status, failed on the network, timed out, or was shed; measured at the client |
| snip | uptime | 99.9% | a failed black-box probe of `/readyz` |
| telemetry-pipeline | trace-delivery | 99.9% | a span the collector refused or failed to export |
| telemetry-pipeline | metric-delivery | 99.9% | a metric point the collector refused or failed to export |
| telemetry-pipeline | log-delivery | 99.9% | a log record the collector refused or failed to export |
| prometheus | query-availability | 99.5% | a query API call answered with a 5xx |
| grafana | availability | 99.5% | a Grafana response with a 5xx status |

The four `snip` objectives look at the same service from different places on purpose. The
server-side ratios are undefined when no request arrives, the client-side journey SLI sees
failures the server never knew about, and the probe keeps reporting when there is no traffic
at all.

### Rule structure

For each SLO and each of seven windows (5m, 30m, 1h, 2h, 6h, 1d, 3d):

```text
slo:sli_error:ratio_rate<window>{service, slo, tier}    share of events that were bad
slo:burn_rate:ratio_rate<window>{service, slo, tier}    that ratio divided by the error budget
slo:objective:ratio, slo:error_budget:ratio             the target and 1 - target
```

Burn rate 1 spends the budget exactly over the 30-day period. Short windows are evaluated
every 15 seconds, long ones every minute.

### Burn-rate alerts

Multi-window, multi-burn-rate alerting as described in the Google SRE Workbook. The long
window proves the burn is significant; the short window proves it is still happening, so
alerts resolve soon after the problem stops.

| Alert | Severity | Burn rate | Windows | Budget consumed when it fires |
|---|---|---|---|---|
| `SLOErrorBudgetFastBurn` | page | 14.4x | 1h and 5m | 2% in one hour |
| `SLOErrorBudgetBurn` | page | 6x | 6h and 30m | 5% in six hours |
| `SLOErrorBudgetSlowBurn` | ticket | 3x, or 1x | 1d and 2h, or 3d and 6h | 10% in a day, or 10% in three days |

The three alerts are generic over `(service, slo)`: nine objectives share them, and a tenth
needs no new alert.

## Alerting

Hand-written rules are in
[`alerts.rules.yml`](observability/prometheus/rules/alerts.rules.yml) (28 alerts). The policy:

* **Page on symptoms, never on causes.** Pages come from SLO burn and from the two symptoms an
  error ratio cannot see: the service being down (`SnipDown`, from the probe) and crash loops.
* **Cause-based alerts are `info` or `ticket`.** They never wake anyone; they are context for
  whoever was woken by a symptom.
* **Cover the blind spots of ratios.** No traffic (`SnipNoTraffic`) and no telemetry
  (`SnipTelemetryMissing`) each make every ratio undefined and every burn-rate alert silent.
* **Alert on the platform too.** Lost telemetry, broken rules, an unreachable Alertmanager and
  a host whose clock is unstable all have alerts, and delivery has its own SLOs.
* **A dead man's switch.** `Watchdog` always fires. Its absence at the receiving end means the
  alerting path is broken.
* **Every alert links to a runbook section and a dashboard**, and CI checks both links exist.

| Label | Values | Meaning |
|---|---|---|
| `severity` | `page`, `ticket`, `info`, `none` | act now; working hours; never notifies; machinery |
| `tier` | `app`, `platform` | which team is notified |

[Alertmanager](observability/alertmanager/alertmanager.yml) routes on those two labels to
`app-pager`, `app-tickets`, `platform-pager` and `platform-tickets`, sends the Watchdog to its
own receiver and `info` alerts nowhere, and groups by alert, service and SLO. Three inhibition rules keep one cause from producing
several notifications: a paging burn alert silences the slow-burn ticket of the same SLO,
`SnipDown` silences everything else about snip, and `HostClockUnstable` silences the alerts
that a stepping clock causes. Receivers are empty so the stack runs offline; add
`pagerduty_configs`, `slack_configs` or `webhook_configs` to make them real.

### Alerts are tested

[`rules_test.yml`](observability/prometheus/tests/rules_test.yml) replays synthetic incidents
through the real rule files with `promtool test rules` and asserts on exactly which alerts
fire, with which labels and annotations. Among the cases: 5% of requests failing pages within
minutes; 10% of requests slow pages on the medium window only; 4xx responses burn nothing; a
failing probe pages with no traffic at all; a service that is up but silent raises a
telemetry alert; a clock that keeps stepping raises a ticket while a single correction does
not.

### Cause an incident

The load generator runs a 45-second fault every 15 minutes, sized to spend about half of the
availability and latency budgets, so the SLO dashboards always show real burn without raising
alerts. To cause a page:

```bash
curl -X POST http://localhost:8080/admin/chaos \
  -d '{"error_rate":0.3,"latency_ms":500,"latency_rate":0.4,"duration_s":180}'
```

Watch the burn rate cross 14.4x on **SLO / Detail**, the page appear on **Alerts & On-call**,
and follow the [runbook](docs/runbooks.md#slo-error-budget-burn). Experiments expire on their
own. For a quiet system: `CHAOS_INTERVAL=0 docker compose up -d loadgen`.

## Verification

[`scripts/smoke.py`](scripts/smoke.py) checks a running stack from the outside. It has no
dependencies beyond the Python standard library.

| Section | What must be true |
|---|---|
| Components | Every component answers its readiness endpoint, every scrape target is up, every probe succeeds. |
| Rules and alerting | Every rule evaluates, every SLO has a burn rate, the Watchdog is firing and has reached Alertmanager. |
| Dashboards | Every query of every panel is executed against its backend (PromQL, LogQL, TraceQL, profiles). None may be invalid; a panel that returns nothing is reported unless it is one that is empty when healthy. |
| Grafana | Every generated dashboard is provisioned, SRE Home is the home dashboard, every datasource is healthy. |
| OpenTelemetry pipeline | For each signal, what the collector accepted it also exported, with nothing lost; resource attributes reach Prometheus; application metrics are fresh. |
| Correlation | A `trace_id` taken from a log record resolves in Tempo; the latency histogram carries exemplars; the service graph has the expected edges; the service has CPU profiles. |

```text
[3] dashboard queries against the live backends
       27 dashboards, 470 panels, 652 queries: 0 invalid, 0 unexpectedly empty, 5 empty because nothing is wrong
[5] OpenTelemetry pipeline
  ok   traces: collector accepted and exported with no loss - 25121 accepted, 24863 sent, 0 lost in 5m
  ok   metrics: collector accepted and exported with no loss - 2004 accepted, 2004 sent, 0 lost in 5m
  ok   logs: collector accepted and exported with no loss - 6934 accepted, 6943 sent, 0 lost in 5m
[6] signal correlation
  ok   log record -> trace 418492533df38349... resolves in Tempo - 4 spans
  ok   request latency histogram carries trace exemplars - 405 exemplars in the last 5m
  ok   service graph is derived from traces - loadgen->snip, snip->snip-store, user->snip
  ok   the service has CPU profiles in Pyroscope - 30.88 CPU-seconds sampled

PASSED: the stack is healthy, every dashboard query is valid, telemetry is delivered and correlated
```

`--wait SECONDS` waits for the stack to become ready and for the first data of each kind
before checking. `--strict` also fails the run on unexpectedly empty panels.

## Continuous integration

Two workflows, split by how long the answer takes.

**[`ci`](.github/workflows/ci.yml)** is the fast gate: everything that can be proven from
files alone. Five jobs run in parallel, so the wall-clock time is that of the slowest job
rather than the sum: about 25 seconds with a warm Go cache, about a minute and a half
without one. No job builds a container image.

| Job | Checks |
|---|---|
| `app` | `gofmt`, then `go vet` and `go test -race` side by side (including the telemetry contract test), `go build` |
| `generated` | SLO rules and dashboards match their generators (`--check`); the generators' own validation |
| `rules` | `promtool check config`, `promtool check rules`, `promtool test rules`, `amtool check-config` |
| `collector` | `alloy validate` |
| `stack` | `docker compose config`, `loki -verify-config` |

Tools run from the same image versions as the stack, read from `docker-compose.yml`, so a
version bump is validated by the version it bumps to.

**[`e2e`](.github/workflows/e2e.yml)** is the slow proof: it starts the whole stack on the
runner and runs the smoke test against it, in about three minutes. It runs beside `ci` on pull requests that touch
the stack, on every push to `main`, weekly (to catch upstream drift when nothing is merged)
and on demand.

Pull requests should pass `ci`, and `e2e` when that workflow is triggered. Dependabot merges
only after checks succeed.

Other workflows:

| Workflow | When it runs | Purpose |
|---|---|---|
| [`gitleaks`](.github/workflows/gitleaks.yml) | Pull request, `main`, manual | Secret scan of git history |
| [`codeql`](.github/workflows/codeql.yml) | Pull request, push to main, weekly, manual | CodeQL for Go and Python |
| [`sbom`](.github/workflows/sbom.yml) | Weekly and manual | SPDX SBOM artifact |
| [`scorecard`](.github/workflows/scorecard.yml) | Weekly and manual | OSSF Scorecard |
| [`auto-merge`](.github/workflows/auto-merge.yml) | Pull request, workflow completion, hourly | Squash-merge eligible green PRs |

## Operating the stack

```bash
docker compose up -d --build        # start, or apply changes
docker compose ps                   # state of the 10 containers
docker compose logs -f snip         # the service's JSON logs (also in Loki, over OTLP)
docker compose down                 # stop, keep data
docker compose down -v              # stop and delete all data
```

After editing a definition, regenerate and reload:

```bash
python slo/generate.py              # after editing slo/definitions.py
python dashboards/generate.py       # after editing dashboards/ (Grafana reloads the files by itself)
curl -X POST http://localhost:9090/-/reload     # after rules or prometheus.yml change
```

Settings, as environment variables for `docker compose`:

| Variable | Default | Effect |
|---|---|---|
| `LOADGEN_RPS` | `25` | Mean request rate of the synthetic load. |
| `CHAOS_INTERVAL` | `15m` | Time between scheduled experiments. `0` turns them off. |
| `CHAOS_DURATION` | `45s` | Length of a scheduled experiment. |
| `CHAOS_ERROR_RATE` | `0.02` | Share of store calls that fail during a scheduled experiment. |
| `CHAOS_LATENCY_MS` | `300` | Delay added to slowed store calls during a scheduled experiment. |
| `TRACE_SAMPLE_RATIO` | `1.0` | Head sampling ratio for traces. |
| `MAX_LINKS` | `100000` | Maximum links the store holds. Exported as `snip_links_limit`. |
| `CACHE_LIMIT` | `5000` | Maximum redirect-cache entries. Exported as `snip_cache_limit`. |
| `VERSION`, `COMMIT` | `2.0.0`, `local` | Built into the binary; reported as `service.version` and `vcs.ref.head.revision`. |

The container health check calls `/readyz`, so Docker stops treating the process as healthy
the moment it starts shutting down. `/healthz` only checks that the process can answer.

Retention is 7 days for metrics (Prometheus) and logs (Loki).

## Design decisions

**OpenTelemetry at the edge, native protocols nowhere.** The application speaks only OTLP.
Prometheus and Loki ingest OTLP directly, so there is no translation layer to maintain in the
collector and resource attributes arrive intact. Changing a backend is a collector change.

**One collector.** Alloy is the OTLP gateway, log tailer, profile scraper and host agent. One
process to run, one configuration to validate, one place to see what was received, refused,
sent and lost.

**Applications push; the platform is scraped.** Pushed metrics carry their identity as
resource attributes and need no service discovery. The cost is that there is no `up` series
for a pushed service, so liveness is established from outside by a probe, and an explicit
alert covers "up but silent".

**Out-of-order ingestion is off in Prometheus.** OTLP samples carry the timestamp of the
process that produced them. If an out-of-order sample of a cumulative counter is accepted, it
reads as a counter reset and `rate()` produces a spike the size of the counter. Rejecting it
costs one export interval of data and is reported as a failed export. The collector's export
queue for metrics has a single consumer so that batches, including retries, stay in order.
This was decided after observing the spikes on a host with an unstable clock.

**Classic histograms with explicit buckets.** A latency SLO needs an exact count of requests
under its threshold; a bucket boundary at 250ms gives that. Native histograms would give
better quantiles at lower cost, and are the direction of travel, but the SLI would become an
estimate.

**Bounded metric labels; detail in logs and traces.** Cardinality is a budget. Anything
unbounded is a span attribute or structured log metadata, and is charted from there when
needed.

**SLOs and dashboards are generated; alerts are tested.** The artefacts that matter most
during an incident are the ones exercised least. Generating them removes drift; unit tests
and the smoke test exercise them every day instead.

**Head sampling at 100%.** At this volume, keeping everything is cheaper than being clever,
and it makes every exemplar resolvable. Sampling is one environment variable.

**The store is simulated.** It has a latency distribution with a tail, fails at a configurable
rate and is traced as a client span, which gives a dependency to observe and to break without
running a database.

**Open-loop load.** Request arrivals are a Poisson process independent of response time, so a
slow server faces a growing backlog as it would in production, and requests the client could
not send are counted (`shed`) rather than silently omitted.

**The platform observes itself**, with its own dashboards, alerts and SLOs. A monitoring
system that fails silently is worse than none.

## Known limitations

* **Single node.** No replication anywhere; local disk; a restart of a backend is an outage of
  that signal.
* **Long SLO windows on a fresh stack.** A 3-day window only contains the data that exists.
  For the first hours, long-window burn rates and the budget figures derived from them
  describe a shorter period than their name says.
* **Series of a restarted instance linger.** `service.instance.id` changes when a container is
  recreated. The old instance's series stay visible for about five minutes, until Prometheus
  marks them stale.
* **Requests that match no route have no `http_route`.** They are counted, with the label
  empty, and listed from logs on the Client Behaviour dashboard.
* **Profiles are not linked per span.** Traces link to the profile of the service for the same
  time range. Span-level profiles need the application to label its profiles, which pull-based
  scraping does not provide.
* **Platform SLOs on a quiet stack have little traffic.** The Prometheus and Grafana objectives
  count requests made by dashboards and by the smoke test. With few requests one failure moves
  the ratio a lot.
* **Pyroscope takes longest to become ready** after start. The smoke test's `--wait` covers
  it.
* **The stack trusts the host clock.** On a machine whose wall clock is being stepped
  repeatedly (seen on Docker Desktop for Windows when Windows itself is not time-synchronised),
  samples are rejected as out of order and rule evaluations are skipped. `HostClockUnstable`
  detects this and the [runbook](docs/runbooks.md#host-clock) has the fix.
* **Receivers are not configured.** Alerts are routed and grouped but notify nobody.

## Production hardening

What would change before this carried real traffic:

| Area | Change |
|---|---|
| Access | Remove anonymous admin from Grafana and put SSO in front of it. Authenticate the OTLP endpoint. Move `/admin/chaos` behind authentication or remove it. Keep pprof on an internal port (it already is not published). |
| Transport | TLS between SDK, collector and backends. |
| Storage | Object storage for Loki, Tempo and Pyroscope; Mimir or Thanos behind Prometheus for long-term, highly available metrics. |
| Collector | Run it as an agent per node plus a gateway tier; add tail sampling at the gateway to keep errors and slow traces and sample the rest; persistent queues. |
| Sampling | Lower the head sampling ratio as volume grows, or move the decision to the tail. |
| Alerting | Real receivers, the Watchdog routed to an external heartbeat monitor, Alertmanager clustered. |
| Histograms | Native histograms for everything that is not an SLO threshold. |
| Tenancy and limits | Per-tenant limits in Loki and Tempo, and series limits in the metrics backend. |
| Delivery | Promote dashboards and rules through environments from this repository; nothing is edited in place. |

## Repository layout

```text
app/                              snip and loadgen (Go), one distroless image
  cmd/snip/                       handlers, metrics, store, cache, chaos, tests
  cmd/loadgen/                    open-loop traffic, client-side SLI, chaos schedule
  internal/telemetry/             OpenTelemetry setup for traces, metrics and logs
slo/
  definitions.py                  every SLO and the burn-rate policy, as data
  generate.py                     -> observability/prometheus/rules/slo.rules.yml
dashboards/
  lib.py                          panel and dashboard builders, shared conventions
  suite/                          the dashboards: home, service, reliability, platform
  generate.py                     -> observability/grafana/dashboards/**, docs/dashboards.md
observability/
  alloy/config.alloy              the collector
  prometheus/                     configuration, rules/, tests/
  alertmanager/                   routing and inhibition
  loki/  tempo/  blackbox/        backend configuration
  grafana/provisioning/           datasources and the dashboard provider
  grafana/dashboards/             generated JSON; do not edit
scripts/smoke.py                  end-to-end verification of a running stack
docs/
  dashboards.md                   generated catalogue
  runbooks.md                     one section per alert
.github/workflows/                ci, e2e, gitleaks, codeql, sbom, scorecard, auto-merge
```
