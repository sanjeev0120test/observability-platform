"""Service level objectives, as data.

This file is the single source of truth for every SLO in the stack. From it
`slo/generate.py` produces the Prometheus recording rules and burn-rate
alerts, and `dashboards/generate.py` produces the SLO dashboards, so an
objective, its alert thresholds and its dashboard can never drift apart.

Adding an SLO is one entry here plus `python slo/generate.py`. No alert rule
and no dashboard needs to be written: both are generic over (service, slo).

An SLI is the ratio of bad events to all events. It is written either as

    errors / total     two PromQL templates, each a rate over `{w}`, or
    ratio              one PromQL template that already yields a 0..1 ratio

`{w}` is replaced by each evaluation window (5m, 30m, 1h, 2h, 6h, 1d, 3d).
"""
from __future__ import annotations

from dataclasses import dataclass

PERIOD_DAYS = 30

# Every window a burn-rate alert or dashboard needs. Short windows are
# evaluated every 15s; the long ones are expensive and move slowly, so they
# are evaluated once a minute.
FAST_WINDOWS = ("5m", "30m", "1h")
SLOW_WINDOWS = ("2h", "6h", "1d", "3d")
WINDOWS = FAST_WINDOWS + SLOW_WINDOWS


@dataclass(frozen=True)
class SLO:
    service: str          # what the objective is about
    name: str             # short identifier, unique within the service
    tier: str             # app | platform - decides who gets paged
    objective: float      # e.g. 0.999
    title: str            # one line, shown on dashboards
    description: str      # what counts as a bad event, in plain words
    errors: str = ""      # PromQL template: rate of bad events over {w}
    total: str = ""       # PromQL template: rate of all events over {w}
    ratio: str = ""       # PromQL template: bad-event ratio over {w}

    @property
    def budget(self) -> float:
        return round(1 - self.objective, 9)

    def error_ratio(self, window: str) -> str:
        if self.ratio:
            return self.ratio.replace("{w}", window)
        errors = self.errors.replace("{w}", window)
        total = self.total.replace("{w}", window)
        # `or vector(0)`: no bad events must read as 0, not as "no data".
        return f"(\n  {errors}\n  or vector(0)\n)\n/\n{total}"

    @property
    def selector(self) -> str:
        return f'service="{self.service}", slo="{self.name}"'


HTTP = 'http_server_request_duration_seconds'

