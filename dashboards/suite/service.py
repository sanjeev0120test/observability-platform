"""Service dashboards: everything about snip, the workload being observed.

Ordered the way an on-call engineer works an incident: symptoms first
(Command Center), then narrowing down (Endpoints, Errors, Dependencies),
then evidence (Traces, Logs, Profiles), then context (Runtime, Business,
Client behaviour).
"""
from __future__ import annotations

from lib import (ALLOC_PROFILE, BLUE, CODE_COLORS, CPU_PROFILE, GOROUTINE_PROFILE, GREEN, GREY, INUSE_PROFILE,
                 LEVEL_COLORS, LOKI, ORANGE, PURPLE, RED, STATUS_COLORS, YELLOW, Dashboard, bargauge, color,
                 custom_var, dashed, flamegraph, heatmap, logs, loki, nodegraph, piechart, prom, query_var,
                 stat, table, text, textbox_var, thresholds, timeseries, traces, value_map)
from suite.common import (AVAIL_ERR_RANGE, BUCKETS, BUDGET_USED_THR, ERR, ERR_THR, INFO, P99_THR, REQ, ROUTE,
                          ZERO_GOOD, budget_used, quantile, routed)

STORE = "db_client_operation_duration_seconds"
SERVER_SPANS = '{resource.service.name="snip" && kind=server'


# ============================================================ Command Center

def command_center():
    d = Dashboard(
        "snip-overview", "Snip / Command Center", "service/00-command-center.json",
        "The first screen to open during an incident: user-facing symptoms (RED), what they cost in "
        "error budget, the health of dependencies, and one-click pivots into logs and traces.",
        "service", tags=["snip", "red"], variables=[ROUTE])

    d.row("Is it healthy right now?")
    d.add(stat("Availability", [prom(f"1 - {AVAIL_ERR_RANGE}", instant=True)], "percentunit",
               "Share of requests that did not fail with a 5xx over the selected time range. SLO: 99.9%.",
               thresholds((None, RED), (0.995, ORANGE), (0.999, GREEN)), "background", "none", 3,
               link=("SLO detail", "/d/slo-detail?var-slo_service=snip&var-slo_name=availability")), 3, 4)
    d.add(stat("Budget spent",
               [prom(budget_used('service="snip", slo="availability"'), instant=True)], "percentunit",
               "Share of the 30-day availability error budget consumed during the selected time range.",
               BUDGET_USED_THR, "background", "none", 2), 3, 4)
    d.add(stat("Throughput", [prom(REQ)], "reqps", "Requests per second across the selected routes.",
               INFO, decimals=1), 3, 4)
    d.add(stat("Error rate", [prom(f"{ERR} / {REQ}")], "percentunit",
               "Share of requests failing with a 5xx right now. The SLO allows 0.1%.", ERR_THR, decimals=2,
               link=("Errors", "/d/snip-errors")), 3, 4)
    d.add(stat("p99 latency", [prom(quantile(0.99))], "s",
               "99th percentile server-side latency. The latency SLO threshold is 250ms.", P99_THR, decimals=0), 3, 4)
    d.add(stat("Apdex (T=100ms)", [prom(
        '(sum(rate(<H>_bucket{<R>, le="0.1"}[<ri>])) + sum(rate(<H>_bucket{<R>, le="0.5"}[<ri>]))) / 2'
        " / sum(rate(<H>_count{<R>}[<ri>]))")], "none",
        "User satisfaction score: satisfied under 100ms, tolerating under 500ms. 1.0 is perfect.",
        thresholds((None, RED), (0.85, ORANGE), (0.94, GREEN)), decimals=3), 3, 4)
    d.add(stat("Alerts firing", [prom(
        'count(ALERTS{alertstate="firing", severity=~"page|ticket"}) or vector(0)', instant=True)], "none",
        "Paging and ticket alerts currently firing, for the service and the platform.",
        thresholds((None, GREEN), (1, RED)), "background", "none",
        link=("Alerts & on-call", "/d/alerts-oncall")), 3, 4)
    d.add(stat("Chaos experiment", [prom("max(snip_chaos_active{<APP>})", instant=True)], "none",
               "Whether faults are being injected on purpose. Check this before declaring an incident.",
               colour="background", graph="none",
               mappings=value_map({"0": ("Off", GREEN), "1": ("ACTIVE", PURPLE)})), 3, 4)

    d.row("RED: Rate, Errors, Duration")
    d.add(timeseries("Requests by status class", [
        prom(f'sum(rate(<H>_count{{<R>, http_response_status_code=~"{c}.."}}[<ri>]))', f"{c}xx") for c in "2345"],
        "reqps", "Traffic split by outcome. 4xx are the client's fault and do not burn error budget; 5xx do.",
        stack=True, overrides=STATUS_COLORS), 8, 8)
    d.add(timeseries("Error ratio (5xx)", [
        prom(f"{ERR} / {REQ}", "all routes"),
        prom(routed('sum by (http_route) (rate(<H>_count{<R>, http_response_status_code=~"5.."}[<ri>]))'
                    " / sum by (http_route) (rate(<H>_count{<R>}[<ri>]))"), "{{http_route}}")],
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
        prom(routed("sum by (http_route) (rate(<H>_count{<R>}[<ri>]))"), "{{http_route}}")],
        "reqps", "Which endpoints carry the traffic.", stack=True), 6, 8)
    d.add(timeseries("Saturation: in-flight requests", [
        prom("sum(http_server_active_requests{<APP>})", "in flight"),
        prom("sum(max_over_time(http_server_active_requests{<APP>}[1m]))", "1m peak")],
        "none", "Concurrent requests being served. A climbing line with flat throughput means the service "
                "is queueing: latency will follow.", overrides=[color("1m peak", ORANGE)]), 6, 8)

    d.row("Per-route breakdown")
    by_route = "sum by (http_route) (rate(<H>_count{<R>}[5m]))"
    d.add(table("Route health (last 5 minutes)", [
        prom(routed(by_route), instant=True, fmt="table"),
        prom(routed(f'(sum by (http_route) (rate(<H>_count{{<R>, http_response_status_code=~"5.."}}[5m]))'
                    f" or {by_route} * 0) / {by_route}"), instant=True, fmt="table"),
        prom(routed(f'(sum by (http_route) (rate(<H>_count{{<R>, http_response_status_code=~"4.."}}[5m]))'
                    f" or {by_route} * 0) / {by_route}"), instant=True, fmt="table"),
        prom(routed(quantile(0.5, "http_route, le", window="5m")), instant=True, fmt="table"),
        prom(routed(quantile(0.95, "http_route, le", window="5m")), instant=True, fmt="table"),
        prom(routed(quantile(0.99, "http_route, le", window="5m")), instant=True, fmt="table")],
        [("http_route", "Route", {"width": 220, "link": (
            "Open endpoint drilldown", "/d/snip-endpoints?var-endpoint=${__value.raw:percentencode}")}),
         ("Value #A", "Rate", {"unit": "reqps", "decimals": 2, "cell": "gauge"}),
         ("Value #B", "5xx", {"unit": "percentunit", "decimals": 2, "cell": "bg", "thr": ERR_THR}),
         ("Value #C", "4xx", {"unit": "percentunit", "decimals": 1, "cell": "text",
                              "thr": thresholds((None, GREEN), (0.1, YELLOW), (0.5, ORANGE))}),
         ("Value #D", "p50", {"unit": "s", "decimals": 1}),
         ("Value #E", "p95", {"unit": "s", "decimals": 1}),
         ("Value #F", "p99", {"unit": "s", "decimals": 0, "cell": "bg", "thr": P99_THR})],
        "One row per route, so a single bad endpoint cannot hide inside a healthy aggregate. Click a route "
        "to drill down.", sort="Rate"), 16, 7)
    d.add(bargauge("Responses by status code", [
        prom("sum by (http_response_status_code) (increase(<H>_count{<R>}[$__range]))",
             "{{http_response_status_code}}", instant=True)],
        "short", "Response count per status code over the selected time range.", decimals=0,
        colour_mode="palette-classic", overrides=CODE_COLORS), 8, 7)

    d.row("Dependencies and the client's point of view")
    d.add(timeseries("Store latency by operation", [
        prom(quantile(0.5, "le, db_operation_name", "<APP>", f"{STORE}_bucket"), "p50 {{db_operation_name}}"),
        prom(quantile(0.99, "le, db_operation_name", "<APP>", f"{STORE}_bucket"), "p99 {{db_operation_name}}")],
        "s", "Latency of the backing store. If this moves and the service's latency moves with it, the "
             "service is a victim rather than the cause."), 6, 7)
    d.add(timeseries("Store operations by result", [
        prom(f"sum by (db_operation_name, snip_store_result) (rate({STORE}_count{{<APP>}}[<ri>]))",
             "{{db_operation_name}} {{snip_store_result}}")],
        "ops", "Store calls split by outcome. `error` is what turns into 5xx responses.", stack=True,
        overrides=[color(".* error", RED, True), color(".* not_found", YELLOW, True)]), 6, 7)
    d.add(timeseries("Cache hit ratio", [
        prom('sum(rate(snip_cache_requests_total{<APP>, snip_cache_result="hit"}[<ri>]))'
             " / sum(rate(snip_cache_requests_total{<APP>}[<ri>]))", "hit ratio")],
        "percentunit", "Share of redirects served without touching the store. A drop pushes load and "
                       "latency onto the store.", max_=1, overrides=[color("hit ratio", BLUE)]), 6, 7)
    d.add(timeseries("Availability: server vs client view", [
        prom(f"1 - {ERR} / {REQ}", "server-side (SLI)"),
        prom('1 - (sum(rate(loadgen_requests_total{job="loadgen", '
             'loadgen_outcome=~"server_error|unexpected_status|network_error|timeout|shed"}[<ri>])) or vector(0))'
             ' / sum(rate(loadgen_requests_total{job="loadgen"}[<ri>]))', "client-side (synthetic)")],
        "percentunit", "The server only knows about requests that reached it. The synthetic client also "
                       "sees unexpected statuses, timeouts and connection failures. When the two disagree, "
                       "suspect the network or a response the scenario did not expect.",
        min_=None, max_=1, decimals=2,
        overrides=[color("server-side (SLI)", GREEN), color("client-side (synthetic)", BLUE)]), 6, 7)

    d.row("Pivot: logs and traces for the same time range")
    d.add(timeseries("Log volume by level", [
        loki('sum by (detected_level) (count_over_time({service_name="snip"}[$__auto]))', "{{detected_level}}")],
        "short", "Application log records by level. Spikes of red line up with error-ratio spikes above.",
        stack=True, bars=True, legend="list", overrides=LEVEL_COLORS), 8, 8)
    d.add(logs("Error logs (expand a line, then 'View trace')",
               '{service_name=~"snip|loadgen"} | detected_level="error"',
               "Every error record carries the trace_id of the request that produced it."), 16, 8)
    d.add(traces("Slowest requests", SERVER_SPANS + " && duration>150ms}",
                 "Server spans slower than 150ms. Click a trace ID to see where the time went."), 12, 8)
    d.add(traces("Failed requests", '{resource.service.name="snip" && status=error}',
                 "Traces containing an error span."), 12, 8)
    return d


