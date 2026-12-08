package main

import (
	"context"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
)

// Attribute keys. HTTP, database and error keys are OpenTelemetry semantic
// conventions; application-specific keys are namespaced under "snip.".
// Every key here is bounded: unbounded dimensions (short code, destination
// host, trace ID) belong on spans and log records, never on metrics.
const (
	keyRedirectResult   = attribute.Key("snip.redirect.result")   // hit | miss | error
	keyCacheResult      = attribute.Key("snip.cache.result")      // hit | miss
	keyValidationReason = attribute.Key("snip.validation.reason") // empty | too_long | bad_scheme | ...
	keyStoreResult      = attribute.Key("snip.store.result")      // ok | not_found | error
	keyDBSystem         = attribute.Key("db.system.name")
	keyDBOperation      = attribute.Key("db.operation.name")
	keyErrorType        = attribute.Key("error.type")
)

// metrics holds the instruments the service records itself. Request rate,
// errors and duration are not here: they come from the otelhttp
// instrumentation as http.server.request.duration.
type metrics struct {
	activeRequests     metric.Int64UpDownCounter
	responseSize       metric.Int64Histogram
	panics             metric.Int64Counter
	linksCreated       metric.Int64Counter
	redirects          metric.Int64Counter
	validationFailures metric.Int64Counter
	cacheRequests      metric.Int64Counter
	storeDuration      metric.Float64Histogram
	requestSize        metric.Int64Histogram
}

func newMetrics(m metric.Meter) (*metrics, error) {
	var (
		mt  metrics
		err error
	)
	if mt.activeRequests, err = m.Int64UpDownCounter("http.server.active_requests",
		metric.WithUnit("{request}"),
		metric.WithDescription("Number of active HTTP server requests.")); err != nil {
		return nil, err
	}
	// otelhttp records request duration only; response size is recorded here
	// under its semantic-convention name with coarse buckets.
	if mt.responseSize, err = m.Int64Histogram("http.server.response.body.size",
		metric.WithUnit("By"),
		metric.WithDescription("Size of HTTP server response bodies."),
		metric.WithExplicitBucketBoundaries(256, 1024, 4096, 16384, 65536)); err != nil {
		return nil, err
	}
	if mt.panics, err = m.Int64Counter("snip.http.panics",
		metric.WithUnit("{panic}"),
		metric.WithDescription("Handler panics recovered by the HTTP middleware.")); err != nil {
		return nil, err
	}
	if mt.linksCreated, err = m.Int64Counter("snip.links.created",
		metric.WithUnit("{link}"),
		metric.WithDescription("Short links created.")); err != nil {
		return nil, err
	}
	if mt.redirects, err = m.Int64Counter("snip.redirects",
		metric.WithUnit("{redirect}"),
		metric.WithDescription("Redirect lookups, by result.")); err != nil {
		return nil, err
	}
	if mt.validationFailures, err = m.Int64Counter("snip.url.validation.failures",
		metric.WithUnit("{request}"),
		metric.WithDescription("Link creations rejected by validation, by reason.")); err != nil {
		return nil, err
	}
	if mt.cacheRequests, err = m.Int64Counter("snip.cache.requests",
		metric.WithUnit("{request}"),
		metric.WithDescription("Redirect cache lookups, by result.")); err != nil {
		return nil, err
	}
	if mt.storeDuration, err = m.Float64Histogram("db.client.operation.duration",
		metric.WithUnit("s"),
		metric.WithDescription("Duration of store operations.")); err != nil {
		return nil, err
	}
	if mt.requestSize, err = m.Int64Histogram("http.server.request.body.size",
		metric.WithUnit("By"),
		metric.WithDescription("Size of HTTP server request bodies, when the client declared one."),
		metric.WithExplicitBucketBoundaries(256, 1024, 4096, 8192)); err != nil {
		return nil, err
	}
	return &mt, nil
}

// registerGauges exports current state through asynchronous instruments, so
// values are read at collection time and can never go stale.
func registerGauges(m metric.Meter, store *Store, cache *cache, chaos *Chaos) error {
	stored, err := m.Int64ObservableGauge("snip.links.stored",
		metric.WithUnit("{link}"), metric.WithDescription("Short links currently held in the store."))
	if err != nil {
		return err
	}
	entries, err := m.Int64ObservableGauge("snip.cache.entries",
		metric.WithUnit("{entry}"), metric.WithDescription("Entries currently held in the redirect cache."))
	if err != nil {
		return err
	}
	// Chaos state is exported so dashboards can annotate experiments and
	// nobody has to wonder whether an incident was real or injected.
	active, err := m.Int64ObservableGauge("snip.chaos.active",
		metric.WithDescription("1 while a fault-injection experiment is running."))
	if err != nil {
		return err
	}
	errorRate, err := m.Float64ObservableGauge("snip.chaos.error_rate",
		metric.WithDescription("Probability of an injected store failure."))
	if err != nil {
		return err
	}
	latency, err := m.Float64ObservableGauge("snip.chaos.latency",
		metric.WithUnit("s"), metric.WithDescription("Injected store latency."))
	if err != nil {
		return err
	}
	linkLimit, err := m.Int64ObservableGauge("snip.links.limit",
		metric.WithUnit("{link}"), metric.WithDescription("Maximum number of links the store will hold."))
	if err != nil {
		return err
	}
	cacheLimit, err := m.Int64ObservableGauge("snip.cache.limit",
		metric.WithUnit("{entry}"), metric.WithDescription("Maximum number of entries the redirect cache will hold."))
	if err != nil {
		return err
	}

	_, err = m.RegisterCallback(func(_ context.Context, o metric.Observer) error {
		o.ObserveInt64(stored, int64(store.Len()))
		o.ObserveInt64(entries, int64(cache.Len()))
		o.ObserveInt64(linkLimit, int64(store.Limit()))
		o.ObserveInt64(cacheLimit, int64(cache.Limit()))
		c := chaos.Current()
		if c.Active {
			o.ObserveInt64(active, 1)
		} else {
			o.ObserveInt64(active, 0)
		}
		o.ObserveFloat64(errorRate, c.ErrorRate)
		o.ObserveFloat64(latency, c.Latency.Seconds())
		return nil
	}, stored, entries, active, errorRate, latency, linkLimit, cacheLimit)
	return err
}
