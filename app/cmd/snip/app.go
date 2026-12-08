package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/trace"
)

//go:embed index.html
var indexHTML []byte

// scope is the instrumentation scope name of everything this package emits.
const scope = "github.com/sanjeev0120test/observability-platform/app/cmd/snip"

// Config is the runtime configuration of the service.
type Config struct {
	Addr             string
	AdminAddr        string
	PublicURL        string
	StoreLatency     time.Duration
	StoreFailureRate float64
	CacheTTL         time.Duration
	MaxLinks         int
	CacheLimit       int
}

// App is the snip URL shortener.
type App struct {
	cfg    Config
	log    *slog.Logger
	tp     trace.TracerProvider
	mp     metric.MeterProvider
	m      *metrics
	chaos  *Chaos
	store  *Store
	cache  *cache
	tracer trace.Tracer
	ready  atomic.Bool
	sf     flightGroup
}

// NewApp wires the service to the given telemetry providers. Providers are
// injected rather than read from globals so tests can observe exactly what
// the service emits.
func NewApp(cfg Config, log *slog.Logger, tp trace.TracerProvider, mp metric.MeterProvider) (*App, error) {
	if cfg.MaxLinks <= 0 {
		cfg.MaxLinks = 100_000
	}
	if cfg.CacheLimit <= 0 {
		cfg.CacheLimit = 5000
	}
	meter := mp.Meter(scope, metric.WithInstrumentationVersion(version))
	m, err := newMetrics(meter)
	if err != nil {
		return nil, err
	}
	a := &App{
		cfg: cfg, log: log, tp: tp, mp: mp, m: m, chaos: &Chaos{},
		tracer: tp.Tracer(scope, trace.WithInstrumentationVersion(version)),
	}
	a.store = NewStore(cfg.MaxLinks, cfg.StoreLatency, cfg.StoreFailureRate, a.chaos, a.m, a.tracer)
	a.cache = newCache(cfg.CacheTTL, cfg.CacheLimit, a.m)
	if err := registerGauges(meter, a.store, a.cache, a.chaos); err != nil {
		return nil, err
	}
	// Export the panic counter from zero. A counter that first appears with
	// the value 1 has no earlier sample to be compared with, so increase()
	// would miss the very event it exists to report.
	a.m.panics.Add(context.Background(), 0)
	a.ready.Store(true)
	return a, nil
}

// Routes builds the HTTP handler.
//
// User-facing routes are instrumented by otelhttp, which produces the server
// span and http.server.request.duration with http.route taken from the
// matched ServeMux pattern - a bounded value by construction. Operational
// endpoints (health, admin) bypass the instrumentation entirely so probes
// cannot dilute the SLIs. A request that matches no route gets no http.route
// attribute, as the HTTP semantic conventions require, so path scanning can
// never mint new time series.
func (a *App) Routes() http.Handler {
	api := http.NewServeMux()
	api.HandleFunc("GET /{$}", a.handleIndex)
	api.HandleFunc("POST /api/v1/links", a.handleCreate)
	api.HandleFunc("GET /api/v1/links/{code}", a.handleGet)
	api.HandleFunc("GET /r/{code}", a.handleRedirect)

	ops := http.NewServeMux()
	ops.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	ops.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if !a.ready.Load() {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "shutting down"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})
	ops.HandleFunc("GET /admin/chaos", a.handleChaosGet)
	ops.HandleFunc("POST /admin/chaos", a.handleChaosSet)
	ops.HandleFunc("DELETE /admin/chaos", a.handleChaosClear)

	instrumented := otelhttp.NewHandler(a.observe(api), "snip",
		otelhttp.WithTracerProvider(a.tp),
		otelhttp.WithMeterProvider(a.mp),
	)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Applied here so operational endpoints get them too. observe()
		// runs after otelhttp has already started the span.
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("X-Frame-Options", "DENY")
		if _, pattern := ops.Handler(r); pattern != "" {
			ops.ServeHTTP(w, r)
			return
		}
		instrumented.ServeHTTP(w, r)
	})
}