# ======================================================= Endpoint drilldown

def endpoints():
    sel = 'job="snip", http_route="$endpoint"'
    count = f"<H>_count{{{sel}}}"
    d = Dashboard(
        "snip-endpoints", "Snip / Endpoint Drilldown", "service/05-endpoint-drilldown.json",
        "Everything about one route: its traffic, errors, latency shape, payload sizes, and the logs "
        "and traces that belong to it. Reached by clicking a route on the Command Center.",
        "service", tags=["snip", "red"],
        variables=[query_var("endpoint", "Endpoint",
                             'label_values(http_server_request_duration_seconds_count{job="snip"}, http_route)',
                             multi=False, default="/r/{code}")])

    d.row("$endpoint")
    d.add(stat("Throughput", [prom(f"sum(rate({count}[<ri>]))")], "reqps",
               "Requests per second to this endpoint.", INFO, decimals=1), 4, 4)
    d.add(stat("Share of all traffic", [prom(f"sum(rate({count}[<ri>])) / sum(rate(<H>_count{{<APP>}}[<ri>]))")],
               "percentunit", "How much of the service's traffic this endpoint carries.", INFO, decimals=1), 4, 4)
    d.add(stat("5xx ratio", [prom(
        f'(sum(rate(<H>_count{{{sel}, http_response_status_code=~"5.."}}[<ri>])) or vector(0))'
        f" / sum(rate({count}[<ri>]))")], "percentunit",
        "Share of this endpoint's requests failing with a server error.", ERR_THR, decimals=2), 4, 4)
    d.add(stat("4xx ratio", [prom(
        f'(sum(rate(<H>_count{{{sel}, http_response_status_code=~"4.."}}[<ri>])) or vector(0))'
        f" / sum(rate({count}[<ri>]))")], "percentunit",
        "Share of this endpoint's requests rejected as client errors.",
        thresholds((None, GREEN), (0.1, YELLOW), (0.5, ORANGE)), decimals=1), 4, 4)
    d.add(stat("p50 latency", [prom(quantile(0.5, selector=sel))], "s", "Median server-side latency.",
               thresholds((None, GREEN), (0.1, ORANGE), (0.25, RED)), decimals=1), 4, 4)
    d.add(stat("p99 latency", [prom(quantile(0.99, selector=sel))], "s",
               "99th percentile server-side latency. The latency SLO threshold is 250ms.", P99_THR, decimals=0), 4, 4)

    d.row("Traffic and errors")
    d.add(timeseries("Requests by status code", [
        prom(f"sum by (http_response_status_code) (rate({count}[<ri>]))", "{{http_response_status_code}}")],
        "reqps", "Every status code this endpoint returns.", stack=True, overrides=CODE_COLORS), 8, 8)
    d.add(timeseries("Latency percentiles", [
        prom(quantile(0.5, selector=sel), "p50"), prom(quantile(0.9, selector=sel), "p90"),
        prom(quantile(0.99, selector=sel), "p99", exemplar=True)],
        "s", "Latency for this endpoint only. Exemplar dots open the trace behind a data point.",
        thr=thresholds((None, "transparent"), (0.25, RED)), thr_style="dashed",
        overrides=[color("p50", GREEN), color("p90", YELLOW), color("p99", ORANGE)]), 8, 8)
    d.add(heatmap("Latency distribution", [
        prom(f"sum by (le) (rate(<H>_bucket{{{sel}}}[<ri>]))", "{{le}}", fmt="heatmap")],
        "The shape of this endpoint's latency. Two bands mean two code paths (for redirects: cache hit "
        "and cache miss)."), 8, 8)

    d.add(timeseries("Latency by status code (p95)", [
        prom(quantile(0.95, "le, http_response_status_code", sel), "{{http_response_status_code}}")],
        "s", "Failures are often much faster or much slower than successes; either is a clue.",
        overrides=CODE_COLORS), 8, 7)
    d.add(timeseries("Response size (p50 / p95)", [
        prom(f"histogram_quantile(0.5, sum by (le) (rate(http_server_response_body_size_bytes_bucket{{{sel}}}"
             "[<ri>])))", "p50"),
        prom(f"histogram_quantile(0.95, sum by (le) (rate(http_server_response_body_size_bytes_bucket{{{sel}}}"
             "[<ri>])))", "p95")],
        "bytes", "Response body size, estimated from coarse histogram buckets."), 8, 7)
    d.add(timeseries("Share of the latency budget", [
        prom(f'1 - sum(rate(<H>_bucket{{{sel}, le="0.25"}}[<ri>])) / sum(rate({count}[<ri>]))', "slower than 250ms")],
        "percentunit", "Fraction of this endpoint's requests slower than the 250ms SLO threshold. The "
                       "latency SLO allows 1% across the whole service.",
        thr=thresholds((None, "transparent"), (0.01, RED)), thr_style="dashed", decimals=2, soft_max=0.02,
        overrides=[color("slower than 250ms", ORANGE)]), 8, 7)

    d.row("Evidence for this endpoint")
    d.add(logs("Access log", '{service_name="snip"} | http_route="$endpoint"',
               "One record per request to this endpoint, with status, duration and a trace link."), 12, 10)
    d.add(traces("Slowest traces", SERVER_SPANS + ' && span.http.route="$endpoint" && duration>50ms}',
                 "Server spans for this endpoint slower than 50ms."), 12, 10)
    d.add(traces("Failed traces", SERVER_SPANS + ' && span.http.route="$endpoint" && status=error}',
                 "Server spans for this endpoint that ended in error."), 12, 8)
    d.add(table("All endpoints, for comparison", [
        prom(routed("sum by (http_route) (rate(<H>_count{<APP>}[5m]))"), instant=True, fmt="table"),
        prom(routed(quantile(0.99, "http_route, le", "<APP>", window="5m")), instant=True, fmt="table")],
        [("http_route", "Route", {"link": ("Switch to this endpoint",
                                           "/d/snip-endpoints?var-endpoint=${__value.raw:percentencode}")}),
         ("Value #A", "Rate", {"unit": "reqps", "decimals": 2, "cell": "gauge"}),
         ("Value #B", "p99", {"unit": "s", "decimals": 0, "cell": "bg", "thr": P99_THR})],
        "Is this endpoint unusual, or is everything slow? Click a route to switch.", sort="Rate"), 12, 8)
    return d


