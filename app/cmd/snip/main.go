// snip is a tiny URL shortener. It exists to be observed: every request
// produces a metric (with a trace exemplar), a trace and a correlated log.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/sanjeev0120test/observability-platform/app/internal/telemetry"
)

// Set at build time via -ldflags.
var (
	version = "dev"
	commit  = "none"
)

func main() {
	healthcheck := flag.Bool("healthcheck", false, "probe the local /healthz endpoint and exit 0/1")
	flag.Parse()

	cfg := Config{
		Addr:             env("ADDR", ":8080"),
		PublicURL:        env("PUBLIC_URL", "http://localhost:8080"),
		LogLevel:         env("LOG_LEVEL", "info"),
		Env:              env("DEPLOY_ENV", "local"),
		SampleRatio:      envFloat("TRACE_SAMPLE_RATIO", 1),
		StoreLatency:     envDuration("STORE_LATENCY", 4*time.Millisecond),
		StoreFailureRate: envFloat("STORE_FAILURE_RATE", 0.0002),
		CacheTTL:         envDuration("CACHE_TTL", 20*time.Second),
	}

	if *healthcheck {
		os.Exit(probe(cfg.Addr))
	}

	log := telemetry.NewLogger(os.Stdout, cfg.LogLevel, "snip", version)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	shutdownTracing, err := telemetry.SetupTracing(ctx, "snip", version, cfg.Env, cfg.SampleRatio)
	if err != nil {
		log.Error("tracing setup failed", "error", err.Error())
		os.Exit(1)
	}

	app := NewApp(cfg, log)
	srv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           app.Routes(),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       60 * time.Second,
	}

	errc := make(chan error, 1)
	go func() { errc <- srv.ListenAndServe() }()
	log.Info("server started", "addr", cfg.Addr, "commit", commit, "env", cfg.Env,
		"store_latency", cfg.StoreLatency.String(), "cache_ttl", cfg.CacheTTL.String())

	select {
	case err := <-errc:
		if !errors.Is(err, http.ErrServerClosed) {
			log.Error("server failed", "error", err.Error())
			os.Exit(1)
		}
	case <-ctx.Done():
	}

	// Graceful shutdown: fail readiness first, then drain, then flush spans.
	log.Info("shutdown started")
	app.ready.Store(false)
	sctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(sctx); err != nil {
		log.Error("graceful shutdown failed", "error", err.Error())
	}
	if err := shutdownTracing(sctx); err != nil {
		log.Warn("trace flush failed", "error", err.Error())
	}
	log.Info("shutdown complete")
}

// probe implements the container healthcheck without needing a shell or
// curl in the (distroless) image.
func probe(addr string) int {
	c := http.Client{Timeout: 2 * time.Second}
	resp, err := c.Get(fmt.Sprintf("http://127.0.0.1%s/healthz", addr))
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

func envDuration(key string, def time.Duration) time.Duration {
	if v, err := time.ParseDuration(os.Getenv(key)); err == nil {
		return v
	}
	return def
}
