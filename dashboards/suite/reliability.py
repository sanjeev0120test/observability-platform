"""Reliability dashboards: objectives, alerts, probes, change and capacity.

These answer the questions that are about the service's promises rather than
its internals: are we meeting our objectives, is anyone being paged, does it
work from the outside, what changed, and how long until we run out of room.
"""
from __future__ import annotations

from lib import (BLUE, GREEN, GREY, ORANGE, PURPLE, RED, UP_DOWN, YELLOW, Dashboard, bargauge, color, dashed,
                 gauge, logs, prom, query_var, stat, state_timeline, table, text, thresholds, timeseries,
                 value_map)
from suite.common import (BUDGET_USED_THR, BURN_THR, ERR_THR, INFO, P99_THR, SLO_PERIOD_SECONDS, ZERO_GOOD,
                          budget_used, quantile)

SLO_SEL = 'service="$slo_service", slo="$slo_name"'
SLO_LINK = "/d/slo-detail?var-slo_service=${__data.fields.Service}&var-slo_name=${__data.fields.SLO}"
FIRING = value_map({"1": ("firing", RED), "0": ("not firing", GREEN)})
SLI_THR = thresholds((None, RED), (0.99, ORANGE), (0.995, YELLOW), (0.999, GREEN))


def _policy_markdown(slos, burn_alerts):
    lines = ["### Objectives", "",
             "| Service | SLO | Objective | Error budget | What counts as a bad event |",
             "|---|---|---|---|---|"]
    for s in slos:
        lines.append(f"| {s.service} | [{s.name}](/d/slo-detail?var-slo_service={s.service}&var-slo_name={s.name}) "
                     f"| {s.objective:.2%} | {s.budget:.2%} | {s.description} |")
    lines += ["", "### Alerting policy (multi-window, multi-burn-rate)", "",
              "| Alert | Severity | Fires when | Budget at risk |", "|---|---|---|---|"]
    for a in burn_alerts:
        cond = " or ".join(f"burn > {b}x over {long} and {short}" for b, long, short in a["conditions"])
        lines.append(f"| {a['alert']} | {a['severity']} | {cond}, for {a['for']} | {a['description']} |")
    lines += ["", "Every row is generated from `slo/definitions.py`, the same file that generates the "
                  "recording rules and alerts, so this table cannot drift from what is evaluated."]
    return "\n".join(lines)


# ============================================================= SLO scorecard

def slo_overview(slos, burn_alerts):
    d = Dashboard(
        "slo-overview", "SLO / Scorecard", "reliability/00-slo-scorecard.json",
        "Every service level objective in one table: how fast each one is burning its error budget "
        "over four windows, and whether an alert is firing. One row per SLO, generated from "
        "slo/definitions.py.",
        "reliability", tags=["slo"], time_from="now-3h", refresh="30s")

    d.row("Are we keeping our promises?")
    d.add(stat("SLOs defined", [prom("count(slo:objective:ratio)", instant=True)], "none",
               "Objectives defined in slo/definitions.py.", INFO, graph="none"), 4, 4)
    d.add(stat("Burning too fast (1h)", [prom(
        "count(slo:burn_rate:ratio_rate1h > 1) or vector(0)", instant=True)], "none",
        "SLOs whose 1-hour burn rate is above 1x: at this pace the budget does not last the 30-day period.",
        thresholds((None, GREEN), (1, ORANGE), (3, RED)), "background", "none"), 4, 4)
    d.add(stat("Paging burn alerts", [prom(
        'count(ALERTS{alertstate="firing", alertname=~"SLOErrorBudget.*", severity="page"}) or vector(0)',
        instant=True)], "none", "Fast- and medium-burn alerts firing right now.",
        thresholds((None, GREEN), (1, RED)), "background", "none",
        link=("Alerts & on-call", "/d/alerts-oncall")), 4, 4)
    d.add(stat("Ticket burn alerts", [prom(
        'count(ALERTS{alertstate="firing", alertname=~"SLOErrorBudget.*", severity="ticket"}) or vector(0)',
        instant=True)], "none", "Slow-burn alerts firing right now.",
        thresholds((None, GREEN), (1, ORANGE)), "background", "none"), 4, 4)
    d.add(stat("Worst burn rate (1h)", [prom("max(slo:burn_rate:ratio_rate1h)")], "none",
               "The highest 1-hour burn rate across all SLOs. 1x is sustainable; 14.4x pages.",
               BURN_THR, "background", decimals=1), 4, 4)
    d.add(stat("Chaos experiment", [prom('max(snip_chaos_active{job="snip"})', instant=True)], "none",
               "Scheduled fault injection burns budget on purpose. Check before reading too much into "
               "a burn.", colour="background", graph="none",
               mappings=value_map({"0": ("Off", GREEN), "1": ("ACTIVE", PURPLE)})), 4, 4)

    d.add(table("Scorecard", [
        # `+ 0` drops the metric name so that all nine results merge on (service, slo, tier).
        prom("slo:objective:ratio + 0", instant=True, fmt="table"),
        prom("1 - slo:sli_error:ratio_rate1h", instant=True, fmt="table"),
        prom("1 - slo:sli_error:ratio_rate1d", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate5m + 0", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate1h + 0", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate6h + 0", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate3d + 0", instant=True, fmt="table"),
        prom("slo:burn_rate:ratio_rate3d * 3 / 30", instant=True, fmt="table"),
        prom('count by (service, slo, tier) (ALERTS{alertstate="firing", alertname=~"SLOErrorBudget.*"})'
             " or slo:objective:ratio * 0", instant=True, fmt="table")],
        [("service", "Service", {"width": 150, "link": ("Open SLO detail", SLO_LINK)}),
         ("slo", "SLO", {"width": 150, "link": ("Open SLO detail", SLO_LINK)}),
         ("tier", "Tier", {"width": 80}),
         ("Value #A", "Objective", {"unit": "percentunit", "decimals": 2, "width": 90}),
         ("Value #B", "SLI 1h", {"unit": "percentunit", "decimals": 3, "cell": "text", "thr": SLI_THR}),
         ("Value #C", "SLI 1d", {"unit": "percentunit", "decimals": 3, "cell": "text", "thr": SLI_THR}),
         ("Value #D", "Burn 5m", {"unit": "none", "decimals": 1, "cell": "bg", "thr": BURN_THR}),
         ("Value #E", "Burn 1h", {"unit": "none", "decimals": 1, "cell": "bg", "thr": BURN_THR}),
         ("Value #F", "Burn 6h", {"unit": "none", "decimals": 1, "cell": "bg", "thr": BURN_THR}),
         ("Value #G", "Burn 3d", {"unit": "none", "decimals": 1, "cell": "bg", "thr": BURN_THR}),
         ("Value #H", "Budget spent (3d)", {"unit": "percentunit", "decimals": 1, "cell": "bg",
                                            "thr": BUDGET_USED_THR}),
         ("Value #I", "Alerts", {"unit": "none", "decimals": 0, "cell": "bg", "width": 80,
                                 "thr": thresholds((None, GREEN), (1, RED))})],
        "Burn rate is how fast the error budget is being spent relative to plan: 1x spends exactly the "
        "budget over 30 days. `Budget spent (3d)` is the share of the 30-day budget the last three days "
        "cost. Long windows only cover the data that exists: on a fresh stack they are shorter than "
        "their name. Click a row to open its detail.", hide=("Time", "__name__"), sort="Burn 1h"), 24, 11)

    d.row("Burn over time")
    d.add(timeseries("Burn rate, 1h window", [
        prom("slo:burn_rate:ratio_rate1h", "{{service}} / {{slo}}"),
        prom("vector(14.4)", "page (14.4x)"), prom("vector(1)", "sustainable (1x)")],
        "none", "The window the fast-burn alert uses as its proof of significance. Anything above the "
                "red line for five minutes pages.", decimals=1,
        overrides=[dashed("page (14.4x)", RED), dashed("sustainable (1x)", GREY)]), 12, 9)
    d.add(timeseries("Burn rate, 6h window", [
        prom("slo:burn_rate:ratio_rate6h", "{{service}} / {{slo}}"),
        prom("vector(6)", "page (6x)"), prom("vector(1)", "sustainable (1x)")],
        "none", "The window the medium-burn alert uses. Slower to react, and slower to recover.", decimals=1,
        overrides=[dashed("page (6x)", RED), dashed("sustainable (1x)", GREY)]), 12, 9)
    d.add(state_timeline("Burn-rate alerts", [prom(
        'max by (service, slo) (ALERTS{alertstate="firing", alertname=~"SLOErrorBudget.*"}) '
        'or max by (service, slo) (slo:objective:ratio) * 0',
        "{{service}} / {{slo}}")], FIRING,
        "One row per objective: red while any of its burn-rate alerts was firing."), 14, 8)
    d.add(bargauge("Budget spent in this time range", [prom(
        f"avg_over_time(slo:burn_rate:ratio_rate5m[$__range]) * $__range_s / {SLO_PERIOD_SECONDS}",
        "{{service}} / {{slo}}", instant=True)],
        "percentunit", "Share of each SLO's 30-day error budget consumed during the selected time range.",
        thr=BUDGET_USED_THR, decimals=2, colour_mode="thresholds", max_=1), 10, 8)

    d.row("Policy")
    d.add(text(_policy_markdown(slos, burn_alerts)), 24, 16)
    return d