# ==================================================================== Errors

def errors():
    d = Dashboard(
        "snip-errors", "Snip / Errors", "service/10-errors.json",
        "Every way a request can fail, classified: server errors that burn budget, client errors that do "
        "not, the store failures behind them, and panics. Starts from counts and ends at the log line "
        "and trace of an individual failure.",
        "service", tags=["snip", "errors"], variables=[ROUTE])

    code = "http_response_status_code"
    d.row("How much is failing, and whose fault is it?")
    d.add(stat("Server errors (5xx)", [prom(f"{ERR}")], "reqps",
               "Requests per second failing because of us. These burn the availability error budget.",
               thresholds((None, GREEN), (0.01, ORANGE), (0.5, RED)), decimals=2), 4, 4)
    d.add(stat("Client errors (4xx)", [prom(
        f'sum(rate(<H>_count{{<R>, {code}=~"4.."}}[<ri>])) or vector(0)')], "reqps",
        "Requests per second rejected because of the caller: unknown links, invalid URLs, unknown routes.",
        thresholds((None, GREEN), (5, YELLOW)), decimals=2), 4, 4)
    d.add(stat("5xx ratio", [prom(f"{ERR} / {REQ}")], "percentunit",
               "Share of requests failing with a server error. The SLO allows 0.1%.", ERR_THR, decimals=2), 4, 4)
    d.add(stat("Store error ratio", [prom(
        f'(sum(rate({STORE}_count{{<APP>, snip_store_result="error"}}[<ri>])) or vector(0))'
        f" / sum(rate({STORE}_count{{<APP>}}[<ri>]))")], "percentunit",
        "Share of store operations failing. Almost every 5xx this service returns starts here.",
        ERR_THR, decimals=2), 4, 4)
    d.add(stat("Handler panics", [prom("sum(increase(snip_http_panics_total{<APP>}[$__range]))", instant=True)],
               "short", "Panics recovered by the HTTP middleware over the selected range. Any is a bug.",
               ZERO_GOOD, "background", "none", decimals=0), 4, 4)
    d.add(stat("Failed requests (range)", [prom(
        f'sum(increase(<H>_count{{<R>, {code}=~"5.."}}[$__range])) or vector(0)', instant=True)], "short",
        "Total requests answered with a 5xx over the selected time range.",
        thresholds((None, GREEN), (1, ORANGE), (100, RED)), graph="none", decimals=0), 4, 4)

    d.row("Server errors")
    d.add(timeseries("5xx by route and status", [prom(routed(
        f'sum by (http_route, {code}) (rate(<H>_count{{<R>, {code}=~"5.."}}[<ri>]))'),
        "{{http_route}} {{" + code + "}}")],
        "reqps", "Which endpoint is failing, and how. 503 is the store being unavailable, 507 is the "
                 "store being full, 500 is a panic.", stack=True, bars=True), 8, 8)
    d.add(timeseries("Store failures by operation and type", [
        prom(f'sum by (db_operation_name, error_type) (rate({STORE}_count{{<APP>, snip_store_result="error"}}'
             "[<ri>]))", "{{db_operation_name}} {{error_type}}")],
        "ops", "Failed store calls by `error.type`. Compare the shape with the 5xx chart: if they match, "
               "the store is the cause.", stack=True, bars=True), 8, 8)
    d.add(timeseries("Span errors by operation", [
        prom('sum by (span_name) (rate(traces_spanmetrics_calls_total{service="snip", '
             'status_code="STATUS_CODE_ERROR"}[<ri>]))', "{{span_name}}")],
        "ops", "Spans that ended in error, from traces. The deepest failing span is usually the cause.",
        stack=True, bars=True), 8, 8)

    d.row("Client errors")
    d.add(timeseries("4xx by route and status", [prom(routed(
        f'sum by (http_route, {code}) (rate(<H>_count{{<R>, {code}=~"4.."}}[<ri>]))'),
        "{{http_route}} {{" + code + "}}")],
        "reqps", "Client mistakes by endpoint. A jump after a client release usually means the client "
                 "broke, not the service.", stack=True, bars=True), 8, 8)
    d.add(timeseries("Rejected link creations by reason", [
        prom("sum by (snip_validation_reason) (rate(snip_url_validation_failures_total{<APP>}[<ri>]))",
             "{{snip_validation_reason}}")],
        "ops", "Why link creation requests are rejected by validation.", stack=True, bars=True), 8, 8)
    d.add(timeseries("Redirect lookups by result", [
        prom("sum by (snip_redirect_result) (rate(snip_redirects_total{<APP>}[<ri>]))", "{{snip_redirect_result}}")],
        "ops", "`miss` is an unknown short code (404), `error` is a store failure (5xx).", stack=True,
        overrides=[color("hit", GREEN), color("miss", YELLOW), color("error", RED)]), 8, 8)

    d.row("What failed, exactly")
    d.add(bargauge("Failures by error code (from logs)", [loki(
        'topk(12, sum by (error_type, http_route) (count_over_time({service_name="snip"} | error_type!="" '
        "[$__range])))", "{{error_type}}  {{http_route}}", instant=True)],
        "short", "The application's own error code for every failed request over the selected range. "
                 "Error codes are bounded, but this breakdown is too detailed to be worth a metric.",
        decimals=0, no_value="0", rows=True), 8, 10)
    d.add(logs("Server-side failures", '{service_name="snip"} | detected_level="error"',
               "Error-level records: 5xx access logs and the store failures behind them, each with a "
               "trace link."), 16, 10)
    d.add(traces("Traces with errors", '{resource.service.name="snip" && status=error}',
                 "Open one to see which span failed and what the caller saw."), 12, 9)
    d.add(logs("What the client saw", '{service_name="loadgen"} | detected_level=~"warn|error"',
               "The synthetic client's view of the same failures: unexpected statuses and network errors."), 12, 9)
    return d


