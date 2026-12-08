package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

//go:embed index.html
var indexHTML []byte

// Config is the runtime configuration of the service.
type Config struct {
	Addr             string
	PublicURL        string
	LogLevel         string
	Env              string
	SampleRatio      float64
	StoreLatency     time.Duration
	StoreFailureRate float64
	CacheTTL         time.Duration
	MaxLinks         int
}

// App is the snip URL shortener.
type App struct {
	cfg    Config
	log    *slog.Logger
	reg    *prometheus.Registry
	m      *metrics
	chaos  *Chaos
	store  *Store
	cache  *cache
	tracer trace.Tracer
	ready  atomic.Bool
}

func NewApp(cfg Config, log *slog.Logger) *App {
	if cfg.MaxLinks <= 0 {
		cfg.MaxLinks = 100_000
	}
	a := &App{cfg: cfg, log: log, reg: newRegistry(), chaos: &Chaos{}, tracer: otel.Tracer("snip")}
	a.m = newMetrics(a.reg, a.chaos, version, commit)
	a.store = NewStore(cfg.MaxLinks, cfg.StoreLatency, cfg.StoreFailureRate, a.chaos, a.m, a.tracer)
	a.cache = newCache(cfg.CacheTTL, 5000, a.m)
	a.ready.Store(true)
	return a
}

// Routes builds the HTTP handler. User-facing routes are instrumented with
// the bounded route pattern as their label; operational endpoints (health,
// metrics, admin) are deliberately left out of the RED metrics so that
// scrapes and probes cannot dilute the SLIs.
func (a *App) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /{$}", a.instrument("/", a.handleIndex))
	mux.Handle("POST /api/v1/links", a.instrument("/api/v1/links", a.handleCreate))
	mux.Handle("GET /api/v1/links/{code}", a.instrument("/api/v1/links/{code}", a.handleGet))
	mux.Handle("GET /r/{code}", a.instrument("/r/{code}", a.handleRedirect))
	mux.Handle("/", a.instrument("unmatched", a.handleNotFound))

	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		if !a.ready.Load() {
			writeJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "shutting down"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})
	mux.Handle("GET /metrics", promhttp.HandlerFor(a.reg, promhttp.HandlerOpts{EnableOpenMetrics: true}))
	mux.HandleFunc("GET /admin/chaos", a.handleChaosGet)
	mux.HandleFunc("POST /admin/chaos", a.handleChaosSet)
	mux.HandleFunc("DELETE /admin/chaos", a.handleChaosClear)
	return mux
}

// statusWriter captures what the handler wrote so the middleware can record it.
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

// instrument is the single place where a request becomes telemetry: one
// server span, one RED observation (with a trace exemplar) and one access
// log line that carries the same trace_id.
func (a *App) instrument(route string, next http.HandlerFunc) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		ctx := otel.GetTextMapPropagator().Extract(r.Context(), propagation.HeaderCarrier(r.Header))
		ctx, span := a.tracer.Start(ctx, r.Method+" "+route,
			trace.WithSpanKind(trace.SpanKindServer),
			trace.WithAttributes(
				attribute.String("http.request.method", r.Method),
				attribute.String("http.route", route),
				attribute.String("url.path", r.URL.Path),
				attribute.String("user_agent.original", r.UserAgent()),
			))
		defer span.End()

		a.m.inFlight.Inc()
		defer a.m.inFlight.Dec()

		rw := &statusWriter{ResponseWriter: w, status: http.StatusOK}
		func() {
			defer func() {
				if rec := recover(); rec != nil {
					a.m.panics.Inc()
					a.log.ErrorContext(ctx, "handler panic", "route", route, "panic", fmt.Sprint(rec))
					a.fail(rw, http.StatusInternalServerError, "panic", "internal error")
				}
			}()
			next(rw, r.WithContext(ctx))
		}()

		elapsed := time.Since(start)
		status := strconv.Itoa(rw.status)
		span.SetAttributes(attribute.Int("http.response.status_code", rw.status))
		if rw.status >= 500 {
			span.SetStatus(codes.Error, rw.errCode)
		}

		a.m.requests.WithLabelValues(r.Method, route, status).Inc()
		a.m.respSize.WithLabelValues(route).Add(float64(rw.bytes))
		hist := a.m.duration.WithLabelValues(r.Method, route)
		if sc := span.SpanContext(); sc.IsSampled() {
			hist.(prometheus.ExemplarObserver).ObserveWithExemplar(elapsed.Seconds(),
				prometheus.Labels{"trace_id": sc.TraceID().String()})
		} else {
			hist.Observe(elapsed.Seconds())
		}

		level := slog.LevelInfo
		switch {
		case rw.status >= 500:
			level = slog.LevelError
		case rw.status >= 400:
			level = slog.LevelWarn
		}
		attrs := []slog.Attr{
			slog.String("method", r.Method),
			slog.String("route", route),
			slog.String("path", r.URL.Path),
			slog.Int("status", rw.status),
			slog.Float64("duration_ms", float64(elapsed.Microseconds())/1000),
			slog.Int("bytes", rw.bytes),
			slog.String("client_ip", clientIP(r)),
			slog.String("user_agent", r.UserAgent()),
		}
		if rw.errCode != "" {
			attrs = append(attrs, slog.String("error", rw.errCode))
		}
		a.log.LogAttrs(ctx, level, "http request", attrs...)
	})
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

