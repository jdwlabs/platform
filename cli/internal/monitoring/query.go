package monitoring

import (
	"context"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// tenantHeader selects the org a multi-tenant Loki or Tempo reads.
const tenantHeader = "X-Scope-OrgID"

// tenantID is the character set Loki and Tempo accept for one tenant. "|" is
// left out on purpose: it is legal in the header and federates the query across
// several tenants, and a row returned by a federated read does not prove which
// tenant's data it is.
var tenantID = regexp.MustCompile(`^[A-Za-z0-9!_.*'()-]+$`)

// ValidateTenant rejects anything that is not exactly one tenant id.
func ValidateTenant(tenant string) error {
	if !tenantID.MatchString(tenant) || tenant == "." || tenant == ".." {
		return fmt.Errorf("invalid tenant %q: want exactly one tenant id", tenant)
	}
	return nil
}

func tenantHeaders(tenant string) (http.Header, error) {
	if err := ValidateTenant(tenant); err != nil {
		return nil, err
	}
	h := http.Header{}
	h.Set(tenantHeader, tenant)
	return h, nil
}

// Window is a query's time range. A zero Start asks for an instant evaluation
// at End.
type Window struct {
	Start time.Time
	End   time.Time
	Step  time.Duration
}

func (w Window) instant() bool { return w.Start.IsZero() }

// Sample is one value of one series, or one log line when it came from a log
// query. Value holds whichever of the two it is.
type Sample struct {
	Time   time.Time
	Labels map[string]string
	Value  string
}

// QueryResult is a decoded query response, flattened to one Sample per value.
type QueryResult struct {
	ResultType string // "vector", "matrix", "scalar", "string" or "streams"
	Samples    []Sample
	Warnings   []string
}

// queryEnvelope is the response shape Prometheus and Loki share.
type queryEnvelope struct {
	Status   string   `json:"status"`
	Error    string   `json:"error"`
	Warnings []string `json:"warnings"`
	Data     struct {
		ResultType string          `json:"resultType"`
		Result     json.RawMessage `json:"result"`
	} `json:"data"`
}

// Query runs a PromQL expression: an instant query at w.End, or a range query
// when w.Start is set.
func (p *PrometheusClient) Query(ctx context.Context, expr string, w Window) (*QueryResult, error) {
	res, err := queryAPI(ctx, p.c, "/api/v1", nil, url.Values{"query": {expr}}, w)
	if err != nil {
		return nil, fmt.Errorf("query Prometheus: %w", err)
	}
	return res, nil
}

// LokiClient reads Loki's HTTP API.
type LokiClient struct {
	c *httpClient
}

func NewLokiClient(base string) *LokiClient {
	return &LokiClient{c: newHTTPClient(base)}
}

// Query runs a LogQL expression as tenant. limit bounds log lines server-side,
// newest first; Loki ignores it for a metric expression.
func (l *LokiClient) Query(ctx context.Context, tenant, expr string, w Window, limit int) (*QueryResult, error) {
	h, err := tenantHeaders(tenant)
	if err != nil {
		return nil, err
	}
	params := url.Values{
		"query":     {expr},
		"limit":     {strconv.Itoa(limit)},
		"direction": {"backward"},
	}
	res, err := queryAPI(ctx, l.c, "/loki/api/v1", h, params, w)
	if err != nil {
		return nil, fmt.Errorf("query Loki as tenant %s: %w", tenant, err)
	}
	return res, nil
}

// queryAPI issues the query or query_range call under prefix. Prometheus and
// Loki agree on the parameter names, on RFC3339 times and on steps in seconds.
func queryAPI(ctx context.Context, c *httpClient, prefix string, h http.Header, params url.Values, w Window) (*QueryResult, error) {
	path := prefix + "/query"
	if w.instant() {
		params.Set("time", w.End.Format(time.RFC3339Nano))
	} else {
		path = prefix + "/query_range"
		params.Set("start", w.Start.Format(time.RFC3339Nano))
		params.Set("end", w.End.Format(time.RFC3339Nano))
		params.Set("step", strconv.FormatFloat(w.Step.Seconds(), 'f', -1, 64))
	}
	var env queryEnvelope
	if err := c.getWithHeaders(ctx, path+"?"+params.Encode(), h, &env); err != nil {
		return nil, err
	}
	if env.Status != "success" {
		return nil, fmt.Errorf("status %q: %s", env.Status, env.Error)
	}
	samples, err := decodeSamples(env.Data.ResultType, env.Data.Result)
	if err != nil {
		return nil, err
	}
	return &QueryResult{ResultType: env.Data.ResultType, Samples: samples, Warnings: env.Warnings}, nil
}

// decodeSamples flattens every result type into Samples. An unknown type is an
// error rather than an empty result, which would read as "no data".
func decodeSamples(resultType string, raw json.RawMessage) ([]Sample, error) {
	switch resultType {
	case "scalar", "string":
		var pair []any
		if err := json.Unmarshal(raw, &pair); err != nil {
			return nil, fmt.Errorf("decode %s result: %w", resultType, err)
		}
		s, err := pairSample(nil, pair)
		if err != nil {
			return nil, err
		}
		return []Sample{s}, nil

	case "vector", "matrix":
		var series []struct {
			Metric     map[string]string `json:"metric"`
			Value      []any             `json:"value"`
			Values     [][]any           `json:"values"`
			Histogram  []any             `json:"histogram"`
			Histograms [][]any           `json:"histograms"`
		}
		if err := json.Unmarshal(raw, &series); err != nil {
			return nil, fmt.Errorf("decode %s result: %w", resultType, err)
		}
		var out []Sample
		for _, s := range series {
			pairs := append(s.Values, s.Histograms...)
			for _, p := range [][]any{s.Value, s.Histogram} {
				if p != nil {
					pairs = append(pairs, p)
				}
			}
			for _, p := range pairs {
				sample, err := pairSample(s.Metric, p)
				if err != nil {
					return nil, err
				}
				out = append(out, sample)
			}
		}
		return out, nil

	case "streams":
		var streams []struct {
			Stream map[string]string `json:"stream"`
			Values [][]any           `json:"values"`
		}
		if err := json.Unmarshal(raw, &streams); err != nil {
			return nil, fmt.Errorf("decode streams result: %w", err)
		}
		var out []Sample
		for _, s := range streams {
			for _, v := range s.Values {
				sample, err := lineSample(s.Stream, v)
				if err != nil {
					return nil, err
				}
				out = append(out, sample)
			}
		}
		// Loki orders lines within a stream, not across them.
		sort.SliceStable(out, func(i, j int) bool { return out[i].Time.After(out[j].Time) })
		return out, nil

	default:
		return nil, fmt.Errorf("unsupported result type %q", resultType)
	}
}

// pairSample decodes a [unixSeconds, value] pair. A float value arrives as a
// string and is kept as one, so nothing is lost to a float round-trip.
func pairSample(labels map[string]string, pair []any) (Sample, error) {
	if len(pair) != 2 {
		return Sample{}, fmt.Errorf("sample has %d elements, want 2", len(pair))
	}
	ts, ok := pair[0].(float64)
	if !ok {
		return Sample{}, fmt.Errorf("sample timestamp %v is not a number", pair[0])
	}
	out := Sample{Time: time.UnixMilli(int64(math.Round(ts * 1000))).UTC(), Labels: labels}
	switch v := pair[1].(type) {
	case string:
		out.Value = v
	case map[string]any:
		out.Value = fmt.Sprintf("histogram count=%v sum=%v", v["count"], v["sum"])
	default:
		return Sample{}, fmt.Errorf("sample value %v has an unsupported type", v)
	}
	return out, nil
}

// lineSample decodes a [unixNanoseconds, line] pair from a log stream.
func lineSample(labels map[string]string, pair []any) (Sample, error) {
	if len(pair) < 2 {
		return Sample{}, fmt.Errorf("log entry has %d elements, want at least 2", len(pair))
	}
	ts, tsOK := pair[0].(string)
	line, lineOK := pair[1].(string)
	if !tsOK || !lineOK {
		return Sample{}, errors.New("log entry is not a [timestamp, line] pair of strings")
	}
	at, err := unixNano(ts)
	if err != nil {
		return Sample{}, err
	}
	return Sample{Time: at, Labels: labels, Value: line}, nil
}

func unixNano(s string) (time.Time, error) {
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return time.Time{}, fmt.Errorf("parse nanosecond timestamp %q: %w", s, err)
	}
	return time.Unix(0, n).UTC(), nil
}