# ============================================================== Dependencies

def dependencies():
    d = Dashboard(
        "snip-dependencies", "Snip / Dependencies", "service/15-dependencies.json",
        "What the service depends on and how those dependencies behave: the service map derived from "
        "traces, the link store, the cache in front of it, and the network between client and server.",
        "service", tags=["snip", "dependencies"])

    d.row("Topology")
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

    d.row("Link store")
    d.add(stat("Store operations", [prom(f"sum(rate({STORE}_count{{<APP>}}[<ri>]))")], "ops",
               "Calls to the link store per second.", INFO, decimals=1), 4, 4)
    d.add(stat("Store p99", [prom(quantile(0.99, "le", "<APP>", f"{STORE}_bucket"))], "s",
               "99th percentile store latency. Request latency cannot be better than this.",
               thresholds((None, GREEN), (0.1, ORANGE), (0.25, RED)), decimals=0), 4, 4)
    d.add(stat("Store error ratio", [prom(
        f'(sum(rate({STORE}_count{{<APP>, snip_store_result="error"}}[<ri>])) or vector(0))'
        f" / sum(rate({STORE}_count{{<APP>}}[<ri>]))")], "percentunit",
        "Share of store operations that failed.", ERR_THR, decimals=2), 4, 4)
    d.add(stat("Time spent in the store", [prom(
        f"sum(rate({STORE}_sum{{<APP>}}[<ri>])) / sum(rate(<H>_sum{{<APP>}}[<ri>]))")], "percentunit",
        "Share of total request time spent waiting for the store. This is the ceiling on what "
        "optimising the service's own code could save.", INFO, decimals=0), 4, 4)
    d.add(stat("Cache hit ratio", [prom(
        'sum(rate(snip_cache_requests_total{<APP>, snip_cache_result="hit"}[<ri>]))'
        " / sum(rate(snip_cache_requests_total{<APP>}[<ri>]))")], "percentunit",
        "Share of redirects answered from the cache without a store call.",
        thresholds((None, RED), (0.5, ORANGE), (0.8, GREEN)), decimals=1), 4, 4)
    d.add(stat("Cache entries", [prom("max(snip_cache_entries{<APP>})")], "short",
               "Entries currently in the redirect cache (capacity 5000, TTL 20s).", INFO, decimals=0), 4, 4)

    d.add(timeseries("Store latency by operation", [
        prom(quantile(0.5, "le, db_operation_name", "<APP>", f"{STORE}_bucket"), "p50 {{db_operation_name}}"),
        prom(quantile(0.95, "le, db_operation_name", "<APP>", f"{STORE}_bucket"), "p95 {{db_operation_name}}"),
        prom(quantile(0.99, "le, db_operation_name", "<APP>", f"{STORE}_bucket"), "p99 {{db_operation_name}}")],
        "s", "Latency of store calls, recorded as `db.client.operation.duration`."), 8, 8)
    d.add(heatmap("Store latency distribution", [
        prom(f"sum by (le) (rate({STORE}_bucket{{<APP>}}[<ri>]))", "{{le}}", fmt="heatmap")],
        "The store's log-normal body and its rare slow tail. Chaos experiments add a second band."), 8, 8)
    d.add(timeseries("Store operations by result", [
        prom(f"sum by (db_operation_name, snip_store_result) (rate({STORE}_count{{<APP>}}[<ri>]))",
             "{{db_operation_name}} {{snip_store_result}}")],
        "ops", "Store calls split by outcome.", stack=True,
        overrides=[color(".* error", RED, True), color(".* not_found", YELLOW, True)]), 8, 8)

    d.row("Cache and network")
    d.add(timeseries("Cache lookups", [
        prom("sum by (snip_cache_result) (rate(snip_cache_requests_total{<APP>}[<ri>]))", "{{snip_cache_result}}")],
        "ops", "Redirect cache lookups. Every miss becomes a store call.", stack=True,
        overrides=[color("hit", GREEN), color("miss", ORANGE)]), 8, 7)
    d.add(timeseries("Latency: client view vs server view (p50)", [
        prom('histogram_quantile(0.5, sum by (le) (rate(http_client_request_duration_seconds_bucket'
             '{job="loadgen", server_address="snip"}[<ri>])))', "client (loadgen)"),
        prom(quantile(0.5, selector="<APP>"), "server (snip)")],
        "s", "The gap between the two lines is everything that is not the handler: network, connection "
             "setup, queueing in front of the server.",
        overrides=[color("client (loadgen)", BLUE), color("server (snip)", GREEN)]), 8, 7)
    d.add(timeseries("Latency: client view vs server view (p99)", [
        prom('histogram_quantile(0.99, sum by (le) (rate(http_client_request_duration_seconds_bucket'
             '{job="loadgen", server_address="snip"}[<ri>])))', "client (loadgen)"),
        prom(quantile(0.99, selector="<APP>"), "server (snip)")],
        "s", "The same comparison at the tail, where queueing shows up first.",
        overrides=[color("client (loadgen)", BLUE), color("server (snip)", GREEN)]), 8, 7)

    d.row("Slow and failed dependency calls")
    d.add(traces("Slow store calls", '{resource.service.name="snip" && kind=client && duration>50ms}',
                 "Store client spans slower than 50ms."), 12, 9)
    d.add(traces("Failed store calls", '{resource.service.name="snip" && kind=client && status=error}',
                 "Store client spans that ended in error."), 12, 9)
    return d


