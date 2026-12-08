#!/usr/bin/env python3
"""Generate the Grafana dashboard suite.

    python dashboards/generate.py           # write observability/grafana/dashboards/**
    python dashboards/generate.py --check   # fail if the committed JSON is stale (CI)

The suite is organised the way an on-call engineer works an incident:

    Command Center      Is it broken? How badly? Since when?        (symptoms)
    SLO & Error Budget  Does it matter? Should anyone be paged?     (impact)
    Traces              Where is the time/failure going?            (localise)
    Logs                What exactly happened?                      (explain)
    Go Runtime          Is the process itself starved?              (saturation)
    Business KPIs       Are users getting value?                    (outcome)
    Observability Stack Can I trust what I am looking at?           (meta)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lib import (BLUE, GREEN, GREY, LEVEL_COLORS, LOKI, ORANGE, PURPLE, RED, STATUS_COLORS, YELLOW,
                 Dashboard, bargauge, color, dashed, gauge, heatmap, logs, loki, nodegraph, prom,
                 query_var, stat, state_timeline, table, text, textbox_var, thresholds, timeseries,
                 traces, value_map)

OUT = Path(__file__).resolve().parent.parent / "observability" / "grafana" / "dashboards"

# Thresholds shared across dashboards so "red" always means the same thing.
BURN_THR = thresholds((None, GREEN), (1, YELLOW), (6, ORANGE), (14.4, RED))
BUDGET_THR = thresholds((None, RED), (0, ORANGE), (0.25, YELLOW), (0.5, GREEN))
P99_THR = thresholds((None, GREEN), (0.25, ORANGE), (0.5, RED))
ERR_THR = thresholds((None, GREEN), (0.001, ORANGE), (0.01, RED))

ROUTE = query_var("route", "Route", 'label_values(http_requests_total{job="snip"}, route)')

# Reusable expressions.
REQ = "sum(rate(http_requests_total{<R>}[<ri>]))"
ERR = '(sum(rate(http_requests_total{<R>, status=~"5.."}[<ri>])) or vector(0))'
BUCKETS = "sum by (le) (rate(http_request_duration_seconds_bucket{<R>}[<ri>]))"
AVAIL_ERR_RANGE = ('(sum(increase(http_requests_total{<APP>, status=~"5.."}[$__range])) or vector(0))'
                   " / sum(increase(http_requests_total{<APP>}[$__range]))")
LATENCY_ERR_RANGE = ('(1 - sum(increase(http_request_duration_seconds_bucket{<APP>, le="0.25"}[$__range]))'
                     " / sum(increase(http_request_duration_seconds_count{<APP>}[$__range])))")


def quantile(q, by="le", selector="<R>", metric="http_request_duration_seconds_bucket", window="<ri>"):
    return f"histogram_quantile({q}, sum by ({by}) (rate({metric}{{{selector}}}[{window}])))"


# ============================================================ Command Center

def command_center():
    d = Dashboard(
        "snip-overview", "Snip / Command Center", "snip/00-command-center.json",
        "The first screen to open during an incident: user-facing symptoms (RED), what they cost in "
        "error budget, the health of dependencies, and one-click pivots into logs and traces.",
        tags=["snip", "red"], variables=[ROUTE])

    d.row("Is it healthy right now?")
    d.add(stat("Availability", [prom(f"1 - {AVAIL_ERR_RANGE}", instant=True)], "percentunit",
               "Share of requests that did not fail with a 5xx over the selected time range. SLO: 99.9%.",
               thresholds((None, RED), (0.995, ORANGE), (0.999, GREEN)), "background", "none", 3), 3, 4)
    d.add(stat("Error budget left", [prom(f"1 - {AVAIL_ERR_RANGE} / 0.001", instant=True)], "percentunit",
               "Availability error budget remaining if the selected time range were the whole SLO period. "
               "Negative means the SLO is already violated for this window.",
               BUDGET_THR, "background", "none", 1), 3, 4)
    d.add(stat("Throughput", [prom(REQ)], "reqps", "Requests per second across the selected routes.",
               thresholds((None, BLUE)), decimals=1), 3, 4)
    d.add(stat("Error rate", [prom(f"{ERR} / {REQ}")], "percentunit",
               "Share of requests failing with a 5xx right now. The SLO allows 0.1%.", ERR_THR, decimals=2), 3, 4)
    d.add(stat("p99 latency", [prom(quantile(0.99))], "s",
               "99th percentile server-side latency. The latency SLO threshold is 250ms.", P99_THR, decimals=0), 3, 4)
    d.add(stat("Apdex (T=100ms)", [prom(
        '(sum(rate(http_request_duration_seconds_bucket{<R>, le="0.1"}[<ri>]))'
        ' + sum(rate(http_request_duration_seconds_bucket{<R>, le="0.5"}[<ri>]))) / 2'
        " / sum(rate(http_request_duration_seconds_count{<R>}[<ri>]))")], "none",
        "User satisfaction score: satisfied under 100ms, tolerating under 500ms. 1.0 is perfect.",
        thresholds((None, RED), (0.85, ORANGE), (0.94, GREEN)), decimals=3), 3, 4)
    d.add(stat("Alerts firing", [prom(
        'count(ALERTS{alertstate="firing", severity=~"page|ticket"}) or vector(0)', instant=True)], "none",
        "Paging and ticket alerts currently firing. Details are on the SLO dashboard.",
        thresholds((None, GREEN), (1, RED)), "background", "none"), 3, 4)
    d.add(stat("Chaos experiment", [prom("max(snip_chaos_active{<APP>})", instant=True)], "none",
               "Whether faults are being injected on purpose. Check this before declaring an incident.",
               colour="background", graph="none",
               mappings=value_map({"0": ("Off", GREEN), "1": ("ACTIVE", PURPLE)})), 3, 4)

    d.row("RED: Rate, Errors, Duration")
    d.add(timeseries("Requests by status class", [
        prom(f'sum(rate(http_requests_total{{<R>, status=~"{c}.."}}[<ri>]))', f"{c}xx") for c in "2345"],
        "reqps", "Traffic split by outcome. 4xx are the client's fault and do not burn error budget; 5xx do.",
        stack=True, overrides=STATUS_COLORS), 8, 8)
    d.add(timeseries("Error ratio (5xx)", [
        prom(f"{ERR} / {REQ}", "all routes"),
        prom('sum by (route) (rate(http_requests_total{<R>, status=~"5.."}[<ri>]))'
             " / sum by (route) (rate(http_requests_total{<R>}[<ri>]))", "{{route}}")],
        "percentunit", "Fraction of requests failing. The dashed line is the 0.1% the availability SLO allows.",
        thr=thresholds((None, "transparent"), (0.001, RED)), thr_style="dashed",
        overrides=[color("all routes", RED)], decimals=2, soft_max=0.005), 8, 8)
    d.add(timeseries("Latency percentiles", [
        prom(quantile(0.5), "p50"), prom(quantile(0.9), "p90"),
        prom(quantile(0.99), "p99", exemplar=True), prom(quantile(0.999), "p99.9")],
        "s", "Server-side latency. The dots are exemplars: click one to open the exact trace behind that "
             "data point. The dashed line is the 250ms latency SLO threshold.",
        thr=thresholds((None, "transparent"), (0.25, RED)), thr_style="dashed",
        overrides=[color("p50", GREEN), color("p90", YELLOW), color("p99", ORANGE), color("p99.9", RED)]), 8, 8)

    d.add(heatmap("Latency distribution", [prom(BUCKETS, "{{le}}", fmt="heatmap")],
                  "Every request, bucketed by latency. Percentiles hide shape; this shows it. The fast band "
                  "is cache hits, the slower band is store round trips, anything above is the tail."), 12, 8)
    d.add(timeseries("Throughput by route", [
        prom("sum by (route) (rate(http_requests_total{<R>}[<ri>]))", "{{route}}")],
        "reqps", "Which endpoints carry the traffic.", stack=True), 6, 8)
    d.add(timeseries("Saturation: in-flight requests", [
        prom("sum(http_requests_in_flight{<APP>})", "in flight"),
        prom("sum(max_over_time(http_requests_in_flight{<APP>}[1m]))", "1m peak")],
        "none", "Concurrent requests being served. A climbing line with flat throughput means the service "
                "is queueing: latency will follow.", overrides=[color("1m peak", ORANGE)]), 6, 8)

    d.row("Per-route breakdown")
    by_route = "sum by (route) (rate(http_requests_total{<R>}[5m]))"
    d.add(table("Route health (last 5 minutes)", [
        prom(by_route, instant=True, fmt="table"),
        prom(f'(sum by (route) (rate(http_requests_total{{<R>, status=~"5.."}}[5m])) or {by_route} * 0)'
             f" / {by_route}", instant=True, fmt="table"),
        prom(f'(sum by (route) (rate(http_requests_total{{<R>, status=~"4.."}}[5m])) or {by_route} * 0)'
             f" / {by_route}", instant=True, fmt="table"),
        prom(quantile(0.5, "route, le", window="5m"), instant=True, fmt="table"),
        prom(quantile(0.95, "route, le", window="5m"), instant=True, fmt="table"),
        prom(quantile(0.99, "route, le", window="5m"), instant=True, fmt="table")],
        [("route", "Route", {"width": 220}),
         ("Value #A", "Rate", {"unit": "reqps", "decimals": 2, "cell": "gauge"}),
         ("Value #B", "5xx", {"unit": "percentunit", "decimals": 2, "cell": "bg", "thr": ERR_THR}),
         ("Value #C", "4xx", {"unit": "percentunit", "decimals": 1, "cell": "text",
                              "thr": thresholds((None, GREEN), (0.1, YELLOW), (0.5, ORANGE))}),
         ("Value #D", "p50", {"unit": "s", "decimals": 1}),
         ("Value #E", "p95", {"unit": "s", "decimals": 1}),
         ("Value #F", "p99", {"unit": "s", "decimals": 0, "cell": "bg", "thr": P99_THR})],
        "One row per route, so a single bad endpoint cannot hide inside a healthy aggregate.",
        sort="Rate"), 16, 7)
    d.add(bargauge("Responses by status code", [
        prom("sum by (status) (increase(http_requests_total{<R>}[$__range]))", "{{status}}", instant=True)],
        "short", "Response count per status code over the selected time range.", decimals=0,
        colour_mode="palette-classic",
        overrides=[color("2..", GREEN, True), color("3..", BLUE, True), color("4..", YELLOW, True),
                   color("5..", RED, True)]), 8, 7)

    d.row("Dependencies: store, cache and the client's point of view")
    d.add(timeseries("Store latency by operation", [
        prom(quantile(0.5, "le, op", "<APP>", "snip_store_operation_duration_seconds_bucket"), "p50 {{op}}"),
        prom(quantile(0.99, "le, op", "<APP>", "snip_store_operation_duration_seconds_bucket"), "p99 {{op}}")],
        "s", "Latency of the backing store. If this moves and the service's latency moves with it, the "
             "service is a victim rather than the cause."), 6, 7)
    d.add(timeseries("Store operations by result", [
        prom("sum by (op, result) (rate(snip_store_operation_duration_seconds_count{<APP>}[<ri>]))",
             "{{op}} {{result}}")],
        "ops", "Store calls split by outcome. `error` is what turns into 5xx responses.", stack=True,
        overrides=[color(".* error", RED, True), color(".* not_found", YELLOW, True)]), 6, 7)
    d.add(timeseries("Cache hit ratio", [
        prom('sum(rate(snip_cache_requests_total{<APP>, result="hit"}[<ri>]))'
             " / sum(rate(snip_cache_requests_total{<APP>}[<ri>]))", "hit ratio")],
        "percentunit", "Share of redirects served without touching the store. A drop pushes load and "
                       "latency onto the store.", max_=1, overrides=[color("hit ratio", BLUE)]), 6, 7)
    d.add(timeseries("Availability: server vs client view", [
        prom(f"1 - {ERR} / {REQ}", "server-side (SLI)"),
        prom('1 - (sum(rate(loadgen_requests_total{outcome=~"server_error|network_error"}[<ri>])) or vector(0))'
             " / sum(rate(loadgen_requests_total[<ri>]))", "client-side (synthetic)")],
        "percentunit", "The server only knows about requests that reached it. The synthetic client also "
                       "sees timeouts and connection failures. When the two disagree, suspect the network.",
        min_=None, max_=1, decimals=2,
        overrides=[color("server-side (SLI)", GREEN), color("client-side (synthetic)", BLUE)]), 6, 7)

    d.row("Pivot: logs and traces for the same time range")
    d.add(timeseries("Log volume by level", [
        loki('sum by (level) (count_over_time({service="snip"}[$__auto]))', "{{level}}")],
        "short", "Application log lines by level. Spikes of red line up with error-ratio spikes above.",
        stack=True, bars=True, legend="list", overrides=LEVEL_COLORS), 8, 8)
    d.add(logs("Error logs (expand a line, then 'View trace')",
               '{service=~"snip|loadgen", level="error"}',
               "Every error line carries the trace_id of the request that produced it."), 16, 8)
    d.add(traces("Slowest requests", '{resource.service.name="snip" && kind=server && duration>150ms}',
                 "Server spans slower than 150ms. Click a trace ID to see where the time went."), 12, 8)
    d.add(traces("Failed requests", '{resource.service.name="snip" && status=error}',
                 "Traces containing an error span."), 12, 8)
    return d


# ======================================================== SLO & error budget

SLOS = [
    {"id": "availability", "title": "Availability SLO: 99.9% of requests succeed", "budget": 0.001,
     "err_range": AVAIL_ERR_RANGE,
     "burndown": ('1 - ((sum(http_requests_total{<APP>, status=~"5.."}) or vector(0))'
                  ' - (sum(http_requests_total{<APP>, status=~"5.."} @ start()) or vector(0)))'
                  " / (sum(http_requests_total{<APP>})"
                  " - (sum(http_requests_total{<APP>} @ start()) or vector(0))) / 0.001"),
     "bad_title": "Failed requests by route and status",
     "bad": [prom('sum by (route, status) (rate(http_requests_total{<APP>, status=~"5.."}[<ri>]))',
                  "{{route}} {{status}}")]},
    {"id": "latency", "title": "Latency SLO: 99% of requests complete within 250ms", "budget": 0.01,
     "err_range": LATENCY_ERR_RANGE,
     "burndown": ('1 - ((sum(http_request_duration_seconds_count{<APP>})'
                  ' - sum(http_request_duration_seconds_bucket{<APP>, le="0.25"}))'
                  ' - ((sum(http_request_duration_seconds_count{<APP>} @ start()) or vector(0))'
                  ' - (sum(http_request_duration_seconds_bucket{<APP>, le="0.25"} @ start()) or vector(0))))'
                  " / (sum(http_request_duration_seconds_count{<APP>})"
                  " - (sum(http_request_duration_seconds_count{<APP>} @ start()) or vector(0))) / 0.01"),
     "bad_title": "Slow requests (>250ms) by route",
     "bad": [prom("sum by (route) (rate(http_request_duration_seconds_count{<APP>}[<ri>]))"
                  ' - sum by (route) (rate(http_request_duration_seconds_bucket{<APP>, le="0.25"}[<ri>]))',
                  "{{route}}")]},
]

SLO_POLICY = """
### How to read this dashboard