SLOS = [
    # ----------------------------------------------------------- the service
    SLO(
        service="snip", name="availability", tier="app", objective=0.999,
        title="99.9% of requests are served without a server error",
        description="A bad event is any response with a 5xx status. Client errors (4xx) are the "
                    "caller's fault and do not count.",
        errors=f'sum(rate({HTTP}_count{{job="snip", http_response_status_code=~"5.."}}[{{w}}]))',
        total=f'sum(rate({HTTP}_count{{job="snip"}}[{{w}}]))',
    ),
    SLO(
        service="snip", name="latency", tier="app", objective=0.99,
        title="99% of requests complete within 250ms",
        description="A bad event is a request slower than 250ms, measured at the server. 250ms is an "
                    "explicit histogram bucket boundary, so the count is exact rather than interpolated.",
        ratio=f'1 - (\n  sum(rate({HTTP}_bucket{{job="snip", le="0.25"}}[{{w}}]))\n  /\n'
              f'  sum(rate({HTTP}_count{{job="snip"}}[{{w}}]))\n)',
    ),
    SLO(
        service="snip", name="journeys", tier="app", objective=0.995,
        title="99.5% of synthetic user journeys succeed, measured from the client",
        description="A bad event is a synthetic request that failed from the client's point of view: "
                    "a 5xx, a status the scenario did not expect, a dropped connection, a client timeout, "
                    "or a request shed because the client was overloaded. This is the only SLI that sees "
                    "failures the server never recorded.",
        errors='sum(rate(loadgen_requests_total{job="loadgen", '
               'loadgen_outcome=~"server_error|unexpected_status|network_error|timeout|shed"}[{w}]))',
        total='sum(rate(loadgen_requests_total{job="loadgen"}[{w}]))',
    ),
    SLO(
        service="snip", name="uptime", tier="app", objective=0.999,
        title="The readiness endpoint answers 99.9% of black-box probes",
        description="A bad event is a failed probe of /readyz from inside the network. Unlike the "
                    "request-based SLIs this keeps reporting when there is no traffic at all.",
        ratio='1 - avg(avg_over_time(probe_success{job="probe", target="snip"}[{w}]))',
    ),
    # --------------------------------------------- the observability platform
    SLO(
        service="telemetry-pipeline", name="trace-delivery", tier="platform", objective=0.999,
        title="99.9% of spans received by the collector are delivered to Tempo",
        description="A bad event is a span the collector refused (memory limiter) or failed to export.",
        errors='(sum(rate(otelcol_receiver_refused_spans_total[{w}])) or vector(0))\n  + '
               '(sum(rate(otelcol_exporter_send_failed_spans_total[{w}])) or vector(0))',
        total='(sum(rate(otelcol_receiver_accepted_spans_total[{w}]))\n'
              '  + (sum(rate(otelcol_receiver_refused_spans_total[{w}])) or vector(0)))',
    ),
    SLO(
        service="telemetry-pipeline", name="metric-delivery", tier="platform", objective=0.999,
        title="99.9% of metric points received by the collector are delivered to Prometheus",
        description="A bad event is a metric data point the collector refused or failed to export.",
        errors='(sum(rate(otelcol_receiver_refused_metric_points_total[{w}])) or vector(0))\n  + '
               '(sum(rate(otelcol_exporter_send_failed_metric_points_total[{w}])) or vector(0))',
        total='(sum(rate(otelcol_receiver_accepted_metric_points_total[{w}]))\n'
              '  + (sum(rate(otelcol_receiver_refused_metric_points_total[{w}])) or vector(0)))',
    ),
    SLO(
        service="telemetry-pipeline", name="log-delivery", tier="platform", objective=0.999,
        title="99.9% of log records received by the collector are delivered to Loki",
        description="A bad event is a log record the collector refused or failed to export.",
        errors='(sum(rate(otelcol_receiver_refused_log_records_total[{w}])) or vector(0))\n  + '
               '(sum(rate(otelcol_exporter_send_failed_log_records_total[{w}])) or vector(0))',
        total='(sum(rate(otelcol_receiver_accepted_log_records_total[{w}]))\n'
              '  + (sum(rate(otelcol_receiver_refused_log_records_total[{w}])) or vector(0)))',
    ),
    SLO(
        service="prometheus", name="query-availability", tier="platform", objective=0.995,
        title="99.5% of Prometheus queries succeed",
        description="A bad event is a query API call answered with a 5xx. Dashboards and alerts are "
                    "only as available as this.",
        errors='sum(rate(prometheus_http_requests_total{job="prometheus", '
               'handler=~"/api/v1/query|/api/v1/query_range", code=~"5.."}[{w}]))',
        total='sum(rate(prometheus_http_requests_total{job="prometheus", '
              'handler=~"/api/v1/query|/api/v1/query_range"}[{w}]))',
    ),
    SLO(
        service="grafana", name="availability", tier="platform", objective=0.995,
        title="99.5% of Grafana requests are served without a server error",
        description="A bad event is a Grafana HTTP response with a 5xx status, including datasource "
                    "proxy calls made on behalf of a dashboard.",
        errors='sum(rate(grafana_http_request_duration_seconds_count{job="grafana", status_code=~"5.."}[{w}]))',
        total='sum(rate(grafana_http_request_duration_seconds_count{job="grafana"}[{w}]))',
    ),
]

# Multi-window, multi-burn-rate alerting policy (Google SRE Workbook, ch. 5).
# Each condition is (burn rate, long window, short window): the long window
# proves the burn is significant, the short one that it is still happening.
RUNBOOK = "https://github.com/sanjeev0120test/observability-platform/blob/main/docs/runbooks.md"

BURN_ALERTS = [
    {
        "alert": "SLOErrorBudgetFastBurn", "severity": "page", "burn": "fast", "for": "1m",
        "conditions": [(14.4, "1h", "5m")],
        "summary": "{{ $labels.service }}/{{ $labels.slo }} is burning its error budget {{ $value | humanize }}x too fast",
        "description": "Burn rate over both 1h and 5m is above 14.4x: 2% of the 30-day error budget is "
                       "consumed every hour and all of it would be gone in about 2 days.",
    },
    {
        "alert": "SLOErrorBudgetBurn", "severity": "page", "burn": "medium", "for": "2m",
        "conditions": [(6, "6h", "30m")],
        "summary": "{{ $labels.service }}/{{ $labels.slo }} is burning its error budget {{ $value | humanize }}x too fast",
        "description": "Burn rate over both 6h and 30m is above 6x: 5% of the 30-day error budget is "
                       "consumed every 6 hours and all of it would be gone in 5 days.",
    },
    {
        "alert": "SLOErrorBudgetSlowBurn", "severity": "ticket", "burn": "slow", "for": "15m",
        "conditions": [(3, "1d", "2h"), (1, "3d", "6h")],
        "summary": "{{ $labels.service }}/{{ $labels.slo }} is slowly burning its error budget ({{ $value | humanize }}x)",
        "description": "Sustained burn above the sustainable rate. Not urgent, but the budget will not "
                       "last the 30-day period unless the cause is fixed.",
    },
]
