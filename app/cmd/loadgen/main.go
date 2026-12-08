// loadgen drives realistic traffic at snip so the dashboards always have
// something to show: a diurnal-style request rate, a skewed link popularity
// distribution, a small share of client mistakes (404/400) and, optionally,
// a scheduled chaos experiment that burns error budget on purpose.
//
// It doubles as a synthetic probe: it exports the client-side view of
// availability and latency, which is what users actually experience.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"math/rand/v2"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promauto"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"

	"github.com/sanjeev0120test/observability-platform/app/internal/telemetry"
)

var version = "dev"

type generator struct {
	target string
	client *http.Client
	log    *slog.Logger
	tracer trace.Tracer

	requests *prometheus.CounterVec
	duration *prometheus.HistogramVec

	mu    sync.RWMutex
	codes []string
}

func main() {
	target := env("TARGET_URL", "http://localhost:8080")
	rps := envFloat("RPS", 25)
	chaosInterval := envDuration("CHAOS_INTERVAL", 0)
	chaosSpec := map[string]any{
		"error_rate":   envFloat("CHAOS_ERROR_RATE", 0.08),
		"latency_ms":   int(envFloat("CHAOS_LATENCY_MS", 300)),
		"latency_rate": envFloat("CHAOS_LATENCY_RATE", 0.3),
		"duration_s":   int(envDuration("CHAOS_DURATION", time.Minute).Seconds()),
	}

	log := telemetry.NewLogger(os.Stdout, env("LOG_LEVEL", "info"), "loadgen", version)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	shutdownTracing, err := telemetry.SetupTracing(ctx, "loadgen", version, env("DEPLOY_ENV", "local"), envFloat("TRACE_SAMPLE_RATIO", 1))
	if err != nil {
		log.Error("tracing setup failed", "error", err.Error())
		os.Exit(1)
	}
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = shutdownTracing(sctx)
	}()

	reg := prometheus.NewRegistry()
	reg.MustRegister(collectors.NewGoCollector(), collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}))
	f := promauto.With(reg)
	g := &generator{
		target: target,
		log:    log,
		tracer: otel.Tracer("loadgen"),
		client: &http.Client{
			Timeout: 5 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		requests: f.NewCounterVec(prometheus.CounterOpts{
			Name: "loadgen_requests_total",
			Help: "Synthetic requests sent, by scenario and outcome (ok, unexpected_status, server_error, network_error).",
		}, []string{"scenario", "outcome"}),
		duration: f.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "loadgen_request_duration_seconds",
			Help:    "Client-side latency of synthetic requests, by scenario.",
			Buckets: []float64{0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5},
		}, []string{"scenario"}),
	}

	go func() {
		mux := http.NewServeMux()
		mux.Handle("GET /metrics", promhttp.HandlerFor(reg, promhttp.HandlerOpts{EnableOpenMetrics: true}))
		srv := &http.Server{Addr: env("METRICS_ADDR", ":9100"), Handler: mux, ReadHeaderTimeout: 5 * time.Second}
		if err := srv.ListenAndServe(); err != nil {
			log.Error("metrics server failed", "error", err.Error())
		}
	}()

	g.waitReady(ctx)
	log.Info("load generation started", "target", target, "rps", rps, "chaos_interval", chaosInterval.String())

	if chaosInterval > 0 {
		go g.chaosLoop(ctx, chaosInterval, chaosSpec)
	}
	go g.summaryLoop(ctx)
	g.run(ctx, rps)
	log.Info("load generation stopped")
}

func (g *generator) waitReady(ctx context.Context) {
	for ctx.Err() == nil {
		resp, err := g.client.Get(g.target + "/readyz")
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return
			}
		}
		select {
		case <-ctx.Done():
		case <-time.After(time.Second):
		}
	}
}

// run is an open-loop generator: arrivals are scheduled independently of
// response times, so a slow server faces a growing backlog exactly like in
// production instead of being politely waited for (no coordinated omission).
func (g *generator) run(ctx context.Context, baseRPS float64) {
	sem := make(chan struct{}, 256)
	start := time.Now()
	for ctx.Err() == nil {
		// Two overlaid sine waves give the graphs a believable traffic shape.
		t := time.Since(start).Seconds()
		rate := baseRPS * (1 + 0.35*math.Sin(2*math.Pi*t/600) + 0.15*math.Sin(2*math.Pi*t/97))
		rate = math.Max(rate, 1)
		// Exponential inter-arrival times, i.e. a Poisson process.
		wait := time.Duration(rand.ExpFloat64() / rate * float64(time.Second))
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
		select {
		case sem <- struct{}{}:
			go func() {
				defer func() { <-sem }()
				g.one(ctx)
			}()
		default:
			g.requests.WithLabelValues("shed", "network_error").Inc()
		}
	}
}

func (g *generator) one(ctx context.Context) {
	switch p := rand.Float64(); {
	case p < 0.68:
		if code, ok := g.pickCode(); ok {
			g.do(ctx, "redirect", http.MethodGet, "/r/"+code, nil, http.StatusFound)
			return
		}
		g.create(ctx)
	case p < 0.71:
		g.do(ctx, "redirect_unknown", http.MethodGet, "/r/"+randomCode(), nil, http.StatusNotFound)
	case p < 0.86:
		g.create(ctx)
	case p < 0.87:
		g.do(ctx, "create_invalid", http.MethodPost, "/api/v1/links", []byte(invalidBodies[rand.IntN(len(invalidBodies))]), http.StatusBadRequest)
	case p < 0.96:
		if code, ok := g.pickCode(); ok {
			g.do(ctx, "stats", http.MethodGet, "/api/v1/links/"+code, nil, http.StatusOK)
		}
	default:
		g.do(ctx, "index", http.MethodGet, "/", nil, http.StatusOK)
	}
}

