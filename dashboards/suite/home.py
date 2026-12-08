"""The landing page: the state of everything in one screen, and the way in.

Grafana opens here. It answers "is anything wrong?" for the service, its
objectives and the platform, then links to the dashboard that explains it.
"""
from __future__ import annotations

from lib import (AREAS, BLUE, GREEN, ORANGE, PURPLE, RED, Dashboard, prom, stat, table, text, thresholds,
                 value_map)
from suite.common import (AVAIL_ERR_RANGE, BURN_THR, ERR_THR, INFO, P99_THR, quantile)

SLO_LINK = "/d/slo-detail?var-slo_service=${__data.fields.Service}&var-slo_name=${__data.fields.SLO}"
APP = "<APP>"


def _first_sentence(s):
    head = s.split(". ")[0].rstrip(".")
    return head + "."


def _directory(area, dashboards):
    lines = [f"### {AREAS[area]}", "", "| Dashboard | What it answers |", "|---|---|"]
    for d in dashboards:
        if d.area == area:
            lines.append(f"| [{d.title}](/d/{d.uid}) | {_first_sentence(d.description)} |")
    return "\n".join(lines)


def home(catalogue):
    d = Dashboard(
        "sre-home", "SRE Home", "home/sre-home.json",
        "The landing page. The state of the service, its objectives and the observability platform on "
        "one screen, with a directory of every dashboard in the suite.",
        "home", time_from="now-1h", refresh="30s")

    d.row("Service: snip")
    d.add(stat("Availability (this range)", [prom(f"1 - {AVAIL_ERR_RANGE}", instant=True)], "percentunit",
               "Share of requests served without a 5xx over the selected time range. The objective is 99.9%.",
               thresholds((None, RED), (0.995, ORANGE), (0.999, GREEN)), "background", "none", 3,
               link=("Command Center", "/d/snip-overview")), 4, 4)
    d.add(stat("Throughput", [prom(f"sum(rate(<H>_count{{{APP}}}[<ri>]))")], "reqps",
               "Requests per second.", INFO, decimals=1, link=("Command Center", "/d/snip-overview")), 4, 4)
    d.add(stat("Error rate", [prom(
        f'(sum(rate(<H>_count{{{APP}, http_response_status_code=~"5.."}}[<ri>])) or vector(0))'
        f" / sum(rate(<H>_count{{{APP}}}[<ri>]))")], "percentunit",
        "Share of requests failing with a 5xx right now.", ERR_THR, decimals=2,
        link=("Errors", "/d/snip-errors")), 4, 4)
    d.add(stat("p99 latency", [prom(quantile(0.99, selector=APP))], "s",
               "99th percentile server-side latency. The latency objective is 250ms.", P99_THR, decimals=0,
               link=("Command Center", "/d/snip-overview")), 4, 4)
    d.add(stat("Readiness probe", [prom('max(probe_success{job="probe", target="snip"})', instant=True)], "none",
               "Whether the service answers its readiness endpoint from outside.", colour="background",
               graph="none", mappings=value_map({"1": ("up", GREEN), "0": ("DOWN", RED)}),
               link=("Synthetic monitoring", "/d/synthetics")), 4, 4)
    d.add(stat("Chaos experiment", [prom(f"max(snip_chaos_active{{{APP}}})", instant=True)], "none",
               "Whether faults are being injected on purpose. The load generator starts one every few "
               "minutes so that the dashboards always have something to show.", colour="background",
               graph="none", mappings=value_map({"0": ("Off", GREEN), "1": ("ACTIVE", PURPLE)})), 4, 4)

    d.row("Reliability")
    d.add(stat("Pages firing", [prom(
        'count(ALERTS{alertstate="firing", severity="page"}) or vector(0)', instant=True)], "none",
        "Alerts that need a human now.", thresholds((None, GREEN), (1, RED)), "background", "none",
        link=("Alerts & on-call", "/d/alerts-oncall")), 4, 4)
    d.add(stat("Tickets firing", [prom(
        'count(ALERTS{alertstate="firing", severity="ticket"}) or vector(0)', instant=True)], "none",
        "Alerts that need attention in working hours.", thresholds((None, GREEN), (1, ORANGE)), "background",
        "none", link=("Alerts & on-call", "/d/alerts-oncall")), 4, 4)
    d.add(stat("SLOs burning too fast", [prom(
        "count(slo:burn_rate:ratio_rate1h > 1) or vector(0)", instant=True)], "none",
        "Objectives whose 1-hour burn rate is above the sustainable 1x.",
        thresholds((None, GREEN), (1, ORANGE), (3, RED)), "background", "none",
        link=("SLO scorecard", "/d/slo-overview")), 4, 4)
    d.add(stat("Worst burn rate (1h)", [prom("max(slo:burn_rate:ratio_rate1h)")], "none",
               "Highest 1-hour burn rate across every SLO. 14.4x pages.", BURN_THR, "background", decimals=1,
               link=("SLO scorecard", "/d/slo-overview")), 4, 4)
    d.add(stat("Probes failing", [prom('count(probe_success{job="probe"} == 0) or vector(0)', instant=True)],
               "none", "Black-box probes failing right now, workload and platform.",
               thresholds((None, GREEN), (1, RED)), "background", "none",
               link=("Synthetic monitoring", "/d/synthetics")), 4, 4)
    d.add(stat("snip restarts (this range)", [prom(
        'sum(resets(process_uptime_seconds{job="snip"}[$__range]))'
        ' + count(count_over_time(process_uptime_seconds{job="snip"}[$__range])) - 1', instant=True)], "none",
        "Process starts over the selected range: deploys and crashes.",
        thresholds((None, GREEN), (1, ORANGE), (4, RED)), graph="none", decimals=0,
        link=("Releases & change", "/d/releases")), 4, 4)

    d.row("Platform")
    d.add(stat("Components up", [
        prom('count(up{tier="observability"} == 1)', instant=True),
        prom('count(up{tier="observability"})', instant=True)], "none",
        "Observability components that are up, out of the total.", INFO, graph="none",
        link=("Stack health", "/d/obs-stack")), 4, 4)
    d.add(stat("Telemetry delivery", [prom(
        '1 - max(slo:sli_error:ratio_rate5m{service="telemetry-pipeline"})')], "percentunit",
        "Worst delivery ratio across traces, metrics and logs through the collector.",
        thresholds((None, RED), (0.99, ORANGE), (0.999, GREEN)), "background", decimals=2,
        link=("OpenTelemetry pipeline", "/d/otel-pipeline")), 4, 4)
    d.add(stat("Active series", [prom('max(prometheus_tsdb_head_series{job="prometheus"})')], "short",
               "Series in Prometheus.", thresholds((None, GREEN), (300000, ORANGE), (500000, RED)),
               link=("Telemetry volume", "/d/telemetry-cost")), 4, 4)
    d.add(stat("Spans per second", [prom(
        'sum(rate(tempo_distributor_spans_received_total{job="tempo"}[<ri>]))')], "short",
        "Spans arriving in Tempo.", INFO, decimals=1, link=("Tempo", "/d/tempo")), 4, 4)
    d.add(stat("Log lines per second", [prom(
        'sum(rate(loki_distributor_lines_received_total{job="loki"}[<ri>]))')], "short",
        "Log lines arriving in Loki.", INFO, decimals=1, link=("Loki", "/d/loki")), 4, 4)
    d.add(stat("Profiles per second", [prom("sum(rate(pyroscope_write_sent_profiles_total[<ri>]))")], "short",
               "Profiles the collector sends to Pyroscope.", INFO, decimals=2,
               link=("Continuous profiling", "/d/snip-profiles")), 4, 4)

    d.row("Objectives and alerts")
    d.add(table("Service level objectives", [
        prom("slo:objective:ratio + 0", instant=True, fmt="table"),
        prom("1 - slo:sli_error:ratio_rate1h", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate1h + 0", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate6h + 0", instant=True, fmt="table")],
        [("service", "Service", {"link": ("Open SLO detail", SLO_LINK)}),
         ("slo", "SLO", {"link": ("Open SLO detail", SLO_LINK)}),
         ("Value #A", "Objective", {"unit": "percentunit", "decimals": 2, "width": 90}),
         ("Value #B", "SLI 1h", {"unit": "percentunit", "decimals": 3, "width": 90}),
         ("Value #C", "Burn 1h", {"unit": "none", "decimals": 1, "width": 90, "cell": "bg", "thr": BURN_THR}),
         ("Value #D", "Burn 6h", {"unit": "none", "decimals": 1, "width": 90, "cell": "bg", "thr": BURN_THR})],
        "Every objective with its current burn rate. 1x spends the error budget exactly over 30 days. "
        "Click a row for the detail.", hide=("Time", "tier"), sort="Burn 1h"), 13, 10)
    d.add(table("Firing alerts", [prom(
        'ALERTS{alertstate="firing", alertname!="Watchdog"}', instant=True, fmt="table")],
        [("alertname", "Alert", {}),
         ("severity", "Severity", {"width": 90, "cell": "text", "mappings": value_map({
             "page": ("page", RED), "ticket": ("ticket", ORANGE), "info": ("info", BLUE)})}),
         ("service", "Service", {"width": 140}), ("slo", "SLO", {"width": 130})],
        "Alerts firing right now. Empty is the healthy state.",
        hide=("Time", "__name__", "Value", "alertstate", "tier", "instance", "job", "burn", "target", "exporter",
              "reason", "rule_group", "integration", "mountpoint", "device", "fstype"),
        merge=False, sort="Severity", sort_desc=False), 11, 10)

    d.row("Dashboards")
    widths = {"service": 8, "reliability": 8, "platform": 8}
    for area, w in widths.items():
        d.add(text(_directory(area, catalogue)), w, 15)
    return d