# ==================================================================== Traces

def traces_dashboard():
    svc = 'service=~"$service"'
    d = Dashboard(
        "snip-traces", "Snip / Traces", "service/20-traces.json",
        "Distributed tracing: per-operation RED metrics that Tempo derives from spans, plus direct entry "
        "points into slow and failed traces. Sampling is 100% by default (OTEL_TRACES_SAMPLER).",
        "service", tags=["snip", "traces"],
        variables=[query_var("service", "Service", "label_values(traces_spanmetrics_calls_total, service)")])

    d.row("Tracing at a glance")
    d.add(stat("Spans per second", [prom(f"sum(rate(traces_spanmetrics_calls_total{{{svc}}}[<ri>]))")], "ops",
               "Spans observed by the Tempo metrics generator.", INFO, decimals=1), 4, 4)
    d.add(stat("Span error rate", [prom(
        f'(sum(rate(traces_spanmetrics_calls_total{{{svc}, status_code="STATUS_CODE_ERROR"}}[<ri>])) or vector(0))'
        f" / sum(rate(traces_spanmetrics_calls_total{{{svc}}}[<ri>]))")], "percentunit",
        "Share of spans that ended with an error status.", ERR_THR, decimals=2), 4, 4)
    d.add(stat("p99 server span", [prom(quantile(
        0.99, "le", f'{svc}, span_kind="SPAN_KIND_SERVER"', "traces_spanmetrics_latency_bucket"))], "s",
        "99th percentile duration of server spans, measured from traces.", P99_THR, decimals=0), 4, 4)
    d.add(stat("Spans per request", [prom(
        'sum(rate(traces_spanmetrics_calls_total{service=~"snip|loadgen"}[<ri>]))'
        " / sum(rate(<H>_count{<APP>}[<ri>]))")], "none",
        "Average number of spans a request produces across client and server. Trace volume, and cost, "
        "scales with this.", INFO, decimals=1), 4, 4)
    d.add(stat("Live traces in Tempo", [prom("sum(tempo_live_store_live_traces)")], "short",
               "Traces currently held in Tempo's live store before being flushed to a block.", INFO), 4, 4)
    d.add(stat("Spans discarded", [prom("sum(rate(tempo_discarded_spans_total[<ri>])) or vector(0)")], "ops",
               "Spans Tempo refused (rate limits, oversized traces). Anything above zero means traces "
               "are incomplete.", ZERO_GOOD, "background", decimals=2), 4, 4)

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

    d.add(table("Operations (last 5 minutes)", [
        prom(f"sum by (service, span_name, span_kind) (rate(traces_spanmetrics_calls_total{{{svc}}}[5m]))",
             instant=True, fmt="table"),
        prom(f'sum by (service, span_name, span_kind) (rate(traces_spanmetrics_calls_total{{{svc}, '
             'status_code="STATUS_CODE_ERROR"}[5m]))', instant=True, fmt="table"),
        prom(quantile(0.5, "le, service, span_name, span_kind", svc, "traces_spanmetrics_latency_bucket", "5m"),
             instant=True, fmt="table"),
        prom(quantile(0.99, "le, service, span_name, span_kind", svc, "traces_spanmetrics_latency_bucket", "5m"),
             instant=True, fmt="table")],
        [("service", "Service", {"width": 110}), ("span_name", "Operation", {}),
         ("span_kind", "Kind", {"width": 170}),
         ("Value #A", "Rate", {"unit": "ops", "decimals": 2, "cell": "gauge"}),
         ("Value #B", "Errors", {"unit": "ops", "decimals": 3, "cell": "text",
                                 "thr": thresholds((None, GREEN), (0.001, RED))}),
         ("Value #C", "p50", {"unit": "s", "decimals": 1}),
         ("Value #D", "p99", {"unit": "s", "decimals": 0, "cell": "bg", "thr": P99_THR})],
        "Every span name with its RED metrics, derived from traces by Tempo.", sort="Rate"), 24, 9)

    d.row("Find a trace")
    d.add(traces("Slowest traces", '{resource.service.name=~"$service" && duration>150ms}',
                 "Spans slower than 150ms in the selected time range."), 12, 9)
    d.add(traces("Traces with errors", '{resource.service.name=~"$service" && status=error}',
                 "Traces containing at least one failed span."), 12, 9)
    d.add(traces("Redirects that missed the cache",
                 '{resource.service.name="snip" && kind=server && span.http.route="/r/{code}"} > {name="get links"}',
                 "Store lookups made on behalf of a redirect: the requests the cache could not answer."), 12, 8)
    d.add(traces("Link creations", '{resource.service.name="snip" && name="POST /api/v1/links"}',
                 "Server spans for link creation."), 12, 8)
    return d


# ====================================================================== Logs

