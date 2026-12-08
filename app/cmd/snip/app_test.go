package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
)

// testEnv is a running service wired to in-memory telemetry, so tests can
// assert on exactly what the service would export.
type testEnv struct {
	app    *App
	srv    *httptest.Server
	reader *sdkmetric.ManualReader
	spans  *tracetest.SpanRecorder
	tp     trace.TracerProvider
	mp     metric.MeterProvider
}

func newTestEnv(t *testing.T) *testEnv {
	t.Helper()
	reader := sdkmetric.NewManualReader()
	spans := tracetest.NewSpanRecorder()
	mp := sdkmetric.NewMeterProvider(sdkmetric.WithReader(reader))
	tp := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(spans))

	app, err := NewApp(Config{PublicURL: "http://snip.test", CacheTTL: time.Minute},
		slog.New(slog.NewTextHandler(io.Discard, nil)), tp, mp)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(app.Routes())
	t.Cleanup(srv.Close)
	return &testEnv{app: app, srv: srv, reader: reader, spans: spans, tp: tp, mp: mp}
}

func newTestServer(t *testing.T) (*App, *httptest.Server) {
	t.Helper()
	env := newTestEnv(t)
	return env.app, env.srv
}

// point is one exported data point, flattened for assertions.
type point struct {
	attrs map[string]string
	value float64
}

// collect returns every data point of the named metric.
func (e *testEnv) collect(t *testing.T, name string) []point {
	t.Helper()
	var rm metricdata.ResourceMetrics
	if err := e.reader.Collect(context.Background(), &rm); err != nil {
		t.Fatal(err)
	}
	flatten := func(set attribute.Set) map[string]string {
		out := map[string]string{}
		for _, kv := range set.ToSlice() {
			out[string(kv.Key)] = kv.Value.Emit()
		}
		return out
	}
	var points []point
	for _, sm := range rm.ScopeMetrics {
		for _, m := range sm.Metrics {
			if m.Name != name {
				continue
			}
			switch d := m.Data.(type) {
			case metricdata.Sum[int64]:
				for _, p := range d.DataPoints {
					points = append(points, point{flatten(p.Attributes), float64(p.Value)})
				}
			case metricdata.Gauge[int64]:
				for _, p := range d.DataPoints {
					points = append(points, point{flatten(p.Attributes), float64(p.Value)})
				}
			case metricdata.Histogram[float64]:
				for _, p := range d.DataPoints {
					points = append(points, point{flatten(p.Attributes), float64(p.Count)})
				}
			case metricdata.Histogram[int64]:
				for _, p := range d.DataPoints {
					points = append(points, point{flatten(p.Attributes), float64(p.Count)})
				}
			default:
				t.Fatalf("metric %s has unhandled type %T", name, d)
			}
		}
	}
	return points
}

// value returns the value of the single data point of name whose attributes
// include want, failing the test if there is not exactly one.
func (e *testEnv) value(t *testing.T, name string, want map[string]string) float64 {
	t.Helper()
	var matches []point
	for _, p := range e.collect(t, name) {
		ok := true
		for k, v := range want {
			if p.attrs[k] != v {
				ok = false
				break
			}
		}
		if ok {
			matches = append(matches, p)
		}
	}
	if len(matches) != 1 {
		t.Fatalf("%s%v: got %d data points, want 1", name, want, len(matches))
	}
	return matches[0].value
}

// noRedirect lets tests observe the 302 instead of following it.
var noRedirect = &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error {
	return http.ErrUseLastResponse
}}

