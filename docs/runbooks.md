# Runbooks

Every alert in `observability/prometheus/rules/alerts.rules.yml` links to a section here.
Each runbook follows the same shape: **what it means**, **how to confirm**, **what to do**.

Dashboards referenced below (Grafana at <http://localhost:3000>):

| Dashboard | Path |
|---|---|
| Command Center | `/d/snip-overview` |
| SLO & Error Budget | `/d/snip-slo` |
| Logs | `/d/snip-logs` |
| Traces & Dependencies | `/d/snip-traces` |
| Go Runtime & Resources | `/d/go-runtime` |
| Observability Stack Health | `/d/obs-stack` |

---

## SLO error budget burn

Alerts: `SLOErrorBudgetFastBurn` (page), `SLOErrorBudgetBurn` (page), `SLOErrorBudgetSlowBurn` (ticket).
The `slo` label says which objective is burning: `availability` (5xx) or `latency` (>250ms).

**What it means.** Users are being failed faster than the SLO allows. Fast burn: the monthly
budget is gone in about two days. Slow burn: it will not last the month.

**Confirm.**

1. Open **SLO & Error Budget**. Is the burn still happening (5m window high) or already over
   (5m back under 1x while the long window decays)?
2. Is the **Chaos experiment** stat on the Command Center `ACTIVE`, or is the incident inside a
   purple annotation? Then it is intentional; see [Chaos experiments](#chaos-experiments).

**Localise.**

1. Command Center, *Per-route breakdown*: one route or all of them?
2. Command Center, *Dependencies*: does store latency or store errors move with the symptom?
   Then the store is the cause and snip is the victim.
3. For `availability`: Command Center, *Failed requests*, open a trace and find the deepest
   span with an error.
4. For `latency`: click an exemplar dot on *Latency percentiles* to open a slow trace and see
   which span holds the time.
5. From the trace, *Logs for this span* shows the exact log lines of that request.

**Mitigate.** Roll back the last deploy if the burn started at a `snip (re)started` annotation.
If the store is failing, fail over or shed load. Stop an accidental chaos experiment with
`curl -X DELETE http://localhost:8080/admin/chaos`.

---

## Snip down

Alert: `SnipDown` (page). Prometheus cannot scrape the service.

**Confirm.** `docker compose ps snip` and `curl -i http://localhost:8080/healthz`.
If the health check answers but the alert fires, the problem is between Prometheus and the
service: check **Observability Stack Health**, *Scrape target health*.

**Do.** `docker compose logs --tail 100 snip` for the crash reason (the last lines before a
restart are also in the **Logs** dashboard, *Lifecycle and chaos events*). Restart with
`docker compose up -d snip`.

---

## Snip no traffic

Alert: `SnipNoTraffic` (ticket). No requests for five minutes.

**Why it exists.** With zero traffic every SLO ratio is undefined, so burn-rate alerts stay
silent. A service nobody can reach looks perfectly healthy without this alert.

**Confirm.** Command Center, *Throughput*. Is the load generator running
(`docker compose ps loadgen`)? Does `curl http://localhost:8080/` work from the host?

**Do.** Fix the path to the service (DNS, proxy, load balancer), or restart the traffic source.

---

## Synthetic probe failing

Alert: `SyntheticProbeFailing` (page). More than 5% of synthetic requests fail from the
client's point of view.

**Confirm.** Command Center, *Availability: server vs client view*.

* Both lines drop: the service is failing; follow [SLO error budget burn](#slo-error-budget-burn).
* Only the client line drops: requests are not reaching the service, or are timing out.
  Suspect the network, DNS or connection limits. Check `network_error` in
  `loadgen_requests_total` and the load generator's error logs.

---

## Handler panics

Alert: `SnipHandlerPanics` (ticket). A request handler panicked and was recovered.

**Confirm and fix.** **Logs** dashboard, search `handler panic`. The line has the route, the
panic value and a trace_id. Panics are always bugs: open the trace, reproduce, fix.

---

## Store errors

Alert: `SnipStoreErrors` (info, never notifies). A cause-based alert that exists to shorten
diagnosis once a symptom alert has fired.

**Confirm.** Command Center, *Store operations by result*, and **Traces**, *Errors by
operation*: `store.get` / `store.put` spans with error status.

**Do.** Treat the store as the incident. If a chaos experiment is active, this is expected.

---

## Chaos experiments

Alert: `SnipChaosExperimentActive` (info). Faults are being injected on purpose.

The load generator runs a short experiment every `CHAOS_INTERVAL` (default 15m) so the SLO
dashboards and alerts always have a real incident to show. Experiments expire on their own.

```bash
# Start a 2 minute incident: 30% of store calls fail, 40% are slowed by ~500ms
curl -X POST http://localhost:8080/admin/chaos \
  -d '{"error_rate":0.3,"latency_ms":500,"latency_rate":0.4,"duration_s":120}'

curl http://localhost:8080/admin/chaos             # current state
curl -X DELETE http://localhost:8080/admin/chaos   # stop now
```

Disable the schedule with `CHAOS_INTERVAL=0 docker compose up -d loadgen`.

---

## Saturation

Alerts: `SnipGoroutineLeak`, `SnipFileDescriptorsNearLimit` (ticket).

**Confirm.** **Go Runtime & Resources**: goroutines should be flat under steady load; file
descriptors should sit far below the limit.

**Do.** A goroutine leak is a bug (usually a missing timeout or an unclosed response body):
capture a goroutine profile before restarting. Restarting buys time, it does not fix it.

---

## Observability stack

Alerts: `ObservabilityTargetDown`, `PrometheusRuleEvaluationFailures`,
`LogPipelineDroppingEntries`, `TracePipelineDroppingSpans` (ticket).

**What it means.** The monitoring is degraded. Until fixed, an empty graph may mean "no data
collected" rather than "nothing happened".

**Confirm.** **Observability Stack Health**: *Scrape target health* shows which component is
down, *Telemetry dropped* must be zero.

**Do.** `docker compose logs --tail 100 <component>`, then `docker compose up -d <component>`.
Rule evaluation failures mean an SLO rule is broken: `promtool check rules` and look at
<http://localhost:9090/rules>.
