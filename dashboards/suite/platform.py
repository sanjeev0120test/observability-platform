"""Platform dashboards: the observability stack, observed.

A monitoring system that cannot tell you it is broken is worse than none,
because it reports "all quiet" with confidence. Every component here is
scraped, probed, profiled and alerted on like any other production service.
"""
from __future__ import annotations

from lib import (BLUE, GREEN, GREY, LEVEL_COLORS, ORANGE, PURPLE, RED, UP_DOWN, YELLOW, Dashboard, bargauge,
                 color, dashed, gauge, logs, loki, prom, query_var, stat, state_timeline, table, thresholds,
                 timeseries, value_map)
from suite.common import BURN_THR, ERR_THR, INFO, ZERO_GOOD

OBS = 'tier="observability"'
USED = thresholds((None, GREEN), (0.7, ORANGE), (0.85, RED))
SIGNALS = (("spans", "Traces"), ("metric_points", "Metrics"), ("log_records", "Logs"))
REAL_FS = 'job="node", fstype!~"tmpfs|overlay|squashfs|vfat|iso9660|9p|fuse.*"'


def _or0(expr):
    return f"({expr} or vector(0))"


def _p(q, metric, selector, by="le"):
    return f"histogram_quantile({q}, sum by ({by}) (rate({metric}_bucket{{{selector}}}[<ri>])))"


def _component_row(d, job, extra=()):
    """The same six health stats at the top of every component dashboard."""
    d.add(stat("Scrape", [prom(f'max(up{{job="{job}"}})', instant=True)], "none",
               "Whether Prometheus can scrape this component's metrics endpoint.", colour="background",
               graph="none", mappings=UP_DOWN), 3, 4)
    d.add(stat("Readiness probe", [prom(f'max(probe_success{{job="probe", target="{job}"}})', instant=True)],
               "none", "Whether the component answers its readiness endpoint, checked from outside by the "
                       "black-box exporter.", colour="background", graph="none", mappings=UP_DOWN), 3, 4)
    d.add(stat("Version", [prom(f'max by (version) ({job}_build_info{{job="{job}"}})', "{{version}}",
                                instant=True)], "none", "Version reported by the component's build_info metric.",
               INFO, graph="none", text="name"), 3, 4)
    d.add(stat("Uptime", [prom(f'max(time() - process_start_time_seconds{{job="{job}"}})', instant=True)],
               "dtdurations", "Time since the process started.", INFO, graph="none", decimals=1), 3, 4)
    d.add(stat("CPU cores", [prom(f'sum(rate(process_cpu_seconds_total{{job="{job}"}}[<ri>]))')], "none",
               "CPU cores in use.", thresholds((None, GREEN), (1, ORANGE), (2, RED)), decimals=3,
               link=("Runtime detail", f"/d/platform-runtime?var-component={job}")), 3, 4)
    d.add(stat("Memory", [prom(f'max(process_resident_memory_bytes{{job="{job}"}})')], "bytes",
               "Resident memory.", thresholds((None, GREEN), (1e9, ORANGE), (2e9, RED)),
               link=("Runtime detail", f"/d/platform-runtime?var-component={job}")), 3, 4)
    for panel in extra:
        d.add(panel, 3, 4)


def _component_logs(d, job, name):
    d.row("Logs")
    d.add(timeseries(f"{name} log records by level", [
        loki(f'sum by (detected_level) (count_over_time({{service_name="{job}"}}[$__auto]))',
             "{{detected_level}}")],
        "short", f"{name}'s own log volume by level.", stack=True, bars=True, legend="list",
        overrides=LEVEL_COLORS), 8, 8)
    d.add(logs(f"{name} warnings and errors", f'{{service_name="{job}"}} | detected_level=~"warn|error"',
               f"What {name} is complaining about."), 16, 8)


# ============================================================== Stack health

def stack():
    d = Dashboard(
        "obs-stack", "Platform / Stack Health", "platform/00-stack-health.json",
        "Can the dashboards be trusted? One screen for the health of every component that collects, "
        "stores, queries or alerts on telemetry, and for the flow of each signal through them.",
        "platform", tags=["meta"])

    d.row("Is the platform healthy?")
    d.add(stat("Components up", [prom(f"count(up{{{OBS}}} == 1)", instant=True),
                                 prom(f"count(up{{{OBS}}})", instant=True)], "none",
               "Scrape targets in the observability tier that are up, out of the total.", INFO,
               graph="none"), 4, 4)
    d.add(stat("Components down", [prom(f"count(up{{{OBS}}} == 0) or vector(0)", instant=True)], "none",
               "Components Prometheus cannot scrape.", thresholds((None, GREEN), (1, RED)), "background",
               "none"), 4, 4)
    d.add(stat("Probes failing", [prom(
        f'count(probe_success{{job="probe", {OBS}}} == 0) or vector(0)', instant=True)], "none",
        "Components failing their readiness probe.", thresholds((None, GREEN), (1, RED)), "background",
        "none", link=("Synthetic monitoring", "/d/synthetics")), 4, 4)
    d.add(stat("Platform alerts", [prom(
        'count(ALERTS{alertstate="firing", tier="platform", alertname!="Watchdog"}) or vector(0)',
        instant=True)], "none", "Alerts firing for the platform tier.",
        thresholds((None, GREEN), (1, ORANGE)), "background", "none",
        link=("Alerts & on-call", "/d/alerts-oncall")), 4, 4)
    d.add(stat("Telemetry delivery", [prom(
        '1 - max(slo:sli_error:ratio_rate5m{service="telemetry-pipeline"})')], "percentunit",
        "Worst delivery ratio across traces, metrics and logs through the collector over 5 minutes.",
        thresholds((None, RED), (0.99, ORANGE), (0.999, GREEN)), "background", decimals=2,
        link=("OpenTelemetry pipeline", "/d/otel-pipeline")), 4, 4)
    d.add(stat("Worst platform SLO burn (1h)", [prom('max(slo:burn_rate:ratio_rate1h{tier="platform"})')],
               "none", "Highest 1-hour burn rate among the platform's own SLOs.", BURN_THR, "background",
               decimals=1, link=("SLO scorecard", "/d/slo-overview")), 4, 4)

    d.add(state_timeline("Scrape health", [prom(f"max by (job) (up{{{OBS}}})", "{{job}}")], UP_DOWN,
                         "One row per component. Red is a failed scrape."), 12, 9)
    d.add(table("Components", [
        prom(f"max by (job) (up{{{OBS}}})", instant=True, fmt="table"),
        prom(f"sum by (job) (rate(process_cpu_seconds_total{{{OBS}}}[5m]))", instant=True, fmt="table"),
        prom(f"max by (job) (process_resident_memory_bytes{{{OBS}}})", instant=True, fmt="table"),
        prom(f"max by (job) (go_goroutines{{{OBS}}})", instant=True, fmt="table"),
        prom(f"max by (job) (time() - process_start_time_seconds{{{OBS}}})", instant=True, fmt="table")],
        [("job", "Component", {"link": ("Open runtime detail",
                                        "/d/platform-runtime?var-component=${__value.raw}")}),
         ("Value #A", "State", {"width": 70, "cell": "bg", "mappings": UP_DOWN}),
         ("Value #B", "CPU", {"unit": "none", "decimals": 3, "cell": "gauge", "width": 130}),
         ("Value #C", "Memory", {"unit": "bytes", "decimals": 0, "cell": "gauge", "width": 130}),
         ("Value #D", "Goroutines", {"unit": "none", "width": 100}),
         ("Value #E", "Uptime", {"unit": "dtdurations", "decimals": 1, "width": 100})],
        "Every scraped component with its resource use. Click a component for its runtime detail.",
        sort="Memory"), 12, 9)

    d.row("Signal flow: is each kind of telemetry arriving?")
    d.add(timeseries("Metrics: samples appended", [
        prom("sum(rate(prometheus_tsdb_head_samples_appended_total[<ri>]))", "samples/s")],
        "short", "Samples written to Prometheus per second, from scrapes, OTLP and remote write."), 6, 7)
    d.add(timeseries("Logs: lines received", [
        prom("sum by (format) (rate(loki_distributor_lines_received_total[<ri>]))", "{{format}}")],
        "short", "Log lines Loki receives per second. `otlp` is application logs from the SDK; `loki` is "
                 "container logs tailed by the collector.", stack=True), 6, 7)
    d.add(timeseries("Traces: spans received", [
        prom("sum(rate(tempo_distributor_spans_received_total[<ri>]))", "spans/s")],
        "short", "Spans Tempo receives per second."), 6, 7)
    d.add(timeseries("Profiles: received", [
        prom("sum(rate(pyroscope_distributor_received_decompressed_bytes_count[<ri>]))", "profiles/s")],
        "short", "Profiles Pyroscope receives per second."), 6, 7)

    d.row("What the platform costs to run")
    d.add(timeseries("CPU by component", [
        prom(f"sum by (job) (rate(process_cpu_seconds_total{{{OBS}}}[<ri>]))", "{{job}}")],
        "none", "CPU cores used by each component.", stack=True, decimals=3), 12, 8)
    d.add(timeseries("Memory by component", [
        prom(f"max by (job) (process_resident_memory_bytes{{{OBS}}})", "{{job}}")],
        "bytes", "Resident memory of each component.", stack=True), 12, 8)

    d.row("What the platform is saying")
    # Loki requires one matcher that cannot match the empty string, hence `=~".+"`.
    d.add(timeseries("Warnings and errors by component", [loki(
        'sum by (service_name) (count_over_time({service_name=~".+", service_name!~"snip|loadgen"} '
        '| detected_level=~"warn|error" [$__auto]))', "{{service_name}}")],
        "short", "Warn and error records from the stack's own containers.", stack=True, bars=True,
        legend="list"), 8, 9)
    d.add(logs("Platform warnings and errors",
               '{service_name=~".+", service_name!~"snip|loadgen"} | detected_level=~"warn|error"',
               "Tailed from container stdout by the collector."), 16, 9)
    return d