func create(t *testing.T, srv *httptest.Server, body string) (*http.Response, linkView) {
	t.Helper()
	resp, err := http.Post(srv.URL+"/api/v1/links", "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var v linkView
	_ = json.NewDecoder(resp.Body).Decode(&v)
	return resp, v
}

func get(t *testing.T, url string) (*http.Response, string) {
	t.Helper()
	resp, err := noRedirect.Get(url)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp, string(b)
}

func TestCreateRedirectAndStats(t *testing.T) {
	_, srv := newTestServer(t)

	resp, link := create(t, srv, `{"url":"https://example.com/docs?page=1"}`)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("create: got %d, want 201", resp.StatusCode)
	}
	if len(link.Code) != 7 || link.ShortURL != "http://snip.test/r/"+link.Code {
		t.Fatalf("unexpected link: %+v", link)
	}

	// Creating the same URL again is idempotent.
	resp, again := create(t, srv, `{"url":"https://example.com/docs?page=1"}`)
	if resp.StatusCode != http.StatusOK || again.Code != link.Code {
		t.Fatalf("idempotent create: got %d %q, want 200 %q", resp.StatusCode, again.Code, link.Code)
	}

	// First redirect is a cache miss, the second a cache hit; both must work.
	for i := range 2 {
		resp, _ = get(t, srv.URL+"/r/"+link.Code)
		if resp.StatusCode != http.StatusFound || resp.Header.Get("Location") != "https://example.com/docs?page=1" {
			t.Fatalf("redirect %d: got %d -> %q", i, resp.StatusCode, resp.Header.Get("Location"))
		}
		if resp.Header.Get("Cache-Control") != "no-store" {
			t.Fatalf("redirect %d cached: %q", i, resp.Header.Get("Cache-Control"))
		}
	}

	resp, body := get(t, srv.URL+"/api/v1/links/"+link.Code)
	var stats linkView
	if err := json.Unmarshal([]byte(body), &stats); err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("stats: %d %v", resp.StatusCode, err)
	}
	if stats.Hits != 2 {
		t.Fatalf("hits: got %d, want 2", stats.Hits)
	}
}

func TestValidation(t *testing.T) {
	_, srv := newTestServer(t)
	cases := map[string]string{
		"not json":     `nope`,
		"empty":        `{"url":""}`,
		"bad scheme":   `{"url":"ftp://example.com/file"}`,
		"javascript":   `{"url":"javascript:alert(1)"}`,
		"missing host": `{"url":"https:///path"}`,
		"userinfo":     `{"url":"https://user:secret@example.com/a"}`,
		"too long":     `{"url":"https://example.com/` + strings.Repeat("a", 2100) + `"}`,
	}
	for name, body := range cases {
		t.Run(name, func(t *testing.T) {
			if resp, _ := create(t, srv, body); resp.StatusCode != http.StatusBadRequest {
				t.Fatalf("got %d, want 400", resp.StatusCode)
			}
		})
	}
}

func TestNotFound(t *testing.T) {
	_, srv := newTestServer(t)
	for _, path := range []string{"/r/missing", "/api/v1/links/missing", "/no/such/route"} {
		if resp, _ := get(t, srv.URL+path); resp.StatusCode != http.StatusNotFound {
			t.Errorf("%s: got %d, want 404", path, resp.StatusCode)
		}
	}
}

func TestChaosInjectsStoreFailuresAndExpires(t *testing.T) {
	app, srv := newTestServer(t)

	app.chaos.Set(ChaosSpec{ErrorRate: 1, DurationS: 60})
	if resp, _ := create(t, srv, `{"url":"https://example.com/"}`); resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("during chaos: got %d, want 503", resp.StatusCode)
	}

	app.chaos.Clear()
	if resp, _ := create(t, srv, `{"url":"https://example.com/"}`); resp.StatusCode != http.StatusCreated {
		t.Fatalf("after chaos: got %d, want 201", resp.StatusCode)
	}

	// An experiment whose deadline has passed is no longer effective.
	app.chaos.Set(ChaosSpec{ErrorRate: 1, DurationS: 60})
	app.chaos.mu.Lock()
	app.chaos.state.Until = time.Now().Add(-time.Second)
	app.chaos.mu.Unlock()
	if app.chaos.Current().Active {
		t.Fatal("expired chaos experiment is still active")
	}
}