var (
	hosts = []string{"docs.example.com", "blog.example.org", "shop.example.net", "news.example.com", "wiki.example.org", "status.example.net"}
	paths = []string{"articles", "products", "guides", "releases", "incidents", "runbooks"}

	invalidBodies = []string{`{"url":"ftp://files.example.com/a.zip"}`, `{"url":""}`, `{"url":"not a url"}`, `{oops`}
)

func (g *generator) create(ctx context.Context) {
	url := fmt.Sprintf("https://%s/%s/%d", hosts[rand.IntN(len(hosts))], paths[rand.IntN(len(paths))], rand.IntN(80))
	body, _ := json.Marshal(map[string]string{"url": url})
	resp := g.do(ctx, "create", http.MethodPost, "/api/v1/links", body, http.StatusCreated, http.StatusOK)
	var v struct {
		Code string `json:"code"`
	}
	if json.Unmarshal(resp, &v) == nil && v.Code != "" {
		g.mu.Lock()
		if len(g.codes) < 5000 {
			g.codes = append(g.codes, v.Code)
		}
		g.mu.Unlock()
	}
}

// pickCode favours early (popular) links: a cubic skew approximates the
// heavy-tailed popularity of real short links and keeps the cache useful.
func (g *generator) pickCode() (string, bool) {
	g.mu.RLock()
	defer g.mu.RUnlock()
	if len(g.codes) == 0 {
		return "", false
	}
	return g.codes[int(math.Pow(rand.Float64(), 3)*float64(len(g.codes)))], true
}

func randomCode() string {
	const alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
	b := make([]byte, 7)
	for i := range b {
		b[i] = alphabet[rand.IntN(len(alphabet))]
	}
	return "zz" + string(b) // 9 chars: can never collide with a real 7-char code
}

// do sends one traced request and classifies the outcome from the client's
// point of view. It returns the response body for successful requests.
func (g *generator) do(ctx context.Context, scenario, method, path string, body []byte, want ...int) []byte {
	ctx, span := g.tracer.Start(ctx, "loadgen "+scenario,
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(
			attribute.String("http.request.method", method),
			attribute.String("loadgen.scenario", scenario),
			attribute.String("peer.service", "snip"),
		))
	defer span.End()

	req, err := http.NewRequestWithContext(ctx, method, g.target+path, bytes.NewReader(body))
	if err != nil {
		return nil
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("User-Agent", "snip-loadgen/"+version)
	otel.GetTextMapPropagator().Inject(ctx, propagation.HeaderCarrier(req.Header))

	start := time.Now()
	resp, err := g.client.Do(req)
	elapsed := time.Since(start).Seconds()
	g.duration.WithLabelValues(scenario).Observe(elapsed)

	if err != nil {
		if ctx.Err() != nil {
			return nil // shutting down
		}
		g.requests.WithLabelValues(scenario, "network_error").Inc()
		span.SetStatus(codes.Error, "network error")
		g.log.ErrorContext(ctx, "synthetic request failed", "scenario", scenario, "error", err.Error())
		return nil
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	span.SetAttributes(attribute.Int("http.response.status_code", resp.StatusCode))

	for _, w := range want {
		if resp.StatusCode == w {
			g.requests.WithLabelValues(scenario, "ok").Inc()
			return data
		}
	}
	outcome := "unexpected_status"
	if resp.StatusCode >= 500 {
		outcome = "server_error"
		span.SetStatus(codes.Error, "server error")
	}
	g.requests.WithLabelValues(scenario, outcome).Inc()
	g.log.WarnContext(ctx, "synthetic request got unexpected status",
		"scenario", scenario, "status", resp.StatusCode, "want", fmt.Sprint(want), "duration_ms", elapsed*1000)
	return nil
}

// chaosLoop periodically injects a short fault into snip so that burn-rate
// panels, alerts and annotations have real incidents to show.
func (g *generator) chaosLoop(ctx context.Context, every time.Duration, spec map[string]any) {
	body, _ := json.Marshal(spec)
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			resp, err := g.client.Post(g.target+"/admin/chaos", "application/json", bytes.NewReader(body))
			if err != nil {
				g.log.Error("could not start chaos experiment", "error", err.Error())
				continue
			}
			resp.Body.Close()
			g.log.Warn("scheduled chaos experiment started", "spec", string(body))
		}
	}
}

func (g *generator) summaryLoop(ctx context.Context) {
	t := time.NewTicker(30 * time.Second)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			g.mu.RLock()
			n := len(g.codes)
			g.mu.RUnlock()
			g.log.Info("load generation heartbeat", "known_links", n)
		}
	}
}

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func envFloat(key string, def float64) float64 {
	if v, err := strconv.ParseFloat(os.Getenv(key), 64); err == nil {
		return v
	}
	return def
}

func envDuration(key string, def time.Duration) time.Duration {
	if v, err := time.ParseDuration(os.Getenv(key)); err == nil {
		return v
	}
	return def
}