# ====================================================== OpenTelemetry pipeline

def otel_pipeline():
    d = Dashboard(
        "otel-pipeline", "Platform / OpenTelemetry Pipeline", "platform/05-otel-pipeline.json",
        "The path every signal takes: SDK -> OTLP -> collector (receive, limit memory, batch, export) -> "
        "backend. Anything lost here is invisible everywhere else, so this is the first place to look "
        "when a dashboard is empty.",
        "platform", tags=["otel", "alloy"])

    d.row("Is telemetry being delivered?")
    for key, name in SIGNALS:
        slo = {"spans": "trace-delivery", "metric_points": "metric-delivery", "log_records": "log-delivery"}[key]
        d.add(stat(f"{name} delivered", [prom(
            f'1 - slo:sli_error:ratio_rate5m{{service="telemetry-pipeline", slo="{slo}"}}')], "percentunit",
            f"Share of {name.lower()} accepted by the collector that reached the backend over 5 minutes. "
            "The objective is 99.9%.", thresholds((None, RED), (0.99, ORANGE), (0.999, GREEN)), "background",
            decimals=2, link=("SLO detail", f"/d/slo-detail?var-slo_service=telemetry-pipeline&var-slo_name={slo}")),
            4, 4)
    d.add(stat("Refused by the collector", [prom(" + ".join(
        _or0(f"sum(rate(otelcol_receiver_refused_{k}_total[<ri>]))") for k, _ in SIGNALS))], "short",
        "Items per second the collector refused, normally because the memory limiter is shedding load. "
        "The SDK retries, then drops.", ZERO_GOOD, "background", decimals=2), 4, 4)
    d.add(stat("Export failures", [prom(" + ".join(
        _or0(f"sum(rate(otelcol_exporter_send_failed_{k}_total[<ri>]))") for k, _ in SIGNALS))], "short",
        "Items per second the collector could not deliver to a backend.", ZERO_GOOD, "background",
        decimals=2), 4, 4)
    d.add(stat("Collector config", [prom("min(alloy_config_last_load_successful)", instant=True)], "none",
               "Whether the collector's last configuration load succeeded. If not, it is still running "
               "the previous configuration.", colour="background", graph="none",
               mappings=value_map({"1": ("loaded", GREEN), "0": ("INVALID", RED)})), 4, 4)

    d.row("Receive: what the SDKs send")
    for key, name in SIGNALS:
        d.add(timeseries(f"{name} received", [
            prom(f"sum by (transport) (rate(otelcol_receiver_accepted_{key}_total[<ri>]))", "accepted ({{transport}})"),
            prom(_or0(f"sum(rate(otelcol_receiver_refused_{key}_total[<ri>]))"), "refused")],
            "short", f"{name} arriving at the collector's OTLP receiver per second.",
            overrides=[color("refused", RED)]), 8, 7)

    d.row("Export: what reaches the backends")
    for key, name in SIGNALS:
        d.add(timeseries(f"{name} exported", [
            prom(f"sum by (exporter) (rate(otelcol_exporter_sent_{key}_total[<ri>]))", "sent"),
            prom(_or0(f"sum(rate(otelcol_exporter_send_failed_{key}_total[<ri>]))"), "failed"),
            prom(f"sum(rate(otelcol_receiver_accepted_{key}_total[<ri>]))", "received")],
            "short", f"{name} leaving the collector per second. `sent` should track `received`; a gap "
                     "that persists is data being queued or lost.",
            overrides=[color("failed", RED), color("sent", GREEN), dashed("received", GREY)]), 8, 7)

    d.row("Inside the collector")
    d.add(timeseries("Export queue utilisation", [
        prom("max by (exporter) (otelcol_exporter_queue_size / otelcol_exporter_queue_capacity)", "{{exporter}}")],
        "percentunit", "How full each exporter's sending queue is. A queue that fills means the backend "
                       "is slower than the incoming data; when it is full, data is dropped.", max_=1,
        thr=thresholds((None, "transparent"), (0.8, RED)), thr_style="dashed", legend="list"), 8, 8)
    d.add(timeseries("Batch size", [
        prom("sum by (processor) (rate(otelcol_processor_batch_batch_send_size_sum[<ri>]))"
             " / sum by (processor) (rate(otelcol_processor_batch_batch_send_size_count[<ri>]))", "mean batch size"),
        prom("sum(rate(otelcol_processor_batch_timeout_trigger_send_total[<ri>]))", "batches/s sent on timeout")],
        "short", "Items per batch sent downstream. Batching trades a little latency for far fewer "
                 "requests to the backends.", legend="list"), 8, 8)
    d.add(timeseries("Processor throughput", [
        prom("sum by (otel_signal) (rate(otelcol_processor_incoming_items_total[<ri>]))", "in {{otel_signal}}"),
        prom("sum by (otel_signal) (rate(otelcol_processor_outgoing_items_total[<ri>]))", "out {{otel_signal}}")],
        "short", "Items entering and leaving the processors, per signal. A processor that emits less "
                 "than it receives is dropping or filtering.", legend="list"), 8, 8)
    d.add(timeseries("Telemetry freshness", [prom(
        'time() - max by (job) (timestamp(process_uptime_seconds{job=~"snip|loadgen"}))', "{{job}}")],
        "s", "Age of the newest metric sample from each instrumented service: export interval plus "
             "pipeline delay. The SDK exports every 15 seconds, so this should stay under about 20 seconds.",
        thr=thresholds((None, "transparent"), (30, RED)), thr_style="dashed", legend="list"), 8, 8)
    d.add(timeseries("Collector components", [
        prom("sum by (health_type) (alloy_component_controller_running_components)", "{{health_type}}")],
        "short", "Components in the collector's pipeline graph by health. Anything other than `healthy` "
                 "is a misconfiguration or a backend that cannot be reached.", stack=True, decimals=0,
        legend="list", overrides=[color("healthy", GREEN), color("unhealthy", RED), color("unknown", GREY)]), 8, 8)
    d.add(timeseries("Collector resource use", [
        prom("sum(rate(alloy_resources_process_cpu_seconds_total[<ri>]))", "CPU cores"),
        prom("max(alloy_resources_process_resident_memory_bytes) / 1e9", "memory (GB)")],
        "none", "What collection costs. The memory limiter starts refusing data well before the "
                "process is in danger.", decimals=3, legend="list"), 8, 8)

    d.row("Other collection paths")
    d.add(timeseries("Container logs tailed", [
        prom("sum(rate(loki_source_docker_target_entries_total[<ri>]))", "read from Docker"),
        prom("sum(rate(loki_write_sent_entries_total[<ri>]))", "sent to Loki"),
        prom(_or0("sum(rate(loki_write_dropped_entries_total[<ri>]))"), "dropped")],
        "short", "Log lines of the stack's own containers, tailed from the Docker socket. The workload's "
                 "logs do not take this path: they arrive over OTLP.",
        overrides=[color("dropped", RED)], legend="list"), 8, 7)
    d.add(timeseries("Profiles scraped", [
        prom("sum(rate(pyroscope_write_sent_profiles_total[<ri>]))", "profiles/s sent"),
        prom(_or0("sum(rate(pyroscope_write_dropped_profiles_total[<ri>]))"), "dropped")],
        "short", "pprof profiles the collector pulls from every Go process and forwards to Pyroscope.",
        overrides=[color("dropped", RED)], legend="list"), 8, 7)
    d.add(timeseries("Host metrics remote-written", [
        prom('sum(rate(prometheus_remote_storage_samples_total{job="alloy"}[<ri>]))', "samples/s sent"),
        prom(_or0('sum(rate(prometheus_remote_storage_samples_failed_total{job="alloy"}[<ri>]))'), "failed")],
        "short", "Host metrics from the collector's embedded node exporter, remote-written to Prometheus.",
        overrides=[color("failed", RED)], legend="list"), 8, 7)
    _component_logs(d, "alloy", "Collector")
    return d