# ================================================================ SLO detail

def slo_detail():
    d = Dashboard(
        "slo-detail", "SLO / Detail", "reliability/05-slo-detail.json",
        "One objective in depth: the SLI against its target, burn rate over every alerting window, and "
        "how much error budget the selected time range cost. Generic over (service, slo); burn-rate "
        "alerts link here with both variables set.",
        "reliability", tags=["slo"], time_from="now-3h", refresh="30s",
        variables=[
            query_var("slo_service", "Service", "label_values(slo:objective:ratio, service)", multi=False,
                      default="snip"),
            query_var("slo_name", "SLO", 'label_values(slo:objective:ratio{service="$slo_service"}, slo)',
                      multi=False, default="availability"),
        ])

    d.row("$slo_service / $slo_name")
    d.add(stat("Objective", [prom(f"slo:objective:ratio{{{SLO_SEL}}}", instant=True)], "percentunit",
               "The target: the share of events that must be good over a 30-day period.", INFO,
               graph="none", decimals=2), 3, 4)
    d.add(stat("SLI (range)", [prom(
        f"1 - avg_over_time(slo:sli_error:ratio_rate5m{{{SLO_SEL}}}[$__range])", instant=True)], "percentunit",
        "The service level actually delivered over the selected time range (time-weighted mean of the "
        "5-minute SLI).", SLI_THR, "background", "none", decimals=3), 3, 4)
    d.add(stat("Budget spent", [prom(budget_used(SLO_SEL), instant=True)], "percentunit",
               "Share of the 30-day error budget consumed during the selected time range.",
               BUDGET_USED_THR, "background", "none", decimals=2), 3, 4)
    d.add(stat("Burn rate 5m", [prom(f"slo:burn_rate:ratio_rate5m{{{SLO_SEL}}}")], "none",
               "Is it still happening? The short window of the fast-burn alert.", BURN_THR, "background",
               decimals=1), 3, 4)
    d.add(stat("Burn rate 1h", [prom(f"slo:burn_rate:ratio_rate1h{{{SLO_SEL}}}")], "none",
               "Is it significant? Above 14.4x together with the 5m window, this pages.", BURN_THR,
               "background", decimals=1), 3, 4)
    d.add(stat("Burn rate 6h", [prom(f"slo:burn_rate:ratio_rate6h{{{SLO_SEL}}}")], "none",
               "Above 6x together with the 30m window, this pages.", BURN_THR, "background", decimals=1), 3, 4)
    d.add(stat("Budget lasts", [prom(
        f"{SLO_PERIOD_SECONDS} / (slo:burn_rate:ratio_rate1h{{{SLO_SEL}}} > 0)", instant=True)], "dtdurations",
        "How long a full 30-day budget would last at the current 1-hour burn rate. Under 30 days means "
        "the objective will be missed if nothing changes.",
        thresholds((None, RED), (2 * 86400, ORANGE), (30 * 86400, GREEN)), graph="none", decimals=1,
        no_value="no burn"), 3, 4)
    d.add(stat("Alerts firing", [prom(
        f'count(ALERTS{{alertstate="firing", alertname=~"SLOErrorBudget.*", {SLO_SEL}}}) or vector(0)',
        instant=True)], "none", "Burn-rate alerts currently firing for this SLO.",
        thresholds((None, GREEN), (1, RED)), "background", "none"), 3, 4)

    d.row("Burn rate against the alerting thresholds")
    d.add(timeseries("Burn rate by window", [
        *[prom(f"slo:burn_rate:ratio_rate{w}{{{SLO_SEL}}}", w) for w in ("5m", "30m", "1h", "6h", "1d", "3d")],
        prom("vector(14.4)", "fast burn (14.4x)"), prom("vector(6)", "medium burn (6x)"),
        prom("vector(1)", "sustainable (1x)")],
        "none", "Short windows react quickly and recover quickly; long windows prove the burn matters. "
                "An alert needs a long and a short window above the same threshold at once.", decimals=1,
        overrides=[dashed("fast burn (14.4x)", RED), dashed("medium burn (6x)", ORANGE),
                   dashed("sustainable (1x)", GREY)]), 16, 10)
    d.add(table("Alert conditions right now", [
        prom(f"slo:burn_rate:ratio_rate1h{{{SLO_SEL}}} / 14.4", instant=True, fmt="table"),
        prom(f"slo:burn_rate:ratio_rate5m{{{SLO_SEL}}} / 14.4", instant=True, fmt="table"),
        prom(f"slo:burn_rate:ratio_rate6h{{{SLO_SEL}}} / 6", instant=True, fmt="table"),
        prom(f"slo:burn_rate:ratio_rate30m{{{SLO_SEL}}} / 6", instant=True, fmt="table"),
        prom(f"slo:burn_rate:ratio_rate1d{{{SLO_SEL}}} / 3", instant=True, fmt="table"),
        prom(f"slo:burn_rate:ratio_rate2h{{{SLO_SEL}}} / 3", instant=True, fmt="table")],
        [("slo", "SLO", {"width": 110}),
         ("Value #A", "Fast: 1h", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR}),
         ("Value #B", "Fast: 5m", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR}),
         ("Value #C", "Medium: 6h", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR}),
         ("Value #D", "Medium: 30m", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR}),
         ("Value #E", "Slow: 1d", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR}),
         ("Value #F", "Slow: 2h", {"unit": "percentunit", "decimals": 0, "cell": "bg", "thr": BUDGET_USED_THR})],
        "Each burn rate as a percentage of its alert threshold. An alert fires when both windows of a "
        "pair reach 100%.", hide=("Time", "__name__", "service", "tier")), 8, 5)
    d.add(state_timeline("Alert history", [
        prom(f'max(ALERTS{{alertstate="firing", alertname="{name}", {SLO_SEL}}}) or vector(0)', legend)
        for name, legend in (("SLOErrorBudgetFastBurn", "fast (page)"), ("SLOErrorBudgetBurn", "medium (page)"),
                             ("SLOErrorBudgetSlowBurn", "slow (ticket)"))], FIRING,
        "When each burn-rate alert for this SLO was firing."), 8, 5)

    d.row("The SLI itself")
    d.add(timeseries("Bad-event ratio against the budget", [
        prom(f"slo:sli_error:ratio_rate5m{{{SLO_SEL}}}", "5m"),
        prom(f"slo:sli_error:ratio_rate1h{{{SLO_SEL}}}", "1h"),
        prom(f"slo:error_budget:ratio{{{SLO_SEL}}}", "error budget")],
        "percentunit", "The share of events that were bad. Staying under the dashed line on average "
                       "means meeting the objective.", decimals=3, soft_max=0.002,
        overrides=[dashed("error budget", RED), color("5m", ORANGE), color("1h", BLUE)]), 12, 9)
    d.add(timeseries("Error budget spent since the start of this range", [prom(
        f"avg_over_time(slo:burn_rate:ratio_rate5m{{{SLO_SEL}}}[$__interval]) * $__interval_ms / "
        f"{SLO_PERIOD_SECONDS * 1000}", "spent")],
        "percentunit", "Cumulative share of the 30-day budget consumed since the left edge of the graph. "
                       "A steep step is an incident; a steady slope is chronic unreliability.",
        decimals=2, legend="hidden", overrides=[color("spent", RED, True)]) | {
        "transformations": [{"id": "calculateField", "options": {
            "mode": "cumulativeFunctions", "replaceFields": True,
            "cumulative": {"field": "spent", "reducer": "sum"}}}]}, 12, 9)

    d.row("Evidence")
    d.add(table("Burn-rate alerts for this SLO", [prom(
        f'ALERTS{{alertname=~"SLOErrorBudget.*", {SLO_SEL}}}', instant=True, fmt="table")],
        [("alertname", "Alert", {}), ("alertstate", "State", {"cell": "bg", "mappings": value_map({
            "firing": ("firing", RED), "pending": ("pending", ORANGE)})}),
         ("severity", "Severity", {}), ("burn", "Burn", {})],
        "Pending and firing burn-rate alerts. Empty is the healthy state.",
        hide=("Time", "__name__", "Value", "service", "slo", "tier"), merge=False), 12, 7)
    d.add(logs("Errors from the service in this range",
               '{service_name=~"$slo_service|snip|loadgen"} | detected_level="error"',
               "Error records for the selected service (and the workload, whose failures most platform "
               "SLOs reflect)."), 12, 7)
    return d