// TempoClient reads Tempo's HTTP API.
type TempoClient struct {
	c *httpClient
}

func NewTempoClient(base string) *TempoClient {
	return &TempoClient{c: newHTTPClient(base)}
}

// TraceSummary is one TraceQL search hit.
type TraceSummary struct {
	TraceID     string
	RootService string
	RootName    string
	Start       time.Time
	Duration    time.Duration
}

// Search runs a TraceQL search as tenant.
func (t *TempoClient) Search(ctx context.Context, tenant, expr string, w Window, limit int) ([]TraceSummary, error) {
	h, err := tenantHeaders(tenant)
	if err != nil {
		return nil, err
	}
	params := url.Values{
		"q":     {expr},
		"limit": {strconv.Itoa(limit)},
		// Tempo's search takes whole unix seconds only.
		"start": {strconv.FormatInt(w.Start.Unix(), 10)},
		"end":   {strconv.FormatInt(w.End.Unix(), 10)},
	}
	var resp struct {
		Traces []struct {
			TraceID           string `json:"traceID"`
			RootServiceName   string `json:"rootServiceName"`
			RootTraceName     string `json:"rootTraceName"`
			StartTimeUnixNano string `json:"startTimeUnixNano"`
			DurationMs        int64  `json:"durationMs"`
		} `json:"traces"`
	}
	if err := t.c.getWithHeaders(ctx, "/api/search?"+params.Encode(), h, &resp); err != nil {
		return nil, fmt.Errorf("search Tempo as tenant %s: %w", tenant, err)
	}
	out := make([]TraceSummary, 0, len(resp.Traces))
	for _, r := range resp.Traces {
		start, err := unixNano(r.StartTimeUnixNano)
		if err != nil {
			return nil, fmt.Errorf("trace %s: %w", r.TraceID, err)
		}
		out = append(out, TraceSummary{
			TraceID:     r.TraceID,
			RootService: r.RootServiceName,
			RootName:    r.RootTraceName,
			Start:       start,
			Duration:    time.Duration(r.DurationMs) * time.Millisecond,
		})
	}
	return out, nil
}