# ================================================================ Prometheus

def prometheus():
    j = 'job="prometheus"'
    d = Dashboard(
        "prometheus", "Platform / Prometheus", "platform/10-prometheus.json",
        "The metrics backend: ingestion over scrape, OTLP and remote write, the size and churn of the "
        "TSDB, query performance and rule evaluation.",
        "platform", tags=["prometheus", "metrics"])

    d.row("Health")
    _component_row(d, "prometheus", [
        stat("Active series", [prom(f"max(prometheus_tsdb_head_series{{{j}}})")], "short",
             "Series in the TSDB head. This is what memory use scales with.",
             thresholds((None, GREEN), (300000, ORANGE), (500000, RED))),
        stat("Samples per second", [prom(f"sum(rate(prometheus_tsdb_head_samples_appended_total{{{j}}}[<ri>]))")],
             "short", "Samples appended to the TSDB per second.", INFO)])

    d.row("Ingestion")
    d.add(timeseries("Samples appended", [
        prom(f"sum(rate(prometheus_tsdb_head_samples_appended_total{{{j}}}[<ri>]))", "samples/s")],
        "short", "Everything written to the TSDB, from every ingestion path."), 8, 8)
    d.add(timeseries("Push ingestion requests", [prom(
        f'sum by (handler, code) (rate(prometheus_http_requests_total{{{j}, '
        'handler=~"/api/v1/otlp/v1/metrics|/api/v1/write"}[<ri>]))', "{{handler}} {{code}}")],
        "reqps", "Requests to the OTLP receiver (the workload's metrics and Tempo's span metrics) and to "
                 "the remote-write receiver (host metrics). Anything but 2xx is lost data.",
        overrides=[color(".* [45]..", RED, True)], legend="list"), 8, 8)
    d.add(timeseries("Rejected samples", [
        prom(_or0(f"sum(rate(prometheus_tsdb_out_of_order_samples_total{{{j}}}[<ri>]))"), "out of order"),
        prom(_or0(f"sum(rate(prometheus_target_scrapes_sample_duplicate_timestamp_total{{{j}}}[<ri>]))"),
             "duplicate timestamp"),
        prom(_or0(f"sum(rate(prometheus_target_scrapes_sample_out_of_bounds_total{{{j}}}[<ri>]))"), "out of bounds"),
        prom(_or0(f"sum(rate(prometheus_tsdb_head_out_of_order_samples_appended_total{{{j}}}[<ri>]))"),
             "out of order, accepted")],
        "short", "Samples Prometheus refused. Pushed data can arrive late; a 10-minute out-of-order "
                 "window accepts it instead of dropping it.",
        overrides=[color("out of order, accepted", BLUE)], legend="list", soft_max=1), 8, 8)
    d.add(timeseries("Scrape duration by job", [prom("max by (job) (scrape_duration_seconds)", "{{job}}")],
                     "s", "How long each target takes to scrape. Slow scrapes approach the 10-second "
                          "timeout and then fail.", legend="list"), 8, 8)
    d.add(timeseries("Samples per scrape by job", [prom("sum by (job) (scrape_samples_scraped)", "{{job}}")],
                     "short", "How much each scraped component exposes.", stack=True, legend="list"), 8, 8)
    d.add(state_timeline("Targets", [prom("max by (job) (up)", "{{job}}")], UP_DOWN,
                         "Scrape result per job."), 8, 8)

    d.row("TSDB")
    d.add(timeseries("Active series", [
        prom(f"max(prometheus_tsdb_head_series{{{j}}})", "series"),
        prom(f"max(prometheus_tsdb_head_chunks{{{j}}})", "chunks")],
        "short", "Series and chunks in the head block."), 8, 8)
    d.add(timeseries("Series churn", [
        prom(f"sum(rate(prometheus_tsdb_head_series_created_total{{{j}}}[<ri>]))", "created"),
        prom(f"sum(rate(prometheus_tsdb_head_series_removed_total{{{j}}}[<ri>]))", "removed")],
        "short", "Series created and removed per second. Sustained creation without a matching rise in "
                 "traffic is a label with unbounded values.", legend="list"), 8, 8)
    d.add(bargauge("Series by job", [prom('sort_desc(count by (job) ({job!=""}))', "{{job}}", instant=True)],
                   "short", "Where the series come from. `snip` and `loadgen` arrive over OTLP, "
                            "`tempo-metrics-generator` series are span metrics and the service graph.",
                   decimals=0), 8, 8)
    d.add(timeseries("Storage size", [
        prom(f"sum(prometheus_tsdb_storage_blocks_bytes{{{j}}})", "blocks"),
        prom(f"sum(prometheus_tsdb_wal_storage_size_bytes{{{j}}})", "WAL"),
        prom(f"sum(prometheus_tsdb_head_chunks_storage_size_bytes{{{j}}})", "head chunks")],
        "bytes", "Disk used by persisted blocks, the write-ahead log and memory-mapped head chunks.",
        stack=True), 8, 8)
    d.add(timeseries("WAL fsync and compaction", [
        prom(f'max(prometheus_tsdb_wal_fsync_duration_seconds{{{j}, quantile="0.99"}})', "WAL fsync p99"),
        prom(f"sum(rate(prometheus_tsdb_compaction_duration_seconds_sum{{{j}}}[10m]))"
             f" / sum(rate(prometheus_tsdb_compaction_duration_seconds_count{{{j}}}[10m]))", "mean compaction")],
        "s", "Slow fsync means slow disk, and slow disk is the usual cause of a struggling Prometheus.",
        legend="list"), 8, 8)
    d.add(timeseries("Exemplars", [
        prom(f"max(prometheus_tsdb_exemplar_exemplars_in_storage{{{j}}})", "in storage"),
        prom(f"max(prometheus_tsdb_exemplar_series_with_exemplars_in_storage{{{j}}})", "series with exemplars")],
        "short", "Exemplars link a metric data point to the trace that produced it. They are stored in "
                 "a fixed-size ring buffer.", legend="list"), 8, 8)

    d.row("Queries and rules")
    d.add(timeseries("Query API requests", [prom(
        f'sum by (handler, code) (rate(prometheus_http_requests_total{{{j}, handler=~"/api/v1/query.*"}}[<ri>]))',
        "{{handler}} {{code}}")],
        "reqps", "Queries from Grafana and from rule evaluation, by result.",
        overrides=[color(".* 5..", RED, True)], legend="list"), 8, 8)
    d.add(timeseries("Query latency (p99)", [prom(
        _p(0.99, "prometheus_http_request_duration_seconds", f'{j}, handler=~"/api/v1/query.*"', "le, handler"),
        "{{handler}}")],
        "s", "99th percentile latency of the query API. This is what dashboard load time is made of.",
        legend="list"), 8, 8)
    d.add(timeseries("Query engine time by phase", [prom(
        f"sum by (slice) (rate(prometheus_engine_query_duration_seconds_sum{{{j}}}[<ri>]))", "{{slice}}")],
        "s", "Seconds of engine time per second, by phase. `queue_time` rising means queries are "
             "waiting for a concurrency slot.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Rule evaluation", [
        prom(f"sum(rate(prometheus_rule_evaluations_total{{{j}}}[<ri>]))", "evaluations/s"),
        prom(f"sum(rate(prometheus_rule_evaluation_failures_total{{{j}}}[<ri>]))", "failures/s")],
        "short", "Recording and alerting rules evaluated per second. Failures must be zero.",
        overrides=[color("failures/s", RED)], legend="list"), 8, 8)
    d.add(timeseries("Rule group duration against interval", [prom(
        f"max by (rule_group) (prometheus_rule_group_last_duration_seconds{{{j}}}"
        f" / prometheus_rule_group_interval_seconds{{{j}}})", "{{rule_group}}")],
        "percentunit", "Share of its interval each rule group needs. At 100% the group starts skipping "
                       "evaluations.", thr=thresholds((None, "transparent"), (0.8, RED)), thr_style="dashed",
        legend="list", decimals=1), 8, 8)
    d.add(timeseries("Concurrent queries", [
        prom(f"max(prometheus_engine_queries{{{j}}})", "running"),
        prom(f"max(prometheus_engine_queries_concurrent_max{{{j}}})", "limit")],
        "short", "Queries executing at once, against the concurrency limit.",
        overrides=[dashed("limit", RED)], legend="list"), 8, 8)
    _component_logs(d, "prometheus", "Prometheus")
    return d