# ======================================================== Alerts and on-call

def alerts():
    d = Dashboard(
        "alerts-oncall", "Alerts & On-call", "reliability/10-alerts-oncall.json",
        "What is firing, what has fired, who was notified, and whether the alerting pipeline itself is "
        "healthy. Pages are symptoms that need a human now; tickets can wait for working hours.",
        "reliability", tags=["alerts"], time_from="now-3h", refresh="30s")

    firing = 'ALERTS{alertstate="firing", alertname!="Watchdog"}'
    d.row("Right now")
    d.add(stat("Pages firing", [prom(
        'count(ALERTS{alertstate="firing", severity="page"}) or vector(0)', instant=True)], "none",
        "Alerts that should have woken someone up.", thresholds((None, GREEN), (1, RED)),
        "background", "none"), 4, 4)
    d.add(stat("Tickets firing", [prom(
        'count(ALERTS{alertstate="firing", severity="ticket"}) or vector(0)', instant=True)], "none",
        "Alerts that need attention during working hours.", thresholds((None, GREEN), (1, ORANGE)),
        "background", "none"), 4, 4)
    d.add(stat("Informational", [prom(
        'count(ALERTS{alertstate="firing", severity="info"}) or vector(0)', instant=True)], "none",
        "Context alerts (for example an active chaos experiment). Never notified.", INFO, graph="none"), 4, 4)
    d.add(stat("Pending", [prom('count(ALERTS{alertstate="pending"}) or vector(0)', instant=True)], "none",
               "Conditions that are true but have not yet held for their `for` duration.",
               thresholds((None, GREEN), (1, YELLOW)), graph="none"), 4, 4)
    d.add(stat("Watchdog", [prom(
        'count(ALERTS{alertname="Watchdog", alertstate="firing"}) or vector(0)', instant=True)], "none",
        "An alert that always fires. If it ever stops, the alerting pipeline is broken; in production "
        "it is routed to a dead man's switch.", colour="background", graph="none",
        mappings=value_map({"1": ("alive", GREEN), "0": ("SILENT", RED)})), 4, 4)
    d.add(stat("Alertmanager connected", [prom(
        'max(prometheus_notifications_alertmanagers_discovered{job="prometheus"})', instant=True)], "none",
        "Alertmanager instances Prometheus is sending alerts to.", thresholds((None, RED), (1, GREEN)),
        "background", "none"), 4, 4)

    d.add(table("Firing and pending alerts", [prom(
        'ALERTS{alertname!="Watchdog"}', instant=True, fmt="table")],
        [("alertname", "Alert", {"width": 260}),
         ("alertstate", "State", {"width": 90, "cell": "bg", "mappings": value_map({
             "firing": ("firing", RED), "pending": ("pending", ORANGE)})}),
         ("severity", "Severity", {"width": 90, "cell": "text", "mappings": value_map({
             "page": ("page", RED), "ticket": ("ticket", ORANGE), "info": ("info", BLUE)})}),
         ("tier", "Tier", {"width": 90}), ("service", "Service", {"width": 150}), ("slo", "SLO", {"width": 150}),
         ("job", "Job", {}), ("target", "Target", {}), ("exporter", "Exporter", {})],
        "Every alert that is pending or firing, with the labels Alertmanager routes on. Empty is the "
        "healthy state.", hide=("Time", "__name__", "Value", "instance", "burn", "reason", "rule_group",
                                "integration", "mountpoint", "device", "fstype"),
        merge=False, sort="Severity", sort_desc=False), 24, 9)

    d.row("History")
    d.add(state_timeline("Alert timeline", [
        prom(f"count({firing}) > bool 0 or vector(0)", "any alert"),
        prom(f"max by (alertname, severity) ({firing})", "{{alertname}} ({{severity}})")], FIRING,
        "When each alert was firing over the selected range. Long bars are incidents; many short bars "
        "are a flapping alert that needs a longer `for` or a better threshold."), 24, 9)
    d.add(timeseries("Firing alerts by severity", [
        prom(f"count by (severity) ({firing})", "{{severity}}")],
        "none", "How many alerts were firing at once. A wall of alerts for one cause is a sign that "
                "inhibition or grouping needs work.", stack=True, bars=True, decimals=0,
        overrides=[color("page", RED), color("ticket", ORANGE), color("info", BLUE)]), 8, 8)
    d.add(bargauge("Time spent firing (this range)", [prom(
        f"count_over_time((max by (alertname) ({firing}))[$__range:1m]) * 60", "{{alertname}}", instant=True)],
        "s", "How long each alert had at least one instance firing over the selected range, to the "
             "minute. The noisiest alerts are at the top.", decimals=0, no_value="0",
        colour_mode="continuous-GrYlRd"), 8, 8)
    d.add(bargauge("Firing by tier and severity (this range)", [prom(
        f"sum by (tier, severity) (count_over_time({firing}[$__range])) * 15", "{{tier}} / {{severity}}",
        instant=True)], "s",
        "Alert-seconds by who owns them: `app` goes to the service team, `platform` to the "
        "observability team.", decimals=0, no_value="0"), 8, 8)

    d.row("Notification pipeline")
    d.add(timeseries("Alerts received by Alertmanager", [
        prom("sum by (status) (rate(alertmanager_alerts_received_total[<ri>]))", "{{status}}")],
        "ops", "Alerts Prometheus is posting to Alertmanager, by status.", stack=True,
        overrides=[color("firing", RED), color("resolved", GREEN)]), 6, 7)
    d.add(timeseries("Notifications sent", [
        prom("sum by (integration) (increase(alertmanager_notifications_total[$__rate_interval]))",
             "{{integration}} sent"),
        prom("sum by (integration) (increase(alertmanager_notifications_failed_total[$__rate_interval]))",
             "{{integration}} failed")],
        "short", "Notifications per integration. Receivers in this repository are webhooks with no "
                 "endpoint configured, so nothing leaves the machine.", bars=True,
        overrides=[color(".* failed", RED, True)]), 6, 7)
    d.add(timeseries("Alertmanager state", [
        prom("sum by (state) (alertmanager_alerts)", "{{state}} alerts"),
        prom("sum(alertmanager_silences{state=\"active\"})", "active silences"),
        prom("sum(alertmanager_dispatcher_aggregation_groups)", "notification groups")],
        "short", "Alerts held by Alertmanager, active silences, and the groups they are batched into.",
        decimals=0), 6, 7)
    d.add(timeseries("Prometheus -> Alertmanager delivery", [
        prom("sum(rate(prometheus_notifications_sent_total[<ri>]))", "sent"),
        prom("sum(rate(prometheus_notifications_errors_total[<ri>])) or vector(0)", "errors"),
        prom("sum(rate(prometheus_notifications_dropped_total[<ri>])) or vector(0)", "dropped")],
        "ops", "Whether alerts are reaching Alertmanager at all.",
        overrides=[color("errors", RED), color("dropped", ORANGE)]), 6, 7)

    d.row("Rule evaluation")
    d.add(timeseries("Rule group evaluation time", [
        prom("max by (rule_group) (prometheus_rule_group_last_duration_seconds)", "{{rule_group}}")],
        "s", "How long each rule group takes. A group slower than its interval skips evaluations and "
             "alerts late.", legend="list"), 8, 8)
    d.add(timeseries("Evaluation failures and missed iterations", [
        prom("sum(rate(prometheus_rule_evaluation_failures_total[<ri>]))", "failures"),
        prom("sum(rate(prometheus_rule_group_iterations_missed_total[<ri>]))", "missed iterations")],
        "ops", "Both must be zero. A failing rule is an alert that cannot fire.",
        overrides=[color("failures", RED), color("missed iterations", ORANGE)], soft_max=0.1), 8, 8)
    d.add(table("Rule groups", [
        prom("max by (rule_group) (prometheus_rule_group_rules)", instant=True, fmt="table"),
        prom("max by (rule_group) (prometheus_rule_group_interval_seconds)", instant=True, fmt="table"),
        prom("max by (rule_group) (prometheus_rule_group_last_duration_seconds)", instant=True, fmt="table"),
        prom("max by (rule_group) (time() - prometheus_rule_group_last_evaluation_timestamp_seconds)",
             instant=True, fmt="table")],
        [("rule_group", "Group", {}),
         ("Value #A", "Rules", {"unit": "none", "width": 70}),
         ("Value #B", "Interval", {"unit": "s", "width": 80}),
         ("Value #C", "Last duration", {"unit": "s", "decimals": 1, "width": 110}),
         ("Value #D", "Last run", {"unit": "s", "decimals": 0, "width": 90, "cell": "text",
                                   "thr": thresholds((None, GREEN), (90, ORANGE), (300, RED))})],
        "Every rule group Prometheus has loaded, and how recently it ran."), 8, 8)
    d.add(logs("Alertmanager log", '{service_name="alertmanager"}',
               "Notification attempts and failures, from the Alertmanager container."), 24, 7)
    return d


