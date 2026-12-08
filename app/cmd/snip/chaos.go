package main

import (
	"sync"
	"time"
)

// ChaosSpec describes a fault-injection experiment against the store.
type ChaosSpec struct {
	ErrorRate   float64 `json:"error_rate"`   // probability a store call fails
	LatencyMS   int     `json:"latency_ms"`   // extra latency added to affected calls
	LatencyRate float64 `json:"latency_rate"` // probability a store call is slowed
	DurationS   int     `json:"duration_s"`   // experiment auto-expires after this long
}

// ChaosState is the currently effective fault injection.
type ChaosState struct {
	Active      bool
	ErrorRate   float64
	Latency     time.Duration
	LatencyRate float64
	Until       time.Time
}

// Chaos is a self-expiring fault injector. Experiments always carry a
// deadline so a forgotten experiment cannot burn the error budget forever.
type Chaos struct {
	mu    sync.RWMutex
	state ChaosState
}

const maxChaosDuration = 15 * time.Minute

// maxChaosLatency stays under the server WriteTimeout (15s). A larger
// injection is cut off by the server and shows up as a timeout, so the
// latency the experiment asked for would never be what the client measured.
const maxChaosLatency = 10 * time.Second

func (c *Chaos) Set(spec ChaosSpec) ChaosState {
	d := time.Duration(spec.DurationS) * time.Second
	if d <= 0 {
		d = time.Minute
	}
	if d > maxChaosDuration {
		d = maxChaosDuration
	}
	latency := time.Duration(max(spec.LatencyMS, 0)) * time.Millisecond
	if latency > maxChaosLatency {
		latency = maxChaosLatency
	}
	s := ChaosState{
		ErrorRate:   clamp01(spec.ErrorRate),
		Latency:     latency,
		LatencyRate: clamp01(spec.LatencyRate),
		Until:       time.Now().Add(d),
	}
	s.Active = s.ErrorRate > 0 || (s.Latency > 0 && s.LatencyRate > 0)
	c.mu.Lock()
	c.state = s
	c.mu.Unlock()
	return s
}

func (c *Chaos) Clear() {
	c.mu.Lock()
	c.state = ChaosState{}
	c.mu.Unlock()
}

func (c *Chaos) Current() ChaosState {
	c.mu.RLock()
	s := c.state
	c.mu.RUnlock()
	if !s.Active || time.Now().After(s.Until) {
		return ChaosState{}
	}
	return s
}

func clamp01(v float64) float64 {
	return min(max(v, 0), 1)
}
