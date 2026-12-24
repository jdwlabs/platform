package cli

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/jdwlabs/platform/internal/k8s"
)

func runObservability(t *testing.T, args ...string) (string, error) {
	t.Helper()
	root := NewRootForTest(k8s.NewFake(), nil)
	var out bytes.Buffer
	root.SetOut(&out)
	root.SetErr(&out)
	root.SetArgs(append([]string{"observability"}, args...))
	err := root.Execute()
	return out.String(), err
}

// Every one of these must be refused before a request, or a port-forward, is
// attempted. The unresolvable address turns a missed refusal into a different
// message.
func TestObservabilityQuery_RefusesBadFlags(t *testing.T) {
	cases := map[string]struct {
		args []string
		want string
	}{
		"no datasource":         {[]string{"--query", "up"}, "--datasource must be"},
		"unknown datasource":    {[]string{"--datasource", "mimir", "--query", "up"}, "--datasource must be"},
		"loki without tenant":   {[]string{"--datasource", "loki", "--query", "{}"}, "--tenant is required for loki"},
		"tempo without tenant":  {[]string{"--datasource", "tempo", "--query", "{}"}, "--tenant is required for tempo"},
		"trace without tenant":  {[]string{"--datasource", "tempo", "--trace-id", "ab"}, "--tenant is required for tempo"},
		"prometheus tenant":     {[]string{"--datasource", "prometheus", "--tenant", "a", "--query", "up"}, "does not apply to prometheus"},
		"federated tenant":      {[]string{"--datasource", "loki", "--tenant", "a|b", "--query", "{}"}, "exactly one tenant id"},
		"no query":              {[]string{"--datasource", "prometheus"}, "--query is required"},
		"query and trace id":    {[]string{"--datasource", "tempo", "--tenant", "a", "--query", "{}", "--trace-id", "ab"}, "exactly one of"},
		"trace id on loki":      {[]string{"--datasource", "loki", "--tenant", "a", "--trace-id", "ab"}, "tempo only"},
		"trace id not hex":      {[]string{"--datasource", "tempo", "--tenant", "a", "--trace-id", "../flush"}, "invalid trace id"},
		"trace id with range":   {[]string{"--datasource", "tempo", "--tenant", "a", "--trace-id", "ab", "--since", "1h"}, "do not apply"},
		"negative range":        {[]string{"--datasource", "prometheus", "--query", "up", "--since", "-1h"}, "must be positive"},
		"step without range":    {[]string{"--datasource", "prometheus", "--query", "up", "--step", "1m"}, "--step needs --since"},
		"step on tempo":         {[]string{"--datasource", "tempo", "--tenant", "a", "--query", "{}", "--step", "1m"}, "does not apply to tempo"},
		"bad end":               {[]string{"--datasource", "prometheus", "--query", "up", "--end", "yesterday"}, "not an RFC3339 time"},
		"zero limit":            {[]string{"--datasource", "prometheus", "--query", "up", "--limit", "0"}, "--limit must be between"},
		"limit above the bound": {[]string{"--datasource", "prometheus", "--query", "up", "--limit", "5001"}, "--limit must be between"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			out, err := runObservability(t, append([]string{"query"}, tc.args...)...)
			if err == nil {
				t.Fatalf("expected a refusal, got:\n%s", out)
			}
			if !strings.Contains(out, tc.want) {
				t.Errorf("want %q in:\n%s", tc.want, out)
			}
		})
	}
}

func TestObservabilityQuery_InstantOrRange(t *testing.T) {
	const empty = `{"status":"success","data":{"resultType":"vector","result":[]}}`
	cases := map[string]struct {
		args []string
		path string
	}{
		"promql is instant":            {[]string{"--datasource", "prometheus", "--query", "up"}, "/api/v1/query"},
		"promql with since is a range": {[]string{"--datasource", "prometheus", "--query", "up", "--since", "1h"}, "/api/v1/query_range"},
		"log query is a range":         {[]string{"--datasource", "loki", "--tenant", "a", "--query", ` {a="b"}`}, "/loki/api/v1/query_range"},
		"metric logql is instant":      {[]string{"--datasource", "loki", "--tenant", "a", "--query", `sum(rate({a="b"}[5m]))`}, "/loki/api/v1/query"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			var got string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				got = r.URL.Path
				_, _ = w.Write([]byte(empty))
			}))
			defer srv.Close()
			out, err := runObservability(t, append([]string{"query", "--prometheus-addr", srv.URL, "--loki-addr", srv.URL}, tc.args...)...)
			if err != nil {
				t.Fatalf("%v\n%s", err, out)
			}
			if got != tc.path {
				t.Errorf("path = %s, want %s", got, tc.path)
			}
			if !strings.Contains(out, "no matching samples") {
				t.Errorf("an empty result must say so:\n%s", out)
			}
		})
	}
}