// TestTelemetryContract pins the names and attributes that dashboards, SLO
// rules and alerts are built on. If this test has to change, so do they.
func TestTelemetryContract(t *testing.T) {
	env := newTestEnv(t)
	_, link := create(t, env.srv, `{"url":"https://example.com/metrics-test"}`)
	get(t, env.srv.URL+"/r/"+link.Code)
	get(t, env.srv.URL+"/r/unknown1")
	get(t, env.srv.URL+"/no/such/route")
	get(t, env.srv.URL+"/healthz")

	const duration = "http.server.request.duration"
	checks := []struct {
		metric string
		attrs  map[string]string
		want   float64
	}{
		{duration, map[string]string{"http.request.method": "POST", "http.route": "/api/v1/links", "http.response.status_code": "201"}, 1},
		{duration, map[string]string{"http.request.method": "GET", "http.route": "/r/{code}", "http.response.status_code": "302"}, 1},
		{duration, map[string]string{"http.request.method": "GET", "http.route": "/r/{code}", "http.response.status_code": "404"}, 1},
		{"http.server.response.body.size", map[string]string{"http.route": "/r/{code}", "http.response.status_code": "302"}, 1},
		{"snip.links.created", nil, 1},
		{"snip.links.stored", nil, 1},
		{"snip.redirects", map[string]string{"snip.redirect.result": "hit"}, 1},
		{"snip.redirects", map[string]string{"snip.redirect.result": "miss"}, 1},
		{"snip.cache.requests", map[string]string{"snip.cache.result": "miss"}, 2},
		{"snip.chaos.active", nil, 0},
		{"db.client.operation.duration", map[string]string{"db.operation.name": "put", "snip.store.result": "ok"}, 1},
		{"db.client.operation.duration", map[string]string{"db.operation.name": "get", "snip.store.result": "not_found"}, 1},
	}
	for _, c := range checks {
		if got := env.value(t, c.metric, c.attrs); got != c.want {
			t.Errorf("%s%v = %v, want %v", c.metric, c.attrs, got, c.want)
		}
	}
	var inflight float64
	for _, p := range env.collect(t, "http.server.active_requests") {
		inflight += p.value
		if route := p.attrs["http.route"]; route != "" && route != "/api/v1/links" && route != "/r/{code}" {
			t.Errorf("active requests route %q", route)
		}
	}
	if inflight != 0 {
		t.Errorf("active requests = %v, want 0", inflight)
	}

	// Cardinality contract: http.route only ever holds a route pattern. An
	// unmatched path is recorded without a route, raw paths never appear, and
	// operational endpoints are not measured at all.
	routes := map[string]bool{}
	unrouted := 0
	for _, p := range env.collect(t, duration) {
		route, ok := p.attrs["http.route"]
		if !ok {
			unrouted++
			if p.attrs["http.response.status_code"] != "404" {
				t.Errorf("unrouted request has status %s, want 404", p.attrs["http.response.status_code"])
			}
			continue
		}
		routes[route] = true
	}
	if unrouted != 1 {
		t.Errorf("got %d unrouted series, want 1", unrouted)
	}
	for route := range routes {
		if route != "/api/v1/links" && route != "/r/{code}" {
			t.Errorf("unexpected http.route %q", route)
		}
	}

	// Trace contract: one server span per request, named "METHOD route", and
	// the store call is a client span in the same trace.
	names := map[string]int{}
	for _, s := range env.spans.Ended() {
		names[s.Name()]++
		if s.SpanKind() != trace.SpanKindServer {
			continue
		}
		// The semantic conventions want http.route on the server span, so a
		// trace can be found by route as well as by span name.
		route := ""
		for _, kv := range s.Attributes() {
			if kv.Key == "http.route" {
				route = kv.Value.AsString()
			}
		}
		// Requests that match no route have no route to report.
		if i := strings.IndexByte(s.Name(), '/'); i >= 0 && route != s.Name()[i:] {
			t.Errorf("server span %q: http.route = %q, want %q", s.Name(), route, s.Name()[i:])
		}
	}
	for name, want := range map[string]int{
		"POST /api/v1/links": 1,
		"GET /r/{code}":      2,
		"put links":          1,
		"get links":          2,
	} {
		if names[name] != want {
			t.Errorf("span %q: got %d, want %d (all spans: %v)", name, names[name], want, names)
		}
	}
}