// Span is one span of a trace looked up by id.
type Span struct {
	SpanID   string
	ParentID string
	Service  string
	Name     string
	Start    time.Time
	Duration time.Duration
	Status   string // "ok", "error" or "unset"
}

// Trace is a trace looked up by id. Partial carries Tempo's own explanation
// when it returned less than the whole trace.
type Trace struct {
	Spans   []Span
	Partial string
}

var traceID = regexp.MustCompile(`^[0-9a-fA-F]{1,32}$`)

// ValidateTraceID rejects anything that is not a hex trace id, which would
// otherwise be spliced into the request path.
func ValidateTraceID(id string) error {
	if !traceID.MatchString(id) {
		return fmt.Errorf("invalid trace id %q: want up to 32 hex digits", id)
	}
	return nil
}

type tempoTraceResponse struct {
	Status  string `json:"status"`
	Message string `json:"message"`
	Trace   struct {
		ResourceSpans []struct {
			Resource struct {
				Attributes []struct {
					Key   string `json:"key"`
					Value struct {
						StringValue string `json:"stringValue"`
					} `json:"value"`
				} `json:"attributes"`
			} `json:"resource"`
			ScopeSpans []struct {
				Spans []struct {
					SpanID            string `json:"spanId"`
					ParentSpanID      string `json:"parentSpanId"`
					Name              string `json:"name"`
					StartTimeUnixNano string `json:"startTimeUnixNano"`
					EndTimeUnixNano   string `json:"endTimeUnixNano"`
					Status            struct {
						Code string `json:"code"`
					} `json:"status"`
				} `json:"spans"`
			} `json:"scopeSpans"`
		} `json:"resourceSpans"`
	} `json:"trace"`
}