// statusWriter captures what the handler wrote so the middleware can log it.
type statusWriter struct {
	http.ResponseWriter
	status  int
	bytes   int
	wrote   bool
	errCode string
}

func (w *statusWriter) WriteHeader(code int) {
	if w.wrote {
		return
	}
	w.status, w.wrote = code, true
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(b []byte) (int, error) {
	w.wrote = true
	n, err := w.ResponseWriter.Write(b)
	w.bytes += n
	return n, err
}

// Unwrap lets http.ResponseController reach the underlying writer
// (flushes, deadlines, hijacking) through the wrapper.
func (w *statusWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// observe runs inside the otelhttp handler and adds what that instrumentation
// does not provide: the in-flight gauge, panic recovery, a response-size
// histogram and one access-log record per request carrying the same trace
// context as the span.
//
// It must pass the request through without copying it: ServeMux records the
// matched pattern on the request it is given, and otelhttp reads it from that
// same request afterwards to fill in http.route.
func (a *App) observe(api *http.ServeMux) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		ctx := r.Context()
		span := trace.SpanFromContext(ctx)

		// The pattern is known before the handler runs, so the in-flight
		// gauge can carry the same bounded route the duration histogram uses.
		_, pattern := api.Handler(r)
		route := routeOf(pattern)
		inFlightAttrs := []attribute.KeyValue{
			attribute.String("http.request.method", r.Method),
			attribute.String("url.scheme", "http"),
		}
		if route != "" {
			inFlightAttrs = append(inFlightAttrs, attribute.String("http.route", route))
		}
		inFlight := metric.WithAttributes(inFlightAttrs...)
		a.m.activeRequests.Add(ctx, 1, inFlight)
		defer a.m.activeRequests.Add(ctx, -1, inFlight)

		// Chunked requests report ContentLength -1. Count the bytes actually
		// read so the body-size histogram still covers them.
		var counted *countingReader
		if r.Body != nil && r.Body != http.NoBody && r.ContentLength < 0 {
			counted = &countingReader{r: r.Body}
			r.Body = counted
		}

		rw := &statusWriter{ResponseWriter: w, status: http.StatusOK}
		func() {
			defer func() {
				if rec := recover(); rec != nil {
					a.m.panics.Add(ctx, 1)
					err := fmt.Errorf("panic: %v", rec)
					span.RecordError(err)
					span.SetStatus(codes.Error, "panic")
					span.SetAttributes(keyErrorType.String("panic"))
					a.log.ErrorContext(ctx, "handler panic", "panic", err.Error())
					a.fail(rw, http.StatusInternalServerError, "panic", "internal error")
				}
			}()
			if pattern == "" {
				a.fail(rw, http.StatusNotFound, "route_not_found", "no such route")
				return
			}
			api.ServeHTTP(rw, r)
		}()

		elapsed := time.Since(start)
		if got := routeOf(r.Pattern); got != "" {
			route = got
		}
		if route != "" {
			// otelhttp names the span after the route and labels its metrics
			// with it, but leaves the span attribute to the application.
			span.SetAttributes(attribute.String("http.route", route))
		}
		// 5xx is a server failure. 499 is a client disconnect: it is not a
		// 5xx and must not be marked as one (otelhttp treats only >= 500
		// as an error, and 499 is below that).
		if rw.errCode != "" && rw.status >= 500 {
			span.SetAttributes(keyErrorType.String(rw.errCode))
		}

		sizeAttrs := []attribute.KeyValue{
			attribute.String("http.request.method", r.Method),
			attribute.Int("http.response.status_code", rw.status),
		}
		if route != "" {
			sizeAttrs = append(sizeAttrs, attribute.String("http.route", route))
		}
		bodySize := r.ContentLength
		if counted != nil && counted.n > 0 {
			bodySize = counted.n
		}
		if bodySize > 0 {
			a.m.requestSize.Record(ctx, bodySize, metric.WithAttributes(sizeAttrs...))
		}
		a.m.responseSize.Record(ctx, int64(rw.bytes), metric.WithAttributes(sizeAttrs...))

		level := slog.LevelInfo
		switch {
		case rw.status >= 500:
			level = slog.LevelError
		case rw.status >= 400:
			level = slog.LevelWarn
		}
		// Attribute names are the HTTP semantic conventions, so a log record
		// and the span it belongs to can be filtered with the same keys.
		attrs := []slog.Attr{
			slog.String("http.request.method", r.Method),
			slog.String("http.route", route),
			slog.String("url.path", r.URL.Path),
			slog.Int("http.response.status_code", rw.status),
			slog.Float64("duration_ms", float64(elapsed.Microseconds())/1000),
			slog.Int("http.response.body.size", rw.bytes),
			slog.String("client.address", clientIP(r)),
			slog.String("user_agent.original", r.UserAgent()),
		}
		if rw.errCode != "" {
			attrs = append(attrs, slog.String("error.type", rw.errCode))
		}
		a.log.LogAttrs(ctx, level, "http request", attrs...)
	})
}

