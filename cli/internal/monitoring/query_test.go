package monitoring

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"
)

var testEnd = time.Date(2026, 8, 20, 10, 0, 0, 0, time.UTC)

func TestPrometheusQuery_InstantVector(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/api/v1/query" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		if got := r.URL.Query().Get("time"); got != "2026-08-20T10:00:00Z" {
			t.Errorf("time = %q", got)
		}
		if _, ok := r.Header[http.CanonicalHeaderKey(tenantHeader)]; ok {
			t.Error("Prometheus must not be sent a tenant header")
		}
		_, _ = w.Write([]byte(`{"status":"success","warnings":["partial"],"data":{"resultType":"vector","result":[
			{"metric":{"__name__":"up","job":"loki"},"value":[1755684000.123,"1"]},
			{"metric":{"job":"h"},"histogram":[1755684000,{"count":"7","sum":"3.5","buckets":[]}]}
		]}}`))
	})

	res, err := NewPrometheusClient(srv.URL).Query(context.Background(), "up", Window{End: testEnd})
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Samples) != 2 {
		t.Fatalf("got %d samples, want 2", len(res.Samples))
	}
	s := res.Samples[0]
	if s.Value != "1" || s.Labels["job"] != "loki" || s.Time.Nanosecond() != 123_000_000 {
		t.Errorf("sample parsed wrong: %+v", s)
	}
	if got := res.Samples[1].Value; got != "histogram count=7 sum=3.5" {
		t.Errorf("native histogram = %q; it must not be dropped", got)
	}
	if len(res.Warnings) != 1 {
		t.Errorf("warnings lost: %v", res.Warnings)
	}
}

func TestPrometheusQuery_RangeSendsWindowAndFlattensMatrix(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if r.URL.Path != "/api/v1/query_range" || q.Get("start") != "2026-08-20T09:00:00Z" ||
			q.Get("end") != "2026-08-20T10:00:00Z" || q.Get("step") != "60" {
			t.Errorf("unexpected range request: %s", r.URL)
		}
		_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"matrix","result":[
			{"metric":{"job":"a"},"values":[[1755680400,"1"],[1755680460,"2"]]},
			{"metric":{"job":"b"},"values":[[1755680400,"3"]]}
		]}}`))
	})

	res, err := NewPrometheusClient(srv.URL).Query(context.Background(), "up",
		Window{Start: testEnd.Add(-time.Hour), End: testEnd, Step: time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Samples) != 3 || res.Samples[1].Value != "2" || res.Samples[2].Labels["job"] != "b" {
		t.Errorf("matrix flattened wrong: %+v", res.Samples)
	}
}

func TestPrometheusQuery_ScalarAndUnknownType(t *testing.T) {
	body := `{"status":"success","data":{"resultType":"scalar","result":[1755684000,"42"]}}`
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) { _, _ = w.Write([]byte(body)) })
	pc := NewPrometheusClient(srv.URL)

	res, err := pc.Query(context.Background(), "42", Window{End: testEnd})
	if err != nil || len(res.Samples) != 1 || res.Samples[0].Value != "42" {
		t.Fatalf("scalar: %+v, %v", res, err)
	}

	body = `{"status":"success","data":{"resultType":"novel","result":[]}}`
	if _, err := pc.Query(context.Background(), "x", Window{End: testEnd}); err == nil {
		t.Error("an unknown result type must be an error, not an empty result")
	}
}

func TestLokiQuery_SendsTenantAndOrdersLinesAcrossStreams(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/loki/api/v1/query_range" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		if got := r.Header.Get("X-Scope-OrgID"); got != "jdwlabs" {
			t.Errorf("X-Scope-OrgID = %q, want jdwlabs", got)
		}
		if q := r.URL.Query(); q.Get("limit") != "7" || q.Get("direction") != "backward" {
			t.Errorf("limit/direction not sent: %s", r.URL.RawQuery)
		}
		_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"streams","result":[
			{"stream":{"app":"a"},"values":[["1755680000000000001","old"]]},
			{"stream":{"app":"b"},"values":[["1755680000000000002","new"]]}
		]}}`))
	})

	res, err := NewLokiClient(srv.URL).Query(context.Background(), "jdwlabs", `{app=~".+"}`,
		Window{Start: testEnd.Add(-time.Hour), End: testEnd, Step: time.Minute}, 7)
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Samples) != 2 || res.Samples[0].Value != "new" || res.Samples[0].Time.Nanosecond() != 2 {
		t.Errorf("lines must be newest first with nanoseconds kept: %+v", res.Samples)
	}
}

func TestTenantIsNeverDefaultedOrFederated(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("no request may be sent for an invalid tenant, got %s", r.URL)
	})
	ctx := context.Background()
	for _, tenant := range []string{"", "a|b", "..", "a b", "a\nb"} {
		if _, err := NewLokiClient(srv.URL).Query(ctx, tenant, "{}", Window{End: testEnd}, 1); err == nil {
			t.Errorf("Loki accepted tenant %q", tenant)
		}
		if _, err := NewTempoClient(srv.URL).Search(ctx, tenant, "{}", Window{End: testEnd}, 1); err == nil {
			t.Errorf("Tempo search accepted tenant %q", tenant)
		}
		if _, err := NewTempoClient(srv.URL).Trace(ctx, tenant, "ab"); err == nil {
			t.Errorf("Tempo trace accepted tenant %q", tenant)
		}
	}
}