// Trace looks one trace up by id as tenant. A trace the tenant cannot see is an
// empty Trace rather than an error: Tempo gives the same answer, an empty trace
// or a 404 depending on version, for an id that does not exist and for one
// another tenant owns, and "not visible to this tenant" is the finding an
// isolation check is after.
func (t *TempoClient) Trace(ctx context.Context, tenant, id string) (*Trace, error) {
	h, err := tenantHeaders(tenant)
	if err != nil {
		return nil, err
	}
	if err := ValidateTraceID(id); err != nil {
		return nil, err
	}
	var resp tempoTraceResponse
	if err := t.c.getWithHeaders(ctx, "/api/v2/traces/"+id, h, &resp); err != nil {
		var status *statusError
		// "page not found" is the router's own 404: the endpoint is missing, so
		// nothing was looked up and the caller must not hear "no such trace".
		if errors.As(err, &status) && status.Code == http.StatusNotFound && !strings.Contains(status.Body, "page not found") {
			return &Trace{}, nil
		}
		return nil, fmt.Errorf("get trace %s from Tempo as tenant %s: %w", id, tenant, err)
	}

	out := &Trace{}
	if resp.Status == "PARTIAL" {
		out.Partial = resp.Message
		if out.Partial == "" {
			out.Partial = "Tempo returned a partial trace"
		}
	}
	for _, rs := range resp.Trace.ResourceSpans {
		service := ""
		for _, a := range rs.Resource.Attributes {
			if a.Key == "service.name" {
				service = a.Value.StringValue
			}
		}
		for _, ss := range rs.ScopeSpans {
			for _, s := range ss.Spans {
				start, err := unixNano(s.StartTimeUnixNano)
				if err != nil {
					return nil, fmt.Errorf("span %s: %w", s.Name, err)
				}
				end, err := unixNano(s.EndTimeUnixNano)
				if err != nil {
					return nil, fmt.Errorf("span %s: %w", s.Name, err)
				}
				out.Spans = append(out.Spans, Span{
					SpanID:   hexID(s.SpanID),
					ParentID: hexID(s.ParentSpanID),
					Service:  service,
					Name:     s.Name,
					Start:    start,
					Duration: end.Sub(start),
					Status:   spanStatus(s.Status.Code),
				})
			}
		}
	}
	sort.SliceStable(out.Spans, func(i, j int) bool { return out.Spans[i].Start.Before(out.Spans[j].Start) })
	return out, nil
}

// hexID renders a span id as hex. Tempo's JSON encodes id bytes as base64,
// while every other surface, Grafana and Loki lines included, prints hex.
func hexID(id string) string {
	if b, err := base64.StdEncoding.DecodeString(id); err == nil && len(b) == 8 {
		return hex.EncodeToString(b)
	}
	return id
}

func spanStatus(code string) string {
	switch code {
	case "STATUS_CODE_ERROR":
		return "error"
	case "STATUS_CODE_OK":
		return "ok"
	default:
		return "unset"
	}
}

// Metrics is a backend's own /metrics page.
type Metrics struct {
	lines []string
}

// FetchMetrics reads base's /metrics. It takes no tenant: the endpoint reports
// the process itself, not any tenant's data.
func FetchMetrics(ctx context.Context, base string) (*Metrics, error) {
	c := newHTTPClient(base)
	body, err := c.fetch(ctx, "/metrics", http.Header{"Accept": {"text/plain;version=0.0.4"}})
	if err != nil {
		return nil, fmt.Errorf("read metrics: %w", err)
	}
	m := &Metrics{}
	for _, l := range strings.Split(string(body), "\n") {
		if l = strings.TrimSpace(l); l != "" && !strings.HasPrefix(l, "#") {
			m.lines = append(m.lines, l)
		}
	}
	return m, nil
}

// MetricSample is one exposition-format line split into its parts. Labels keeps
// the raw text between the braces.
type MetricSample struct {
	Name   string
	Labels string
	Value  string
}

// Select returns every sample of the metric called name, counting a histogram's
// or summary's _bucket, _sum and _count series as part of it.
func (m *Metrics) Select(name string) []MetricSample {
	var out []MetricSample
	for _, l := range m.lines {
		s := parseMetricLine(l)
		switch s.Name {
		case name, name + "_bucket", name + "_sum", name + "_count":
			out = append(out, s)
		}
	}
	return out
}

// NamesContaining lists the distinct sample names that contain part, so a
// caller whose exact name matched nothing can be shown what does exist.
func (m *Metrics) NamesContaining(part string) []string {
	seen := map[string]bool{}
	var out []string
	for _, l := range m.lines {
		n := parseMetricLine(l).Name
		if strings.Contains(n, part) && !seen[n] {
			seen[n] = true
			out = append(out, n)
		}
	}
	sort.Strings(out)
	return out
}

// parseMetricLine splits `name{labels} value [timestamp]`. The labels end at
// the last brace, because a label value may contain one and a sample value
// cannot.
func parseMetricLine(l string) MetricSample {
	var s MetricSample
	rest := ""
	if open, end := strings.IndexByte(l, '{'), strings.LastIndexByte(l, '}'); open >= 0 && end > open {
		s.Name, s.Labels, rest = l[:open], l[open+1:end], l[end+1:]
	} else {
		s.Name, rest, _ = strings.Cut(l, " ")
	}
	if f := strings.Fields(rest); len(f) > 0 {
		s.Value = f[0]
	}
	return s
}