# ================================================================ Synthetics

def synthetics():
    t = 'job="probe", target=~"$target"'
    d = Dashboard(
        "synthetics", "Synthetic Monitoring", "reliability/15-synthetics.json",
        "The outside-in view. Black-box probes ask every component whether it is ready, and a synthetic "
        "client walks the service's user journeys. Both keep reporting when real traffic stops, which "
        "is exactly when request-based SLIs go blind.",
        "reliability", tags=["synthetics"],
        variables=[query_var("target", "Probe target", 'label_values(probe_success{job="probe"}, target)',
                             all_value=".+")])

    d.row("Black-box probes")
    d.add(stat("Targets up", [prom(f"count(probe_success{{{t}}} == 1) or vector(0)", instant=True),
                              prom(f"count(probe_success{{{t}}})", instant=True)], "none",
               "Probe targets currently answering, out of the total.", INFO, graph="none"), 4, 4)
    d.add(stat("Targets failing", [prom(f"count(probe_success{{{t}}} == 0) or vector(0)", instant=True)],
               "none", "Probe targets that are not answering right now.", thresholds((None, GREEN), (1, RED)),
               "background", "none"), 4, 4)
    d.add(stat("Probe uptime (this range)", [prom(
        f"avg(avg_over_time(probe_success{{{t}}}[$__range]))", instant=True)], "percentunit",
        "Share of probes that succeeded over the selected range, across the selected targets.",
        thresholds((None, RED), (0.99, ORANGE), (0.999, GREEN)), "background", "none", decimals=3), 4, 4)
    d.add(stat("Slowest probe", [prom(f"max(probe_duration_seconds{{{t}}})")], "s",
               "Duration of the slowest probe in the last round.",
               thresholds((None, GREEN), (0.5, ORANGE), (2, RED)), decimals=0), 4, 4)
    d.add(stat("snip readiness", [prom('max(probe_success{job="probe", target="snip"})', instant=True)], "none",
               "The probe behind the SnipDown page and the uptime SLO.", colour="background", graph="none",
               mappings=UP_DOWN), 4, 4)
    d.add(stat("Uptime SLO burn (1h)", [prom(
        'slo:burn_rate:ratio_rate1h{service="snip", slo="uptime"}')], "none",
        "Burn rate of the probe-based uptime SLO.", BURN_THR, "background", decimals=1,
        link=("SLO detail", "/d/slo-detail?var-slo_service=snip&var-slo_name=uptime")), 4, 4)

    d.add(state_timeline("Probe results", [prom(f"max by (target) (probe_success{{{t}}})", "{{target}}")],
                         UP_DOWN, "One row per target. Red is a failed probe."), 14, 10)
    d.add(table("Targets", [
        prom(f"max by (target, tier, instance) (probe_success{{{t}}})", instant=True, fmt="table"),
        prom(f"max by (target, tier, instance) (probe_http_status_code{{{t}}})", instant=True, fmt="table"),
        prom(f"max by (target, tier, instance) (probe_duration_seconds{{{t}}})", instant=True, fmt="table"),
        prom(f"max by (target, tier, instance) (avg_over_time(probe_success{{{t}}}[$__range]))",
             instant=True, fmt="table")],
        [("target", "Target", {"width": 110}), ("tier", "Tier", {"width": 110}), ("instance", "URL", {}),
         ("Value #A", "State", {"width": 70, "cell": "bg", "mappings": UP_DOWN}),
         ("Value #B", "HTTP", {"width": 60, "unit": "none"}),
         ("Value #C", "Duration", {"width": 90, "unit": "s", "decimals": 0}),
         ("Value #D", "Uptime", {"width": 90, "unit": "percentunit", "decimals": 2, "cell": "text",
                                 "thr": thresholds((None, RED), (0.99, ORANGE), (0.999, GREEN))})],
        "Each probed endpoint with its last result and its uptime over the selected range.",
        sort="Uptime", sort_desc=False), 10, 10)
    d.add(timeseries("Probe duration by target", [
        prom(f"max by (target) (probe_duration_seconds{{{t}}})", "{{target}}")],
        "s", "End-to-end time of each probe. A component that is getting slow to answer its readiness "
             "check is usually about to fail it.", legend="list"), 12, 8)
    d.add(timeseries("Probe duration by phase", [
        prom(f"avg by (phase) (probe_http_duration_seconds{{{t}}})", "{{phase}}")],
        "s", "Where probe time goes: DNS resolution, TCP connect, TLS, server processing, transfer. "
             "Averaged over the selected targets.", stack=True, legend="list"), 12, 8)

    d.row("Synthetic user journeys")
    ok = 'loadgen_requests_total{job="loadgen", loadgen_outcome="ok"}'
    all_ = 'loadgen_requests_total{job="loadgen"}'
    d.add(stat("Journey success", [prom(
        f"sum(rate({ok}[<ri>])) / sum(rate({all_}[<ri>]))")], "percentunit",
        "Share of synthetic requests that got the response the client expected.",
        thresholds((None, RED), (0.99, ORANGE), (0.995, GREEN)), decimals=2), 4, 4)
    d.add(stat("Synthetic load", [prom(f"sum(rate({all_}[<ri>]))")], "reqps",
               "Requests per second the synthetic client is attempting.", INFO, decimals=1), 4, 4)
    d.add(stat("Server errors seen", [prom(
        'sum(rate(loadgen_requests_total{job="loadgen", loadgen_outcome="server_error"}[<ri>])) or vector(0)')],
        "reqps", "Synthetic requests answered with a 5xx.", thresholds((None, GREEN), (0.01, ORANGE), (0.5, RED)),
        decimals=2), 4, 4)
    d.add(stat("Network errors", [prom(
        'sum(rate(loadgen_requests_total{job="loadgen", loadgen_outcome="network_error"}[<ri>])) or vector(0)')],
        "reqps", "Requests that never got a response: connection refused, reset or timed out. The "
                 "server cannot count these.", ZERO_GOOD, "background", decimals=2), 4, 4)
    d.add(stat("Load shed", [prom(
        'sum(rate(loadgen_requests_total{job="loadgen", loadgen_outcome="shed"}[<ri>])) or vector(0)')],
        "reqps", "Requests the client could not even send because all of its workers were stuck "
                 "waiting on a slow service.", ZERO_GOOD, "background", decimals=2), 4, 4)
    d.add(stat("Journeys SLO burn (1h)", [prom(
        'slo:burn_rate:ratio_rate1h{service="snip", slo="journeys"}')], "none",
        "Burn rate of the client-measured journeys SLO.", BURN_THR, "background", decimals=1,
        link=("SLO detail", "/d/slo-detail?var-slo_service=snip&var-slo_name=journeys")), 4, 4)

    d.add(timeseries("Outcomes", [
        prom(f"sum by (loadgen_outcome) (rate({all_}[<ri>]))", "{{loadgen_outcome}}")],
        "reqps", "Every synthetic request by outcome. `unexpected_status` is a response the client did "
                 "not expect that is not a 5xx.", stack=True,
        overrides=[color("ok", GREEN), color("server_error", RED), color("network_error", PURPLE),
                   color("shed", ORANGE), color("unexpected_status", YELLOW)]), 8, 8)
    d.add(timeseries("Success ratio by journey", [prom(
        f"sum by (loadgen_scenario) (rate({ok}[<ri>])) / sum by (loadgen_scenario) (rate({all_}[<ri>]))",
        "{{loadgen_scenario}}")],
        "percentunit", "Success per scenario. One scenario dropping while the others hold points at "
                       "one endpoint.", min_=None, max_=1, decimals=2), 8, 8)
    d.add(timeseries("Client-side latency by journey (p95)", [prom(
        quantile(0.95, "le, loadgen_scenario", 'job="loadgen"', "loadgen_request_duration_seconds_bucket"),
        "{{loadgen_scenario}}")],
        "s", "Latency as the client experiences it, including the network and connection setup."), 8, 8)
    d.add(logs("Failed synthetic requests", '{service_name="loadgen"} | detected_level=~"warn|error"',
               "What the client saw when a journey failed, with a link to the trace."), 24, 8)
    return d