**Burn rate** is how fast the error budget is being spent. `1x` means the budget lasts exactly the
30-day SLO period; `14.4x` means 2% of the month's budget disappears every hour.

Alerts require **two windows** to agree: the long one proves the burn is significant, the short one
proves it is still happening. That makes them fast to fire and fast to clear.

| Severity | Burn rate | Long window | Short window | Budget consumed |
|---|---|---|---|---|
| **page** | 14.4x | 1h | 5m | 2% in 1 hour |
| **page** | 6x | 6h | 30m | 5% in 6 hours |
| ticket | 3x | 1d | 2h | 10% in 1 day |
| ticket | 1x | 3d | 6h | 10% in 3 days |

Purple regions are chaos experiments: budget spent there was spent on purpose.
"""


def slo():
    d = Dashboard(
        "snip-slo", "Snip / SLO & Error Budget", "snip/10-slo-error-budget.json",
        "Service level objectives, error budgets and multi-window multi-burn-rate alerting, following "
        "the Google SRE Workbook. Answers: are we within SLO, how fast are we spending budget, and "
        "should a human be interrupted?",
        tags=["snip", "slo"], time_from="now-1h")

    d.row("Policy and alert state")
    d.add(text(SLO_POLICY), 10, 9)
    d.add(table("Active alerts", [
        prom('ALERTS{alertstate=~"firing|pending"}', instant=True, fmt="table")],
        [("alertname", "Alert", {}),
         ("severity", "Severity", {"width": 100, "cell": "bg", "mappings": value_map(
             {"page": ("page", RED), "ticket": ("ticket", ORANGE), "info": ("info", BLUE)})}),
         ("alertstate", "State", {"width": 100, "cell": "text", "mappings": value_map(
             {"firing": ("firing", RED), "pending": ("pending", YELLOW)})}),
         ("slo", "SLO", {"width": 110}), ("burn", "Burn", {"width": 80}), ("service", "Service", {"width": 110})],
        "Alerts that are pending or firing in Prometheus right now. Empty is good.",
        hide=("Time", "Value", "__name__", "cluster", "environment", "instance", "job", "tier"),
        merge=False), 14, 9)
    d.add(state_timeline("Alert history", [
        # The fallback series keeps the panel readable when nothing has fired.
        prom('max by (alertname, slo) (ALERTS{alertstate="firing"})'
             ' or on() label_replace(vector(0), "alertname", "no alerts firing", "", "")',
             "{{alertname}} {{slo}}")],
        value_map({"1": ("firing", RED), "0": ("ok", GREEN)}),
        "When each alert was firing. Compare with the burn-rate charts below to judge whether alerts "
        "fire early enough and clear quickly enough."), 24, 5)

    for s in SLOS:
        sel = f'slo="{s["id"]}"'
        d.row(s["title"])
        d.add(stat("SLI (selected range)", [prom(f"1 - {s['err_range']}", instant=True)], "percentunit",
                   "Measured service level over the selected time range.",
                   thresholds((None, RED), (1 - s["budget"], GREEN)), "background", "none", 3), 4, 5)
        d.add(stat("Objective", [prom(f"slo:objective:ratio{{{sel}}}", instant=True)], "percentunit",
                   "The target this SLI is held to.", thresholds((None, BLUE)), "value", "none", 1), 3, 5)
        d.add(gauge("Error budget left (selected range)",
                    [prom(f"1 - {s['err_range']} / {s['budget']}", instant=True)],
                    desc="Budget remaining if the selected time range were the whole SLO period. "
                         "Empty means the SLO is violated for this window.",
                    thr=BUDGET_THR, decimals=1), 5, 5)
        for window in ("5m", "1h", "6h", "3d"):
            d.add(stat(f"Burn rate {window}", [prom(f"slo:burn_rate:ratio_rate{window}{{{sel}}}")], "suffix:x",
                       f"Error budget burn rate over the last {window}. Above 1x the budget will not last "
                       "the SLO period.", BURN_THR, "background", "area", 2), 3, 5)

        d.add(timeseries("Burn rate by window", [
            prom(f"slo:burn_rate:ratio_rate{w}{{{sel}}}", w) for w in ("5m", "30m", "1h", "6h")],
            "suffix:x", "Short windows react quickly, long windows show significance. Paging thresholds "
                        "are drawn at 6x and 14.4x; 1x is the sustainable rate.",
            thr=thresholds((None, "transparent"), (1, YELLOW), (6, ORANGE), (14.4, RED)), thr_style="dashed",
            decimals=2, soft_max=2), 12, 8)
        d.add(timeseries("Error budget burn-down (selected range)", [prom(s["burndown"], "budget left")],
                         "percentunit",
                         "Budget remaining since the start of the selected time range, as if that range "
                         "were the whole SLO period. Steps down are incidents; below 0% the SLO is blown.",
                         min_=None, max_=1, thr=thresholds((None, RED), (0, "transparent")), thr_style="area",
                         overrides=[color("budget left", GREEN)], legend="list", decimals=1), 12, 8)
        d.add(timeseries("SLI over time", [
            prom(f"1 - slo:sli_error:ratio_rate5m{{{sel}}}", "5m"),
            prom(f"1 - slo:sli_error:ratio_rate1h{{{sel}}}", "1h"),
            prom(f"slo:objective:ratio{{{sel}}}", "objective")],
            "percentunit", "The service level indicator over rolling windows against its objective.",
            min_=None, max_=1, decimals=2, overrides=[dashed("objective", RED), color("1h", BLUE)]), 12, 7)
        d.add(timeseries(s["bad_title"], s["bad"], "reqps",
                         "The events that are consuming this budget, and where they come from.",
                         stack=True, bars=True), 12, 7)
    return d


# ====================================================================== Logs

def logs_dashboard():
    sel = '{service=~"$service", level=~"$level"} |~ "(?i)$search"'
    d = Dashboard(
        "snip-logs", "Snip / Logs", "snip/20-logs.json",
        "Structured logs for the service and for the observability stack itself. Every application "
        "line carries a trace_id: expand a line and follow 'View trace'.",
        tags=["snip", "logs"],
        variables=[
            query_var("service", "Service", "label_values(service)", LOKI, all_value=".+"),
            query_var("level", "Level", "label_values(level)", LOKI, all_value=".+"),
            textbox_var("search", "Search (regex, case-insensitive)"),
        ])

    d.row("Volume")
    d.add(stat("Matching lines", [loki(f"sum(count_over_time({sel} [$__range]))", instant=True)], "short",
               "Log lines matching the filters over the selected time range.", thresholds((None, BLUE)),
               graph="none", no_value="0"), 4, 4)
    d.add(stat("Errors", [loki('sum(count_over_time({service=~"$service", level="error"}[$__range]))',
                               instant=True)], "short", "Error-level lines over the selected time range.",
               thresholds((None, GREEN), (1, RED)), "background", "none", no_value="0"), 4, 4)
    d.add(stat("Warnings", [loki('sum(count_over_time({service=~"$service", level="warn"}[$__range]))',
                                 instant=True)], "short", "Warn-level lines over the selected time range.",
               thresholds((None, GREEN), (1, YELLOW)), "background", "none", no_value="0"), 4, 4)
    d.add(stat("Error share", [loki(
        'sum(count_over_time({service=~"$service", level="error"}[$__range]))'
        ' / sum(count_over_time({service=~"$service"}[$__range]))', instant=True)], "percentunit",
        "Share of all lines that are errors.", thresholds((None, GREEN), (0.01, ORANGE), (0.05, RED)),
        graph="none", decimals=2, no_value="0%"), 4, 4)
    d.add(stat("Ingest rate", [loki('sum(bytes_rate({service=~"$service"}[$__auto]))')], "Bps",
               "Bytes of log data per second. Logging is not free: watch this after deploys.",
               thresholds((None, BLUE))), 4, 4)
    d.add(stat("Active streams", [loki(
        'count(count by (service, level, container) (count_over_time({service=~"$service"}[$__range])))',
        instant=True)], "short",
        "Distinct label combinations. Loki cost scales with streams, which is why trace_id is structured "
        "metadata and not a label.", thresholds((None, BLUE)), graph="none"), 4, 4)

    d.add(timeseries("Lines by level", [loki(f"sum by (level) (count_over_time({sel} [$__auto]))", "{{level}}")],
                     "short", "Log volume by severity for the current filters.", stack=True, bars=True,
                     legend="list", overrides=LEVEL_COLORS), 12, 7)
    d.add(timeseries("Lines by service", [
        loki(f"sum by (service) (count_over_time({sel} [$__auto]))", "{{service}}")],
        "short", "Who is talking. A component that suddenly gets loud is usually worth a look.",
        stack=True, bars=True, legend="list"), 12, 7)

    d.row("Metrics derived from application logs")
    d.add(timeseries("HTTP status codes (from access logs)", [
        loki('sum by (status) (count_over_time({service="snip"} | json | msg="http request" [$__auto]))',
             "{{status}}")],
        "short", "The same signal as the request metrics, rebuilt from logs. If the two disagree, either "
                 "logs are being dropped or a code path is not instrumented.",
        stack=True, bars=True, legend="list",
        overrides=[color("2..", GREEN, True), color("3..", BLUE, True), color("4..", YELLOW, True),
                   color("5..", RED, True)]), 8, 7)
    d.add(timeseries("p95 request duration by route (from access logs)", [
        loki('quantile_over_time(0.95, {service="snip"} | json | msg="http request" '
             "| unwrap duration_ms [$__auto]) by (route)", "{{route}}")],
        "ms", "Exact percentiles computed from every access log line, not interpolated from buckets.",
        legend="list"), 8, 7)
    d.add(bargauge("Top warning and error messages", [
        loki('topk(10, sum by (service, level, msg, error) (count_over_time('
             '{service=~"snip|loadgen", level=~"warn|error"} | json | __error__="" [$__range])))',
             "{{service}} {{level}}: {{msg}} {{error}}", instant=True)],
        "short", "What the application is complaining about most over the selected time range.",
        decimals=0, no_value="0", rows=True), 8, 7)

    d.row("Log lines")
    d.add(logs("Logs", sel, "Filtered by the variables at the top. Expand a line for parsed fields and "
                            "the trace link.", max_lines=500), 24, 14)
    d.add(logs("Slow requests (>200ms)", '{service="snip"} | json | msg="http request" | duration_ms > 200',
               "Access log lines for slow requests, each with a trace link."), 12, 9)
    d.add(logs("Lifecycle and chaos events",
               '{service=~"snip|loadgen"} |~ "chaos|server started|shutdown|load generation"',
               "Deploys, restarts and fault-injection windows, to line up against anomalies."), 12, 9)
    return d


# ==================================================================== Traces

def traces_dashboard():
    svc = 'service=~"$service"'
    d = Dashboard(
        "snip-traces", "Snip / Traces & Dependencies", "snip/30-traces.json",
        "Distributed tracing: the service map and per-operation RED metrics that Tempo derives from "
        "spans, plus direct entry points into slow and failed traces.",
        tags=["snip", "traces"],
        variables=[query_var("service", "Service", "label_values(traces_spanmetrics_calls_total, service)")])

    d.row("Tracing at a glance")
    d.add(stat("Spans per second", [prom(f"sum(rate(traces_spanmetrics_calls_total{{{svc}}}[<ri>]))")], "ops",
               "Spans observed by the Tempo metrics generator.", thresholds((None, BLUE)), decimals=1), 4, 4)
    d.add(stat("Span error rate", [prom(
        f'(sum(rate(traces_spanmetrics_calls_total{{{svc}, status_code="STATUS_CODE_ERROR"}}[<ri>])) or vector(0))'
        f" / sum(rate(traces_spanmetrics_calls_total{{{svc}}}[<ri>]))")], "percentunit",
        "Share of spans that ended with an error status.", ERR_THR, decimals=2), 4, 4)
    d.add(stat("p99 server span", [prom(quantile(
        0.99, "le", f'{svc}, span_kind="SPAN_KIND_SERVER"', "traces_spanmetrics_latency_bucket"))], "s",
        "99th percentile duration of server spans, measured from traces.", P99_THR, decimals=0), 4, 4)
    d.add(stat("Live traces in Tempo", [prom("sum(tempo_ingester_live_traces)")], "short",
               "Traces currently held in the ingester before being flushed to a block.",
               thresholds((None, BLUE))), 4, 4)
    d.add(stat("Spans received", [prom("sum(rate(tempo_distributor_spans_received_total[<ri>]))")], "ops",
               "Spans arriving at Tempo. Should track 'Spans per second'.", thresholds((None, BLUE)),
               decimals=1), 4, 4)
    d.add(stat("Spans discarded", [prom("sum(rate(tempo_discarded_spans_total[<ri>])) or vector(0)")], "ops",
               "Spans Tempo refused (rate limits, oversized traces). Anything above zero means traces "
               "are incomplete.", thresholds((None, GREEN), (0.001, RED)), "background", decimals=2), 4, 4)

    d.row("Service map and dependencies")
    d.add(nodegraph("Service map",
                    "Built from spans, not configuration: an edge exists because a request actually "
                    "crossed it. Node colour is the error share; click a node for its RED metrics."), 12, 11)
    d.add(timeseries("Requests per dependency edge", [
        prom("sum by (client, server) (rate(traces_service_graph_request_total[<ri>]))",
             "{{client}} -> {{server}}"),
        prom("sum by (client, server) (rate(traces_service_graph_request_failed_total[<ri>]))",
             "{{client}} -> {{server}} failed")],
        "reqps", "Call rate across each edge of the service map, with failures.",
        overrides=[color(".* failed", RED, True)]), 6, 11)
    d.add(timeseries("p95 latency per dependency edge", [
        prom("histogram_quantile(0.95, sum by (le, client, server) "
             "(rate(traces_service_graph_request_client_seconds_bucket[<ri>])))", "{{client}} -> {{server}}")],
        "s", "Latency as experienced by the caller on each edge."), 6, 11)

    d.row("RED per operation (span metrics)")
    d.add(timeseries("Rate by operation", [
        prom(f"sum by (span_name) (rate(traces_spanmetrics_calls_total{{{svc}}}[<ri>]))", "{{span_name}}")],
        "ops", "Calls per second for each span name.", stack=True), 8, 8)
    d.add(timeseries("Errors by operation", [
        prom(f'sum by (span_name) (rate(traces_spanmetrics_calls_total{{{svc}, status_code="STATUS_CODE_ERROR"}}'
             "[<ri>]))", "{{span_name}}")],
        "ops", "Failing spans per second for each span name. The deepest failing span is usually the cause.",
        stack=True, bars=True), 8, 8)
    d.add(timeseries("p95 duration by operation", [
        prom(quantile(0.95, "le, span_name", svc, "traces_spanmetrics_latency_bucket"), "{{span_name}}")],
        "s", "95th percentile span duration for each span name."), 8, 8)

    d.row("Find a trace")
    d.add(traces("Slowest traces", '{resource.service.name=~"$service" && duration>150ms}',
                 "Spans slower than 150ms in the selected time range."), 12, 9)
    d.add(traces("Traces with errors", '{resource.service.name=~"$service" && status=error}',
                 "Traces containing at least one failed span."), 12, 9)
    return d


# ================================================================ Go runtime

def runtime():
    j = 'job="$job"'
    d = Dashboard(
        "go-runtime", "Snip / Go Runtime & Resources", "snip/40-go-runtime.json",
        "Process-level saturation (the U and S of USE): CPU, memory, garbage collection, goroutines and "
        "file descriptors. Works for any Go process in the stack - pick it with the Job variable.",
        tags=["snip", "runtime"],
        variables=[query_var("job", "Job", "label_values(go_goroutines, job)", multi=False, default="snip")])

    d.row("Process")
    d.add(stat("Uptime", [prom(f"time() - max(process_start_time_seconds{{{j}}})", instant=True)], "dtdurations",
               "Time since the process started. A small number during an incident means it restarted.",
               thresholds((None, BLUE)), graph="none", decimals=1), 4, 4)
    d.add(stat("Go version", [prom(f"go_info{{{j}}}", "{{version}}", instant=True)], "none",
               "Go toolchain the binary was built with.", thresholds((None, BLUE)), graph="none", text="name"), 4, 4)
    d.add(stat("CPU cores used", [prom(f"sum(rate(process_cpu_seconds_total{{{j}}}[<ri>]))")], "none",
               "CPU time consumed per second of wall time. 1.0 is one full core.",
               thresholds((None, GREEN), (0.8, ORANGE), (1.5, RED)), decimals=3), 4, 4)
    d.add(stat("Resident memory", [prom(f"sum(process_resident_memory_bytes{{{j}}})")], "bytes",
               "Physical memory held by the process.", thresholds((None, GREEN), (5e8, ORANGE), (1e9, RED))), 4, 4)
    d.add(stat("Goroutines", [prom(f"sum(go_goroutines{{{j}}})")], "short",
               "Live goroutines. Should be flat under steady load; steady growth is a leak.",
               thresholds((None, GREEN), (1000, ORANGE), (5000, RED))), 4, 4)
    d.add(stat("File descriptors used", [prom(
        f"max(process_open_fds{{{j}}} / process_max_fds{{{j}}})")], "percentunit",
        "Open file descriptors against the limit. At 100% the process cannot accept connections.",
        thresholds((None, GREEN), (0.6, ORANGE), (0.8, RED)), decimals=2), 4, 4)

    d.row("CPU and memory")
    d.add(timeseries("CPU usage", [prom(f"sum(rate(process_cpu_seconds_total{{{j}}}[<ri>]))", "cores")],
                     "none", "CPU cores consumed.", decimals=3), 8, 8)
    d.add(timeseries("Memory", [
        prom(f"sum(process_resident_memory_bytes{{{j}}})", "resident (RSS)"),
        prom(f"sum(go_memstats_heap_inuse_bytes{{{j}}})", "heap in use"),
        prom(f"sum(go_memstats_heap_alloc_bytes{{{j}}})", "heap allocated"),
        prom(f"sum(go_memstats_heap_idle_bytes{{{j}}})", "heap idle"),
        prom(f"sum(go_memstats_stack_inuse_bytes{{{j}}})", "stack"),
        prom(f"sum(go_memstats_next_gc_bytes{{{j}}})", "next GC target")],
        "bytes", "RSS is what the OS charges the process; heap in use is what Go is actively using. "
                 "A widening gap is memory not yet returned to the OS.",
        overrides=[dashed("next GC target", GREY)]), 8, 8)
    d.add(timeseries("Allocation rate", [
        prom(f"sum(rate(go_memstats_alloc_bytes_total{{{j}}}[<ri>]))", "bytes allocated")],
        "Bps", "Heap bytes allocated per second. Allocation pressure drives GC frequency and CPU."), 8, 8)

    d.row("Garbage collection and concurrency")
    d.add(timeseries("GC pause duration", [
        prom(f"max by (quantile) (go_gc_duration_seconds{{{j}}})", "q{{quantile}}")],
        "s", "Stop-the-world pause quantiles. Pauses add directly to tail latency."), 8, 8)
    d.add(timeseries("GC cycles", [prom(f"sum(rate(go_gc_duration_seconds_count{{{j}}}[<ri>]))", "cycles/s")],
                     "ops", "Garbage collections per second."), 8, 8)
    d.add(timeseries("Goroutines and OS threads", [
        prom(f"sum(go_goroutines{{{j}}})", "goroutines"), prom(f"sum(go_threads{{{j}}})", "threads")],
        "short", "Goroutines scale with in-flight work. Threads growing means goroutines are blocking "
                 "in system calls."), 8, 8)
    d.add(timeseries("Heap objects", [prom(f"sum(go_memstats_heap_objects{{{j}}})", "objects")],
                     "short", "Live objects on the heap. The GC's work is proportional to this."), 8, 7)
    d.add(timeseries("File descriptors", [
        prom(f"sum(process_open_fds{{{j}}})", "open"), prom(f"sum(process_max_fds{{{j}}})", "limit")],
        "short", "Open descriptors against the limit.", log=True, min_=None,
        overrides=[dashed("limit", RED)]), 8, 7)
    d.add(timeseries("Object allocation and free rate", [
        prom(f"sum(rate(go_memstats_mallocs_total{{{j}}}[<ri>]))", "mallocs"),
        prom(f"sum(rate(go_memstats_frees_total{{{j}}}[<ri>]))", "frees")],
        "ops", "Objects allocated and freed per second. Mallocs persistently above frees means the "
               "heap is growing."), 8, 7)
    return d


# ============================================================= Business KPIs

def business():
    d = Dashboard(
        "snip-business", "Snip / Business KPIs", "snip/50-business-kpis.json",
        "What the service is for: links created and redirects served. Technical health only matters "
        "because of these numbers. High-cardinality breakdowns (per link, per host) come from logs so "
        "that metric cardinality stays bounded.",
        tags=["snip", "business"], time_from="now-1h")

    d.row("Outcomes over the selected time range")
    d.add(stat("Links created", [prom("sum(increase(snip_links_created_total{<APP>}[$__range]))", instant=True)],
               "short", "New short links created.", thresholds((None, BLUE)), graph="none", decimals=0), 4, 4)
    d.add(stat("Links stored", [prom("max(snip_links_stored{<APP>})")], "short",
               "Links currently held by the service.", thresholds((None, BLUE)), decimals=0), 4, 4)
    d.add(stat("Redirects served", [prom(
        'sum(increase(snip_redirects_total{<APP>, result="hit"}[$__range]))', instant=True)], "short",
        "Successful redirects: the value the product delivers.", thresholds((None, GREEN)), graph="none",
        decimals=0), 4, 4)
    d.add(stat("Redirect success", [prom(
        'sum(increase(snip_redirects_total{<APP>, result="hit"}[$__range]))'
        " / sum(increase(snip_redirects_total{<APP>}[$__range]))", instant=True)], "percentunit",
        "Share of redirect attempts that found their link. Misses are dead or mistyped links; errors "
        "are our fault.", thresholds((None, RED), (0.9, ORANGE), (0.95, GREEN)), graph="none", decimals=2), 4, 4)
    d.add(stat("Redirects per new link", [prom(
        'sum(increase(snip_redirects_total{<APP>, result="hit"}[$__range]))'
        " / sum(increase(snip_links_created_total{<APP>}[$__range]))", instant=True)], "none",
        "Engagement: how often a link is used relative to how many are being created.",
        thresholds((None, BLUE)), graph="none", decimals=1), 4, 4)
    d.add(stat("Rejected creations", [prom(
        "sum(increase(snip_url_validation_failures_total{<APP>}[$__range])) or vector(0)", instant=True)],
        "short", "Link creations rejected by validation. A jump after a client release usually means "
                 "the client broke.", thresholds((None, GREEN), (50, YELLOW)), graph="none", decimals=0), 4, 4)

    d.row("Trends")
    d.add(timeseries("Redirects by result", [
        prom("sum by (result) (rate(snip_redirects_total{<APP>}[<ri>]))", "{{result}}")],
        "ops", "Redirect lookups per second. `miss` is an unknown code, `error` is a store failure.",
        stack=True, overrides=[color("hit", GREEN), color("miss", YELLOW), color("error", RED)]), 12, 8)
    d.add(timeseries("Links created per minute", [
        prom("sum(rate(snip_links_created_total{<APP>}[<ri>])) * 60", "links/min")],
        "short", "Creation rate. It falls over time as popular URLs are already shortened (creation is "
                 "idempotent).", overrides=[color("links/min", BLUE)]), 12, 8)
    d.add(timeseries("Cache effectiveness", [
        prom("sum by (result) (rate(snip_cache_requests_total{<APP>}[<ri>]))", "{{result}}")],
        "ops", "Redirect cache lookups. Hits are served without touching the store.", stack=True,
        overrides=[color("hit", GREEN), color("miss", ORANGE)]), 8, 7)
    d.add(timeseries("Rejected creations by reason", [
        prom("sum by (reason) (rate(snip_url_validation_failures_total{<APP>}[<ri>]))", "{{reason}}")],
        "ops", "Why link creations are being rejected.", stack=True, bars=True), 8, 7)
    d.add(timeseries("Response bytes by route", [
        prom("sum by (route) (rate(http_response_size_bytes_total{<APP>}[<ri>]))", "{{route}}")],
        "Bps", "Egress per route.", stack=True), 8, 7)

    d.row("High-cardinality breakdowns (from logs)")
    d.add(bargauge("Most followed links", [loki(
        'topk(10, sum by (path) (count_over_time({service="snip"} | json | msg="http request" '
        '| route="/r/{code}" | status="302" [$__range])))', "{{path}}", instant=True)],
        "short", "Top links by redirects over the selected time range. The short code is unbounded, so "
                 "it is a log field rather than a metric label.", decimals=0, no_value="0", rows=True), 12, 9)
    d.add(bargauge("Most shortened destinations", [loki(
        'topk(10, sum by (target_host) (count_over_time({service="snip"} | json | msg="link created" '
        "[$__range])))", "{{target_host}}", instant=True)],
        "short", "Which sites people are creating links to.", decimals=0, colour_mode="continuous-GrYlRd",
        no_value="0", rows=True), 12, 9)
    return d


# ======================================================= Observability stack

def stack():
    d = Dashboard(
        "obs-stack", "Platform / Observability Stack Health", "platform/90-observability-stack.json",
        "Monitoring for the monitoring. If Prometheus, Loki, Tempo or Alloy are unhealthy, every other "
        "dashboard is lying by omission - check here before trusting an empty graph.",
        tags=["platform", "meta"])

    d.row("Can I trust what I am looking at?")
    d.add(state_timeline("Scrape target health", [prom("max by (job) (up)", "{{job}}")],
                         value_map({"1": ("up", GREEN), "0": ("down", RED)}),
                         "One row per scrape job. Red means Prometheus could not scrape it, so its "
                         "metrics are missing for that period."), 24, 7)
    d.add(stat("Targets up", [prom("count(up == 1)")], "short", "Scrape targets currently healthy.",
               thresholds((None, RED), (8, GREEN)), "background", "none", decimals=0), 4, 4)
    d.add(stat("Targets down", [prom("count(up == 0) or vector(0)")], "short",
               "Scrape targets currently failing.", thresholds((None, GREEN), (1, RED)), "background", "none",
               decimals=0), 4, 4)
    d.add(stat("Active series", [prom("sum(prometheus_tsdb_head_series)")], "short",
               "Series in the Prometheus head block. This is the cardinality bill.",
               thresholds((None, GREEN), (200000, ORANGE), (1000000, RED))), 4, 4)
    d.add(stat("Log lines ingested", [prom("sum(rate(loki_distributor_lines_received_total[<ri>]))")], "cps",
               "Log lines per second accepted by Loki.", thresholds((None, BLUE)), decimals=1), 4, 4)
    d.add(stat("Spans ingested", [prom("sum(rate(tempo_distributor_spans_received_total[<ri>]))")], "cps",
               "Spans per second accepted by Tempo.", thresholds((None, BLUE)), decimals=1), 4, 4)
    d.add(stat("Telemetry dropped", [prom(
        "(sum(rate(loki_write_dropped_entries_total[<ri>])) or vector(0))"
        " + (sum(rate(otelcol_exporter_send_failed_spans_total[<ri>])) or vector(0))"
        " + (sum(rate(tempo_discarded_spans_total[<ri>])) or vector(0))")], "cps",
        "Log entries and spans lost anywhere in the pipeline. Must be zero.",
        thresholds((None, GREEN), (0.001, RED)), "background", decimals=2), 4, 4)

    d.row("Prometheus: metrics")
    d.add(timeseries("Samples ingested", [
        prom("sum(rate(prometheus_tsdb_head_samples_appended_total[<ri>]))", "samples/s")],
        "cps", "Samples appended to the TSDB per second."), 8, 7)
    d.add(timeseries("Scrape duration by job", [prom("max by (job) (scrape_duration_seconds)", "{{job}}")],
                     "s", "How long each scrape takes. Approaching the scrape timeout (4s) means dropped "
                          "scrapes are next."), 8, 7)
    d.add(timeseries("Rule evaluation duration", [
        prom("max by (rule_group) (prometheus_rule_group_last_duration_seconds)", "{{rule_group}}")],
        "s", "Time to evaluate each rule group. SLO recording rules are only as fresh as this allows.",
        legend="list"), 8, 7)

    d.row("Loki: logs")
    d.add(timeseries("Ingestion", [
        prom("sum(rate(loki_distributor_bytes_received_total[<ri>]))", "bytes/s")],
        "Bps", "Log bytes per second accepted by the distributor."), 8, 7)
    d.add(timeseries("Request latency p99 by route", [
        prom(quantile(0.99, "le, route", 'route=~"loki_api_v1_push|loki_api_v1_query_range|loki_api_v1_query"',
                      "loki_request_duration_seconds_bucket"), "{{route}}")],
        "s", "Push latency is the write path; query_range is what dashboards feel."), 8, 7)
    d.add(timeseries("Streams in memory", [prom("sum(loki_ingester_memory_streams)", "streams")],
                     "short", "Active log streams. Grows with label cardinality."), 8, 7)

    d.row("Tempo: traces")
    d.add(timeseries("Spans received", [
        prom("sum(rate(tempo_distributor_spans_received_total[<ri>]))", "received"),
        prom("sum(rate(tempo_discarded_spans_total[<ri>])) or vector(0)", "discarded")],
        "cps", "Spans accepted and refused by Tempo.", overrides=[color("discarded", RED)]), 8, 7)
    d.add(timeseries("Live traces", [prom("sum(tempo_ingester_live_traces)", "traces")],
                     "short", "Traces held in memory before being cut into a block."), 8, 7)
    d.add(timeseries("Metrics generator series", [
        prom("sum(tempo_metrics_generator_registry_active_series)", "active series")],
        "short", "Series produced from spans (span metrics and service graph). Cardinality here comes "
                 "from span names: keep them templated."), 8, 7)

    d.row("Alloy: collection pipeline")
    d.add(timeseries("Log entries forwarded to Loki", [
        prom("sum(rate(loki_write_sent_entries_total[<ri>]))", "sent"),
        prom("sum(rate(loki_write_dropped_entries_total[<ri>])) or vector(0)", "dropped")],
        "cps", "Log entries shipped by Alloy. Any dropped entries are lost for good.",
        overrides=[color("dropped", RED)]), 8, 7)
    d.add(timeseries("Spans through the pipeline", [
        prom("sum(rate(otelcol_receiver_accepted_spans_total[<ri>]))", "accepted"),
        prom("sum(rate(otelcol_exporter_sent_spans_total[<ri>]))", "exported"),
        prom("sum(rate(otelcol_exporter_send_failed_spans_total[<ri>])) or vector(0)", "failed")],
        "cps", "Spans received over OTLP and exported to Tempo. Accepted and exported should overlap.",
        overrides=[color("failed", RED)]), 8, 7)
    d.add(timeseries("Component health", [
        prom("sum by (health_type) (alloy_component_controller_running_components)", "{{health_type}}")],
        "short", "Alloy pipeline components by health state. Anything other than healthy needs attention.",
        stack=True, overrides=[color("healthy", GREEN), color("unhealthy", RED)]), 8, 7)

    d.row("Footprint: what observability costs")
    d.add(timeseries("Memory by component", [
        prom("sum by (job) (process_resident_memory_bytes)", "{{job}}")],
        "bytes", "Resident memory of every process in the stack, workload included.", stack=True), 8, 8)
    d.add(timeseries("CPU by component", [
        prom("sum by (job) (rate(process_cpu_seconds_total[<ri>]))", "{{job}}")],
        "none", "CPU cores used by every process in the stack.", stack=True, decimals=3), 8, 8)
    d.add(timeseries("Grafana requests by status", [
        prom("sum by (status_code) (rate(grafana_http_request_duration_seconds_count[<ri>]))",
             "{{status_code}}")],
        "reqps", "Requests served by Grafana itself, including datasource proxy calls.", stack=True,
        overrides=[color("2..", GREEN, True), color("3..", BLUE, True), color("4..", YELLOW, True),
                   color("5..", RED, True)]), 8, 8)
    return d


DASHBOARDS = [command_center, slo, logs_dashboard, traces_dashboard, runtime, business, stack]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="verify committed dashboards are up to date")
    args = ap.parse_args()

    built = [f() for f in DASHBOARDS]
    uids = [d.uid for d in built]
    assert len(uids) == len(set(uids)), "duplicate dashboard uids"

    stale = []
    for d in built:
        path = OUT / d.path
        model = d.build()
        if args.check:
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                current = None
            if current != model:
                stale.append(d.path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(model, indent=2) + "\n")
        panels = sum(1 for p in model["panels"] if p["type"] != "row")
        print(f"wrote {d.path:38} {panels:3} panels")

    expected = {(OUT / d.path).resolve() for d in built}
    orphans = [str(p.relative_to(OUT)) for p in OUT.rglob("*.json") if p.resolve() not in expected]
    if args.check:
        if stale or orphans:
            for s in stale:
                print(f"STALE   {s}: run `python dashboards/generate.py` and commit the result")
            for o in orphans:
                print(f"ORPHAN  {o}: not produced by the generator")
            return 1
        print(f"{len(built)} dashboards are up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