func TestPanicIsRecoveredAndCounted(t *testing.T) {
	env := newTestEnv(t)
	api := http.NewServeMux()
	api.HandleFunc("GET /boom", func(http.ResponseWriter, *http.Request) { panic("boom") })
	handler := otelhttp.NewHandler(env.app.observe(api), "snip",
		otelhttp.WithTracerProvider(env.tp), otelhttp.WithMeterProvider(env.mp))
	srv := httptest.NewServer(handler)
	defer srv.Close()

	if resp, _ := get(t, srv.URL+"/boom"); resp.StatusCode != http.StatusInternalServerError {
		t.Fatalf("got %d, want 500", resp.StatusCode)
	}
	if got := env.value(t, "snip.http.panics", nil); got != 1 {
		t.Fatalf("snip.http.panics = %v, want 1", got)
	}
	var found bool
	for _, s := range env.spans.Ended() {
		if s.Name() != "GET /boom" {
			continue
		}
		found = true
		if s.Status().Code != codes.Error {
			t.Errorf("span status %s, want error", s.Status().Code)
		}
		if len(s.Events()) == 0 {
			t.Error("panic was not recorded as a span event")
		}
	}
	if !found {
		t.Fatal("no server span for the panic")
	}
}

func TestShortCodeIsDeterministic(t *testing.T) {
	a, b := shortCode("https://example.com", 0), shortCode("https://example.com", 0)
	if a != b || len(a) != 7 {
		t.Fatalf("codes differ or have wrong length: %q %q", a, b)
	}
	if shortCode("https://example.com", 1) == a {
		t.Fatal("salt did not change the code")
	}
}

func TestRootRouteIsSlash(t *testing.T) {
	env := newTestEnv(t)
	resp, _ := get(t, env.srv.URL+"/")
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d", resp.StatusCode)
	}
	if resp.Header.Get("X-Content-Type-Options") != "nosniff" {
		t.Fatal("missing nosniff header")
	}
	if resp.Header.Get("X-Frame-Options") != "DENY" {
		t.Fatal("missing frame denial")
	}
	if got := env.value(t, "http.server.request.duration", map[string]string{"http.route": "/{$}"}); got != 1 {
		t.Fatalf("root route samples = %v", got)
	}
}

func TestOperationalEndpointsAreNotMeasured(t *testing.T) {
	env := newTestEnv(t)
	for _, path := range []string{"/healthz", "/readyz", "/admin/chaos"} {
		if resp, _ := get(t, env.srv.URL+path); resp.StatusCode != http.StatusOK {
			t.Fatalf("%s: %d", path, resp.StatusCode)
		}
	}
	if pts := env.collect(t, "http.server.request.duration"); len(pts) != 0 {
		t.Fatalf("operational requests were measured: %+v", pts)
	}
}

func TestOversizedBodyIsItsOwnReason(t *testing.T) {
	env := newTestEnv(t)
	resp, _ := create(t, env.srv, `{"url":"`+strings.Repeat("a", 9000)+`"}`)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("status %d", resp.StatusCode)
	}
	if got := env.value(t, "snip.url.validation.failures", map[string]string{"snip.validation.reason": "body_too_large"}); got != 1 {
		t.Fatalf("body_too_large = %v", got)
	}
}

func TestLimitsAreExported(t *testing.T) {
	env := newTestEnv(t)
	if got := env.value(t, "snip.links.limit", nil); got != 100_000 {
		t.Fatalf("link limit %v", got)
	}
	if got := env.value(t, "snip.cache.limit", nil); got != 5000 {
		t.Fatalf("cache limit %v", got)
	}
}

func TestStoreFullReturns507(t *testing.T) {
	env := newTestEnv(t)
	env.app.store.maxLinks = 1
	if resp, _ := create(t, env.srv, `{"url":"https://example.com/one"}`); resp.StatusCode != http.StatusCreated {
		t.Fatalf("first create: %d", resp.StatusCode)
	}
	resp, body := createBody(t, env.srv, `{"url":"https://example.com/two"}`)
	if resp.StatusCode != http.StatusInsufficientStorage {
		t.Fatalf("second create: %d %s", resp.StatusCode, body)
	}
}

func TestCacheReplaceDoesNotEvictAndExpiryDrops(t *testing.T) {
	env := newTestEnv(t)
	c := env.app.cache
	c.limit = 1
	c.ttl = time.Hour
	c.set("a", "https://a.example")
	c.set("a", "https://b.example")
	if got, ok := c.peek("a"); !ok || got != "https://b.example" || c.Len() != 1 {
		t.Fatalf("replace: %q ok=%v len=%d", got, ok, c.Len())
	}
	c.ttl = time.Millisecond
	c.set("a", "https://c.example")
	time.Sleep(5 * time.Millisecond)
	if c.Len() != 0 {
		t.Fatalf("expired entry still counted: %d", c.Len())
	}
}