# ====================================================================== Loki

def loki_dashboard():
    j = 'job="loki"'
    d = Dashboard(
        "loki", "Platform / Loki", "platform/15-loki.json",
        "The logs backend: what is being ingested over OTLP and the push API, how many streams that "
        "creates, and how the read and write paths perform.",
        "platform", tags=["loki", "logs"])

    d.row("Health")
    _component_row(d, "loki", [
        stat("Lines per second", [prom(f"sum(rate(loki_distributor_lines_received_total{{{j}}}[<ri>]))")],
             "short", "Log lines received per second.", INFO, decimals=1),
        stat("Active streams", [prom(f"sum(loki_ingester_memory_streams{{{j}}})")], "short",
             "Streams held in memory. Streams are the unit of cardinality in Loki: one per unique label "
             "set.", thresholds((None, GREEN), (5000, ORANGE), (20000, RED)))])

    d.row("Write path")
    d.add(timeseries("Lines received by protocol", [
        prom(f"sum by (format) (rate(loki_distributor_lines_received_total{{{j}}}[<ri>]))", "{{format}}")],
        "short", "`otlp` is the workload's logs from the OpenTelemetry SDK; `loki` is container logs "
                 "pushed by the collector.", stack=True), 8, 8)
    d.add(timeseries("Bytes received", [
        prom(f"sum(rate(loki_distributor_bytes_received_total{{{j}}}[<ri>]))", "total"),
        prom(f"sum(rate(loki_distributor_structured_metadata_bytes_received_total{{{j}}}[<ri>]))",
             "of which structured metadata")],
        "Bps", "Ingest volume. With OTLP, attributes such as trace_id travel as structured metadata "
               "next to the line rather than as index labels, so they cost bytes but not cardinality.",
        legend="list"), 8, 8)
    d.add(timeseries("Discarded lines", [
        prom(_or0(f"sum by (reason) (rate(loki_discarded_samples_total{{{j}}}[<ri>]))"), "{{reason}}")],
        "short", "Lines Loki rejected (rate limits, too old, too long). Must be zero.", soft_max=1,
        legend="list", overrides=[color("Value", GREEN)]), 8, 8)
    d.add(timeseries("Streams", [
        prom(f"sum(loki_ingester_memory_streams{{{j}}})", "active streams"),
        prom(f"sum(rate(loki_ingester_streams_created_total{{{j}}}[<ri>]))", "created/s"),
        prom(f"sum(rate(loki_ingester_streams_removed_total{{{j}}}[<ri>]))", "removed/s")],
        "short", "Only service_name and deployment_environment_name are index labels, so the stream "
                 "count stays close to the number of services.", legend="list"), 8, 8)
    d.add(timeseries("Chunks", [
        prom(f"sum(loki_ingester_memory_chunks{{{j}}})", "in memory"),
        prom(f"sum(rate(loki_ingester_chunks_created_total{{{j}}}[<ri>]))", "created/s"),
        prom(f"sum(loki_ingester_flush_queue_length{{{j}}})", "flush queue")],
        "short", "Chunks being built in the ingester and waiting to be flushed to storage.",
        legend="list"), 8, 8)
    d.add(timeseries("Write-ahead log", [
        prom(f"sum(loki_ingester_wal_bytes_in_use{{{j}}})", "bytes in use")],
        "bytes", "Size of the ingester's write-ahead log, which protects unflushed data across restarts."), 8, 8)

    d.row("Request performance")
    d.add(timeseries("Requests by route", [prom(
        f"sum by (route) (rate(loki_request_duration_seconds_count{{{j}}}[<ri>]))", "{{route}}")],
        "reqps", "Requests to Loki's HTTP and gRPC API by route.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Request errors", [prom(
        _or0(f'sum by (route, status_code) (rate(loki_request_duration_seconds_count{{{j}, '
             'status_code=~"5..|error"}[<ri>]))'), "{{route}} {{status_code}}")],
        "reqps", "Requests that failed on the server side.", bars=True, legend="list", soft_max=0.1), 8, 8)
    d.add(timeseries("Latency by route (p99)", [prom(
        _p(0.99, "loki_request_duration_seconds", j, "le, route"), "{{route}}")],
        "s", "99th percentile request latency per route. Push routes are the write path; query routes "
             "are what Grafana waits for.", legend="list"), 8, 8)

    d.row("What is stored (queried from Loki itself)")
    d.add(timeseries("Bytes by service", [loki(
        'sum by (service_name) (bytes_over_time({service_name=~".+"}[$__auto]))', "{{service_name}}")],
        "bytes", "Log bytes per service per interval. The loudest service is the one to tune first.",
        stack=True, bars=True, legend="list"), 12, 8)
    d.add(timeseries("Records by level", [loki(
        'sum by (detected_level) (count_over_time({service_name=~".+"}[$__auto]))', "{{detected_level}}")],
        "short", "Every record in Loki by detected level.", stack=True, bars=True, legend="list",
        overrides=LEVEL_COLORS), 12, 8)
    _component_logs(d, "loki", "Loki")
    return d


# ===================================================================== Tempo

