"""A small, dependency-free toolkit for writing Grafana dashboards as code.

Why generate instead of hand-editing JSON?

* Consistency - every panel gets the same units, legends, thresholds, colours
  and tooltips, so the suite reads as one product instead of thirty.
* Reviewability - a new panel is a three-line diff, not three hundred.
* Safety - the generator validates what Grafana would silently accept
  (duplicate ids, panels wider than the grid, panels without a description,
  targets without a datasource).

Layout is a simple flow: panels are placed left to right on the 24-column
grid and wrap automatically; `row()` starts a new titled section.
"""
from __future__ import annotations

PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}
PYRO = {"type": "grafana-pyroscope-datasource", "uid": "pyroscope"}

# Semantic colours, used identically on every dashboard.
GREEN, YELLOW, ORANGE, RED = "green", "yellow", "orange", "red"
BLUE, PURPLE, GREY = "blue", "purple", "#8e8e8e"

# Shorthand used in queries throughout the suite.
#   <H>    the HTTP server duration histogram (OpenTelemetry semantic conventions)
#   <APP>  the service under observation
#   <R>    the service, filtered by the Route variable
#   <ri>   Grafana's rate interval
_TOKENS = {
    "<H>": "http_server_request_duration_seconds",
    "<APP>": 'job="snip"',
    "<R>": 'job="snip", http_route=~"$route"',
    "<ri>": "$__rate_interval",
}


def expand(expr: str) -> str:
    """Expand the shorthand tokens and collapse whitespace."""
    for token, value in _TOKENS.items():
        expr = expr.replace(token, value)
    return " ".join(expr.split())


# ------------------------------------------------------------------ targets

def prom(expr, legend="", instant=False, fmt=None, exemplar=False):
    t = {
        "datasource": PROM,
        "expr": expand(expr),
        "legendFormat": legend or "__auto",
        "editorMode": "code",
        "range": not instant,
        "instant": instant,
    }
    if fmt:
        t["format"] = fmt
    if exemplar:
        t["exemplar"] = True
    return t


def loki(expr, legend="", instant=False, max_lines=None):
    t = {
        "datasource": LOKI,
        "expr": " ".join(expr.split()),
        "legendFormat": legend,
        "editorMode": "code",
        "queryType": "instant" if instant else "range",
    }
    if max_lines:
        t["maxLines"] = max_lines
    return t


def traceql(query, limit=20):
    return {
        "datasource": TEMPO,
        "queryType": "traceql",
        "query": query,
        "limit": limit,
        "tableType": "traces",
        "filters": [],
    }


CPU_PROFILE = "process_cpu:cpu:nanoseconds:cpu:nanoseconds"
ALLOC_PROFILE = "memory:alloc_space:bytes:space:bytes"
INUSE_PROFILE = "memory:inuse_space:bytes:space:bytes"
GOROUTINE_PROFILE = "goroutine:goroutine:count:goroutine:count"


def pyro(selector, profile=CPU_PROFILE, kind="profile", group_by=()):
    """kind: "profile" for a flame graph, "metrics" for a time series."""
    return {
        "datasource": PYRO,
        "labelSelector": selector,
        "profileTypeId": profile,
        "queryType": kind,
        "groupBy": list(group_by),
    }


# ------------------------------------------------------------ field helpers

def thresholds(*steps):
    """thresholds((None, GREEN), (0.5, RED)) - the first step is the base."""
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in steps]}


def color(name, colour, regex=False):
    """Pin a series to a semantic colour."""
    return {
        "matcher": {"id": "byRegexp" if regex else "byName", "options": name},
        "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": colour}}],
    }