# ======================================================= Releases and change

def releases():
    d = Dashboard(
        "releases", "Releases & Change", "reliability/20-releases.json",
        "Most incidents start with a change. This dashboard shows what is running, when it started, "
        "and how the service behaved per version, so a regression can be tied to the release that "
        "introduced it.",
        "reliability", tags=["releases"], time_from="now-3h", refresh="30s")

    d.row("What is running")
    d.add(stat("snip version", [prom(
        'max by (service_version) (target_info{job="snip"})', "{{service_version}}", instant=True)], "none",
        "The service.version resource attribute reported by the running process.", INFO, graph="none",
        text="name"), 4, 4)
    d.add(stat("Commit", [prom(
        'max by (vcs_ref_head_revision) (target_info{job="snip"})', "{{vcs_ref_head_revision}}", instant=True)],
        "none", "The vcs.ref.head.revision resource attribute: the commit the binary was built from.",
        INFO, graph="none", text="name"), 4, 4)
    d.add(stat("Uptime", [prom('min(process_uptime_seconds{job="snip"})', instant=True)], "dtdurations",
               "Time since the youngest snip process started.", INFO, graph="none", decimals=1), 4, 4)
    d.add(stat("Process starts (this range)", [prom(
        'sum(resets(process_uptime_seconds{job="snip"}[$__range]))'
        ' + count(count_over_time(process_uptime_seconds{job="snip"}[$__range])) - 1', instant=True)], "none",
        "Restarts and replacements of the snip process over the selected range. Deploys and crashes "
        "both count.", thresholds((None, GREEN), (1, YELLOW), (4, RED)), graph="none", decimals=0), 4, 4)
    d.add(stat("Versions serving", [prom(
        'count(count by (service_version) (<H>_count{<APP>}))', instant=True)], "none",
        "Distinct versions currently reporting request metrics. More than one means a rollout is in "
        "progress (or a previous instance's series have not aged out yet).",
        thresholds((None, GREEN), (2, YELLOW)), graph="none"), 4, 4)
    d.add(stat("OpenTelemetry SDK", [prom(
        'max by (telemetry_sdk_language, telemetry_sdk_version) (target_info{job="snip"})',
        "{{telemetry_sdk_language}} {{telemetry_sdk_version}}", instant=True)], "none",
        "Language and version of the OpenTelemetry SDK inside the service.", INFO, graph="none",
        text="name"), 4, 4)

    d.row("Before and after")
    d.add(state_timeline("Version timeline", [prom(
        'max by (service_version, instance) (target_info{job="snip"})', "{{service_version}} @ {{instance}}")],
        value_map({"1": ("running", GREEN)}),
        "Which version was running on which instance. A gap is downtime; an overlap is a rolling deploy."), 24, 6)
    d.add(timeseries("Error ratio by version", [prom(
        '(sum by (service_version) (rate(<H>_count{<APP>, http_response_status_code=~"5.."}[<ri>]))'
        " or sum by (service_version) (rate(<H>_count{<APP>}[<ri>])) * 0)"
        " / sum by (service_version) (rate(<H>_count{<APP>}[<ri>]))", "{{service_version}}")],
        "percentunit", "5xx ratio split by the version that served the request: the fastest way to see "
                       "whether a release made things worse.", decimals=2, soft_max=0.005,
        thr=thresholds((None, "transparent"), (0.001, RED)), thr_style="dashed"), 8, 8)
    d.add(timeseries("p99 latency by version", [prom(
        quantile(0.99, "le, service_version", "<APP>"), "{{service_version}}")],
        "s", "Tail latency split by version.",
        thr=thresholds((None, "transparent"), (0.25, RED)), thr_style="dashed"), 8, 8)
    d.add(timeseries("Throughput by version", [prom(
        "sum by (service_version) (rate(<H>_count{<APP>}[<ri>]))", "{{service_version}}")],
        "reqps", "Traffic moving from one version to the next during a rollout.", stack=True), 8, 8)
    d.add(timeseries("CPU per request", [prom(
        'sum(rate(process_cpu_time_seconds_total{job="snip"}[<ri>])) / sum(rate(<H>_count{<APP>}[<ri>]))',
        "CPU seconds per request")],
        "s", "Efficiency regressions show up here before they show up in latency."), 8, 7)
    d.add(timeseries("Memory after start", [
        prom('max by (instance) (process_memory_usage_bytes{job="snip"})', "{{instance}}")],
        "bytes", "Resident memory per instance. A new version that settles higher than the last one "
                 "has a memory regression."), 8, 7)
    d.add(timeseries("Process uptime", [
        prom('max by (instance) (process_uptime_seconds{job="snip"})', "{{instance}}")],
        "dtdurations", "A sawtooth is a crash loop. Each drop to zero is a start.", legend="list"), 8, 7)

    d.row("The platform")
    d.add(table("Component versions", [prom(
        'count by (job, version, revision, goversion) ({__name__=~".+_build_info", __name__!="go_build_info", '
        'job!=""})', instant=True, fmt="table")],
        [("job", "Component", {"width": 180}), ("version", "Version", {"width": 160}),
         ("goversion", "Go", {"width": 110}), ("revision", "Revision", {})],
        "Versions of the observability stack, read from each component's build_info metric. They are "
        "pinned in docker-compose.yml.", hide=("Time", "Value"), merge=False, sort="Component",
        sort_desc=False), 12, 9)
    d.add(table("Configuration reloads", [prom(
        "max by (job) (time() - prometheus_config_last_reload_success_timestamp_seconds)"
        " or max by (job) (time() - alertmanager_config_last_reload_success_timestamp_seconds)"
        " or max by (job) (time() - alloy_config_last_load_success_timestamp_seconds)"
        " or max by (job) (time() - blackbox_exporter_config_last_reload_success_timestamp_seconds)",
        instant=True, fmt="table")],
        [("job", "Component", {}),
         ("Value", "Since last successful load", {"unit": "dtdurations", "decimals": 1})],
        "How long ago each component last loaded its configuration successfully. A very recent value "
        "next to an anomaly is a suspect.", merge=False, sort="Since last successful load",
        sort_desc=False), 12, 9)
    d.add(logs("Lifecycle events",
               '{service_name=~"snip|loadgen"} |~ "server started|shutdown|chaos experiment|load generation st"',
               "Starts, stops and chaos experiments: the changes most likely to explain an anomaly."), 24, 8)
    return d