def tempo():
    j = 'job="tempo"'
    d = Dashboard(
        "tempo", "Platform / Tempo", "platform/20-tempo.json",
        "The traces backend: ingestion, the live store, query performance, and the metrics generator "
        "that turns spans into RED metrics and the service graph.",
        "platform", tags=["tempo", "traces"])

    d.row("Health")
    _component_row(d, "tempo", [
        stat("Spans per second", [prom(f"sum(rate(tempo_distributor_spans_received_total{{{j}}}[<ri>]))")],
             "short", "Spans received per second.", INFO, decimals=1),
        stat("Spans discarded", [prom(_or0(f"sum(rate(tempo_discarded_spans_total{{{j}}}[<ri>]))"))], "short",
             "Spans refused per second (rate limits, oversized traces). Must be zero.", ZERO_GOOD,
             "background", decimals=2)])

    d.row("Ingestion")
    d.add(timeseries("Spans received", [
        prom(f"sum(rate(tempo_distributor_spans_received_total{{{j}}}[<ri>]))", "received"),
        prom(_or0(f"sum(rate(tempo_discarded_spans_total{{{j}}}[<ri>]))"), "discarded")],
        "short", "Spans arriving at the distributor per second.", overrides=[color("discarded", RED)],
        legend="list"), 8, 8)
    d.add(timeseries("Bytes received", [
        prom(f"sum(rate(tempo_distributor_bytes_received_total{{{j}}}[<ri>]))", "bytes/s")],
        "Bps", "Trace data received per second. Storage cost follows this."), 8, 8)
    d.add(timeseries("Push latency", [
        prom(_p(0.5, "tempo_distributor_push_duration_seconds", j), "p50"),
        prom(_p(0.99, "tempo_distributor_push_duration_seconds", j), "p99")],
        "s", "How long the distributor takes to accept a batch from the collector.", legend="list"), 8, 8)
    d.add(timeseries("Live traces", [
        prom(f"sum(tempo_live_store_live_traces{{{j}}})", "live traces"),
        prom(f"sum(rate(tempo_live_store_traces_created_total{{{j}}}[<ri>]))", "created/s")],
        "short", "Traces held in the live store until they go idle and are cut into a block.",
        legend="list"), 8, 8)
    d.add(timeseries("Blocks", [
        prom(f"sum(increase(tempo_live_store_blocks_cut_total{{{j}}}[$__rate_interval]))", "cut"),
        prom(f"sum(increase(tempo_live_store_blocks_completed_total{{{j}}}[$__rate_interval]))", "completed"),
        prom(_or0(f"sum(increase(tempo_live_store_failed_completions_total{{{j}}}[$__rate_interval]))"), "failed")],
        "short", "Blocks cut from the live store and completed to storage.", bars=True, legend="list",
        overrides=[color("failed", RED)]), 8, 8)
    d.add(timeseries("Span lateness (p99)", [prom(
        _p(0.99, "tempo_spans_distance_in_past_seconds", j), "p99 age at ingest")],
        "s", "How old spans are when they arrive. This is the end-to-end delay of the trace pipeline: "
             "SDK batching, collector batching and transport."), 8, 8)

    d.row("Queries")
    d.add(timeseries("Requests by route", [prom(
        f'sum by (route) (rate(tempo_request_duration_seconds_count{{{j}, '
        'route!~"/tempopb.BackendScheduler/.*"}[<ri>]))', "{{route}}")],
        "reqps", "Requests to Tempo by route. The idle backend-scheduler poll is excluded.", stack=True,
        legend="list"), 8, 8)
    d.add(timeseries("Latency by route (p99)", [prom(
        _p(0.99, "tempo_request_duration_seconds", f'{j}, route!~"/tempopb.BackendScheduler/.*"', "le, route"),
        "{{route}}")], "s", "99th percentile latency per route.", legend="list"), 8, 8)
    d.add(timeseries("Query frontend", [
        prom(f"sum by (op, result) (rate(tempo_query_frontend_queries_total{{{j}}}[<ri>])) or on() vector(0)",
             "{{op}} {{result}}")],
        "reqps", "Trace lookups and searches by outcome. Grafana's trace panels and the service map "
                 "issue these.", legend="list"), 8, 8)

    d.row("Metrics generator: spans into metrics")
    d.add(timeseries("Spans into the generator", [
        prom(f"sum(rate(tempo_metrics_generator_spans_received_total{{{j}}}[<ri>]))", "received"),
        prom(_or0(f"sum by (reason) (rate(tempo_metrics_generator_spans_discarded_total{{{j}}}[<ri>]))"),
             "discarded {{reason}}")],
        "short", "Spans the metrics generator processes into span metrics and service-graph edges. "
                 "Discarded spans make those metrics undercount.", legend="list"), 8, 8)
    d.add(timeseries("Generated series", [
        prom(f"sum(tempo_metrics_generator_registry_active_series{{{j}}})", "active series"),
        prom(f"max(tempo_metrics_generator_registry_max_active_series{{{j}}}) > 0", "limit")],
        "short", "Series the generator maintains and pushes to Prometheus. Span names with unbounded "
                 "values would show up here first.", overrides=[dashed("limit", RED)], legend="list"), 8, 8)
    d.add(timeseries("Service graph edges", [
        prom(f"sum(rate(tempo_metrics_generator_processor_service_graphs_edges{{{j}}}[<ri>]))", "edges/s"),
        prom(_or0(f"sum(rate(tempo_metrics_generator_processor_service_graphs_expired_edges{{{j}}}[<ri>]))"),
             "expired/s"),
        prom(_or0(f"sum(rate(tempo_metrics_generator_processor_service_graphs_dropped_spans{{{j}}}[<ri>]))"),
             "dropped spans/s")],
        "short", "An edge is a client span matched with its server span. Expired edges are calls where "
                 "only one side was seen: a missing instrumentation or a lost span.", legend="list"), 8, 8)
    _component_logs(d, "tempo", "Tempo")
    return d


# ================================================================= Pyroscope

def pyroscope():
    j = 'job="pyroscope"'
    d = Dashboard(
        "pyroscope", "Platform / Pyroscope", "platform/25-pyroscope.json",
        "The profiles backend: what the collector scrapes and sends, what Pyroscope ingests, and how "
        "its API performs.",
        "platform", tags=["pyroscope", "profiles"])

    d.row("Health")
    _component_row(d, "pyroscope", [
        stat("Profiles per second", [prom(
            f"sum(rate(pyroscope_distributor_received_decompressed_bytes_count{{{j}}}[<ri>]))")], "short",
            "Profiles ingested per second.", INFO, decimals=2),
        stat("Rejected requests", [prom(
            _or0(f"sum(rate(pyroscope_distributor_rejected_requests_total{{{j}}}[<ri>]))"))], "short",
            "Push requests Pyroscope rejected. Must be zero.", ZERO_GOOD, "background", decimals=2)])

    d.row("Ingestion")
    d.add(timeseries("Profiles sent by the collector", [
        prom("sum(rate(pyroscope_write_sent_profiles_total[<ri>]))", "sent"),
        prom(_or0("sum(rate(pyroscope_write_dropped_profiles_total[<ri>]))"), "dropped")],
        "short", "Profiles the collector scraped from Go processes and forwarded.",
        overrides=[color("dropped", RED)], legend="list"), 8, 8)
    d.add(timeseries("Bytes sent by the collector", [
        prom("sum(rate(pyroscope_write_sent_bytes_total[<ri>]))", "bytes/s")],
        "Bps", "Compressed profile data leaving the collector."), 8, 8)
    d.add(timeseries("Mean profile size at ingest", [prom(
        f"sum(rate(pyroscope_distributor_received_decompressed_bytes_sum{{{j}}}[<ri>]))"
        f" / sum(rate(pyroscope_distributor_received_decompressed_bytes_count{{{j}}}[<ri>]))", "bytes per profile")],
        "bytes", "Decompressed size of an average profile. Larger means deeper or more varied stacks."), 8, 8)

    d.row("Request performance")
    d.add(timeseries("Requests by route", [prom(
        f"sum by (route) (rate(pyroscope_request_duration_seconds_count{{{j}}}[<ri>]))", "{{route}}")],
        "reqps", "Requests to Pyroscope by route.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Request errors", [prom(
        _or0(f'sum by (route, status_code) (rate(pyroscope_request_duration_seconds_count{{{j}, '
             'status_code=~"5..|error"}[<ri>]))'), "{{route}} {{status_code}}")],
        "reqps", "Requests that failed on the server side.", bars=True, legend="list", soft_max=0.1), 8, 8)
    d.add(timeseries("Latency by route (p99)", [prom(
        _p(0.99, "pyroscope_request_duration_seconds", j, "le, route"), "{{route}}")],
        "s", "99th percentile latency per route.", legend="list"), 8, 8)
    _component_logs(d, "pyroscope", "Pyroscope")
    return d


# =================================================================== Grafana