def dashed(name, colour):
    """Render a series as a dashed reference line (objectives, limits)."""
    return {
        "matcher": {"id": "byName", "options": name},
        "properties": [
            {"id": "color", "value": {"mode": "fixed", "fixedColor": colour}},
            {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
            {"id": "custom.fillOpacity", "value": 0},
            {"id": "custom.lineWidth", "value": 1},
        ],
    }


def value_map(mapping):
    """value_map({"1": ("Up", GREEN), "0": ("Down", RED)})"""
    return [{
        "type": "value",
        "options": {k: {"text": text, "color": colour, "index": i}
                    for i, (k, (text, colour)) in enumerate(mapping.items())},
    }]


STATUS_COLORS = [color("2xx", GREEN), color("3xx", BLUE), color("4xx", YELLOW), color("5xx", RED)]
CODE_COLORS = [color("2..", GREEN, True), color("3..", BLUE, True), color("4..", YELLOW, True),
               color("5..", RED, True)]
LEVEL_COLORS = [color("error", RED), color("critical", RED), color("fatal", RED), color("warn", YELLOW),
                color("info", GREEN), color("debug", BLUE), color("trace", BLUE), color("unknown", GREY)]
UP_DOWN = value_map({"1": ("up", GREEN), "0": ("down", RED)})


# ------------------------------------------------------------------- panels

def _panel(kind, title, targets, desc="", **extra):
    targets = [dict(t, refId=chr(ord("A") + i)) for i, t in enumerate(targets)]
    p = {"type": kind, "title": title, "description": desc, "targets": targets}
    if targets:
        p["datasource"] = targets[0]["datasource"]
    p.update(extra)
    return p


def _defaults(unit, thr=None, decimals=None, min_=None, max_=None, mappings=(), no_value=None, **custom):
    d = {"unit": unit, "mappings": list(mappings), "thresholds": thr or thresholds((None, GREEN))}
    for key, val in (("decimals", decimals), ("min", min_), ("max", max_), ("noValue", no_value)):
        if val is not None:
            d[key] = val
    if custom:
        d["custom"] = custom
    return d


def timeseries(title, targets, unit="short", desc="", stack=False, bars=False, fill=12, min_=0, max_=None,
               decimals=None, legend="table", calcs=("mean", "max", "lastNotNull"), thr=None,
               thr_style="off", overrides=(), log=False, palette=True, soft_max=None, points=False):
    """soft_max keeps the axis sensible when every value is zero (Grafana
    would otherwise fall back to a 0-100 range, i.e. 10000% for ratios)."""
    extra = {"axisSoftMax": soft_max} if soft_max is not None else {}
    defaults = _defaults(
        unit, thr, decimals, min_, max_,
        drawStyle="points" if points else ("bars" if bars else "line"),
        lineInterpolation="linear",
        lineWidth=1,
        fillOpacity=80 if bars else (40 if stack else fill),
        gradientMode="none" if (bars or stack) else "opacity",
        showPoints="always" if points else "never",
        pointSize=4,
        spanNulls=False,
        stacking={"mode": "normal" if stack else "none", "group": "A"},
        thresholdsStyle={"mode": thr_style},
        scaleDistribution={"type": "log", "log": 10} if log else {"type": "linear"},
        axisBorderShow=False,
        **extra,
    )
    defaults["color"] = {"mode": "palette-classic" if palette else "thresholds"}
    return _panel(
        "timeseries", title, targets, desc,
        fieldConfig={"defaults": defaults, "overrides": list(overrides)},
        options={
            "legend": {
                "showLegend": legend != "hidden",
                "displayMode": "table" if legend == "table" else "list",
                "placement": "bottom",
                "calcs": list(calcs) if legend == "table" else [],
            },
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    )


def stat(title, targets, unit="short", desc="", thr=None, colour="value", graph="area", decimals=None,
         mappings=(), calc="lastNotNull", text="auto", no_value=None, min_=None, max_=None, link=None):
    """link: (title, url) makes the whole panel a drill-down."""
    defaults = _defaults(unit, thr, decimals, min_, max_, mappings, no_value)
    if link:
        defaults["links"] = [{"title": link[0], "url": link[1], "targetBlank": False}]
    return _panel(
        "stat", title, targets, desc,
        fieldConfig={"defaults": defaults, "overrides": []},
        options={
            "reduceOptions": {"calcs": [calc], "fields": "", "values": False},
            "colorMode": colour,
            "graphMode": graph,
            "textMode": text,
            "justifyMode": "center",
            "orientation": "auto",
            "wideLayout": True,
        },
    )


def gauge(title, targets, unit="percentunit", desc="", thr=None, min_=0, max_=1, decimals=None):
    return _panel(
        "gauge", title, targets, desc,
        fieldConfig={"defaults": _defaults(unit, thr, decimals, min_, max_), "overrides": []},
        options={
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "showThresholdLabels": False,
            "showThresholdMarkers": True,
        },
    )


def bargauge(title, targets, unit="short", desc="", thr=None, decimals=None, colour_mode="continuous-BlPu",
             overrides=(), no_value=None, rows=False, max_=None):
    """rows=True draws one bar per result row. Use it for instant queries that
    return a single table frame (Loki topk), which would otherwise be reduced
    to one bar."""
    defaults = _defaults(unit, thr, decimals, min_=0, max_=max_, no_value=no_value)
    defaults["color"] = {"mode": colour_mode}
    reduce = {"calcs": ["lastNotNull"], "fields": "", "values": rows}
    if rows:
        reduce["limit"] = 25
    return _panel(
        "bargauge", title, targets, desc,
        fieldConfig={"defaults": defaults, "overrides": list(overrides)},
        options={
            "reduceOptions": reduce,
            "orientation": "horizontal",
            "displayMode": "gradient",
            "valueMode": "color",
            "showUnfilled": True,
            "namePlacement": "auto",
            "minVizHeight": 14,
            "maxVizHeight": 28,
            "sizing": "auto",
        },
    )


def piechart(title, targets, unit="short", desc="", overrides=(), decimals=None):
    defaults = _defaults(unit, decimals=decimals)
    defaults["color"] = {"mode": "palette-classic"}
    return _panel(
        "piechart", title, targets, desc,
        fieldConfig={"defaults": defaults, "overrides": list(overrides)},
        options={
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "pieType": "donut",
            "displayLabels": ["percent"],
            "legend": {"showLegend": True, "displayMode": "table", "placement": "right",
                       "values": ["value", "percent"]},
            "tooltip": {"mode": "single", "sort": "none"},
        },
    )


def heatmap(title, targets, desc="", unit="s"):
    return _panel(
        "heatmap", title, targets, desc,
        fieldConfig={"defaults": {"custom": {"hideFrom": {"legend": False, "tooltip": False, "viz": False}}},
                     "overrides": []},
        options={
            "calculate": False,
            "cellGap": 1,
            "cellValues": {"unit": "reqps", "decimals": 2},
            "color": {"mode": "scheme", "scheme": "Turbo", "steps": 64, "reverse": False, "exponent": 0.5,
                      "fill": "dark-orange", "scale": "exponential"},
            "exemplars": {"color": "rgba(255,255,255,0.9)"},
            "filterValues": {"le": 1e-9},
            "legend": {"show": True},
            "rowsFrame": {"layout": "auto"},
            "showValue": "never",
            "tooltip": {"mode": "single", "showColorScale": True, "yHistogram": True},
            "yAxis": {"axisPlacement": "left", "unit": unit, "reverse": False},
        },
    )


def table(title, targets, columns, desc="", hide=("Time",), sort=None, merge=True, sort_desc=True):
    """columns: [(field, display name, {unit, decimals, cell, thr, width, mappings, min, max, link})]

    link is (title, url); the url may reference ${__data.fields.<name>}.
    """
    overrides, order = [], {}
    for i, (field, name, opts) in enumerate(columns):
        order[field] = i
        props = [{"id": "displayName", "value": name}]
        for key in ("unit", "decimals", "min", "max", "mappings"):
            if key in opts:
                props.append({"id": key, "value": opts[key]})
        if "thr" in opts:
            props.append({"id": "thresholds", "value": opts["thr"]})
        if "width" in opts:
            props.append({"id": "custom.width", "value": opts["width"]})
        if "link" in opts:
            props.append({"id": "links", "value": [{"title": opts["link"][0], "url": opts["link"][1],
                                                    "targetBlank": False}]})
        cell = opts.get("cell")
        if cell == "gauge":
            props.append({"id": "custom.cellOptions",
                          "value": {"type": "gauge", "mode": "gradient", "valueDisplayMode": "text"}})
            props.append({"id": "color", "value": {"mode": opts.get("scheme", "continuous-BlPu")}})
        elif cell == "bg":
            props.append({"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}})
        elif cell == "text":
            props.append({"id": "custom.cellOptions", "value": {"type": "color-text"}})
        overrides.append({"matcher": {"id": "byName", "options": field}, "properties": props})

    transformations = [{"id": "merge", "options": {}}] if merge else []
    transformations.append({
        "id": "organize",
        "options": {"excludeByName": {h: True for h in hide}, "indexByName": order, "renameByName": {}},
    })
    options = {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}
    if sort:
        options["sortBy"] = [{"displayName": sort, "desc": sort_desc}]
    return _panel(
        "table", title, targets, desc,
        fieldConfig={"defaults": {"custom": {"align": "auto", "filterable": False,
                                             "cellOptions": {"type": "auto"}, "inspect": False},
                                  "thresholds": thresholds((None, GREEN)), "mappings": []},
                     "overrides": overrides},
        options=options,
        transformations=transformations,
    )


def traces(title, query, desc="", limit=20):
    """A table of traces matching a TraceQL query; rows link to the trace view."""
    return _panel(
        "table", title, [traceql(query, limit)], desc,
        fieldConfig={"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                     "overrides": []},
        options={"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
    )


def logs(title, expr, desc="", max_lines=300):
    return _panel(
        "logs", title, [loki(expr, max_lines=max_lines)], desc,
        options={
            "showTime": True,
            "showLabels": False,
            "showCommonLabels": False,
            "wrapLogMessage": True,
            "prettifyLogMessage": False,
            "enableLogDetails": True,
            "enableInfiniteScrolling": False,
            "dedupStrategy": "none",
            "sortOrder": "Descending",
        },
    )


def state_timeline(title, targets, mappings, desc="", show_value="never"):
    # The panel colours numeric states from thresholds and only takes the
    # label from the value mapping, so the mapping's colours are restated as
    # threshold steps.
    states = sorted((float(k), v["color"]) for k, v in mappings[0]["options"].items())
    steps = thresholds((None, states[0][1]), *states[1:]) if states else thresholds((None, GREY))
    return _panel(
        "state-timeline", title, targets, desc,
        fieldConfig={"defaults": {"mappings": mappings, "thresholds": steps,
                                  "color": {"mode": "thresholds"},
                                  "custom": {"fillOpacity": 85, "lineWidth": 0, "spanNulls": False}},
                     "overrides": []},
        options={"mergeValues": True, "showValue": show_value, "rowHeight": 0.85, "alignValue": "center",
                 "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                 "tooltip": {"mode": "single", "sort": "none"}},
    )


def nodegraph(title, desc=""):
    return _panel("nodeGraph", title, [{"datasource": TEMPO, "queryType": "serviceMap", "limit": 20,
                                         "tableType": "traces", "filters": []}], desc, options={})


def flamegraph(title, selector, profile=CPU_PROFILE, desc=""):
    return _panel("flamegraph", title, [pyro(selector, profile)], desc, options={})


def text(content, title=""):
    p = _panel("text", title, [], options={"mode": "markdown", "content": content.strip() + "\n"})
    p["transparent"] = True
    return p


# ---------------------------------------------------------------- variables

def query_var(name, label, query, datasource=PROM, multi=True, default=None, all_value=".*"):
    v = {
        "name": name, "label": label, "type": "query", "datasource": datasource,
        "query": query, "definition": query,
        "refresh": 2, "sort": 1, "multi": multi, "includeAll": multi, "options": [],
    }
    if multi:
        v["allValue"] = all_value
    if default is None:
        v["current"] = {"selected": True, "text": ["All"], "value": ["$__all"]}
    else:
        v["current"] = {"selected": True, "text": default, "value": default}
    return v


def custom_var(name, label, values, default=None, multi=False, all_value=".+"):
    """A fixed list of choices. With multi=True it defaults to All."""
    if multi:
        return {
            "name": name, "label": label, "type": "custom", "query": ",".join(values),
            "multi": True, "includeAll": True, "allValue": all_value,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
            "options": [{"selected": True, "text": "All", "value": "$__all"}]
                       + [{"selected": False, "text": v, "value": v} for v in values],
        }
    default = default or values[0]
    return {
        "name": name, "label": label, "type": "custom", "query": ",".join(values),
        "multi": False, "includeAll": False,
        "current": {"selected": True, "text": default, "value": default},
        "options": [{"selected": v == default, "text": v, "value": v} for v in values],
    }


def textbox_var(name, label):
    return {"name": name, "label": label, "type": "textbox", "query": "",
            "current": {"selected": False, "text": "", "value": ""},
            "options": [{"selected": True, "text": "", "value": ""}]}


# --------------------------------------------------------------- dashboards

SUITE_TAG = "sre-suite"
AREAS = {"home": "Home", "service": "Service", "reliability": "Reliability", "platform": "Platform"}

# Context that should be visible on every time series in the suite: was a
# chaos experiment running, was someone paged, did the service restart or
# change version?
ANNOTATIONS = [
    {"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": True, "hide": True,
     "iconColor": "rgba(0, 211, 255, 1)", "name": "Annotations & Alerts", "type": "dashboard"},
    {"datasource": PROM, "enable": True, "name": "Chaos experiments", "iconColor": PURPLE,
     "expr": 'snip_chaos_active{job="snip"} == 1', "step": "15s",
     "titleFormat": "Chaos experiment", "textFormat": "Fault injection active - errors here are intentional"},
    {"datasource": PROM, "enable": True, "name": "Paging alerts", "iconColor": RED,
     "expr": 'ALERTS{alertstate="firing", severity="page"}', "step": "15s",
     "titleFormat": "{{alertname}}", "textFormat": "{{service}} {{slo}}", "tagKeys": "severity,slo"},
    {"datasource": PROM, "enable": True, "name": "Restarts", "iconColor": BLUE,
     "expr": 'process_uptime_seconds{job="snip"} < 45', "step": "15s",
     "titleFormat": "snip (re)started", "textFormat": "version {{service_version}} on {{instance}}"},
]


def _nav():
    links = [{"type": "link", "title": "SRE Home", "url": "/d/sre-home", "icon": "home",
              "keepTime": True, "targetBlank": False}]
    for tag, title in AREAS.items():
        if tag == "home":
            continue
        links.append({"type": "dashboards", "tags": [tag], "asDropdown": True, "title": title,
                      "icon": "external link", "includeVars": False, "keepTime": True, "targetBlank": False})
    return links


class Dashboard:
    def __init__(self, uid, title, path, description, area, tags=(), variables=(), time_from="now-30m",
                 refresh="10s"):
        assert area in AREAS, f"{uid}: unknown area {area!r}"
        self.uid, self.title, self.path, self.description = uid, title, path, description
        self.area = area
        self.tags = [SUITE_TAG, area, *tags]
        self.variables = list(variables)
        self.time_from, self.refresh = time_from, refresh
        self.panels = []
        self._x = self._y = self._line_h = 0
        self._id = 0

    def _newline(self):
        if self._x:
            self._y += self._line_h
            self._x = self._line_h = 0

    def row(self, title):
        self._newline()
        self._id += 1
        self.panels.append({"type": "row", "id": self._id, "title": title, "collapsed": False, "panels": [],
                            "gridPos": {"h": 1, "w": 24, "x": 0, "y": self._y}})
        self._y += 1

    def add(self, panel, w, h):
        if self._x + w > 24:
            self._newline()
        self._id += 1
        panel = dict(panel, id=self._id, gridPos={"h": h, "w": w, "x": self._x, "y": self._y})
        self.panels.append(panel)
        self._x += w
        self._line_h = max(self._line_h, h)

    def build(self):
        self._validate()
        return {
            "uid": self.uid,
            "title": self.title,
            "description": self.description,
            "tags": self.tags,
            "timezone": "browser",
            "editable": True,
            "graphTooltip": 1,  # shared crosshair: correlate panels by eye
            "refresh": self.refresh,
            "time": {"from": self.time_from, "to": "now"},
            "timepicker": {"refresh_intervals": ["5s", "10s", "30s", "1m", "5m", "15m"]},
            "schemaVersion": 39,
            "version": 1,
            "fiscalYearStartMonth": 0,
            "liveNow": False,
            "weekStart": "",
            "annotations": {"list": ANNOTATIONS},
            "links": _nav(),
            "templating": {"list": self.variables},
            "panels": self.panels,
        }

    def _validate(self):
        ids = [p["id"] for p in self.panels]
        assert len(ids) == len(set(ids)), f"{self.uid}: duplicate panel ids"
        assert self.description, f"{self.uid}: dashboard has no description"
        for p in self.panels:
            g = p["gridPos"]
            assert g["x"] + g["w"] <= 24, f"{self.uid}: panel {p['title']!r} overflows the grid"
            if p["type"] in ("row", "text"):
                continue
            assert p["title"], f"{self.uid}: panel {p['id']} has no title"
            assert p["description"], f"{self.uid}: panel {p['title']!r} has no description"
            assert p["targets"], f"{self.uid}: panel {p['title']!r} has no targets"
            for t in p["targets"]:
                assert t.get("datasource", {}).get("uid"), f"{self.uid}: {p['title']!r} target lacks a datasource"
                for token in _TOKENS:
                    assert token not in t.get("expr", ""), f"{self.uid}: {p['title']!r} has an unexpanded {token}"