// routeOf strips the method from a ServeMux pattern ("GET /r/{code}" ->
// "/r/{code}"). It returns "" when no route matched. The root pattern is
// kept as "/{$}", which is the pattern Go uses to match only "/", so the
// span attribute and the metric label stay the same value.
func routeOf(pattern string) string {
	if i := strings.IndexByte(pattern, '/'); i >= 0 {
		return pattern[i:]
	}
	return ""
}

type linkView struct {
	Code      string    `json:"code"`
	ShortURL  string    `json:"short_url"`
	URL       string    `json:"url"`
	CreatedAt time.Time `json:"created_at"`
	Hits      int64     `json:"hits"`
}

func (a *App) view(l Link) linkView {
	return linkView{
		Code:      l.Code,
		ShortURL:  strings.TrimRight(a.cfg.PublicURL, "/") + "/r/" + l.Code,
		URL:       l.URL,
		CreatedAt: l.CreatedAt,
		Hits:      l.Hits,
	}
}

func (a *App) handleIndex(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = w.Write(indexHTML)
}

func (a *App) handleCreate(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	var req struct {
		URL string `json:"url"`
	}
	r.Body = http.MaxBytesReader(w, r.Body, 8<<10)
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		reason := "invalid_json"
		var tooBig *http.MaxBytesError
		if errors.As(err, &tooBig) {
			reason = "body_too_large"
		}
		a.m.validationFailures.Add(ctx, 1, metric.WithAttributes(keyValidationReason.String(reason)))
		a.fail(w, http.StatusBadRequest, reason, `body must be JSON like {"url": "https://example.com"}`)
		return
	}
	target, reason := validateURL(req.URL)
	if reason != "" {
		a.m.validationFailures.Add(ctx, 1, metric.WithAttributes(keyValidationReason.String(reason)))
		a.fail(w, http.StatusBadRequest, "invalid_url_"+reason, "url must be an absolute http(s) URL of at most 2048 characters")
		return
	}

	link, created, err := a.store.Put(ctx, target)
	if err != nil {
		a.storeError(w, r, "put", err)
		return
	}
	status := http.StatusOK
	if created {
		status = http.StatusCreated
		a.m.linksCreated.Add(ctx, 1)
		host := ""
		if u, perr := url.Parse(link.URL); perr == nil {
			host = u.Host
		}
		a.log.InfoContext(ctx, "link created", "snip.code", link.Code, "snip.target_host", host)
	}
	writeJSON(w, status, a.view(link))
}