def logs_dashboard():
    sel = '{service_name=~"$service"} | detected_level=~"$level" |~ "(?i)$search"'
    base = '{service_name=~"$service"}'
    d = Dashboard(
        "snip-logs", "Snip / Logs", "service/25-logs.json",
        "Logs for the service (shipped over OTLP, with trace context) and for the observability stack "
        "itself (tailed from container stdout). Severity is the `detected_level` field on every record; "
        "expand a line and follow 'View trace'.",
        "service", tags=["snip", "logs"],
        variables=[
            query_var("service", "Service", "label_values(service_name)", LOKI, all_value=".+"),
            custom_var("level", "Level", ["error", "warn", "info", "debug", "unknown"], multi=True),
            textbox_var("search", "Search (regex, case-insensitive)"),
        ])

    d.row("Volume")
    d.add(stat("Matching records", [loki(f"sum(count_over_time({sel} [$__range]))", instant=True)], "short",
               "Log records matching the filters over the selected time range.", INFO,
               graph="none", no_value="0"), 4, 4)
    d.add(stat("Errors", [loki(f'sum(count_over_time({base} | detected_level="error" [$__range]))',
                               instant=True)], "short", "Error-level records over the selected time range.",
               thresholds((None, GREEN), (1, RED)), "background", "none", no_value="0"), 4, 4)
    d.add(stat("Warnings", [loki(f'sum(count_over_time({base} | detected_level="warn" [$__range]))',
                                 instant=True)], "short", "Warn-level records over the selected time range.",
               thresholds((None, GREEN), (1, YELLOW)), "background", "none", no_value="0"), 4, 4)
    d.add(stat("Error share", [loki(
        f'sum(count_over_time({base} | detected_level="error" [$__range]))'
        f" / sum(count_over_time({base} [$__range]))", instant=True)], "percentunit",
        "Share of all records that are errors.", thresholds((None, GREEN), (0.01, ORANGE), (0.05, RED)),
        graph="none", decimals=2, no_value="0%"), 4, 4)
    d.add(stat("Ingest rate", [loki(f"sum(bytes_rate({base} [$__auto]))")], "Bps",
               "Bytes of log data per second. Logging is not free: watch this after deploys.", INFO), 4, 4)
    d.add(stat("Records with a trace", [loki(
        'sum(count_over_time({service_name=~"snip|loadgen"} | trace_id!="" [$__range]))'
        ' / sum(count_over_time({service_name=~"snip|loadgen"} [$__range]))', instant=True)], "percentunit",
        "Share of application log records that carry a trace_id. Request-scoped records always do; "
        "lifecycle records (startup, heartbeat) have no request to belong to.",
        INFO, graph="none", decimals=1), 4, 4)

    d.add(timeseries("Records by level", [
        loki(f"sum by (detected_level) (count_over_time({sel} [$__auto]))", "{{detected_level}}")],
        "short", "Log volume by severity for the current filters.", stack=True, bars=True,
        legend="list", overrides=LEVEL_COLORS), 12, 7)
    d.add(timeseries("Records by service", [
        loki(f"sum by (service_name) (count_over_time({sel} [$__auto]))", "{{service_name}}")],
        "short", "Who is talking. A component that suddenly gets loud is usually worth a look.",
        stack=True, bars=True, legend="list"), 12, 7)

    d.row("Metrics derived from application logs")
    d.add(timeseries("HTTP status codes (from access logs)", [
        loki('sum by (http_response_status_code) (count_over_time({service_name="snip"} '
             '| http_route!="" or error_type="route_not_found" [$__auto]))', "{{http_response_status_code}}")],
        "short", "The same signal as the request metrics, rebuilt from logs. If the two disagree, either "
                 "logs are being dropped or a code path is not instrumented.",
        stack=True, bars=True, legend="list", overrides=CODE_COLORS), 8, 7)
    d.add(timeseries("p95 request duration by route (from access logs)", [
        loki('quantile_over_time(0.95, {service_name="snip"} | http_route!="" '
             "| unwrap duration_ms [$__auto]) by (http_route)", "{{http_route}}")],
        "ms", "Exact percentiles computed from every access log record, not interpolated from buckets.",
        legend="list"), 8, 7)
    d.add(bargauge("Top warning and error messages", [
        loki('topk(10, sum by (service_name, detected_level, msg) (count_over_time('
             '{service_name=~"snip|loadgen"} | detected_level=~"warn|error" '
             '| label_format msg=`{{ __line__ }}` [$__range])))',
             "{{service_name}} {{detected_level}}: {{msg}}", instant=True)],
        "short", "What the application is complaining about most over the selected time range.",
        decimals=0, no_value="0", rows=True), 8, 7)

    d.row("Log records")
    d.add(logs("Logs", sel, "Filtered by the variables at the top. Expand a record for its attributes "
                            "and the trace link.", max_lines=500), 24, 14)
    d.add(logs("Slow requests (>200ms)", '{service_name="snip"} | http_route!="" | duration_ms > 200',
               "Access log records for slow requests, each with a trace link."), 12, 9)
    d.add(logs("Lifecycle and chaos events",
               '{service_name=~"snip|loadgen"} |~ "chaos|server started|shutdown|load generation"',
               "Deploys, restarts and fault-injection windows, to line up against anomalies."), 12, 9)
    return d


# =================================================================== Runtime

def runtime():
    j = 'job="$job"'
    d = Dashboard(
        "snip-runtime", "Snip / Runtime & Resources", "service/30-runtime.json",
        "Process-level saturation (the U and S of USE) from the OpenTelemetry Go runtime and process "
        "metrics: CPU, memory, allocation, goroutines and file descriptors.",
        "service", tags=["snip", "runtime"],
        variables=[query_var("job", "Service", "label_values(go_goroutine_count, job)", multi=False,
                             default="snip")])

    d.row("Process")
    d.add(stat("Uptime", [prom(f"min(process_uptime_seconds{{{j}}})", instant=True)], "dtdurations",
               "Time since the process started. A small number during an incident means it restarted.",
               INFO, graph="none", decimals=1), 4, 4)
    d.add(stat("Version", [prom(f"max by (service_version) (target_info{{{j}}})", "{{service_version}}",
                                instant=True)], "none",
               "The service.version resource attribute of the running process.", INFO, graph="none",
               text="name"), 4, 4)
    d.add(stat("CPU cores used", [prom(f"sum(rate(process_cpu_time_seconds_total{{{j}}}[<ri>]))")], "none",
               "CPU time consumed per second of wall time. 1.0 is one full core.",
               thresholds((None, GREEN), (0.8, ORANGE), (1.5, RED)), decimals=3), 4, 4)
    d.add(stat("Resident memory", [prom(f"max(process_memory_usage_bytes{{{j}}})")], "bytes",
               "Physical memory held by the process.", thresholds((None, GREEN), (5e8, ORANGE), (1e9, RED))), 4, 4)
    d.add(stat("Goroutines", [prom(f"max(go_goroutine_count{{{j}}})")], "short",
               "Live goroutines. Should be flat under steady load; steady growth is a leak.",
               thresholds((None, GREEN), (1000, ORANGE), (5000, RED))), 4, 4)
    d.add(stat("File descriptors used", [prom(
        f"max(process_open_file_descriptor_count{{{j}}} / process_open_file_descriptor_limit{{{j}}})")],
        "percentunit", "Open file descriptors against the limit. At 100% the process cannot accept "
                       "connections.", thresholds((None, GREEN), (0.6, ORANGE), (0.8, RED)), decimals=2), 4, 4)

    d.row("CPU and memory")
    d.add(timeseries("CPU usage by mode", [
        prom(f"sum by (cpu_mode) (rate(process_cpu_time_seconds_total{{{j}}}[<ri>]))", "{{cpu_mode}}"),
        prom(f"max(go_processor_limit{{{j}}})", "GOMAXPROCS")],
        "none", "CPU cores consumed in user and system mode, against the number of cores Go will use.",
        decimals=3, overrides=[dashed("GOMAXPROCS", GREY)], log=False), 8, 8)
    d.add(timeseries("Memory", [
        prom(f"max(process_memory_usage_bytes{{{j}}})", "resident (RSS)"),
        prom(f"sum(go_memory_used_bytes{{{j}}})", "Go memory used"),
        prom(f'sum(go_memory_used_bytes{{{j}, go_memory_type="stack"}})', "of which stack"),
        prom(f"max(go_memory_gc_goal_bytes{{{j}}})", "GC goal")],
        "bytes", "RSS is what the OS charges the process; Go memory used is what the runtime is holding. "
                 "The heap is collected when it approaches the GC goal.",
        overrides=[dashed("GC goal", GREY)]), 8, 8)
    d.add(timeseries("Allocation rate", [
        prom(f"sum(rate(go_memory_allocated_bytes_total{{{j}}}[<ri>]))", "bytes allocated")],
        "Bps", "Heap bytes allocated per second. Allocation pressure drives GC frequency and CPU."), 8, 8)

    d.row("Concurrency and efficiency")
    d.add(timeseries("Goroutines", [prom(f"max(go_goroutine_count{{{j}}})", "goroutines")],
                     "short", "Goroutines scale with in-flight work. A line that only ever goes up is a leak."), 8, 7)
    d.add(timeseries("Object allocation rate", [
        prom(f"sum(rate(go_memory_allocations_total{{{j}}}[<ri>]))", "objects/s"),],
        "ops", "Heap objects allocated per second."), 8, 7)
    d.add(timeseries("File descriptors", [
        prom(f"max(process_open_file_descriptor_count{{{j}}})", "open"),
        prom(f"max(process_open_file_descriptor_limit{{{j}}})", "limit")],
        "short", "Open descriptors against the limit (log scale).", log=True, min_=None,
        overrides=[dashed("limit", RED)]), 8, 7)
    d.add(timeseries("CPU per request (snip)", [
        prom('sum(rate(process_cpu_time_seconds_total{job="snip"}[<ri>])) / sum(rate(<H>_count{job="snip"}[<ri>]))',
             "CPU seconds per request")],
        "s", "Unit cost: CPU time spent per request served. A rise after a deploy is a performance "
             "regression even if latency still looks fine."), 8, 7)
    d.add(timeseries("Allocation per request (snip)", [
        prom('sum(rate(go_memory_allocated_bytes_total{job="snip"}[<ri>])) / sum(rate(<H>_count{job="snip"}[<ri>]))',
             "bytes per request")],
        "bytes", "Unit cost: heap bytes allocated per request served."), 8, 7)
    d.add(timeseries("CPU saturation", [
        prom(f"sum(rate(process_cpu_time_seconds_total{{{j}}}[<ri>])) / max(go_processor_limit{{{j}}})",
             "share of GOMAXPROCS")],
        "percentunit", "CPU used as a share of the cores available to the Go scheduler. Sustained values "
                       "near 100% mean requests are waiting for CPU.", max_=1,
        thr=thresholds((None, "transparent"), (0.8, RED)), thr_style="dashed"), 8, 7)
    return d


