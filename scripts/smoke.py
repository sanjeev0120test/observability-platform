#!/usr/bin/env python3
"""End-to-end verification of a running stack (`docker compose up -d --build`).

It proves the things a screenshot cannot:

  1. every component is ready and every scrape target and probe is up
  2. every recording and alerting rule evaluates, every SLO has data, and the
     alerting pipeline is alive (Watchdog reaches Alertmanager)
  3. every query on every dashboard is valid against the live backends, and
     which ones currently return no data
  4. the OpenTelemetry pipeline delivers all three signals without loss
  5. the signals are correlated: a log record's trace_id resolves to a trace,
     metrics carry trace exemplars, traces produce a service graph, and the
     service has profiles

Exit code is non-zero if anything is broken. Standard library only.

    python scripts/smoke.py                # check now
    python scripts/smoke.py --wait 180     # wait up to 180s for the stack to become ready first
    python scripts/smoke.py --strict       # also fail on panels that return no data but should
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHBOARDS = ROOT / "observability" / "grafana" / "dashboards"
sys.path.insert(0, str(ROOT))

GRAFANA, PROM, LOKI, TEMPO, PYRO, AM, ALLOY = (
    f"http://127.0.0.1:{p}" for p in (3000, 9090, 3100, 3200, 4040, 9093, 12345))
HEALTH = {
    "snip": "http://127.0.0.1:8080/readyz",
    "alloy": f"{ALLOY}/-/ready",
    "prometheus": f"{PROM}/-/ready",
    "alertmanager": f"{AM}/-/ready",
    "loki": f"{LOKI}/ready",
    "tempo": f"{TEMPO}/ready",
    "pyroscope": f"{PYRO}/ready",
    "grafana": f"{GRAFANA}/api/health",
}

# Grafana variables and macros, replaced with representative values.
WINDOW = 15 * 60
SUBSTITUTIONS = {
    "$__rate_interval": "1m", "$__range_s": str(WINDOW), "$__range": "15m", "$__auto": "1m",
    "$__interval_ms": "60000", "$__interval": "1m",
    "$route": ".*", "$endpoint": "/r/{code}", "$service": ".+", "$level": ".+", "$search": "",
    "$job": "snip", "$component": "prometheus", "$profile_service": "snip", "$target": ".+",
    "$slo_service": "snip", "$slo_name": "availability",
}

# Panels that are empty when the system is healthy. Everything else that
# returns no data is reported, and fails the run under --strict.
EMPTY_WHEN_HEALTHY = (
    "alert", "Alert", "firing", "Firing", "Failed", "failed", "errors", "Errors", "error", "panic",
    "Slow", "slow", "Discarded", "discarded", "Rejected", "rejected", "warnings", "Warnings", "Budget lasts",
    "Link store full in", "Lifecycle", "What the client saw", "unknown paths", "Aborted", "limit",
    "Top warning", "Failures by", "Disallowed", "log records by level", "Datasource query latency",
)

# Queries that select only failures return nothing until something fails.
FAILURE_SELECTORS = ('"5.."', 'detected_level="error"', "status=error", "status = error", "STATUS_CODE_ERROR",
                     '_result="error"', "server_error", "network_error")

failures: list[str] = []


def get(url: str, params: dict | None = None, timeout: float = 30):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        body = resp.read().decode()
    try:
        return json.loads(body)
    except ValueError:
        return body


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'ok  ' if ok else 'FAIL'} {name}{' - ' + detail if detail else ''}")
    if not ok:
        failures.append(f"{name} {detail}".strip())
    return ok


def attempt(name: str, fn):
    try:
        return fn()
    except urllib.error.HTTPError as e:
        check(name, False, f"HTTP {e.code}: {e.read().decode()[:300]}")
    except Exception as e:  # noqa: BLE001 - report anything as a failure
        check(name, False, f"{type(e).__name__}: {e}")
    return None


def substitute(expr: str) -> str:
    for key in sorted(SUBSTITUTIONS, key=len, reverse=True):
        expr = expr.replace(key, SUBSTITUTIONS[key])
    return expr


def prom_query(expr: str) -> list:
    return get(f"{PROM}/api/v1/query", {"query": expr})["data"]["result"]


def prom_value(expr: str) -> float | None:
    result = prom_query(expr)
    return float(result[0]["value"][1]) if result else None


def snip_cpu_ticks() -> int:
    """CPU time (ns) Pyroscope holds for the service over the last 15 minutes."""
    data = get(f"{PYRO}/pyroscope/render", {
        "query": 'process_cpu:cpu:nanoseconds:cpu:nanoseconds{service_name="snip"}',
        "from": "now-15m", "until": "now", "format": "json"})
    return data.get("flamebearer", {}).get("numTicks", 0)


def wait_until_ready(seconds: int) -> None:
    """Block until every component answers and telemetry is flowing."""
    deadline = time.time() + seconds
    pending = dict(HEALTH)
    while pending and time.time() < deadline:
        for name, url in list(pending.items()):
            try:
                get(url, timeout=3)
                del pending[name]
            except Exception:  # noqa: BLE001
                pass
        if pending:
            time.sleep(2)
    # Readiness is not the same as having data: wait for the first scrape of
    # every target, the first OTLP metrics, the first rule evaluations, the
    # first service-graph edge, the first profile and the first alert to
    # travel from Prometheus to Alertmanager.
    probes = {
        "first scrape of every target": lambda: all(
            t["health"] != "unknown" for t in get(f"{PROM}/api/v1/targets")["data"]["activeTargets"] or [{"health": "unknown"}]),
        "application metrics over OTLP": 'count(http_server_request_duration_seconds_count{job="snip"})',
        "SLO recording rules": "count(slo:burn_rate:ratio_rate5m)",
        "span metrics": "count(traces_spanmetrics_calls_total)",
        "service graph": 'count(traces_service_graph_request_total{client="loadgen", server="snip"})',
        "CPU profile of the service": lambda: snip_cpu_ticks() > 0,
        "black-box probes": 'count(probe_success{job="probe"} == 1) >= 9',
        "Watchdog delivered to Alertmanager": lambda: any(
            a["labels"]["alertname"] == "Watchdog" for a in get(f"{AM}/api/v2/alerts")),
    }
    while probes and time.time() < deadline:
        for name, probe in list(probes.items()):
            try:
                if probe() if callable(probe) else prom_query(probe):
                    del probes[name]
            except Exception:  # noqa: BLE001
                pass
        if probes:
            time.sleep(3)
    waited = seconds - max(0, int(deadline - time.time()))
    missing = list(pending) + list(probes)
    print(f"waited {waited}s for the stack" + (f"; still missing: {missing}" if missing else ""))


def components():
    print("\n[1] components")
    for name, url in HEALTH.items():
        attempt(name, lambda: check(f"{name} is ready", get(url, timeout=5) is not None))

    targets = attempt("targets", lambda: get(f"{PROM}/api/v1/targets")["data"]["activeTargets"]) or []
    down = sorted({f"{t['labels']['job']}/{t['labels'].get('target', t['labels']['instance'])}"
                   for t in targets if t["health"] != "up"})
    check(f"prometheus scrape targets ({len(targets)})", bool(targets) and not down, f"down: {down}" if down else "")
    probes = attempt("probes", lambda: prom_query('probe_success{job="probe"}')) or []
    failing = sorted(r["metric"]["target"] for r in probes if r["value"][1] != "1")
    check(f"black-box probes ({len(probes)})", bool(probes) and not failing,
          f"failing: {failing}" if failing else "")


def rules():
    print("\n[2] rules, SLOs and alerting")
    from slo.definitions import SLOS

    groups = attempt("rules", lambda: get(f"{PROM}/api/v1/rules")["data"]["groups"]) or []
    all_rules = [r for g in groups for r in g["rules"]]
    bad = [f"{r['name']}: {r.get('lastError', '')}" for r in all_rules if r.get("health") not in ("ok", "unknown")]
    recording = sum(1 for r in all_rules if r["type"] == "recording")
    check(f"{recording} recording + {len(all_rules) - recording} alerting rules healthy",
          bool(all_rules) and not bad, "; ".join(bad[:5]))

    have = {(r["metric"]["service"], r["metric"]["slo"])
            for r in attempt("slo series", lambda: prom_query("slo:burn_rate:ratio_rate5m")) or []}
    missing = sorted(f"{s.service}/{s.name}" for s in SLOS if (s.service, s.name) not in have)
    check(f"every SLO has a burn rate ({len(SLOS)} defined)", not missing, f"no data: {missing}" if missing else "")

    firing = sorted({r["name"] for r in all_rules if r["type"] == "alerting" and r.get("state") == "firing"})
    check("Watchdog is firing (the alerting pipeline is alive)", "Watchdog" in firing)
    alerts = attempt("alertmanager", lambda: get(f"{AM}/api/v2/alerts")) or []
    names = {a["labels"]["alertname"] for a in alerts}
    check("Alertmanager received the Watchdog from Prometheus", "Watchdog" in names)
    limit = prom_value('max(snip_links_limit{job="snip"})')
    cache = prom_value('max(snip_cache_limit{job="snip"})')
    check("the link store exports its limit", limit == 100000, f"{limit}")
    check("the redirect cache exports its limit", cache == 5000, f"{cache}")
    print(f"       firing right now: {[n for n in firing if n != 'Watchdog'] or 'nothing but the Watchdog'}")


def run_target(target: dict) -> int:
    """Run one dashboard target against its backend; return the number of results."""
    kind = target["datasource"]["type"]
    now = time.time()
    if kind == "prometheus":
        return len(prom_query(substitute(target["expr"])))
    if kind == "loki":
        expr = substitute(target["expr"])
        if target.get("queryType") == "instant":
            return len(get(f"{LOKI}/loki/api/v1/query", {"query": expr, "limit": 5})["data"]["result"])
        data = get(f"{LOKI}/loki/api/v1/query_range", {
            "query": expr, "start": int((now - WINDOW) * 1e9), "end": int(now * 1e9), "limit": 5, "step": "60"})
        return len(data["data"]["result"])
    if kind == "tempo":
        if target.get("queryType") == "serviceMap":
            return len(prom_query("traces_service_graph_request_total"))
        data = get(f"{TEMPO}/api/search", {
            "q": substitute(target["query"]), "limit": 5, "start": int(now - WINDOW), "end": int(now)})
        return len(data.get("traces", []))
    if kind == "grafana-pyroscope-datasource":
        query = target["profileTypeId"] + substitute(target["labelSelector"])
        data = get(f"{PYRO}/pyroscope/render", {"query": query, "from": "now-15m", "until": "now", "format": "json"})
        return 1 if data.get("flamebearer", {}).get("numTicks", 0) > 0 else 0
    raise ValueError(f"unknown datasource type {kind}")


def dashboards(strict: bool):
    print("\n[3] dashboard queries against the live backends")
    total = errors = panels = 0
    expected_empty: list[str] = []
    unexpected_empty: list[str] = []
    files = sorted(DASHBOARDS.rglob("*.json"))
    for path in files:
        model = json.loads(path.read_text(encoding="utf-8"))
        n = bad = 0
        for panel in model["panels"]:
            targets = panel.get("targets", [])
            panels += bool(targets)
            for target in targets:
                n += 1
                label = f"{model['title']} / {panel['title']} [{target['refId']}]"
                try:
                    if run_target(target) == 0:
                        query = target.get("expr") or target.get("query") or ""
                        healthy = (any(word in panel["title"] or word in target.get("legendFormat", "")
                                       for word in EMPTY_WHEN_HEALTHY)
                                   or any(selector in query for selector in FAILURE_SELECTORS))
                        (expected_empty if healthy else unexpected_empty).append(label)
                except urllib.error.HTTPError as e:
                    bad += 1
                    check(label, False, f"HTTP {e.code}: {e.read().decode()[:300]}")
                except Exception as e:  # noqa: BLE001
                    bad += 1
                    check(label, False, f"{type(e).__name__}: {e}")
        total, errors = total + n, errors + bad
        check(f"{model['title']}: {n} queries valid", bad == 0)
    print(f"\n       {len(files)} dashboards, {panels} panels, {total} queries: {errors} invalid, "
          f"{len(unexpected_empty)} unexpectedly empty, {len(expected_empty)} empty because nothing is wrong")
    for label in unexpected_empty:
        print(f"       (no data) {label}")
    if strict:
        check("no panel is unexpectedly empty", not unexpected_empty, f"{len(unexpected_empty)} panels")

    print("\n[4] Grafana")
    found = attempt("grafana search", lambda: get(f"{GRAFANA}/api/search", {"tag": "sre-suite", "limit": 500})) or []
    check(f"Grafana provisioned {len(found)} of {len(files)} dashboards", len(found) == len(files))
    # Depending on the Grafana version this returns the dashboard itself or a redirect to it.
    home = attempt("home", lambda: get(f"{GRAFANA}/api/dashboards/home")) or {}
    check("the home dashboard is SRE Home",
          home.get("dashboard", {}).get("uid") == "sre-home" or home.get("redirectUri", "").endswith("/sre-home"))
    for uid in ("prometheus", "loki", "pyroscope"):
        res = attempt(f"datasource {uid}", lambda: get(f"{GRAFANA}/api/datasources/uid/{uid}/health"))
        if res is not None:
            check(f"datasource {uid}", res.get("status") == "OK", str(res.get("message", ""))[:80])
    # The Tempo plugin has no health endpoint; reach it through Grafana's proxy instead.
    res = attempt("datasource tempo", lambda: get(f"{GRAFANA}/api/datasources/proxy/uid/tempo/api/echo"))
    if res is not None:
        check("datasource tempo", "echo" in str(res), "reachable through the Grafana proxy")


def pipeline():
    print("\n[5] OpenTelemetry pipeline")
    for signal, name in (("spans", "traces"), ("metric_points", "metrics"), ("log_records", "logs")):
        def delivered(signal=signal, name=name):
            accepted = prom_value(f"sum(increase(otelcol_receiver_accepted_{signal}_total[5m]))") or 0
            sent = prom_value(f"sum(increase(otelcol_exporter_sent_{signal}_total[5m]))") or 0
            lost = prom_value(
                f"(sum(increase(otelcol_receiver_refused_{signal}_total[5m])) or vector(0))"
                f" + (sum(increase(otelcol_exporter_send_failed_{signal}_total[5m])) or vector(0))") or 0
            check(f"{name}: collector accepted and exported with no loss", accepted > 0 and sent > 0 and lost == 0,
                  f"{accepted:.0f} accepted, {sent:.0f} sent, {lost:.0f} lost in 5m")
        attempt(name, delivered)

    def resource():
        info = prom_query('target_info{job="snip"}')
        labels = info[0]["metric"] if info else {}
        want = ("service_version", "deployment_environment_name", "telemetry_sdk_name", "host_name")
        missing = [k for k in want if k not in labels]
        check("resource attributes reach Prometheus as target_info", bool(info) and not missing,
              f"missing {missing}" if missing else
              f"service.version={labels['service_version']}, sdk={labels.get('telemetry_sdk_version')}")
    attempt("resource", resource)

    def freshness():
        age = prom_value('time() - max(timestamp(process_uptime_seconds{job="snip"}))')
        check("application metrics are fresh", age is not None and age < 45, f"newest sample is {age:.0f}s old")
    attempt("freshness", freshness)


def correlation():
    print("\n[6] signal correlation")
    now = time.time()

    def log_to_trace():
        # Look a little into the past so the trace has reached Tempo.
        data = get(f"{LOKI}/loki/api/v1/query_range", {
            "query": '{service_name="snip"} | trace_id!="" | http_route!=""',
            "start": int((now - 180) * 1e9), "end": int((now - 30) * 1e9), "limit": 1})
        streams = data["data"]["result"]
        if not check("application logs arrive over OTLP with trace context", bool(streams)):
            return
        trace_id = streams[0]["stream"]["trace_id"]
        trace = get(f"{TEMPO}/api/traces/{trace_id}")
        spans = sum(len(ss.get("spans", [])) for b in trace.get("batches", []) for ss in b.get("scopeSpans", []))
        check(f"log record -> trace {trace_id[:16]}... resolves in Tempo", spans > 0, f"{spans} spans")

    def exemplars():
        data = get(f"{PROM}/api/v1/query_exemplars", {
            "query": 'http_server_request_duration_seconds_bucket{job="snip"}', "start": now - 300, "end": now})
        found = [e for s in data["data"] for e in s["exemplars"]]
        check("request latency histogram carries trace exemplars",
              bool(found) and "trace_id" in found[0]["labels"], f"{len(found)} exemplars in the last 5m")
        if not found:
            return
        trace_id = found[0]["labels"]["trace_id"]
        trace = get(f"{TEMPO}/api/traces/{trace_id}")
        spans = sum(len(ss.get("spans", [])) for b in trace.get("batches", []) for ss in b.get("scopeSpans", []))
        check("exemplar trace resolves in Tempo", spans > 0, f"{spans} spans")

    def service_graph():
        edges = sorted(f"{r['metric'].get('client')}->{r['metric'].get('server')}"
                       for r in prom_query("sum by (client, server) (traces_service_graph_request_total)"))
        check("service graph is derived from traces", "loadgen->snip" in edges, ", ".join(edges))

    def profiles():
        ticks = snip_cpu_ticks()
        check("the service has CPU profiles in Pyroscope", ticks > 0, f"{ticks / 1e9:.2f} CPU-seconds sampled")

    attempt("log to trace", log_to_trace)
    attempt("exemplars", exemplars)
    attempt("service graph", service_graph)
    attempt("profiles", profiles)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                        help="wait up to this long for the stack to become ready before checking")
    parser.add_argument("--strict", action="store_true",
                        help="fail when a panel that should have data returns none")
    args = parser.parse_args()

    if args.wait:
        wait_until_ready(args.wait)
    components()
    rules()
    dashboards(args.strict)
    pipeline()
    correlation()
    print()
    if failures:
        print(f"FAILED: {len(failures)} problem(s)")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("PASSED: the stack is healthy, every dashboard query is valid, telemetry is delivered and correlated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
