// Package telemetry configures OpenTelemetry for every binary in this repo.
//
// One call to Setup yields the three signals, all exported over OTLP to the
// collector and all describing the same resource:
//
//	traces   OTel SDK -> OTLP -> collector -> Tempo
//	metrics  OTel SDK -> OTLP -> collector -> Prometheus (OTLP receiver)
//	logs     slog -> OTel log bridge -> OTLP -> collector -> Loki (OTLP)
//
// Configuration follows the OpenTelemetry environment variable specification
// (OTEL_SERVICE_NAME, OTEL_RESOURCE_ATTRIBUTES, OTEL_EXPORTER_OTLP_ENDPOINT,
// OTEL_TRACES_SAMPLER, OTEL_METRIC_EXPORT_INTERVAL, ...), so operators tune
// telemetry without code changes and without learning anything specific to
// this service.
//
// If OTEL_EXPORTER_OTLP_ENDPOINT is unset nothing is exported: spans are still
// created (so stdout logs keep their trace_id) and the process runs normally.
// Telemetry must never be a reason for a service to fail to start.
package telemetry

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"strings"

	"go.opentelemetry.io/contrib/bridges/otelslog"
	"go.opentelemetry.io/contrib/instrumentation/runtime"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlpmetric/otlpmetrichttp"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/log/global"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/propagation"
	sdklog "go.opentelemetry.io/otel/sdk/log"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

// DurationBuckets are the explicit histogram boundaries (seconds) used for
// every latency histogram. They extend the OpenTelemetry HTTP defaults with
// 1ms and 2.5ms because this service answers in single-digit milliseconds,
// and they contain 0.25 so the latency SLO is an exact bucket boundary.
var DurationBuckets = []float64{0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 10}

// Telemetry is the configured set of providers for one process.
type Telemetry struct {
	Logger         *slog.Logger
	TracerProvider trace.TracerProvider
	MeterProvider  metric.MeterProvider

	shutdown []func(context.Context) error
}

// Shutdown flushes and stops every provider. Call it before the process
// exits or the last few seconds of telemetry are lost.
func (t *Telemetry) Shutdown(ctx context.Context) error {
	var errs []error
	for i := len(t.shutdown) - 1; i >= 0; i-- {
		errs = append(errs, t.shutdown[i](ctx))
	}
	return errors.Join(errs...)
}

// Setup installs global providers and returns them. attrs are added to the
// resource that describes this process on every signal.
func Setup(ctx context.Context, service, version string, attrs ...attribute.KeyValue) (*Telemetry, error) {
	level := parseLevel(os.Getenv("LOG_LEVEL"))
	stdout := NewStdoutHandler(os.Stdout, level).WithAttrs([]slog.Attr{
		slog.String("service", service), slog.String("version", version),
	})

	// SDK-internal errors go to stdout only; routing them through the OTLP
	// log pipeline would loop when that pipeline is what is failing.
	sdkLog := slog.New(stdout)
	otel.SetErrorHandler(otel.ErrorHandlerFunc(func(err error) {
		sdkLog.Warn("opentelemetry sdk error", "error", err.Error())
	}))
	otel.SetTextMapPropagator(propagation.NewCompositeTextMapPropagator(
		propagation.TraceContext{}, propagation.Baggage{},
	))

	res := newResource(ctx, service, version, attrs)
	exporting := os.Getenv("OTEL_EXPORTER_OTLP_ENDPOINT") != ""
	t := &Telemetry{}

	// Traces. The sampler is taken from OTEL_TRACES_SAMPLER by the SDK.
	traceOpts := []sdktrace.TracerProviderOption{sdktrace.WithResource(res)}
	if exporting {
		exp, err := otlptracehttp.New(ctx)
		if err != nil {
			return nil, err
		}
		traceOpts = append(traceOpts, sdktrace.WithBatcher(exp))
	}
	tp := sdktrace.NewTracerProvider(traceOpts...)
	otel.SetTracerProvider(tp)
	t.TracerProvider = tp
	t.shutdown = append(t.shutdown, tp.Shutdown)

	// Metrics. Exemplars are attached by the SDK whenever a measurement is
	// recorded inside a sampled span, which is what links a latency bucket to
	// the trace that landed in it.
	metricOpts := []sdkmetric.Option{sdkmetric.WithResource(res), sdkmetric.WithView(durationViews()...)}
	if exporting {
		exp, err := otlpmetrichttp.New(ctx)
		if err != nil {
			return nil, err
		}
		metricOpts = append(metricOpts, sdkmetric.WithReader(sdkmetric.NewPeriodicReader(exp)))
	}
	mp := sdkmetric.NewMeterProvider(metricOpts...)
	otel.SetMeterProvider(mp)
	t.MeterProvider = mp
	t.shutdown = append(t.shutdown, mp.Shutdown)

	// Logs. stdout stays (twelve-factor, `docker logs`); OTLP is added so
	// records reach Loki with resource attributes and trace context attached
	// by the SDK rather than parsed back out of text.
	handlers := []slog.Handler{stdout}
	if exporting {
		exp, err := otlploghttp.New(ctx)
		if err != nil {
			return nil, err
		}
		lp := sdklog.NewLoggerProvider(
			sdklog.WithResource(res),
			sdklog.WithProcessor(sdklog.NewBatchProcessor(exp)),
		)
		global.SetLoggerProvider(lp)
		handlers = append(handlers, otelslog.NewHandler(service, otelslog.WithLoggerProvider(lp)))
		t.shutdown = append(t.shutdown, lp.Shutdown)
	}
	t.Logger = slog.New(fanout{min: level, handlers: handlers})

	// Runtime and process metrics (Go and process semantic conventions).
	if err := runtime.Start(runtime.WithMeterProvider(mp)); err != nil {
		return nil, err
	}
	if err := registerProcessMetrics(mp.Meter("github.com/sanjeev0120test/observability-platform/app/internal/telemetry")); err != nil {
		return nil, err
	}
	return t, nil
}