# ================================================================== Profiles

def profiles():
    sel = '{service_name="$profile_service"}'
    cpu = ('sum(rate(process_cpu_time_seconds_total{job="$profile_service"}[<ri>]))'
           ' or sum(rate(process_cpu_seconds_total{job="$profile_service"}[<ri>]))')
    mem = ('max(process_memory_usage_bytes{job="$profile_service"})'
           ' or max(process_resident_memory_bytes{job="$profile_service"})')
    d = Dashboard(
        "snip-profiles", "Snip / Continuous Profiling", "service/35-profiling.json",
        "The fourth signal. Metrics say a process is using CPU or memory; profiles say which function. "
        "The collector scrapes pprof from every Go process in the stack every 15 seconds and stores the "
        "result in Pyroscope, so there is always a profile for the moment an incident happened.",
        "service", tags=["snip", "profiles"], time_from="now-15m", refresh="30s",
        variables=[custom_var("profile_service", "Service", ["snip", "prometheus", "loki", "tempo", "alloy"])])

    d.row("Resource usage of $profile_service (from metrics)")
    d.add(timeseries("CPU cores used", [prom(cpu, "cores")], "none",
                     "CPU consumption from metrics. Select a spike here, then read the flame graph for "
                     "the same time range.", decimals=3), 12, 6)
    d.add(timeseries("Resident memory", [prom(mem, "resident (RSS)")], "bytes",
                     "Physical memory from metrics, to compare with the in-use memory profile."), 12, 6)

    d.row("Where the CPU goes")
    d.add(flamegraph("CPU", sel, CPU_PROFILE,
                     "On-CPU time by call stack over the selected time range. Width is share of CPU. Look "
                     "for wide frames you did not expect."), 24, 16)

    d.row("Where the memory goes")
    d.add(flamegraph("Allocated memory (allocation pressure)", sel, ALLOC_PROFILE,
                     "Bytes allocated by call stack, including memory already freed. This is what drives "
                     "garbage collection."), 12, 14)
    d.add(flamegraph("In-use memory (what is retained)", sel, INUSE_PROFILE,
                     "Bytes still referenced, by the call stack that allocated them. This is where to "
                     "look for a leak."), 12, 14)

    d.row("What the goroutines are doing")
    d.add(flamegraph("Goroutines", sel, GOROUTINE_PROFILE,
                     "Live goroutines by the stack they are parked in. A leak shows up as one stack "
                     "growing without bound."), 24, 12)
    return d


# ============================================================= Business KPIs

def business():
    hit = 'snip_redirects_total{<APP>, snip_redirect_result="hit"}'
    d = Dashboard(
        "snip-business", "Snip / Business KPIs", "service/40-business-kpis.json",
        "What the service is for: links created and redirects served. Technical health only matters "
        "because of these numbers. High-cardinality breakdowns (per link, per host) come from logs so "
        "that metric cardinality stays bounded.",
        "service", tags=["snip", "business"], time_from="now-1h")

    d.row("Outcomes over the selected time range")
    d.add(stat("Links created", [prom("sum(increase(snip_links_created_total{<APP>}[$__range]))", instant=True)],
               "short", "New short links created.", INFO, graph="none", decimals=0), 4, 4)
    d.add(stat("Links stored", [prom("max(snip_links_stored{<APP>})")], "short",
               "Links currently held by the service.", INFO, decimals=0), 4, 4)
    d.add(stat("Redirects served", [prom(f"sum(increase({hit}[$__range]))", instant=True)], "short",
               "Successful redirects: the value the product delivers.", thresholds((None, GREEN)), graph="none",
               decimals=0), 4, 4)
    d.add(stat("Redirect success", [prom(
        f"sum(increase({hit}[$__range])) / sum(increase(snip_redirects_total{{<APP>}}[$__range]))",
        instant=True)], "percentunit",
        "Share of redirect attempts that found their link. Misses are dead or mistyped links; errors "
        "are our fault.", thresholds((None, RED), (0.9, ORANGE), (0.95, GREEN)), graph="none", decimals=2), 4, 4)
    d.add(stat("Redirects per new link", [prom(
        f"sum(increase({hit}[$__range])) / sum(increase(snip_links_created_total{{<APP>}}[$__range]))",
        instant=True)], "none",
        "Engagement: how often a link is used relative to how many are being created.",
        INFO, graph="none", decimals=1), 4, 4)
    d.add(stat("Redirects lost to failures", [prom(
        'sum(increase(snip_redirects_total{<APP>, snip_redirect_result="error"}[$__range])) or vector(0)',
        instant=True)], "short",
        "Redirects a user asked for and did not get because the store failed. This is the business "
        "cost of unreliability.", thresholds((None, GREEN), (1, ORANGE), (50, RED)), "background", "none",
        decimals=0), 4, 4)

    d.row("Trends")
    d.add(timeseries("Redirects by result", [
        prom("sum by (snip_redirect_result) (rate(snip_redirects_total{<APP>}[<ri>]))", "{{snip_redirect_result}}")],
        "ops", "Redirect lookups per second. `miss` is an unknown code, `error` is a store failure.",
        stack=True, overrides=[color("hit", GREEN), color("miss", YELLOW), color("error", RED)]), 12, 8)
    d.add(timeseries("Links created per minute", [
        prom("sum(rate(snip_links_created_total{<APP>}[<ri>])) * 60", "links/min")],
        "short", "Creation rate. It falls over time as popular URLs are already shortened (creation is "
                 "idempotent).", overrides=[color("links/min", BLUE)]), 12, 8)
    d.add(timeseries("Links stored", [prom("max(snip_links_stored{<APP>})", "links")],
                     "short", "Size of the link store. It resets when the process restarts because the "
                              "store is in memory."), 8, 7)
    d.add(timeseries("Rejected creations by reason", [
        prom("sum by (snip_validation_reason) (rate(snip_url_validation_failures_total{<APP>}[<ri>]))",
             "{{snip_validation_reason}}")],
        "ops", "Why link creations are being rejected.", stack=True, bars=True), 8, 7)
    d.add(timeseries("Response bytes by route", [
        prom(routed("sum by (http_route) (rate(http_server_response_body_size_bytes_sum{<APP>}[<ri>]))"),
             "{{http_route}}")],
        "Bps", "Egress per route.", stack=True), 8, 7)

    d.row("High-cardinality breakdowns (from logs)")
    d.add(bargauge("Most followed links", [loki(
        'topk(10, sum by (url_path) (count_over_time({service_name="snip"} | http_route="/r/{code}" '
        '| http_response_status_code="302" [$__range])))', "{{url_path}}", instant=True)],
        "short", "Top links by redirects over the selected time range. The short code is unbounded, so "
                 "it is a log attribute rather than a metric label.", decimals=0, no_value="0", rows=True), 12, 9)
    d.add(bargauge("Most shortened destinations", [loki(
        'topk(10, sum by (snip_target_host) (count_over_time({service_name="snip"} |= "link created" '
        "[$__range])))", "{{snip_target_host}}", instant=True)],
        "short", "Which sites people are creating links to.", decimals=0, colour_mode="continuous-GrYlRd",
        no_value="0", rows=True), 12, 9)
    return d


