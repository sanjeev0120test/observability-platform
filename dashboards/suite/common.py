"""Expressions, thresholds and variables shared by more than one dashboard.

Keeping them here is what makes "red" mean the same thing everywhere and
guarantees that two dashboards showing "error ratio" compute it identically.
"""
from __future__ import annotations

from lib import BLUE, GREEN, ORANGE, RED, YELLOW, query_var, thresholds

# Thresholds.
BURN_THR = thresholds((None, GREEN), (1, YELLOW), (6, ORANGE), (14.4, RED))
BUDGET_USED_THR = thresholds((None, GREEN), (0.5, YELLOW), (0.8, ORANGE), (1, RED))
P99_THR = thresholds((None, GREEN), (0.25, ORANGE), (0.5, RED))
ERR_THR = thresholds((None, GREEN), (0.001, ORANGE), (0.01, RED))
ZERO_GOOD = thresholds((None, GREEN), (0.000001, RED))
INFO = thresholds((None, BLUE))

SLO_PERIOD_SECONDS = 30 * 24 * 3600

# The Route variable. Requests that matched no route carry no http.route
# attribute; the All option (".*") includes them. The index is Go's exact-root
# pattern "/{$}", not a prefix match, so that is the label value.
ROUTE = query_var("route", "Route", 'label_values(http_server_request_duration_seconds_count{job="snip"}, http_route)')

# RED expressions for the service.
REQ = "sum(rate(<H>_count{<R>}[<ri>]))"
ERR = '(sum(rate(<H>_count{<R>, http_response_status_code=~"5.."}[<ri>])) or vector(0))'
BUCKETS = "sum by (le) (rate(<H>_bucket{<R>}[<ri>]))"
AVAIL_ERR_RANGE = ('(sum(increase(<H>_count{<APP>, http_response_status_code=~"5.."}[$__range])) or vector(0))'
                   " / sum(increase(<H>_count{<APP>}[$__range]))")


def quantile(q, by="le", selector="<R>", metric="<H>_bucket", window="<ri>"):
    return f"histogram_quantile({q}, sum by ({by}) (rate({metric}{{{selector}}}[{window}])))"


def routed(expr):
    """Give requests that matched no route a readable name in legends."""
    return f'label_replace({expr}, "http_route", "(unmatched)", "http_route", "")'


def budget_used(selector, window="$__range"):
    """Share of the 30-day error budget consumed during `window`.

    Burn rate 1x consumes the budget in exactly one period, so the time
    integral of the burn rate over a window, divided by the period, is the
    fraction of the budget that window cost.
    """
    seconds = "$__range_s" if window == "$__range" else None
    assert seconds, "only the dashboard range is supported"
    return (f"avg_over_time(slo:burn_rate:ratio_rate5m{{{selector}}}[{window}]) * {seconds} / "
            f"{SLO_PERIOD_SECONDS}")
