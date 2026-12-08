package telemetry

import (
	"bytes"
	"context"
	"os"
	"strconv"
	"time"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
)

// registerProcessMetrics exports the process-level saturation signals the Go
// runtime instrumentation does not cover, named after the OpenTelemetry
// process semantic conventions. Values are read from /proc; on platforms
// without it the instruments simply report nothing.
func registerProcessMetrics(m metric.Meter) error {
	start := time.Now()

	cpu, err := m.Float64ObservableCounter("process.cpu.time",
		metric.WithUnit("s"), metric.WithDescription("Total CPU seconds, by mode."))
	if err != nil {
		return err
	}
	mem, err := m.Int64ObservableUpDownCounter("process.memory.usage",
		metric.WithUnit("By"), metric.WithDescription("Physical memory in use (resident set size)."))
	if err != nil {
		return err
	}
	fds, err := m.Int64ObservableUpDownCounter("process.open_file_descriptor.count",
		metric.WithUnit("{file_descriptor}"), metric.WithDescription("File descriptors in use."))
	if err != nil {
		return err
	}
	fdLimit, err := m.Int64ObservableUpDownCounter("process.open_file_descriptor.limit",
		metric.WithUnit("{file_descriptor}"), metric.WithDescription("Soft limit on open file descriptors."))
	if err != nil {
		return err
	}
	uptime, err := m.Float64ObservableGauge("process.uptime",
		metric.WithUnit("s"), metric.WithDescription("Time since the process started."))
	if err != nil {
		return err
	}

	user := metric.WithAttributes(attribute.String("cpu.mode", "user"))
	system := metric.WithAttributes(attribute.String("cpu.mode", "system"))

	_, err = m.RegisterCallback(func(_ context.Context, o metric.Observer) error {
		if u, s, ok := cpuSeconds(); ok {
			o.ObserveFloat64(cpu, u, user)
			o.ObserveFloat64(cpu, s, system)
		}
		if rss, ok := residentBytes(); ok {
			o.ObserveInt64(mem, rss)
		}
		if n, ok := openFDs(); ok && n > 0 {
			// The directory fd used to list /proc/self/fd is included in the
			// count. It is not a descriptor the process is holding open.
			o.ObserveInt64(fds, n-1)
		}
		if n, ok := fdSoftLimit(); ok {
			o.ObserveInt64(fdLimit, n)
		}
		o.ObserveFloat64(uptime, time.Since(start).Seconds())
		return nil
	}, cpu, mem, fds, fdLimit, uptime)
	return err
}

// clockTicks is USER_HZ, which is 100 on every Linux platform Go supports.
const clockTicks = 100

// cpuSeconds parses utime and stime from /proc/self/stat. The command name
// (field 2) may contain spaces, so fields are counted from the closing ')'.
func cpuSeconds() (user, system float64, ok bool) {
	data, err := os.ReadFile("/proc/self/stat")
	if err != nil {
		return 0, 0, false
	}
	i := bytes.LastIndexByte(data, ')')
	if i < 0 {
		return 0, 0, false
	}
	fields := bytes.Fields(data[i+1:])
	if len(fields) < 13 { // state is fields[0]; utime and stime are fields[11] and fields[12]
		return 0, 0, false
	}
	u, err1 := strconv.ParseFloat(string(fields[11]), 64)
	s, err2 := strconv.ParseFloat(string(fields[12]), 64)
	if err1 != nil || err2 != nil {
		return 0, 0, false
	}
	return u / clockTicks, s / clockTicks, true
}

func residentBytes() (int64, bool) {
	data, err := os.ReadFile("/proc/self/statm")
	if err != nil {
		return 0, false
	}
	fields := bytes.Fields(data)
	if len(fields) < 2 {
		return 0, false
	}
	pages, err := strconv.ParseInt(string(fields[1]), 10, 64)
	if err != nil {
		return 0, false
	}
	return pages * int64(os.Getpagesize()), true
}

func openFDs() (int64, bool) {
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		return 0, false
	}
	return int64(len(entries)), true
}

// fdSoftLimit reads "Max open files" from /proc/self/limits.
func fdSoftLimit() (int64, bool) {
	data, err := os.ReadFile("/proc/self/limits")
	if err != nil {
		return 0, false
	}
	for _, line := range bytes.Split(data, []byte("\n")) {
		if !bytes.HasPrefix(line, []byte("Max open files")) {
			continue
		}
		fields := bytes.Fields(line)
		if len(fields) < 4 {
			return 0, false
		}
		n, err := strconv.ParseInt(string(fields[3]), 10, 64)
		return n, err == nil
	}
	return 0, false
}