def grafana():
    j = 'job="grafana"'
    h = "grafana_http_request_duration_seconds"
    d = Dashboard(
        "grafana", "Platform / Grafana", "platform/30-grafana.json",
        "The thing you are looking at. Request rate, errors and latency of Grafana itself, including "
        "the datasource queries it makes on behalf of every panel.",
        "platform", tags=["grafana"])

    d.row("Health")
    _component_row(d, "grafana", [
        stat("Requests per second", [prom(f"sum(rate({h}_count{{{j}}}[<ri>]))")], "reqps",
             "HTTP requests Grafana serves per second.", INFO, decimals=1),
        stat("5xx ratio", [prom(
            _or0(f'sum(rate({h}_count{{{j}, status_code=~"5.."}}[<ri>]))') + f" / sum(rate({h}_count{{{j}}}[<ri>]))")],
            "percentunit", "Share of Grafana's responses that are server errors. The objective allows 0.5%.",
            thresholds((None, GREEN), (0.005, ORANGE), (0.05, RED)), decimals=2)])

    d.row("Requests")
    d.add(timeseries("Requests by status", [prom(
        f"sum by (status_code) (rate({h}_count{{{j}}}[<ri>]))", "{{status_code}}")],
        "reqps", "Every HTTP response by status code.", stack=True,
        overrides=[color("2..", GREEN, True), color("3..", BLUE, True), color("4..", YELLOW, True),
                   color("5..", RED, True)], legend="list"), 8, 8)
    d.add(timeseries("Datasource query latency", [
        prom(_p(0.5, h, f'{j}, handler="/api/ds/query"'), "p50"),
        prom(_p(0.99, h, f'{j}, handler="/api/ds/query"'), "p99")],
        "s", "Latency of /api/ds/query, the endpoint behind every panel. This is how long panels "
             "take to load. Empty until someone has opened a dashboard.", legend="list"), 8, 8)
    d.add(timeseries("In-flight requests", [prom(f"sum(grafana_http_request_in_flight{{{j}}})", "in flight")],
                     "short", "Requests Grafana is serving at this moment."), 8, 8)
    d.add(table("Slowest handlers (last 5 minutes)", [
        prom(f"topk(15, sum by (handler) (rate({h}_count{{{j}}}[5m])))", instant=True, fmt="table"),
        prom(f"histogram_quantile(0.99, sum by (le, handler) (rate({h}_bucket{{{j}}}[5m])))", instant=True,
             fmt="table"),
        prom(f'sum by (handler) (rate({h}_count{{{j}, status_code=~"5.."}}[5m]))', instant=True, fmt="table")],
        [("handler", "Handler", {}),
         ("Value #A", "Rate", {"unit": "reqps", "decimals": 2, "cell": "gauge", "width": 160}),
         ("Value #B", "p99", {"unit": "s", "decimals": 0, "width": 100, "cell": "text",
                              "thr": thresholds((None, GREEN), (1, ORANGE), (5, RED))}),
         ("Value #C", "5xx", {"unit": "reqps", "decimals": 3, "width": 100, "cell": "text",
                              "thr": thresholds((None, GREEN), (0.001, RED))})],
        "Grafana's own endpoints by traffic, with tail latency and server errors.", sort="Rate"), 14, 10)
    d.add(timeseries("Datasource proxy and API responses", [
        prom(f"sum by (code) (rate(grafana_api_response_status_total{{{j}}}[<ri>]))", "api {{code}}"),
        prom(f"sum by (code) (rate(grafana_proxy_response_status_total{{{j}}}[<ri>]))", "proxy {{code}}"),
        prom(f"sum by (code) (rate(grafana_page_response_status_total{{{j}}}[<ri>]))", "page {{code}}")],
        "reqps", "Responses by kind: API calls, datasource proxy calls and page loads.",
        legend="list", overrides=[color(".* 500", RED, True)]), 10, 10)

    d.row("Internals")
    d.add(timeseries("Database connections", [
        prom(f"max(grafana_database_conn_open{{{j}}})", "open"),
        prom(f"max(grafana_database_conn_in_use{{{j}}})", "in use"),
        prom(f"max(grafana_database_conn_idle{{{j}}})", "idle")],
        "short", "Connections to Grafana's own database (SQLite here).", legend="list"), 8, 7)
    d.add(timeseries("Provisioned objects", [
        prom(f"max(grafana_stat_totals_dashboard{{{j}}})", "dashboards"),
        prom(f"max(grafana_stat_totals_datasource{{{j}}})", "datasources"),
        prom(f"max(grafana_stat_totals_folder{{{j}}})", "folders")],
        "short", "What Grafana has loaded from the provisioning directory. A drop after a deploy means "
                 "a dashboard failed to load.", legend="list", decimals=0), 8, 7)
    d.add(timeseries("Live connections", [
        prom(f"max(grafana_live_node_num_clients{{{j}}})", "clients"),
        prom(f"max(grafana_live_node_num_subscriptions{{{j}}})", "subscriptions")],
        "short", "Browser sessions connected to Grafana Live.", legend="list", decimals=0), 8, 7)
    _component_logs(d, "grafana", "Grafana")
    return d


# ============================================================ Telemetry cost

def telemetry_cost():
    d = Dashboard(
        "telemetry-cost", "Platform / Telemetry Volume & Cardinality", "platform/35-telemetry-volume.json",
        "Telemetry is not free: every series, log line, span and profile is stored and queried. This "
        "dashboard shows what each signal costs, who produces it, and what a request costs in telemetry.",
        "platform", tags=["cost", "cardinality"], time_from="now-1h", refresh="30s")

    req = "sum(rate(<H>_count{<APP>}[<ri>]))"
    d.row("Volume right now")
    d.add(stat("Active series", [prom('max(prometheus_tsdb_head_series{job="prometheus"})')], "short",
               "Series in Prometheus. The cardinality alert fires at 500,000.",
               thresholds((None, GREEN), (300000, ORANGE), (500000, RED))), 4, 4)
    d.add(stat("Samples per second", [prom(
        'sum(rate(prometheus_tsdb_head_samples_appended_total{job="prometheus"}[<ri>]))')], "short",
        "Metric samples ingested per second.", INFO), 4, 4)
    d.add(stat("Log volume", [prom('sum(rate(loki_distributor_bytes_received_total{job="loki"}[<ri>]))')],
               "Bps", "Log bytes ingested per second.", INFO), 4, 4)
    d.add(stat("Spans per second", [prom(
        'sum(rate(tempo_distributor_spans_received_total{job="tempo"}[<ri>]))')], "short",
        "Spans ingested per second.", INFO, decimals=1), 4, 4)
    d.add(stat("Trace volume", [prom(
        'sum(rate(tempo_distributor_bytes_received_total{job="tempo"}[<ri>]))')], "Bps",
        "Trace bytes ingested per second.", INFO), 4, 4)
    d.add(stat("Profile volume", [prom("sum(rate(pyroscope_write_sent_bytes_total[<ri>]))")], "Bps",
               "Profile bytes sent to Pyroscope per second.", INFO), 4, 4)

    d.row("Projected per day at the current rate")
    d.add(stat("Samples per day", [prom(
        'sum(rate(prometheus_tsdb_head_samples_appended_total{job="prometheus"}[15m])) * 86400')], "short",
        "Metric samples per day at the rate of the last 15 minutes.", INFO, graph="none"), 6, 4)
    d.add(stat("Log bytes per day", [prom(
        'sum(rate(loki_distributor_bytes_received_total{job="loki"}[15m])) * 86400')], "bytes",
        "Uncompressed log bytes per day at the rate of the last 15 minutes.", INFO, graph="none"), 6, 4)
    d.add(stat("Trace bytes per day", [prom(
        'sum(rate(tempo_distributor_bytes_received_total{job="tempo"}[15m])) * 86400')], "bytes",
        "Trace bytes per day at the rate of the last 15 minutes.", INFO, graph="none"), 6, 4)
    d.add(stat("Profile bytes per day", [prom(
        "sum(rate(pyroscope_write_sent_bytes_total[15m])) * 86400")], "bytes",
        "Profile bytes per day at the rate of the last 15 minutes.", INFO, graph="none"), 6, 4)

    d.row("Metrics: where the cardinality is")
    d.add(bargauge("Series by job", [prom('sort_desc(count by (job) ({job!=""}))', "{{job}}", instant=True)],
                   "short", "Active series per job.", decimals=0), 8, 10)
    d.add(bargauge("Largest metrics", [prom(
        'topk(15, count by (__name__) ({__name__!=""}))', "{{__name__}}", instant=True)],
        "short", "The fifteen metric names with the most series. Histograms dominate because every "
                 "bucket is a series.", decimals=0), 8, 10)
    d.add(bargauge("Largest snip metrics", [prom(
        'topk(15, count by (__name__) ({job="snip"}))', "{{__name__}}", instant=True)],
        "short", "The workload's own metrics by series count: the cardinality the service team controls.",
        decimals=0), 8, 10)
    d.add(timeseries("Active series by source", [
        prom('count({job="snip"})', "snip (OTLP)"), prom('count({job="loadgen"})', "loadgen (OTLP)"),
        prom('count({__name__=~"traces_.+"})', "span metrics and service graph"),
        prom(f"count({{{OBS}}})", "platform self-monitoring"),
        prom('count({job="node"})', "host"), prom('count({__name__=~"slo:.+"})', "SLO recording rules")],
        "short", "Series grouped by where they come from. The platform watching itself is the largest "
                 "share in a stack this small.", stack=True, decimals=0), 12, 8)
    d.add(timeseries("Label cardinality of the request histogram", [
        prom("count(count by (http_route) (<H>_count{<APP>}))", "routes"),
        prom("count(count by (http_response_status_code) (<H>_count{<APP>}))", "status codes"),
        prom("count(count by (http_request_method) (<H>_count{<APP>}))", "methods"),
        prom("count(count by (le) (<H>_bucket{<APP>}))", "buckets"),
        prom("count(<H>_bucket{<APP>})", "bucket series (the product)")],
        "short", "Series = the product of label values. Routes are templates, never raw paths, which is "
                 "what keeps this bounded.", decimals=0, log=True, min_=None), 12, 8)

    d.row("Logs")
    d.add(timeseries("Log bytes by service", [loki(
        'sum by (service_name) (bytes_rate({service_name=~".+"}[$__auto]))', "{{service_name}}")],
        "Bps", "Who produces the log volume.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Log lines by service", [loki(
        'sum by (service_name) (rate({service_name=~".+"}[$__auto]))', "{{service_name}}")],
        "short", "Lines per second by service.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Structured metadata share", [prom(
        'sum(rate(loki_distributor_structured_metadata_bytes_received_total{job="loki"}[<ri>]))'
        ' / sum(rate(loki_distributor_bytes_received_total{job="loki"}[<ri>]))', "share of bytes")],
        "percentunit", "How much of the ingested volume is attributes rather than message text. OTLP "
                       "logs are attribute-heavy by design.", max_=1), 8, 8)

    d.row("Traces")
    d.add(timeseries("Spans by service", [prom(
        "sum by (service) (rate(traces_spanmetrics_calls_total[<ri>]))", "{{service}}")],
        "short", "Spans per second by the service that produced them.", stack=True, legend="list"), 8, 8)
    d.add(timeseries("Bytes per span", [prom(
        'sum(rate(tempo_distributor_bytes_received_total{job="tempo"}[<ri>]))'
        ' / sum(rate(tempo_distributor_spans_received_total{job="tempo"}[<ri>]))', "bytes per span")],
        "bytes", "Average size of a span. Attributes and events make spans bigger."), 8, 8)
    d.add(timeseries("Series generated from spans", [prom(
        'sum(tempo_metrics_generator_registry_active_series{job="tempo"})', "active series")],
        "short", "Span metrics and service-graph series Tempo maintains in Prometheus."), 8, 8)

    d.row("Unit cost: telemetry per request served")
    d.add(stat("Spans per request", [prom(
        f'sum(rate(tempo_distributor_spans_received_total{{job="tempo"}}[<ri>])) / {req}')], "none",
        "Spans produced for each request the service handles, across client and server.", INFO,
        decimals=1), 6, 5)
    d.add(stat("Log bytes per request", [prom(
        f'sum(rate(loki_distributor_bytes_received_total{{job="loki"}}[<ri>])) / {req}')], "bytes",
        "Log bytes ingested for each request served, including the platform's own logs.", INFO,
        decimals=0), 6, 5)
    d.add(stat("Trace bytes per request", [prom(
        f'sum(rate(tempo_distributor_bytes_received_total{{job="tempo"}}[<ri>])) / {req}')], "bytes",
        "Trace bytes ingested for each request served.", INFO, decimals=0), 6, 5)
    d.add(stat("Samples per request", [prom(
        f'sum(rate(prometheus_tsdb_head_samples_appended_total{{job="prometheus"}}[<ri>])) / {req}')], "none",
        "Metric samples ingested per request served. Unlike logs and traces, metric volume does not "
        "grow with traffic, so this falls as load rises.", INFO, decimals=1), 6, 5)
    return d


