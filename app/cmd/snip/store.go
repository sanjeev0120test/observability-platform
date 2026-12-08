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
	"go.opentelemetry.io/otel/trace"
)

var (
	ErrNotFound    = errors.New("link not found")
	ErrUnavailable = errors.New("store unavailable")
	ErrFull        = errors.New("store is full")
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
// traced as a client span. That gives the service a real dependency to
// observe (and to break with chaos experiments) without needing a database.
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

// Put stores a URL and returns its link. It is idempotent: the same URL
// always maps to the same code. created reports whether a new link was made.
func (s *Store) Put(ctx context.Context, url string) (link Link, created bool, err error) {
	err = s.op(ctx, "put", func() error {
		s.mu.Lock()
		defer s.mu.Unlock()
		for salt := 0; ; salt++ {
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
			s.m.linksStored.Set(float64(len(s.links)))
			link, created = *l, true
			return nil
		}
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

func (s *Store) op(ctx context.Context, name string, fn func() error) error {
	ctx, span := s.tracer.Start(ctx, "store."+name,
		trace.WithSpanKind(trace.SpanKindClient),
		trace.WithAttributes(
			attribute.String("db.system", "memory"),
			attribute.String("db.operation", name),
			attribute.String("peer.service", "snip-store"),
		))
	defer span.End()

	start := time.Now()
	err := s.simulate(ctx)
	if err == nil {
		err = fn()
	}
	result := "ok"
	switch {
	case err == nil:
	case errors.Is(err, ErrNotFound):
		result = "not_found"
	default:
		result = "error"
		span.RecordError(err)
		span.SetStatus(codes.Error, err.Error())
	}
	s.m.storeDuration.WithLabelValues(name, result).Observe(time.Since(start).Seconds())
	return err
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
	if p := chaos.ErrorRate + s.failureRate; p > 0 && rand.Float64() < p {
		return ErrUnavailable
	}
	return nil
}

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
	max   int
	items map[string]cacheItem
	m     *metrics
}

type cacheItem struct {
	url     string
	expires time.Time
}

func newCache(ttl time.Duration, max int, m *metrics) *cache {
	return &cache{ttl: ttl, max: max, items: make(map[string]cacheItem), m: m}
}

func (c *cache) get(code string) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	it, ok := c.items[code]
	if ok && time.Now().Before(it.expires) {
		c.m.cacheRequests.WithLabelValues("hit").Inc()
		return it.url, true
	}
	if ok {
		delete(c.items, code)
		c.m.cacheEntries.Set(float64(len(c.items)))
	}
	c.m.cacheRequests.WithLabelValues("miss").Inc()
	return "", false
}

func (c *cache) set(code, url string) {
	if c.ttl <= 0 {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.items) >= c.max {
		for k := range c.items { // evict an arbitrary entry
			delete(c.items, k)
			break
		}
	}
	c.items[code] = cacheItem{url: url, expires: time.Now().Add(c.ttl)}
	c.m.cacheEntries.Set(float64(len(c.items)))
}