func (a *App) handleGet(w http.ResponseWriter, r *http.Request) {
	link, err := a.store.Get(r.Context(), r.PathValue("code"))
	if err != nil {
		a.storeError(w, r, "get", err)
		return
	}
	writeJSON(w, http.StatusOK, a.view(link))
}

var (
	redirectHit   = metric.WithAttributes(keyRedirectResult.String("hit"))
	redirectMiss  = metric.WithAttributes(keyRedirectResult.String("miss"))
	redirectError = metric.WithAttributes(keyRedirectResult.String("error"))
)

func (a *App) handleRedirect(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	code := r.PathValue("code")
	span := trace.SpanFromContext(ctx)
	// The short code is high-cardinality, so it goes on the span, not a metric.
	span.SetAttributes(attribute.String("snip.code", code))
	if a.chaos.Current().Active {
		span.SetAttributes(attribute.Bool("snip.chaos.active", true))
	}

	target, hit, err := a.resolve(ctx, code)
	if hit {
		span.SetAttributes(keyCacheResult.String("hit"))
	} else {
		span.SetAttributes(keyCacheResult.String("miss"))
	}
	if err != nil {
		if errors.Is(err, ErrNotFound) {
			a.m.redirects.Add(ctx, 1, redirectMiss)
		} else {
			a.m.redirects.Add(ctx, 1, redirectError)
		}
		a.storeError(w, r, "get", err)
		return
	}
	a.store.Hit(code)
	a.m.redirects.Add(ctx, 1, redirectHit)
	a.log.DebugContext(ctx, "redirect", "snip.code", code)
	// A cached 302 would skip the service, so hit counts and latency would
	// describe the browser cache instead of the shortener.
	w.Header().Set("Cache-Control", "no-store")
	http.Redirect(w, r, target, http.StatusFound)
}

// resolve returns the target URL for code. Concurrent misses for the same
// code share one store read, and one caller's cancellation does not fail
// the others.
func (a *App) resolve(ctx context.Context, code string) (string, bool, error) {
	if target, ok := a.cache.get(ctx, code); ok {
		return target, true, nil
	}
	v, err := a.sf.do(code, func() (string, error) {
		if target, ok := a.cache.peek(code); ok {
			return target, nil
		}
		link, err := a.store.Get(context.WithoutCancel(ctx), code)
		if err != nil {
			return "", err
		}
		a.cache.set(code, link.URL)
		return link.URL, nil
	})
	if err != nil {
		return "", false, err
	}
	if ctx.Err() != nil {
		return "", false, ctx.Err()
	}
	// A miss was already counted. peek-hit inside the flight is still a miss
	// for this request: it did not find the entry on its own lookup.
	return v, false, nil
}

// storeError maps a store failure to an HTTP response. Only genuine
// dependency failures become 5xx (and therefore burn error budget).
func (a *App) storeError(w http.ResponseWriter, r *http.Request, op string, err error) {
	switch {
	case errors.Is(err, ErrNotFound):
		a.fail(w, http.StatusNotFound, "link_not_found", "no link with that code")
	case errors.Is(err, context.Canceled):
		a.fail(w, 499, "client_closed_request", "client closed the request")
	case errors.Is(err, context.DeadlineExceeded):
		a.fail(w, http.StatusGatewayTimeout, "timeout", "timed out waiting for the link store")
	case errors.Is(err, ErrCodeExhausted):
		a.fail(w, http.StatusServiceUnavailable, "code_collision", "could not allocate a short code")
	case errors.Is(err, ErrFull):
		a.log.ErrorContext(r.Context(), "store operation failed", "db.operation.name", op, "error", err.Error())
		a.fail(w, http.StatusInsufficientStorage, "store_full", "link store is full")
	default:
		a.log.ErrorContext(r.Context(), "store operation failed", "db.operation.name", op, "error", err.Error())
		a.fail(w, http.StatusServiceUnavailable, "store_unavailable", "link store is temporarily unavailable")
	}
}