# ====================================================================== Host

def host():
    n = 'job="node"'
    d = Dashboard(
        "host", "Platform / Host (USE)", "platform/40-host.json",
        "Utilisation, saturation and errors of the machine everything runs on, from the collector's "
        "embedded node exporter. On Docker Desktop this is the Linux VM, not the Windows or macOS host.",
        "platform", tags=["host", "use"])

    cores = f'count(count by (cpu) (node_cpu_seconds_total{{{n}}}))'
    d.row("Utilisation")
    d.add(gauge("CPU", [prom(
        f'1 - avg(rate(node_cpu_seconds_total{{{n}, mode="idle"}}[<ri>]))')], "percentunit",
        "Share of CPU time not idle, across all cores.", USED), 4, 6)
    d.add(gauge("Memory", [prom(
        f"1 - max(node_memory_MemAvailable_bytes{{{n}}} / node_memory_MemTotal_bytes{{{n}}})")], "percentunit",
        "Memory that is not available for new allocations.", USED), 4, 6)
    d.add(gauge("Disk", [prom(
        f"1 - min(node_filesystem_avail_bytes{{{REAL_FS}}} / node_filesystem_size_bytes{{{REAL_FS}}})")],
        "percentunit", "Fullest real filesystem.", USED), 4, 6)
    d.add(stat("Load per core (1m)", [prom(f"max(node_load1{{{n}}}) / {cores}")], "none",
               "1-minute load average divided by the number of cores. Above 1 means work is queueing "
               "for CPU.", thresholds((None, GREEN), (0.8, ORANGE), (1.5, RED)), decimals=2), 4, 6)
    d.add(stat("Cores / memory", [prom(cores, "cores", instant=True),
                                  prom(f"max(node_memory_MemTotal_bytes{{{n}}}) / 2^30", "GiB", instant=True)],
               "none", "Size of the machine: CPU cores and total memory in GiB.", INFO, graph="none",
               decimals=0, text="value_and_name"), 4, 6)
    d.add(stat("Uptime", [prom(f"max(time() - node_boot_time_seconds{{{n}}})", instant=True)], "dtdurations",
               "Time since the machine booted.", INFO, graph="none", decimals=1), 4, 3)
    d.add(stat("Clock steps (15m)", [prom(f"max(changes(node_boot_time_seconds{{{n}}}[15m]))")], "none",
               "Times the wall clock was stepped in the last 15 minutes. Boot time is wall-clock time "
               "minus uptime, so it moves only when the clock jumps. Anything but zero means "
               "timestamps across the stack cannot be trusted: samples are rejected as out of order "
               "and rule evaluations are skipped.", thresholds((None, GREEN), (1, ORANGE), (3, RED)),
               "background", decimals=0), 4, 3)

    d.row("CPU")
    d.add(timeseries("CPU by mode", [prom(
        f'sum by (mode) (rate(node_cpu_seconds_total{{{n}, mode!="idle"}}[<ri>])) / scalar({cores})', "{{mode}}")],
        "percentunit", "CPU time by mode as a share of all cores. `iowait` is CPU idle because of slow "
                       "disk; `steal` is CPU taken by the hypervisor.", stack=True, max_=1, legend="list"), 8, 8)
    d.add(timeseries("Load average", [
        prom(f"max(node_load1{{{n}}})", "1m"), prom(f"max(node_load5{{{n}}})", "5m"),
        prom(f"max(node_load15{{{n}}})", "15m"), prom(cores, "cores")],
        "short", "Runnable and uninterruptible tasks. Load above the core count is saturation.",
        overrides=[dashed("cores", RED)], legend="list"), 8, 8)
    d.add(timeseries("Pressure stall (PSI)", [
        prom(f"max(rate(node_pressure_cpu_waiting_seconds_total{{{n}}}[<ri>]))", "cpu: some waiting"),
        prom(f"max(rate(node_pressure_memory_waiting_seconds_total{{{n}}}[<ri>]))", "memory: some waiting"),
        prom(f"max(rate(node_pressure_memory_stalled_seconds_total{{{n}}}[<ri>]))", "memory: all stalled"),
        prom(f"max(rate(node_pressure_io_waiting_seconds_total{{{n}}}[<ri>]))", "io: some waiting"),
        prom(f"max(rate(node_pressure_io_stalled_seconds_total{{{n}}}[<ri>]))", "io: all stalled")],
        "percentunit", "Share of time tasks were stalled waiting for a resource. This measures "
                       "saturation directly, where utilisation only hints at it.", legend="list",
        soft_max=0.05), 8, 8)

    d.row("Memory")
    d.add(timeseries("Memory breakdown", [
        prom(f"max(node_memory_MemTotal_bytes{{{n}}} - node_memory_MemAvailable_bytes{{{n}}})", "used"),
        prom(f"max(node_memory_Cached_bytes{{{n}}} + node_memory_Buffers_bytes{{{n}}})", "cache and buffers"),
        prom(f"max(node_memory_MemFree_bytes{{{n}}})", "free"),
        prom(f"max(node_memory_MemTotal_bytes{{{n}}})", "total")],
        "bytes", "Used memory, reclaimable page cache and free memory against the total.",
        overrides=[dashed("total", RED)], legend="list"), 8, 8)
    d.add(timeseries("Swap and paging", [
        prom(f"max(node_memory_SwapTotal_bytes{{{n}}} - node_memory_SwapFree_bytes{{{n}}})", "swap used"),],
        "bytes", "Swap in use. A machine that is swapping is out of memory in every way that matters "
                 "for latency.", legend="list"), 8, 8)
    d.add(timeseries("Major page faults and OOM kills", [
        prom(f"max(rate(node_vmstat_pgmajfault{{{n}}}[<ri>]))", "major faults/s"),
        prom(f"max(increase(node_vmstat_oom_kill{{{n}}}[$__rate_interval]))", "OOM kills")],
        "short", "Major faults read from disk to satisfy a memory access. An OOM kill is the kernel "
                 "ending a process to reclaim memory.", overrides=[color("OOM kills", RED)], legend="list"), 8, 8)

    d.row("Disk")
    d.add(table("Filesystems", [
        prom(f"max by (mountpoint, fstype, device) (node_filesystem_size_bytes{{{REAL_FS}}})", instant=True,
             fmt="table"),
        prom(f"max by (mountpoint, fstype, device) (node_filesystem_avail_bytes{{{REAL_FS}}})", instant=True,
             fmt="table"),
        prom(f"max by (mountpoint, fstype, device) (1 - node_filesystem_avail_bytes{{{REAL_FS}}}"
             f" / node_filesystem_size_bytes{{{REAL_FS}}})", instant=True, fmt="table")],
        [("mountpoint", "Mount point", {}), ("device", "Device", {"width": 130}), ("fstype", "Type", {"width": 70}),
         ("Value #A", "Size", {"unit": "bytes", "decimals": 1, "width": 90}),
         ("Value #B", "Available", {"unit": "bytes", "decimals": 1, "width": 100}),
         ("Value #C", "Used", {"unit": "percentunit", "decimals": 1, "width": 140, "cell": "gauge",
                               "min": 0, "max": 1, "scheme": "continuous-GrYlRd"})],
        "Real filesystems visible to the collector. Docker Desktop mounts the same volume at several "
        "paths, so rows can repeat.", sort="Used"), 10, 9)
    d.add(timeseries("Disk throughput", [
        prom(f"sum by (device) (rate(node_disk_read_bytes_total{{{n}}}[<ri>]))", "read {{device}}"),
        prom(f"sum by (device) (rate(node_disk_written_bytes_total{{{n}}}[<ri>]))", "write {{device}}")],
        "Bps", "Bytes read and written per device.", legend="list"), 7, 9)
    d.add(timeseries("Disk busy time", [prom(
        f"max by (device) (rate(node_disk_io_time_seconds_total{{{n}}}[<ri>]))", "{{device}}")],
        "percentunit", "Share of time each device had I/O in progress. Near 100% the device is "
                       "saturated.", max_=1, legend="list"), 7, 9)

    d.row("Network and kernel")
    d.add(timeseries("Network throughput", [
        prom(f'sum by (device) (rate(node_network_receive_bytes_total{{{n}, device!="lo"}}[<ri>])) * 8',
             "receive {{device}}"),
        prom(f'sum by (device) (rate(node_network_transmit_bytes_total{{{n}, device!="lo"}}[<ri>])) * 8',
             "transmit {{device}}")],
        "bps", "Bits per second received and transmitted, excluding loopback.", legend="list"), 8, 8)
    d.add(timeseries("Network errors and drops", [
        prom(f"sum(rate(node_network_receive_errs_total{{{n}}}[<ri>]))", "receive errors"),
        prom(f"sum(rate(node_network_transmit_errs_total{{{n}}}[<ri>]))", "transmit errors"),
        prom(f"sum(rate(node_network_receive_drop_total{{{n}}}[<ri>]))", "receive drops"),
        prom(f"sum(rate(node_network_transmit_drop_total{{{n}}}[<ri>]))", "transmit drops")],
        "pps", "The E in USE for the network. All four should be zero.", legend="list", soft_max=1), 8, 8)
    d.add(timeseries("Scheduler", [
        prom(f"max(node_procs_running{{{n}}})", "running"),
        prom(f"max(node_procs_blocked{{{n}}})", "blocked on I/O"),
        prom(f"max(rate(node_context_switches_total{{{n}}}[<ri>])) / 1000", "context switches (k/s)"),
        prom(f"max(rate(node_forks_total{{{n}}}[<ri>]))", "forks/s")],
        "short", "Processes runnable and blocked, context switches and process creation.",
        legend="list"), 8, 8)
    return d


