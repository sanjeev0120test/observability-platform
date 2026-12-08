package main

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"math"
	"math/rand/v2"
	"strconv"
	"sync"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/metric"
	"go.opentelemetry.io/otel/trace"
)

var (
	ErrNotFound      = errors.New("link not found")
	ErrUnavailable   = errors.New("store unavailable")
	ErrFull          = errors.New("store is full")
	ErrCodeExhausted = errors.New("short code space exhausted for this url")
)

// Link is a shortened URL.
type Link struct {
	Code      string
	URL       string
	CreatedAt time.Time
	Hits      int64
}

// Store is an in-memory link store that behaves like a remote datastore: every
// operation has a latency distribution with a long tail, can fail, and is
// traced as a database client span. That gives the service a real dependency
// to observe (and to break with chaos experiments) without needing a database.
type Store struct {
	mu    sync.RWMutex
	links map[string]*Link

	maxLinks    int
	baseLatency time.Duration
	failureRate float64

	chaos  *Chaos
	m      *metrics
	tracer trace.Tracer
}

const storeSystem = "memory"

func NewStore(maxLinks int, baseLatency time.Duration, failureRate float64, chaos *Chaos, m *metrics, tracer trace.Tracer) *Store {
	return &Store{
		links:       make(map[string]*Link),
		maxLinks:    maxLinks,
		baseLatency: baseLatency,
		failureRate: failureRate,
		chaos:       chaos,
		m:           m,
		tracer:      tracer,
	}
}

// Limit is the maximum number of links the store holds.
func (s *Store) Limit() int { return s.maxLinks }

// Len returns the number of stored links.
func (s *Store) Len() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.links)
}

// Put stores a URL and returns its link. It is idempotent: the same URL
// always maps to the same code. created reports whether a new link was made.
func (s *Store) Put(ctx context.Context, url string) (link Link, created bool, err error) {
	err = s.op(ctx, "put", func() error {
		s.mu.Lock()
		defer s.mu.Unlock()
		for salt := 0; salt < maxSalt; salt++ {
			code := shortCode(url, salt)
			if l, ok := s.links[code]; ok {
				if l.URL == url {
					link = *l
					return nil
				}
				continue // hash collision with a different URL: re-salt
			}
			if len(s.links) >= s.maxLinks {
				return ErrFull
			}
			l := &Link{Code: code, URL: url, CreatedAt: time.Now().UTC()}
			s.links[code] = l
			link, created = *l, true
			return nil
		}
		return ErrCodeExhausted
	})
	return link, created, err
}

// Get returns the link for code or ErrNotFound.
func (s *Store) Get(ctx context.Context, code string) (link Link, err error) {
	err = s.op(ctx, "get", func() error {
		s.mu.RLock()
		defer s.mu.RUnlock()
		l, ok := s.links[code]
		if !ok {
			return ErrNotFound
		}
		link = *l
		return nil
	})
	return link, err
}

// Hit increments the hit counter of a link. It is a cheap local write and is
// intentionally not subject to simulated latency.
func (s *Store) Hit(code string) {
	s.mu.Lock()
	if l, ok := s.links[code]; ok {
		l.Hits++
	}
	s.mu.Unlock()
}

// op wraps a store call in a database client span and records
// db.client.operation.duration, following the OpenTelemetry database
// conventions. peer.service lets Tempo draw the store as a node on the
// service map even though it emits no spans of its own.
func (s *Store) op(ctx context.Context, name string, fn func() error) error {
	ctx, span := s.tracer.Start(ctx, name+" links",
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(
			keyDBSystem.String(storeSystem),
			keyDBOperation.String(name),
			attribute.String("db.collection.name", "links"),
			attribute.String("peer.service", "snip-store"),
		))
	defer span.End()

	start := time.Now()
	err := s.simulate(ctx)
	if err == nil {
		err = fn()
	}

	attrs := []attribute.KeyValue{keyDBSystem.String(storeSystem), keyDBOperation.String(name)}
	switch {
	case err == nil:
		attrs = append(attrs, keyStoreResult.String("ok"))
	case errors.Is(err, ErrNotFound):
		// A miss is a successful lookup with an empty result, not a failure.
		attrs = append(attrs, keyStoreResult.String("not_found"))
	default:
		kind := errorType(err)
		attrs = append(attrs, keyStoreResult.String("error"), keyErrorType.String(kind))
		span.RecordError(err)
		span.SetStatus(codes.Error, err.Error())
		span.SetAttributes(keyErrorType.String(kind))
	}
	s.m.storeDuration.Record(ctx, time.Since(start).Seconds(), metric.WithAttributes(attrs...))
	return err
}

