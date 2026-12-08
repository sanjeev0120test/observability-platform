// snip is a tiny URL shortener. It exists to be observed: every request
// produces a span, a metric measurement (with a trace exemplar) and a
// correlated log record, all exported over OTLP by the OpenTelemetry SDK.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/http"
	"net/http/pprof"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"go.opentelemetry.io/otel/attribute"

	"github.com/sanjeev0120test/observability-platform/app/internal/telemetry"
)

// Set at build time via -ldflags.
var (
	version = "dev"
	commit  = "none"
)

func main() {
	healthcheck := flag.Bool("healthcheck", false, "probe the local /readyz endpoint and exit 0/1")
	flag.Parse()

	cfg := Config{
		Addr:             env("ADDR", ":8080"),
		AdminAddr:        env("ADMIN_ADDR", ":6060"),
		PublicURL:        env("PUBLIC_URL", "http://localhost:8080"),
		StoreLatency:     envDuration("STORE_LATENCY", 4*time.Millisecond),
		StoreFailureRate: envFloat("STORE_FAILURE_RATE", 0.0002),
		CacheTTL:         envDuration("CACHE_TTL", 20*time.Second),
		MaxLinks:         envInt("MAX_LINKS", 100_000),
		CacheLimit:       envInt("CACHE_LIMIT", 5000),
	}

	if *healthcheck {
		os.Exit(probe(cfg.Addr))
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	tel, err := telemetry.Setup(ctx, "snip", version, attribute.String("vcs.ref.head.revision", commit))
	if err != nil {
		fmt.Fprintln(os.Stderr, "telemetry setup failed:", err)
		os.Exit(1)
	}
	log := tel.Logger

	app, err := NewApp(cfg, log, tel.TracerProvider, tel.MeterProvider)
	if err != nil {
		log.Error("startup failed", "error", err.Error())
		flushTelemetry(tel)
		os.Exit(1)
	}
	srv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           app.Routes(),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	// pprof is served on a separate listener that is never published outside
	// the container network. The collector scrapes it for continuous
	// profiling, so the user-facing port exposes no debug surface.
	admin := &http.Server{Addr: cfg.AdminAddr, Handler: pprofMux(), ReadHeaderTimeout: 5 * time.Second}

	errc := make(chan error, 2)
	go func() { errc <- srv.ListenAndServe() }()
	go func() {
		if err := admin.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			errc <- fmt.Errorf("admin server: %w", err)
		}
	}()
	log.Info("server started", "addr", cfg.Addr, "admin_addr", cfg.AdminAddr, "commit", commit,
		"store_latency", cfg.StoreLatency.String(), "cache_ttl", cfg.CacheTTL.String())

	select {
	case err := <-errc:
		if !errors.Is(err, http.ErrServerClosed) {
			log.Error("server failed", "error", err.Error())
			app.ready.Store(false)
			sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			_ = srv.Shutdown(sctx)
			_ = admin.Shutdown(sctx)
			cancel()
			flushTelemetry(tel)
			os.Exit(1)
		}
	case <-ctx.Done():
	}

	// Graceful shutdown: fail readiness first, then drain, then flush telemetry.
	log.Info("shutdown started")
	app.ready.Store(false)
	sctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(sctx); err != nil {
		log.Error("graceful shutdown failed", "error", err.Error())
	}
	_ = admin.Shutdown(sctx)
	log.Info("shutdown complete")
	if err := tel.Shutdown(sctx); err != nil {
		fmt.Fprintln(os.Stderr, "telemetry flush failed:", err)
	}
}

func pprofMux() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/debug/pprof/", pprof.Index)
	mux.HandleFunc("/debug/pprof/cmdline", pprof.Cmdline)
	mux.HandleFunc("/debug/pprof/profile", pprof.Profile)
	mux.HandleFunc("/debug/pprof/symbol", pprof.Symbol)
	mux.HandleFunc("/debug/pprof/trace", pprof.Trace)
	return mux
}

// probe implements the container healthcheck without needing a shell or
// curl in the (distroless) image.
// probeURL is the readiness URL for a listen address. A wildcard bind
// (":8080", "0.0.0.0:8080") is probed on loopback; a specific host is probed
// as given. Concatenating the raw address onto 127.0.0.1 breaks both.
func probeURL(addr string) (string, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return "", err
	}
	if host == "" || host == "0.0.0.0" || host == "::" || host == "[::]" {
		host = "127.0.0.1"
	}
	return "http://" + net.JoinHostPort(host, port) + "/readyz", nil
}

func probe(addr string) int {
	url, err := probeURL(addr)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	c := http.Client{Timeout: 2 * time.Second}
	resp, err := c.Get(url)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 1
	}
	return 0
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

func flushTelemetry(tel *telemetry.Telemetry) {
	sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = tel.Shutdown(sctx)
}

func envInt(key string, def int) int {
	v := os.Getenv(key)
	if v == "" {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil || n <= 0 {
		return def
	}
	return n
}

func envDuration(key string, def time.Duration) time.Duration {
	if v, err := time.ParseDuration(os.Getenv(key)); err == nil {
		return v
	}
	return def
}