# ========================================================= Component runtime

def platform_runtime():
    j = 'job="$component"'
    d = Dashboard(
        "platform-runtime", "Platform / Component Runtime", "platform/45-component-runtime.json",
        "Go runtime and process metrics for any scraped component of the stack, from the classic "
        "Prometheus client metrics each one exposes. For the workload, which reports OpenTelemetry "
        "runtime metrics instead, use Snip / Runtime & Resources.",
        "platform", tags=["runtime"],
        variables=[query_var("component", "Component", f"label_values(go_goroutines{{{OBS}}}, job)",
                             multi=False, default="prometheus")])

    d.row("$component")
    d.add(stat("Scrape", [prom(f"max(up{{{j}}})", instant=True)], "none",
               "Whether Prometheus can scrape this component.", colour="background", graph="none",
               mappings=UP_DOWN), 4, 4)
    d.add(stat("Uptime", [prom(f"max(time() - process_start_time_seconds{{{j}}})", instant=True)], "dtdurations",
               "Time since the process started.", INFO, graph="none", decimals=1), 4, 4)
    d.add(stat("Go version", [prom(f"max by (version) (go_info{{{j}}})", "{{version}}", instant=True)], "none",
               "Go toolchain the component was built with.", INFO, graph="none", text="name"), 4, 4)
    d.add(stat("CPU cores", [prom(f"sum(rate(process_cpu_seconds_total{{{j}}}[<ri>]))")], "none",
               "CPU cores in use.", thresholds((None, GREEN), (1, ORANGE), (2, RED)), decimals=3), 4, 4)
    d.add(stat("Resident memory", [prom(f"max(process_resident_memory_bytes{{{j}}})")], "bytes",
               "Physical memory held by the process.", thresholds((None, GREEN), (1e9, ORANGE), (2e9, RED))), 4, 4)
    d.add(stat("Goroutines", [prom(f"max(go_goroutines{{{j}}})")], "short",
               "Live goroutines.", thresholds((None, GREEN), (5000, ORANGE), (20000, RED))), 4, 4)

    d.row("CPU and memory")
    d.add(timeseries("CPU", [prom(f"sum(rate(process_cpu_seconds_total{{{j}}}[<ri>]))", "cores")], "none",
                     "CPU cores consumed (user and system).", decimals=3), 8, 8)
    d.add(timeseries("Memory", [
        prom(f"max(process_resident_memory_bytes{{{j}}})", "resident (RSS)"),
        prom(f"max(go_memstats_heap_inuse_bytes{{{j}}})", "heap in use"),
        prom(f"max(go_memstats_heap_alloc_bytes{{{j}}})", "heap allocated"),
        prom(f"max(go_memstats_next_gc_bytes{{{j}}})", "next GC target")],
        "bytes", "What the OS sees (RSS) against what the Go heap holds. The heap is collected when "
                 "it reaches the next GC target.", overrides=[dashed("next GC target", GREY)]), 8, 8)
    d.add(timeseries("Allocation rate", [
        prom(f"sum(rate(go_memstats_alloc_bytes_total{{{j}}}[<ri>]))", "bytes allocated")],
        "Bps", "Heap bytes allocated per second. Allocation is what makes the garbage collector work."), 8, 8)

    d.row("Garbage collection and concurrency")
    d.add(timeseries("GC pause", [
        prom(f'max(go_gc_duration_seconds{{{j}, quantile="0.5"}})', "median"),
        prom(f'max(go_gc_duration_seconds{{{j}, quantile=~"1|1.0"}})', "max")],
        "s", "Stop-the-world pause per collection. Pauses add directly to tail latency."), 8, 8)
    d.add(timeseries("GC frequency", [
        prom(f"sum(rate(go_gc_duration_seconds_count{{{j}}}[<ri>]))", "collections/s")],
        "ops", "Garbage collections per second."), 8, 8)
    d.add(timeseries("Goroutines and threads", [
        prom(f"max(go_goroutines{{{j}}})", "goroutines"), prom(f"max(go_threads{{{j}}})", "OS threads")],
        "short", "Goroutines should be stable under steady load. Threads grow when goroutines block "
                 "in system calls."), 8, 8)
    d.add(timeseries("File descriptors", [
        prom(f"max(process_open_fds{{{j}}})", "open"), prom(f"max(process_max_fds{{{j}}})", "limit")],
        "short", "Open descriptors against the limit (log scale).", log=True, min_=None,
        overrides=[dashed("limit", RED)]), 8, 8)
    d.add(timeseries("Heap objects", [prom(f"max(go_memstats_heap_objects{{{j}}})", "live objects")],
                     "short", "Objects on the heap. The garbage collector's work scales with this."), 8, 8)
    d.add(timeseries("Network I/O", [
        prom(f"sum(rate(process_network_receive_bytes_total{{{j}}}[<ri>]))", "received"),
        prom(f"sum(rate(process_network_transmit_bytes_total{{{j}}}[<ri>]))", "transmitted")],
        "Bps", "Bytes the process receives and sends."), 8, 8)

    d.row("Logs")
    d.add(logs("$component warnings and errors", '{service_name="$component"} | detected_level=~"warn|error"',
               "What the selected component is complaining about."), 24, 9)
    return d


DASHBOARDS = [stack, otel_pipeline, prometheus, loki_dashboard, tempo, pyroscope, grafana, telemetry_cost, host,
              platform_runtime]