func TestObservabilityQuery_SaysWhenRowsWereCut(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/loki") {
			_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"streams","result":[{"stream":{"a":"b"},"values":[["2","y"],["1","x"]]}]}}`))
			return
		}
		_, _ = w.Write([]byte(`{"status":"success","data":{"resultType":"vector","result":[
			{"metric":{"__name__":"up","job":"a"},"value":[1,"1"]},
			{"metric":{"__name__":"up","job":"b"},"value":[1,"0"]},
			{"metric":{"__name__":"up","job":"c"},"value":[1,"1"]}]}}`))
	}))
	defer srv.Close()

	out, err := runObservability(t, "query", "--datasource", "prometheus", "--prometheus-addr", srv.URL, "--query", "up", "--limit", "2")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out, "showing 2 of 3 samples") || !strings.Contains(out, "samples[2]{time,series,value}") || strings.Contains(out, `job=\"c\"`) {
		t.Errorf("client-side cut not reported:\n%s", out)
	}

	out, err = runObservability(t, "query", "--datasource", "loki", "--tenant", "a", "--loki-addr", srv.URL, "--query", "{}", "--limit", "2")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out, "--limit 2 reached") || !strings.Contains(out, "tenant: a") {
		t.Errorf("server-side cut or tenant not reported:\n%s", out)
	}
}

// The check that prompted this command: tenant B must not see tenant A's
// trace, and the same command must answer both sides.
func TestObservabilityQuery_TraceIsolationAcrossTenants(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Scope-OrgID") != "jdwlabs" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = w.Write([]byte(`{"trace":{"resourceSpans":[{"scopeSpans":[{"spans":[
			{"spanId":"AQIDBAUGBwg=","name":"GET /","startTimeUnixNano":"1","endTimeUnixNano":"2","status":{}}]}]}]}}`))
	}))
	defer srv.Close()

	owner, err := runObservability(t, "query", "--datasource", "tempo", "--tenant", "jdwlabs", "--tempo-addr", srv.URL, "--trace-id", "ab")
	if err != nil || !strings.Contains(owner, "0102030405060708") {
		t.Errorf("owner must see the span: %v\n%s", err, owner)
	}
	other, err := runObservability(t, "query", "--datasource", "tempo", "--tenant", "dotablaze-tech", "--tempo-addr", srv.URL, "--trace-id", "ab")
	if err != nil || !strings.Contains(other, "no matching spans") {
		t.Errorf("another tenant must get a definite empty answer: %v\n%s", err, other)
	}
}

func TestObservabilityQuery_BackendErrorIsReported(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte("parse error at line 1"))
	}))
	defer srv.Close()
	out, err := runObservability(t, "query", "--datasource", "loki", "--tenant", "a", "--loki-addr", srv.URL, "--query", "{")
	if err == nil || !strings.Contains(out, "parse error at line 1") {
		t.Errorf("the backend's own message must reach the user: %v\n%s", err, out)
	}
	if ExitCode(err) != ExitHardFail {
		t.Errorf("exit code = %d, want %d", ExitCode(err), ExitHardFail)
	}
}

func TestObservabilityQueryJSON(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(`{"traces":[{"traceID":"ab","rootServiceName":"s","rootTraceName":"n","startTimeUnixNano":"1","durationMs":5}]}`))
	}))
	defer srv.Close()
	out, err := runObservability(t, "query", "--json", "--datasource", "tempo", "--tenant", "a", "--tempo-addr", srv.URL, "--query", "{}")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")
	if len(lines) != 2 {
		t.Fatalf("want one event per trace plus a summary:\n%s", out)
	}
	var row, sum Event
	if err := json.Unmarshal([]byte(lines[0]), &row); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(lines[1]), &sum); err != nil {
		t.Fatal(err)
	}
	if row.Status != "info" || row.Detail["traceID"] != "ab" || row.Detail["duration"] != "5ms" {
		t.Errorf("row event wrong: %+v", row)
	}
	if sum.Status != "ok" || sum.Detail["tenant"] != "a" {
		t.Errorf("summary event wrong: %+v", sum)
	}
}

func TestObservabilityMetrics(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/metrics" {
			t.Errorf("path = %s", r.URL.Path)
		}
		_, _ = w.Write([]byte("tempo_build_info{version=\"3\"} 1\ntempo_distributor_spans_received_total{tenant=\"jdwlabs\"} 12\n"))
	}))
	defer srv.Close()

	out, err := runObservability(t, "metrics", "--datasource", "tempo", "--tempo-addr", srv.URL,
		"--name", "tempo_build_info", "--name", "spans_received")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out, "samples[1]{name,labels,value}") {
		t.Errorf("only the named metric may be printed:\n%s", out)
	}
	if !strings.Contains(out, "spans_received is not exported; names that contain it: tempo_distributor_spans_received_total") {
		t.Errorf("a wrong name must point at the real one:\n%s", out)
	}

	if out, err := runObservability(t, "metrics", "--datasource", "tempo", "--tempo-addr", srv.URL); err == nil {
		t.Errorf("--name must be required:\n%s", out)
	}
}