// newResource describes this process. Code supplies defaults; the standard
// environment variables are applied last so operators can override anything.
func newResource(ctx context.Context, service, version string, extra []attribute.KeyValue) *resource.Resource {
	host, _ := os.Hostname()
	res, err := resource.New(ctx,
		resource.WithAttributes(append([]attribute.KeyValue{
			attribute.String("service.name", service),
			attribute.String("service.version", version),
			attribute.String("service.instance.id", host),
		}, extra...)...),
		resource.WithTelemetrySDK(),
		resource.WithHost(),
		resource.WithFromEnv(),
	)
	if res == nil || (err != nil && len(res.Attributes()) == 0) {
		return resource.Default()
	}
	return res
}

func durationViews() []sdkmetric.View {
	names := []string{
		"http.server.request.duration",
		"http.client.request.duration",
		"db.client.operation.duration",
		"loadgen.request.duration",
	}
	views := make([]sdkmetric.View, 0, len(names))
	for _, name := range names {
		views = append(views, sdkmetric.NewView(
			sdkmetric.Instrument{Name: name},
			sdkmetric.Stream{Aggregation: sdkmetric.AggregationExplicitBucketHistogram{Boundaries: DurationBuckets}},
		))
	}
	return views
}

func parseLevel(s string) slog.Level {
	var lvl slog.Level
	if err := lvl.UnmarshalText([]byte(s)); err != nil {
		return slog.LevelInfo
	}
	return lvl
}

// NewStdoutHandler returns a JSON handler that adds trace_id and span_id from
// the context and writes lower-case levels.
func NewStdoutHandler(w io.Writer, level slog.Level) slog.Handler {
	return traceHandler{slog.NewJSONHandler(w, &slog.HandlerOptions{
		Level: level,
		ReplaceAttr: func(groups []string, a slog.Attr) slog.Attr {
			if a.Key == slog.LevelKey && len(groups) == 0 {
				a.Value = slog.StringValue(strings.ToLower(a.Value.String()))
			}
			return a
		},
	})}
}

type traceHandler struct{ slog.Handler }

func (h traceHandler) Handle(ctx context.Context, r slog.Record) error {
	if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
		r.AddAttrs(
			slog.String("trace_id", sc.TraceID().String()),
			slog.String("span_id", sc.SpanID().String()),
		)
	}
	return h.Handler.Handle(ctx, r)
}

func (h traceHandler) WithAttrs(a []slog.Attr) slog.Handler {
	return traceHandler{h.Handler.WithAttrs(a)}
}

func (h traceHandler) WithGroup(n string) slog.Handler {
	return traceHandler{h.Handler.WithGroup(n)}
}

// fanout sends each record to every handler, so stdout and OTLP always agree.
type fanout struct {
	min      slog.Level
	handlers []slog.Handler
}

func (f fanout) Enabled(_ context.Context, l slog.Level) bool { return l >= f.min }

func (f fanout) Handle(ctx context.Context, r slog.Record) error {
	var errs []error
	for _, h := range f.handlers {
		errs = append(errs, h.Handle(ctx, r.Clone()))
	}
	return errors.Join(errs...)
}

func (f fanout) WithAttrs(a []slog.Attr) slog.Handler {
	hs := make([]slog.Handler, len(f.handlers))
	for i, h := range f.handlers {
		hs[i] = h.WithAttrs(a)
	}
	return fanout{min: f.min, handlers: hs}
}

func (f fanout) WithGroup(n string) slog.Handler {
	hs := make([]slog.Handler, len(f.handlers))
	for i, h := range f.handlers {
		hs[i] = h.WithGroup(n)
	}
	return fanout{min: f.min, handlers: hs}
}