func (a *App) handleNotFound(w http.ResponseWriter, _ *http.Request) {
	a.fail(w, http.StatusNotFound, "route_not_found", "no such route")
}

func (a *App) handleCreate(w http.ResponseWriter, r *http.Request) {
	var req struct {
		URL string `json:"url"`
	}
	r.Body = http.MaxBytesReader(w, r.Body, 8<<10)
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		a.m.validationFailures.WithLabelValues("invalid_json").Inc()
		a.fail(w, http.StatusBadRequest, "invalid_json", `body must be JSON like {"url": "https://example.com"}`)
		return
	}
	target, reason := validateURL(req.URL)
	if reason != "" {
		a.m.validationFailures.WithLabelValues(reason).Inc()
		a.fail(w, http.StatusBadRequest, "invalid_url_"+reason, "url must be an absolute http(s) URL of at most 2048 characters")
		return
	}

	link, created, err := a.store.Put(r.Context(), target)
	if err != nil {
		a.storeError(w, r, "put", err)
		return
	}
	status := http.StatusOK
	if created {
		status = http.StatusCreated
		a.m.linksCreated.Inc()
		host := ""
		if u, perr := url.Parse(link.URL); perr == nil {
			host = u.Host
		}
		a.log.InfoContext(r.Context(), "link created", "code", link.Code, "target_host", host)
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

func (a *App) handleRedirect(w http.ResponseWriter, r *http.Request) {
	code := r.PathValue("code")
	trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("snip.code", code))

	target, ok := a.cache.get(code)
	if !ok {
		link, err := a.store.Get(r.Context(), code)
		if err != nil {
			if errors.Is(err, ErrNotFound) {
				a.m.redirects.WithLabelValues("miss").Inc()
			} else {
				a.m.redirects.WithLabelValues("error").Inc()
			}
			a.storeError(w, r, "get", err)
			return
		}
		target = link.URL
		a.cache.set(code, target)
	}
	a.store.Hit(code)
	a.m.redirects.WithLabelValues("hit").Inc()
	a.log.DebugContext(r.Context(), "redirect", "code", code)
	http.Redirect(w, r, target, http.StatusFound)
}

// storeError maps a store failure to an HTTP response. Only genuine
// dependency failures become 5xx (and therefore burn error budget).
func (a *App) storeError(w http.ResponseWriter, r *http.Request, op string, err error) {
	switch {
	case errors.Is(err, ErrNotFound):
		a.fail(w, http.StatusNotFound, "link_not_found", "no link with that code")
	case errors.Is(err, context.Canceled):
		a.fail(w, 499, "client_closed_request", "client closed the request")
	case errors.Is(err, ErrFull):
		a.log.ErrorContext(r.Context(), "store operation failed", "op", op, "error", err.Error())
		a.fail(w, http.StatusInsufficientStorage, "store_full", "link store is full")
	default:
		a.log.ErrorContext(r.Context(), "store operation failed", "op", op, "error", err.Error())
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
	switch {
	case err != nil:
		return "", "unparseable"
	case u.Scheme != "http" && u.Scheme != "https":
		return "", "bad_scheme"
	case u.Host == "":
		return "", "missing_host"
	}
	return u.String(), ""
}

func writeJSON(w http.ResponseWriter, status int, v any) {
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