# ================================================ Client behaviour and abuse

def security():
    code = "http_response_status_code"
    d = Dashboard(
        "snip-security", "Snip / Client Behaviour & Abuse Signals", "service/45-client-behaviour.json",
        "Who is calling the service and how: scanning for routes that do not exist, guessing short "
        "codes, submitting dangerous URLs. These are signals for a human to interpret, not a WAF. "
        "Per-client detail comes from logs because client addresses are unbounded.",
        "service", tags=["snip", "security"], time_from="now-1h")

    d.row("Signals")
    d.add(stat("Unrouted requests", [prom(
        'sum(rate(<H>_count{<APP>, http_route=""}[<ri>])) or vector(0)')], "reqps",
        "Requests for paths that match no route. Sustained traffic here is a scanner.",
        thresholds((None, GREEN), (1, YELLOW), (10, RED)), decimals=2), 4, 4)
    d.add(stat("Unknown short codes", [prom(
        'sum(rate(snip_redirects_total{<APP>, snip_redirect_result="miss"}[<ri>]))')], "ops",
        "Redirect lookups for codes that do not exist: dead links, typos, or someone enumerating codes.",
        thresholds((None, GREEN), (5, YELLOW), (50, RED)), decimals=2), 4, 4)
    d.add(stat("Miss share of redirects", [prom(
        'sum(rate(snip_redirects_total{<APP>, snip_redirect_result="miss"}[<ri>]))'
        " / sum(rate(snip_redirects_total{<APP>}[<ri>]))")], "percentunit",
        "Share of redirect lookups that miss. Enumeration pushes this towards 100%.",
        thresholds((None, GREEN), (0.2, YELLOW), (0.5, RED)), decimals=1), 4, 4)
    d.add(stat("Disallowed URL schemes", [prom(
        'sum(increase(snip_url_validation_failures_total{<APP>, snip_validation_reason="bad_scheme"}[$__range]))'
        " or vector(0)", instant=True)], "short",
        "Attempts to shorten a URL that is not http(s) - for example javascript: or ftp: - over the "
        "selected range. All were rejected.", thresholds((None, GREEN), (1, YELLOW)), graph="none",
        decimals=0), 4, 4)
    d.add(stat("Client error share", [prom(
        f'sum(rate(<H>_count{{<APP>, {code}=~"4.."}}[<ri>])) / sum(rate(<H>_count{{<APP>}}[<ri>]))')],
        "percentunit", "Share of all requests rejected as client errors.",
        thresholds((None, GREEN), (0.2, YELLOW), (0.5, RED)), decimals=1), 4, 4)
    d.add(stat("Aborted by client", [prom(
        f'sum(rate(<H>_count{{<APP>, {code}="499"}}[<ri>])) or vector(0)')], "reqps",
        "Requests the client gave up on before the server answered (status 499).",
        thresholds((None, GREEN), (0.5, YELLOW)), decimals=2), 4, 4)

    d.row("Trends")
    d.add(timeseries("Client errors by status", [
        prom(f'sum by ({code}) (rate(<H>_count{{<APP>, {code}=~"4.."}}[<ri>]))', "{{" + code + "}}")],
        "reqps", "400 is a rejected payload, 404 an unknown link or route.", stack=True, bars=True), 8, 8)
    d.add(timeseries("Requests by method", [
        prom("sum by (http_request_method) (rate(<H>_count{<APP>}[<ri>]))", "{{http_request_method}}")],
        "reqps", "HTTP methods in use. The service only implements GET and POST; anything else is "
                 "recorded with the method the semantic conventions prescribe.", stack=True), 8, 8)
    d.add(timeseries("Rejected creations by reason", [
        prom("sum by (snip_validation_reason) (rate(snip_url_validation_failures_total{<APP>}[<ri>]))",
             "{{snip_validation_reason}}")],
        "ops", "Why link creation requests were refused.", stack=True, bars=True), 8, 8)

    d.row("Who (from logs)")
    d.add(bargauge("Top clients by requests", [loki(
        'topk(10, sum by (client_address) (count_over_time({service_name="snip"} | client_address!="" '
        "[$__range])))", "{{client_address}}", instant=True)],
        "short", "Client addresses by request count over the selected range.", decimals=0, no_value="0",
        rows=True), 8, 9)
    d.add(bargauge("Top clients by client errors", [loki(
        'topk(10, sum by (client_address) (count_over_time({service_name="snip"} '
        '| http_response_status_code=~"4.." [$__range])))', "{{client_address}}", instant=True)],
        "short", "Clients generating the most 4xx responses: the first place to look for a scanner or "
                 "a broken integration.", decimals=0, no_value="0", rows=True,
        colour_mode="continuous-GrYlRd"), 8, 9)
    d.add(piechart("Requests by user agent", [loki(
        'sum by (user_agent_original) (count_over_time({service_name="snip"} | user_agent_original!="" '
        "[$__range]))", "{{user_agent_original}}", instant=True)],
        "short", "Which clients are in use, by User-Agent header.", decimals=0), 8, 9)
    d.add(bargauge("Most requested unknown paths", [loki(
        'topk(15, sum by (url_path) (count_over_time({service_name="snip"} | error_type="route_not_found" '
        "[$__range])))", "{{url_path}}", instant=True)],
        "short", "Paths that matched no route. Scanners announce themselves here (/.env, /wp-login.php). "
                 "Raw paths are unbounded, which is why they never become a metric label.",
        decimals=0, no_value="0", rows=True), 12, 9)
    d.add(logs("Rejected requests", '{service_name="snip"} | http_response_status_code=~"4.."',
               "Access log records for client errors, with client address, user agent and trace link."), 12, 9)
    return d


DASHBOARDS = [command_center, endpoints, errors, dependencies, traces_dashboard, logs_dashboard, runtime,
              profiles, business, security]
