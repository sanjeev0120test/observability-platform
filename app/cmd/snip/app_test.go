package main

import (
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func newTestServer(t *testing.T) (*App, *httptest.Server) {
	t.Helper()
	app := NewApp(Config{PublicURL: "http://snip.test", CacheTTL: time.Minute},
		slog.New(slog.NewTextHandler(io.Discard, nil)))
	srv := httptest.NewServer(app.Routes())
	t.Cleanup(srv.Close)
	return app, srv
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

func TestMetricsExposeBoundedRouteLabels(t *testing.T) {
	_, srv := newTestServer(t)
	_, link := create(t, srv, `{"url":"https://example.com/metrics-test"}`)
	get(t, srv.URL+"/r/"+link.Code)
	get(t, srv.URL+"/r/unknown1")
	get(t, srv.URL+"/healthz")

	_, body := get(t, srv.URL+"/metrics")
	for _, want := range []string{
		`http_requests_total{method="POST",route="/api/v1/links",status="201"} 1`,
		`http_requests_total{method="GET",route="/r/{code}",status="302"} 1`,
		`http_requests_total{method="GET",route="/r/{code}",status="404"} 1`,
		`snip_links_created_total 1`,
		`snip_redirects_total{result="hit"} 1`,
		`snip_redirects_total{result="miss"} 1`,
		`snip_cache_requests_total{result="miss"} 2`,
		`snip_links_stored 1`,
		`snip_chaos_active 0`,
	} {
		if !strings.Contains(body, want) {
			t.Errorf("metrics output is missing %q", want)
		}
	}
	// Raw paths and operational endpoints must never become label values.
	for _, banned := range []string{link.Code, "unknown1", `route="/healthz"`, `route="/metrics"`} {
		if strings.Contains(body, banned) {
			t.Errorf("metrics output leaks %q", banned)
		}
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
