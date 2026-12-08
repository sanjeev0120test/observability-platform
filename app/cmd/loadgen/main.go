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
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"math/rand/v2"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/trace"

	"github.com/sanjeev0120test/observability-platform/app/internal/telemetry"
)

var (
	version = "dev"
	commit  = "none"
)

const scope = "github.com/sanjeev0120test/observability-platform/app/cmd/loadgen"

// Bounded attribute keys for the synthetic-traffic metrics.
const (
	keyScenario = attribute.Key("loadgen.scenario") // redirect | create | stats | ...
	keyOutcome  = attribute.Key("loadgen.outcome")  // ok | unexpected_status | server_error | network_error | timeout | shed
)

type generator struct {
	target string
	client *http.Client
	ops    *http.Client
	log    *slog.Logger
	tracer trace.Tracer

	requests metric.Int64Counter
	duration metric.Float64Histogram

	mu    sync.RWMutex
	codes []string
	seen  map[string]struct{}
}

func (g *generator) count(ctx context.Context, scenario, outcome string) {
	g.requests.Add(ctx, 1, metric.WithAttributes(keyScenario.String(scenario), keyOutcome.String(outcome)))
}

func main() {
	target := env("TARGET_URL", "http://localhost:8080")
	rps := envFloat("RPS", 25)
	chaosInterval := envDuration("CHAOS_INTERVAL", 0)
	chaosSpec := map[string]any{
		"error_rate":   envFloat("CHAOS_ERROR_RATE", 0.02),
		"latency_ms":   int(envFloat("CHAOS_LATENCY_MS", 300)),
		"latency_rate": envFloat("CHAOS_LATENCY_RATE", 0.3),
		"duration_s":   int(envDuration("CHAOS_DURATION", time.Minute).Seconds()),
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	tel, err := telemetry.Setup(ctx, "loadgen", version, attribute.String("vcs.ref.head.revision", commit))
	if err != nil {
		fmt.Fprintln(os.Stderr, "telemetry setup failed:", err)
		os.Exit(1)
	}
	log := tel.Logger
	defer func() {
		sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = tel.Shutdown(sctx)
	}()

	meter := tel.MeterProvider.Meter(scope, metric.WithInstrumentationVersion(version))
	requests, err := meter.Int64Counter("loadgen.requests",
		metric.WithUnit("{request}"),
		metric.WithDescription("Synthetic requests sent, by scenario and outcome."))
	if err != nil {
		log.Error("startup failed", "error", err.Error())
		os.Exit(1)
	}
	duration, err := meter.Float64Histogram("loadgen.request.duration",
		metric.WithUnit("s"),
		metric.WithDescription("Client-side latency of synthetic requests, by scenario."))
	if err != nil {
		log.Error("startup failed", "error", err.Error())
		os.Exit(1)
	}

	g := &generator{
		target:   target,
		log:      log,
		tracer:   tel.TracerProvider.Tracer(scope, trace.WithInstrumentationVersion(version)),
		requests: requests,
		duration: duration,
		seen:     map[string]struct{}{},
		client: &http.Client{
			Timeout: 5 * time.Second,
			// otelhttp creates the HTTP client span, injects W3C trace
			// context and records http.client.request.duration.
			Transport: otelhttp.NewTransport(http.DefaultTransport,
				otelhttp.WithTracerProvider(tel.TracerProvider),
				otelhttp.WithMeterProvider(tel.MeterProvider),
			),
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		// Readiness polls and chaos control are not user journeys. Keeping
		// them off the instrumented client stops them diluting client latency.
		ops: &http.Client{Timeout: 5 * time.Second},
	}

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
		resp, err := g.ops.Get(g.target + "/readyz")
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
			// The in-flight limit is reached: the target is too slow to
			// keep up. Count the arrival instead of silently dropping it.
			g.count(ctx, "any", "shed")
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
		} else {
			g.create(ctx)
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
		if _, ok := g.seen[v.Code]; !ok && len(g.codes) < 5000 {
			g.seen[v.Code] = struct{}{}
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
	// One span per user journey step; the HTTP client span created by the
	// otelhttp transport becomes its child.
	ctx, span := g.tracer.Start(ctx, "loadgen "+scenario,
		trace.WithAttributes(keyScenario.String(scenario)))
	defer span.End()

	req, err := http.NewRequestWithContext(ctx, method, g.target+path, bytes.NewReader(body))
	if err != nil {
		return nil
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set("User-Agent", "snip-loadgen/"+version)

	start := time.Now()
	resp, err := g.client.Do(req)
	if err != nil {
		g.duration.Record(ctx, time.Since(start).Seconds(), metric.WithAttributes(keyScenario.String(scenario)))
		if ctx.Err() != nil {
			return nil // shutting down
		}
		outcome := "network_error"
		var netErr net.Error
		if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &netErr) && netErr.Timeout()) {
			outcome = "timeout"
		}
		g.count(ctx, scenario, outcome)
		span.SetStatus(codes.Error, outcome)
		g.log.ErrorContext(ctx, "synthetic request failed", "loadgen.scenario", scenario, "error", err.Error(),
			"loadgen.outcome", outcome)
		return nil
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	elapsed := time.Since(start).Seconds()
	g.duration.Record(ctx, elapsed, metric.WithAttributes(keyScenario.String(scenario)))

	for _, w := range want {
		if resp.StatusCode == w {
			g.count(ctx, scenario, "ok")
			return data
		}
	}
	outcome := "unexpected_status"
	if resp.StatusCode >= 500 {
		outcome = "server_error"
		span.SetStatus(codes.Error, "server error")
	}
	g.count(ctx, scenario, outcome)
	g.log.WarnContext(ctx, "synthetic request got unexpected status",
		"loadgen.scenario", scenario, "http.response.status_code", resp.StatusCode,
		"want", fmt.Sprint(want), "duration_ms", elapsed*1000)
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
			resp, err := g.ops.Post(g.target+"/admin/chaos", "application/json", bytes.NewReader(body))
			if err != nil {
				g.log.Error("could not start chaos experiment", "error", err.Error())
				continue
			}
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				g.log.Error("chaos experiment was rejected", "http.response.status_code", resp.StatusCode)
				continue
			}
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
