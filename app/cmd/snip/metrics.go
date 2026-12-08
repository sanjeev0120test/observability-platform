package main

import (
	"runtime"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promauto"
)

// Buckets are chosen around the latency SLO threshold (250ms) so that the
// SLI can be computed exactly from a bucket boundary instead of interpolated.
var latencyBuckets = []float64{0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5}

// metrics holds every instrument the service exposes. Label sets are kept
// deliberately small and bounded: route is the mux pattern (never the raw
// path) and high-cardinality dimensions such as the short code live in logs
// and traces instead.
type metrics struct {
	// RED
	requests *prometheus.CounterVec
	duration *prometheus.HistogramVec
	inFlight prometheus.Gauge
	respSize *prometheus.CounterVec
	panics   prometheus.Counter

	// Business
	linksCreated       prometheus.Counter
	linksStored        prometheus.Gauge
	redirects          *prometheus.CounterVec
	validationFailures *prometheus.CounterVec

	// Dependencies
	cacheRequests *prometheus.CounterVec
	cacheEntries  prometheus.Gauge
	storeDuration *prometheus.HistogramVec
}

func newRegistry() *prometheus.Registry {
	reg := prometheus.NewRegistry()
	reg.MustRegister(
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
	)
	return reg
}

func newMetrics(reg prometheus.Registerer, chaos *Chaos, version, commit string) *metrics {
	f := promauto.With(reg)
	m := &metrics{
		requests: f.NewCounterVec(prometheus.CounterOpts{
			Name: "http_requests_total",
			Help: "HTTP requests served, by method, route pattern and status code.",
		}, []string{"method", "route", "status"}),
		duration: f.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "http_request_duration_seconds",
			Help:    "HTTP request latency, by method and route pattern.",
			Buckets: latencyBuckets,
		}, []string{"method", "route"}),
		inFlight: f.NewGauge(prometheus.GaugeOpts{
			Name: "http_requests_in_flight",
			Help: "HTTP requests currently being served.",
		}),
		respSize: f.NewCounterVec(prometheus.CounterOpts{
			Name: "http_response_size_bytes_total",
			Help: "Bytes written in HTTP response bodies, by route pattern.",
		}, []string{"route"}),
		panics: f.NewCounter(prometheus.CounterOpts{
			Name: "http_panics_total",
			Help: "Handler panics recovered by the HTTP middleware.",
		}),
		linksCreated: f.NewCounter(prometheus.CounterOpts{
			Name: "snip_links_created_total",
			Help: "Short links created.",
		}),
		linksStored: f.NewGauge(prometheus.GaugeOpts{
			Name: "snip_links_stored",
			Help: "Short links currently held in the store.",
		}),
		redirects: f.NewCounterVec(prometheus.CounterOpts{
			Name: "snip_redirects_total",
			Help: "Redirect lookups, by result (hit, miss, error).",
		}, []string{"result"}),
		validationFailures: f.NewCounterVec(prometheus.CounterOpts{
			Name: "snip_url_validation_failures_total",
			Help: "Rejected link creations, by validation failure reason.",
		}, []string{"reason"}),
		cacheRequests: f.NewCounterVec(prometheus.CounterOpts{
			Name: "snip_cache_requests_total",
			Help: "Redirect cache lookups, by result (hit, miss).",
		}, []string{"result"}),
		cacheEntries: f.NewGauge(prometheus.GaugeOpts{
			Name: "snip_cache_entries",
			Help: "Entries currently held in the redirect cache.",
		}),
		storeDuration: f.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "snip_store_operation_duration_seconds",
			Help:    "Store operation latency, by operation and result (ok, not_found, error).",
			Buckets: latencyBuckets,
		}, []string{"op", "result"}),
	}

	f.NewGaugeVec(prometheus.GaugeOpts{
		Name: "snip_build_info",
		Help: "Build metadata; the value is always 1.",
	}, []string{"version", "commit", "goversion"}).WithLabelValues(version, commit, runtime.Version()).Set(1)

	// Chaos state is exported so that dashboards can annotate experiments and
	// nobody has to wonder whether an incident was real or injected.
	f.NewGaugeFunc(prometheus.GaugeOpts{
		Name: "snip_chaos_active",
		Help: "1 while a fault-injection experiment is running.",
	}, func() float64 {
		if chaos.Current().Active {
			return 1
		}
		return 0
	})
	f.NewGaugeFunc(prometheus.GaugeOpts{
		Name: "snip_chaos_error_rate",
		Help: "Probability of an injected store failure.",
	}, func() float64 { return chaos.Current().ErrorRate })
	f.NewGaugeFunc(prometheus.GaugeOpts{
		Name: "snip_chaos_latency_seconds",
		Help: "Injected store latency.",
	}, func() float64 { return chaos.Current().Latency.Seconds() })

	// Pre-create the series the SLO rules depend on so ratios are defined
	// from the first scrape instead of appearing with the first error.
	for _, r := range []string{"hit", "miss", "error"} {
		m.redirects.WithLabelValues(r)
	}
	for _, r := range []string{"hit", "miss"} {
		m.cacheRequests.WithLabelValues(r)
	}
	return m
}