// errorType maps an error to a bounded error.type value.
func errorType(err error) string {
	switch {
	case errors.Is(err, ErrUnavailable):
		return "unavailable"
	case errors.Is(err, ErrFull):
		return "full"
	case errors.Is(err, context.Canceled):
		return "canceled"
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout"
	case errors.Is(err, ErrCodeExhausted):
		return "collision"
	default:
		return "_OTHER"
	}
}

// simulate applies the latency and failure profile of a remote dependency,
// plus whatever the active chaos experiment injects on top.
func (s *Store) simulate(ctx context.Context) error {
	chaos := s.chaos.Current()

	var d time.Duration
	if s.baseLatency > 0 {
		// Log-normal body with a rare slow tail, like a real datastore.
		d = time.Duration(float64(s.baseLatency) * math.Exp(rand.NormFloat64()*0.6))
		if rand.Float64() < 0.008 {
			d += time.Duration(80+rand.IntN(220)) * time.Millisecond
		}
	}
	if chaos.Latency > 0 && rand.Float64() < chaos.LatencyRate {
		d += chaos.Latency/2 + time.Duration(rand.Int64N(int64(chaos.Latency)))
	}
	if d > 0 {
		t := time.NewTimer(d)
		defer t.Stop()
		select {
		case <-t.C:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	if p := min(chaos.ErrorRate+s.failureRate, 1); p > 0 && rand.Float64() < p {
		return ErrUnavailable
	}
	return nil
}

// maxSalt bounds re-hashing when a code is already taken by a different URL.
// Seven base62 characters make a collision vanishingly rare; the bound is
// what stops a pathological key set from looping forever.
const maxSalt = 8

const alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

// shortCode derives a deterministic 7-character base62 code from the URL.
func shortCode(url string, salt int) string {
	sum := sha256.Sum256([]byte(strconv.Itoa(salt) + ":" + url))
	n := binary.BigEndian.Uint64(sum[:8])
	b := make([]byte, 7)
	for i := range b {
		b[i] = alphabet[n%62]
		n /= 62
	}
	return string(b)
}

// cache is a small TTL cache in front of the store. Hot links skip the
// (simulated) datastore round trip, which is what makes the latency
// distribution of redirects bimodal on the heatmap.
type cache struct {
	mu    sync.Mutex
	ttl   time.Duration
	limit int
	items map[string]cacheItem
	m     *metrics
}

type cacheItem struct {
	url     string
	expires time.Time
}

var (
	cacheHit  = metric.WithAttributes(keyCacheResult.String("hit"))
	cacheMiss = metric.WithAttributes(keyCacheResult.String("miss"))
)

func newCache(ttl time.Duration, limit int, m *metrics) *cache {
	return &cache{ttl: ttl, limit: limit, items: make(map[string]cacheItem), m: m}
}

// Len returns the number of unexpired entries, dropping expired ones.
func (c *cache) Len() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	for k, it := range c.items {
		if !now.Before(it.expires) {
			delete(c.items, k)
		}
	}
	return len(c.items)
}

// Limit is the maximum number of entries the cache holds.
func (c *cache) Limit() int { return c.limit }

func (c *cache) get(ctx context.Context, code string) (string, bool) {
	if url, ok := c.peek(code); ok {
		c.m.cacheRequests.Add(ctx, 1, cacheHit)
		return url, true
	}
	c.m.cacheRequests.Add(ctx, 1, cacheMiss)
	return "", false
}

// peek reports a fresh entry without counting the lookup.
func (c *cache) peek(code string) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	it, ok := c.items[code]
	if !ok || !time.Now().Before(it.expires) {
		if ok {
			delete(c.items, code)
		}
		return "", false
	}
	return it.url, true
}

func (c *cache) set(code, url string) {
	if c.ttl <= 0 {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	if _, exists := c.items[code]; !exists && len(c.items) >= c.limit {
		for k, it := range c.items {
			if !now.Before(it.expires) {
				delete(c.items, k)
			}
		}
		if len(c.items) >= c.limit {
			for k := range c.items {
				delete(c.items, k)
				break
			}
		}
	}
	c.items[code] = cacheItem{url: url, expires: now.Add(c.ttl)}
}