func TestURLCanonicalisation(t *testing.T) {
	_, srv := newTestServer(t)
	_, first := create(t, srv, `{"url":"HTTPS://Example.COM:443/docs"}`)
	resp, again := create(t, srv, `{"url":"https://example.com/docs"}`)
	if resp.StatusCode != http.StatusOK || again.Code != first.Code || again.URL != "https://example.com/docs" {
		t.Fatalf("canonical create: %d %+v vs %+v", resp.StatusCode, again, first)
	}
}

func TestStoreDeadlineIsGatewayTimeout(t *testing.T) {
	env := newTestEnv(t)
	env.app.store.baseLatency = time.Hour
	ctx, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	_, err := env.app.store.Get(ctx, "missing")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("store error %v", err)
	}
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/r/missing", nil)
	env.app.storeError(rec, req, "get", err)
	if rec.Code != http.StatusGatewayTimeout {
		t.Fatalf("status %d, want 504", rec.Code)
	}
}

func TestShortCodeExhaustionTerminates(t *testing.T) {
	env := newTestEnv(t)
	const target = "https://example.com/collide"
	env.app.store.mu.Lock()
	for salt := 0; salt < maxSalt; salt++ {
		code := shortCode(target, salt)
		env.app.store.links[code] = &Link{Code: code, URL: "https://other.example/" + string(rune('a'+salt))}
	}
	env.app.store.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_, _, err := env.app.store.Put(ctx, target)
	if !errors.Is(err, ErrCodeExhausted) || ctx.Err() != nil {
		t.Fatalf("err=%v ctx=%v", err, ctx.Err())
	}
}

func TestFlightPanicDoesNotStrandWaiters(t *testing.T) {
	var g flightGroup
	got := make(chan error, 1)
	go func() {
		_, err := g.do("k", func() (string, error) { panic("boom") })
		got <- err
	}()
	select {
	case err := <-got:
		if err == nil || !strings.Contains(err.Error(), "boom") {
			t.Fatalf("leader err %v", err)
		}
	case <-time.After(time.Second):
		t.Fatal("panicking flight did not finish")
	}
	v, err := g.do("k", func() (string, error) { return "ok", nil })
	if err != nil || v != "ok" {
		t.Fatalf("next flight %q %v", v, err)
	}
}

func TestProbeURLRewritesWildcards(t *testing.T) {
	cases := map[string]string{
		":8080":         "http://127.0.0.1:8080/readyz",
		"0.0.0.0:8080":  "http://127.0.0.1:8080/readyz",
		"[::]:8080":     "http://127.0.0.1:8080/readyz",
		"10.1.2.3:8080": "http://10.1.2.3:8080/readyz",
	}
	for addr, want := range cases {
		got, err := probeURL(addr)
		if err != nil || got != want {
			t.Errorf("%s: %q %v, want %s", addr, got, err, want)
		}
	}
}

func TestChaosLatencyIsCapped(t *testing.T) {
	env := newTestEnv(t)
	s := env.app.chaos.Set(ChaosSpec{LatencyMS: 999999, LatencyRate: 1, DurationS: 30, ErrorRate: 2})
	if s.Latency != maxChaosLatency || s.ErrorRate != 1 {
		t.Fatalf("latency %s error rate %v", s.Latency, s.ErrorRate)
	}
}

func TestConcurrentRedirectsShareOneStoreRead(t *testing.T) {
	env := newTestEnv(t)
	env.app.store.baseLatency = 150 * time.Millisecond
	_, link := create(t, env.srv, `{"url":"https://example.com/shared"}`)
	var wg sync.WaitGroup
	wg.Add(2)
	for range 2 {
		go func() {
			defer wg.Done()
			get(t, env.srv.URL+"/r/"+link.Code)
		}()
	}
	wg.Wait()
	if got := env.value(t, "db.client.operation.duration", map[string]string{"db.operation.name": "get", "snip.store.result": "ok"}); got != 1 {
		t.Fatalf("store gets = %v, want 1", got)
	}
}

func createBody(t *testing.T, srv *httptest.Server, body string) (*http.Response, string) {
	t.Helper()
	resp, err := http.Post(srv.URL+"/api/v1/links", "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	return resp, string(b)
}