func (a *App) fail(w http.ResponseWriter, status int, code, message string) {
	if sw, ok := w.(*statusWriter); ok {
		sw.errCode = code
	}
	writeJSON(w, status, map[string]string{"error": code, "message": message})
}

func (a *App) handleChaosGet(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, chaosView(a.chaos.Current()))
}

func (a *App) handleChaosSet(w http.ResponseWriter, r *http.Request) {
	var spec ChaosSpec
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&spec); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid_json"})
		return
	}
	s := a.chaos.Set(spec)
	a.log.WarnContext(r.Context(), "chaos experiment started",
		"error_rate", s.ErrorRate, "latency_ms", s.Latency.Milliseconds(),
		"latency_rate", s.LatencyRate, "until", s.Until.UTC().Format(time.RFC3339))
	writeJSON(w, http.StatusOK, chaosView(s))
}

func (a *App) handleChaosClear(w http.ResponseWriter, r *http.Request) {
	a.chaos.Clear()
	a.log.WarnContext(r.Context(), "chaos experiment cleared")
	writeJSON(w, http.StatusOK, chaosView(ChaosState{}))
}

func chaosView(s ChaosState) map[string]any {
	v := map[string]any{
		"active":       s.Active,
		"error_rate":   s.ErrorRate,
		"latency_ms":   s.Latency.Milliseconds(),
		"latency_rate": s.LatencyRate,
	}
	if s.Active {
		v["until"] = s.Until.UTC().Format(time.RFC3339)
	}
	return v
}

// validateURL returns the normalised URL, or the reason it was rejected.
func validateURL(raw string) (string, string) {
	raw = strings.TrimSpace(raw)
	switch {
	case raw == "":
		return "", "empty"
	case len(raw) > 2048:
		return "", "too_long"
	}
	u, err := url.Parse(raw)
	if err != nil {
		return "", "unparseable"
	}
	u.Scheme = strings.ToLower(u.Scheme)
	switch {
	case u.Scheme != "http" && u.Scheme != "https":
		return "", "bad_scheme"
	case u.Host == "":
		return "", "missing_host"
	case u.User != nil:
		return "", "has_userinfo"
	}
	host := strings.ToLower(u.Hostname())
	if host == "" {
		return "", "missing_host"
	}
	port := u.Port()
	if (u.Scheme == "http" && port == "80") || (u.Scheme == "https" && port == "443") {
		port = ""
	}
	if port == "" {
		u.Host = host
	} else {
		u.Host = net.JoinHostPort(host, port)
	}
	return u.String(), ""
}

// countingReader records how many bytes a request body actually yielded.
type countingReader struct {
	r io.Reader
	n int64
}

func (c *countingReader) Read(p []byte) (int, error) {
	n, err := c.r.Read(p)
	c.n += int64(n)
	return n, err
}

func (c *countingReader) Close() error {
	if closer, ok := c.r.(io.Closer); ok {
		return closer.Close()
	}
	return nil
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

// flightGroup runs one call per key at a time and shares the result.
type flightGroup struct {
	mu sync.Mutex
	m  map[string]*flight
}

type flight struct {
	done chan struct{}
	val  string
	err  error
}

func (g *flightGroup) do(key string, fn func() (string, error)) (val string, err error) {
	g.mu.Lock()
	if g.m == nil {
		g.m = map[string]*flight{}
	}
	if f, ok := g.m[key]; ok {
		g.mu.Unlock()
		<-f.done
		return f.val, f.err
	}
	f := &flight{done: make(chan struct{})}
	g.m[key] = f
	g.mu.Unlock()

	defer func() {
		if rec := recover(); rec != nil {
			val, err = "", fmt.Errorf("panic: %v", rec)
		}
		f.val, f.err = val, err
		close(f.done)
		g.mu.Lock()
		delete(g.m, key)
		g.mu.Unlock()
	}()
	return fn()
}
