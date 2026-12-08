#!/usr/bin/env python3
"""End-to-end smoke test for a running stack (`docker compose up -d`).

It proves the things a screenshot cannot:

  1. every component is healthy and every scrape target is up
  2. all recording and alerting rules evaluate without error
  3. every query on every dashboard is valid against the live backends
     (and reports which ones currently return no data)
  4. the three signals are actually correlated: a trace_id found in a log
     line resolves to a trace in Tempo, and metrics carry trace exemplars

Exit code is non-zero if anything is broken. Standard library only.

    python scripts/smoke.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DASHBOARDS = ROOT / "observability" / "grafana" / "dashboards"

GRAFANA, PROM, LOKI, TEMPO = (f"http://127.0.0.1:{p}" for p in (3000, 9090, 3100, 3200))
HEALTH = {
    "snip": "http://127.0.0.1:8080/healthz",
    "grafana": f"{GRAFANA}/api/health",
    "prometheus": f"{PROM}/-/ready",
    "alertmanager": "http://127.0.0.1:9093/-/ready",
    "loki": f"{LOKI}/ready",
    "tempo": f"{TEMPO}/ready",
    "alloy": "http://127.0.0.1:12345/-/ready",
}

# Grafana variables/macros replaced with representative values.
SUBSTITUTIONS = {
    "$__rate_interval": "1m", "$__range": "15m", "$__auto": "1m", "$__interval": "1m",
    "$route": ".*", "$service": ".+", "$level": ".+", "$search": "", "$job": "snip",
}

failures: list[str] = []


def get(url: str, params: dict | None = None, timeout: float = 20):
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


def components():
    print("\n[1] component health")
    for name, url in HEALTH.items():
        attempt(name, lambda: check(name, get(url, timeout=5) is not None))

    targets = attempt("targets", lambda: get(f"{PROM}/api/v1/targets")["data"]["activeTargets"]) or []
    down = [t["labels"]["job"] for t in targets if t["health"] != "up"]
    check(f"prometheus scrape targets ({len(targets)})", bool(targets) and not down, f"down: {down}" if down else "")


def rules():
    print("\n[2] rules")
    groups = attempt("rules", lambda: get(f"{PROM}/api/v1/rules")["data"]["groups"]) or []
    all_rules = [r for g in groups for r in g["rules"]]
    bad = [f"{r['name']}: {r.get('lastError', '')}" for r in all_rules if r.get("health") not in ("ok", "unknown")]
    recording = sum(1 for r in all_rules if r["type"] == "recording")
    check(f"{recording} recording + {len(all_rules) - recording} alerting rules healthy",
          bool(all_rules) and not bad, "; ".join(bad))
    firing = [r["name"] for r in all_rules if r["type"] == "alerting" and r.get("state") == "firing"]
    print(f"       firing right now: {sorted(set(firing)) or 'none'}")


def run_target(target: dict) -> int | None:
    """Run one dashboard target; return the number of results (None on error)."""
    kind = target["datasource"]["type"]
    if kind == "prometheus":
        data = get(f"{PROM}/api/v1/query", {"query": substitute(target["expr"])})
        return len(data["data"]["result"])
    if kind == "loki":
        expr = substitute(target["expr"])
        now = time.time_ns()
        data = get(f"{LOKI}/loki/api/v1/query_range",
                   {"query": expr, "start": now - 15 * 60 * 10**9, "end": now, "limit": 5, "step": "60"})
        return len(data["data"]["result"])
    if kind == "tempo":
        if target.get("queryType") == "serviceMap":
            data = get(f"{PROM}/api/v1/query", {"query": "traces_service_graph_request_total"})
            return len(data["data"]["result"])
        now = int(time.time())
        data = get(f"{TEMPO}/api/search",
                   {"q": substitute(target["query"]), "limit": 5, "start": now - 900, "end": now})
        return len(data.get("traces", []))
    raise ValueError(f"unknown datasource type {kind}")


def dashboards():
    print("\n[3] dashboard queries against live backends")
    total = errors = 0
    empty: list[str] = []
    for path in sorted(DASHBOARDS.rglob("*.json")):
        model = json.loads(path.read_text(encoding="utf-8"))
        n = bad = 0
        for panel in model["panels"]:
            for target in panel.get("targets", []):
                n += 1
                label = f"{model['title']} / {panel['title']} [{target['refId']}]"
                try:
                    if run_target(target) == 0:
                        empty.append(label)
                except urllib.error.HTTPError as e:
                    bad += 1
                    check(label, False, f"HTTP {e.code}: {e.read().decode()[:300]}")
                except Exception as e:  # noqa: BLE001
                    bad += 1
                    check(label, False, f"{type(e).__name__}: {e}")
        total, errors = total + n, errors + bad
        check(f"{model['title']}: {n} queries valid", bad == 0)
    print(f"\n       {total} queries, {errors} invalid, {len(empty)} currently return no data")
    for label in empty:
        print(f"       (no data) {label}")

    found = attempt("grafana search", lambda: get(f"{GRAFANA}/api/search", {"tag": "sre-suite"})) or []
    check(f"grafana has provisioned {len(found)} suite dashboards", len(found) == len(list(DASHBOARDS.rglob('*.json'))))
    for uid in ("prometheus", "loki"):
        res = attempt(f"datasource {uid}", lambda: get(f"{GRAFANA}/api/datasources/uid/{uid}/health"))
        if res is not None:
            check(f"grafana datasource {uid}", res.get("status") == "OK", str(res.get("message", "")))
    # The Tempo plugin has no health endpoint; query it through Grafana's proxy instead.
    res = attempt("datasource tempo", lambda: get(f"{GRAFANA}/api/datasources/proxy/uid/tempo/api/echo"))
    if res is not None:
        check("grafana datasource tempo", "echo" in str(res), "reachable through the Grafana proxy")


def correlation():
    print("\n[4] signal correlation")
    now = time.time_ns()

    def log_to_trace():
        # Look a little into the past so the trace has been flushed to Tempo.
        data = get(f"{LOKI}/loki/api/v1/query_range", {
            "query": '{service="snip"} | json | msg="http request" | trace_id!=""',
            "start": now - 120 * 10**9, "end": now - 20 * 10**9, "limit": 1})
        streams = data["data"]["result"]
        if not check("application logs carry a trace_id", bool(streams)):
            return
        trace_id = json.loads(streams[0]["values"][0][1])["trace_id"]
        trace = get(f"{TEMPO}/api/traces/{trace_id}")
        spans = sum(len(ss.get("spans", [])) for b in trace.get("batches", []) for ss in b.get("scopeSpans", []))
        check(f"log line -> trace {trace_id[:16]}... resolves in Tempo", spans > 0, f"{spans} spans")

    def exemplars():
        end = time.time()
        data = get(f"{PROM}/api/v1/query_exemplars", {
            "query": "http_request_duration_seconds_bucket", "start": end - 300, "end": end})
        n = sum(len(s["exemplars"]) for s in data["data"])
        check("latency histogram carries trace exemplars", n > 0, f"{n} exemplars in the last 5m")

    def service_graph():
        data = get(f"{PROM}/api/v1/query", {"query": "sum by (client, server) (traces_service_graph_request_total)"})
        edges = sorted(f"{r['metric'].get('client')}->{r['metric'].get('server')}" for r in data["data"]["result"])
        check("service graph derived from traces", bool(edges), ", ".join(edges))

    attempt("log to trace", log_to_trace)
    attempt("exemplars", exemplars)
    attempt("service graph", service_graph)


def main() -> int:
    components()
    rules()
    dashboards()
    correlation()
    print()
    if failures:
        print(f"FAILED: {len(failures)} problem(s)")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("PASSED: stack is healthy, every dashboard query is valid, signals are correlated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