# ================================================================== Capacity

def capacity():
    d = Dashboard(
        "capacity", "Capacity & Saturation", "reliability/25-capacity.json",
        "How close every finite resource is to its limit, and how fast it is getting there. Saturation "
        "is the leading indicator: latency and errors follow it.",
        "reliability", tags=["capacity"], time_from="now-3h", refresh="30s")

    used = thresholds((None, GREEN), (0.7, ORANGE), (0.85, RED))
    d.row("Headroom")
    d.add(gauge("Link store", [prom(
        'max(snip_links_stored{job="snip"}) / max(snip_links_limit{job="snip"})')], "percentunit",
        "Links held against snip_links_limit. At 100% creations fail with 507.", used), 4, 6)
    d.add(gauge("Redirect cache", [prom(
        'max(snip_cache_entries{job="snip"}) / max(snip_cache_limit{job="snip"})')], "percentunit",
        "Cache entries against snip_cache_limit. A full cache evicts, which lowers the hit ratio.",
        thresholds((None, GREEN), (0.9, YELLOW))), 4, 6)
    d.add(gauge("CPU (snip)", [prom(
        'sum(rate(process_cpu_time_seconds_total{job="snip"}[<ri>])) / max(go_processor_limit{job="snip"})')],
        "percentunit", "CPU used as a share of the cores available to the Go scheduler.", used), 4, 6)
    d.add(gauge("File descriptors (snip)", [prom(
        'max(process_open_file_descriptor_count{job="snip"} / process_open_file_descriptor_limit{job="snip"})')],
        "percentunit", "Open descriptors against the process limit.", used), 4, 6)
    d.add(gauge("Host memory", [prom(
        '1 - max(node_memory_MemAvailable_bytes{job="node"} / node_memory_MemTotal_bytes{job="node"})')],
        "percentunit", "Memory in use on the Docker host (the Linux VM on Docker Desktop).", used), 4, 6)
    d.add(gauge("Host disk", [prom(
        '1 - min(node_filesystem_avail_bytes{job="node", fstype!~"tmpfs|overlay|squashfs|vfat|iso9660|9p|fuse.*"}'
        ' / node_filesystem_size_bytes{job="node", fstype!~"tmpfs|overlay|squashfs|vfat|iso9660|9p|fuse.*"})')],
        "percentunit", "Fullest real filesystem on the Docker host. Every telemetry store writes here.",
        used), 4, 6)

    d.row("Demand")
    d.add(timeseries("Throughput: now, 1h mean, 1h peak", [
        prom("sum(rate(<H>_count{<APP>}[<ri>]))", "now"),
        prom("avg_over_time(sum(rate(<H>_count{<APP>}[1m]))[1h:1m])", "1h mean"),
        prom("max_over_time(sum(rate(<H>_count{<APP>}[1m]))[1h:1m])", "1h peak")],
        "reqps", "Capacity is planned for the peak, not the mean.",
        overrides=[dashed("1h mean", GREY), dashed("1h peak", ORANGE)]), 8, 8)
    d.add(timeseries("Concurrency", [
        prom('sum(http_server_active_requests{job="snip"})', "in-flight requests"),
        prom('max(go_goroutine_count{job="snip"})', "goroutines")],
        "short", "In-flight requests and the goroutines serving them. Throughput = concurrency / "
                 "latency, so concurrency rising at constant throughput means latency is rising."), 8, 8)
    d.add(timeseries("Cost per request", [
        prom('sum(rate(process_cpu_time_seconds_total{job="snip"}[<ri>])) / sum(rate(<H>_count{<APP>}[<ri>]))',
             "CPU seconds")],
        "s", "CPU time per request. Multiply by expected peak throughput to get the cores needed."), 8, 8)

    d.row("Growth and time to exhaustion")
    d.add(timeseries("Link store growth", [
        prom('max(snip_links_stored{job="snip"})', "links stored"),
        prom('max(predict_linear(snip_links_stored{job="snip"}[30m], 6 * 3600))', "forecast in 6h"),
        prom('max(snip_links_limit{job="snip"})', "capacity")],
        "short", "Links stored, with a linear forecast six hours ahead based on the last 30 minutes. "
                 "Capacity is the limit the process exports, not a number baked into the dashboard.",
        overrides=[dashed("capacity", RED), dashed("forecast in 6h", BLUE)]), 8, 8)
    d.add(stat("Link store full in", [prom(
        '(max(snip_links_limit{job="snip"}) - max(snip_links_stored{job="snip"}))'
        ' / (max(deriv(snip_links_stored{job="snip"}[30m])) > 0)',
        instant=True)], "dtdurations",
        "Time until the link store is full at the growth rate of the last 30 minutes.",
        thresholds((None, RED), (86400, ORANGE), (7 * 86400, GREEN)), graph="none", decimals=1,
        no_value="not growing"), 4, 8)
    d.add(timeseries("Prometheus active series", [
        prom('max(prometheus_tsdb_head_series{job="prometheus"})', "active series")],
        "short", "Series in the TSDB head. Memory use is roughly proportional to this, and unbounded "
                 "growth means a cardinality leak."), 6, 8)
    d.add(timeseries("Storage used by the telemetry stores", [
        prom('sum(prometheus_tsdb_storage_blocks_bytes{job="prometheus"}) + '
             'sum(prometheus_tsdb_wal_storage_size_bytes{job="prometheus"}) + '
             'sum(prometheus_tsdb_head_chunks_storage_size_bytes{job="prometheus"})', "prometheus (blocks + WAL + head)"),
        prom('sum(loki_ingester_wal_bytes_in_use{job="loki"})', "loki (WAL in use)")],
        "bytes", "Disk held by Prometheus and by Loki's write-ahead log."), 6, 8)

    d.row("Platform resource use")
    cpu = ('sum by (job) (rate(process_cpu_seconds_total{tier="observability"}[<ri>]))'
           ' or sum by (job) (rate(process_cpu_time_seconds_total[<ri>]))')
    mem = ('max by (job) (process_resident_memory_bytes{tier="observability"})'
           ' or max by (job) (process_memory_usage_bytes)')
    d.add(timeseries("CPU by process", [prom(cpu, "{{job}}")], "none",
                     "CPU cores used by every process in the stack, workload and platform alike.",
                     stack=True, decimals=3), 8, 8)
    d.add(timeseries("Memory by process", [prom(mem, "{{job}}")], "bytes",
                     "Resident memory of every process in the stack.", stack=True), 8, 8)
    d.add(timeseries("Host pressure (PSI)", [
        prom('rate(node_pressure_cpu_waiting_seconds_total{job="node"}[<ri>])', "cpu waiting"),
        prom('rate(node_pressure_memory_waiting_seconds_total{job="node"}[<ri>])', "memory waiting"),
        prom('rate(node_pressure_io_waiting_seconds_total{job="node"}[<ri>])', "io waiting")],
        "percentunit", "Share of time at least one task was stalled waiting for a resource. Pressure is "
                       "saturation measured directly rather than inferred from utilisation.",
        soft_max=0.05), 8, 8)
    return d


def build(slos, burn_alerts):
    return [slo_overview(slos, burn_alerts), slo_detail(), alerts(), synthetics(), releases(), capacity()]