func TestTempoSearch(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if r.URL.Path != "/api/search" || r.Header.Get("X-Scope-OrgID") != "jdwlabs" ||
			q.Get("q") != "{ status = error }" || q.Get("limit") != "5" ||
			q.Get("start") != "1787216400" || q.Get("end") != "1787220000" {
			t.Errorf("unexpected request: %s", r.URL)
		}
		_, _ = w.Write([]byte(`{"traces":[{"traceID":"2f3e0cee77ae5dc9","rootServiceName":"servicediscovery",
			"rootTraceName":"GET /api/remotes","startTimeUnixNano":"1787218000000000000","durationMs":557}],"metrics":{}}`))
	})

	got, err := NewTempoClient(srv.URL).Search(context.Background(), "jdwlabs", "{ status = error }",
		Window{Start: testEnd.Add(-time.Hour), End: testEnd}, 5)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 || got[0].RootService != "servicediscovery" || got[0].Duration != 557*time.Millisecond {
		t.Errorf("search hit parsed wrong: %+v", got)
	}
}

const traceJSON = `{"status":"PARTIAL","message":"too large","trace":{"resourceSpans":[{
	"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"servicediscovery"}}]},
	"scopeSpans":[{"spans":[
		{"spanId":"AQIDBAUGBwg=","parentSpanId":"CAcGBQQDAgE=","name":"child","startTimeUnixNano":"2000000","endTimeUnixNano":"3000000","status":{"code":"STATUS_CODE_ERROR"}},
		{"spanId":"CAcGBQQDAgE=","name":"root","startTimeUnixNano":"1000000","endTimeUnixNano":"5000000","status":{}}
	]}]}]}}`

func TestTempoTrace_DecodesSpans(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v2/traces/2f3e0cee" || r.Header.Get("X-Scope-OrgID") != "jdwlabs" {
			t.Errorf("unexpected request: %s", r.URL)
		}
		_, _ = w.Write([]byte(traceJSON))
	})

	tr, err := NewTempoClient(srv.URL).Trace(context.Background(), "jdwlabs", "2f3e0cee")
	if err != nil {
		t.Fatal(err)
	}
	if len(tr.Spans) != 2 || tr.Partial != "too large" {
		t.Fatalf("trace parsed wrong: %+v", tr)
	}
	root, child := tr.Spans[0], tr.Spans[1]
	if root.Name != "root" || root.Duration != 4*time.Millisecond || root.Status != "unset" {
		t.Errorf("root span wrong: %+v", root)
	}
	if child.SpanID != "0102030405060708" || child.ParentID != root.SpanID ||
		child.Service != "servicediscovery" || child.Status != "error" {
		t.Errorf("child span wrong: %+v", child)
	}
}

func TestTempoTrace_NotFoundIsEmptyButMissingRouteIsAnError(t *testing.T) {
	code, body := http.StatusOK, `{"trace":{},"metrics":{}}`
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(code)
		_, _ = w.Write([]byte(body))
	})
	tc := NewTempoClient(srv.URL)

	if tr, err := tc.Trace(context.Background(), "other", "2f3e0cee"); err != nil || len(tr.Spans) != 0 {
		t.Errorf("Tempo 3's empty trace must be empty, got %+v, %v", tr, err)
	}
	code, body = http.StatusNotFound, ""

	tr, err := tc.Trace(context.Background(), "other", "2f3e0cee")
	if err != nil || len(tr.Spans) != 0 {
		t.Errorf("a trace the tenant cannot see must be empty, got %+v, %v", tr, err)
	}

	body = "404 page not found\n"
	if _, err := tc.Trace(context.Background(), "other", "2f3e0cee"); err == nil {
		t.Error("a missing endpoint must not read as a missing trace")
	}
	if _, err := tc.Trace(context.Background(), "other", "../../flush"); err == nil {
		t.Error("a trace id that is not hex must be refused")
	}
}

func TestFetchMetrics_SelectsByFamily(t *testing.T) {
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/metrics" {
			t.Errorf("path = %s", r.URL.Path)
		}
		_, _ = w.Write([]byte(`# HELP req_seconds x
# TYPE req_seconds histogram
req_seconds_bucket{route="/a{b}",le="1"} 3
req_seconds_sum{route="/a{b}"} 1.5
req_seconds_count{route="/a{b}"} 3
req_seconds_max 9
build_info{version="3"} 1 1755680000000
`))
	})

	m, err := FetchMetrics(context.Background(), srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	got := m.Select("req_seconds")
	if len(got) != 3 {
		t.Fatalf("got %d samples, want the 3 histogram series: %+v", len(got), got)
	}
	if got[0].Labels != `route="/a{b}",le="1"` || got[0].Value != "3" {
		t.Errorf("labels or value parsed wrong: %+v", got[0])
	}
	if s := m.Select("build_info"); len(s) != 1 || s[0].Value != "1" {
		t.Errorf("a trailing timestamp must not become the value: %+v", s)
	}
	if names := strings.Join(m.NamesContaining("_max"), ","); names != "req_seconds_max" {
		t.Errorf("NamesContaining = %q", names)
	}
}

func TestFetch_RefusesOversizedResponse(t *testing.T) {
	old := maxResponseBody
	maxResponseBody = 10
	t.Cleanup(func() { maxResponseBody = old })
	srv := newTestServer(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(strings.Repeat("x", 11)))
	})
	if _, err := FetchMetrics(context.Background(), srv.URL); err == nil || !strings.Contains(err.Error(), "larger than") {
		t.Errorf("an oversized response must be refused, not cut short: %v", err)
	}
}
