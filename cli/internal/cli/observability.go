package cli

import (
	"context"
	"fmt"
	"io"
	"math"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/spf13/cobra"

	"github.com/jdwlabs/platform/internal/display"
	"github.com/jdwlabs/platform/internal/monitoring"
)

const (
	// The Loki chart puts app.kubernetes.io/name=loki on the gateway, canary
	// and memcached pods too, and none of those serves the query API.
	lokiPodSelector = "app.kubernetes.io/name=loki,app.kubernetes.io/component=single-binary"
	lokiPort        = 3100
	lokiDefaultAddr = "http://platform-loki.monitoring.svc:3100"
	lokiAddrEnv     = "PLATFORMCTL_LOKI_ADDR"

	tempoPodSelector = "app.kubernetes.io/name=tempo"
	tempoPort        = 3200
	tempoDefaultAddr = "http://platform-tempo.monitoring.svc:3200"
	tempoAddrEnv     = "PLATFORMCTL_TEMPO_ADDR"

	observabilityDefaultLimit = 100
	// observabilityMaxLimit is Loki's own default max_entries_limit_per_query;
	// a higher value would only be refused by the server.
	observabilityMaxLimit = 5000

	observabilityDefaultSince = time.Hour
)

// datasource is one backend the observability commands can read.
type datasource struct {
	addrEnv     string
	defaultAddr string
	podSelector string
	port        int
	tenanted    bool
}

var datasources = map[string]datasource{
	"prometheus": {prometheusAddrEnv, prometheusDefaultAddr, prometheusPodSelector, prometheusPort, false},
	"loki":       {lokiAddrEnv, lokiDefaultAddr, lokiPodSelector, lokiPort, true},
	"tempo":      {tempoAddrEnv, tempoDefaultAddr, tempoPodSelector, tempoPort, true},
}

type observabilityGlobals struct {
	Datasource string
	addrs      map[string]*string
}

// resolve looks up --datasource, so a bad value is refused before anything
// touches the cluster.
func (s *observabilityGlobals) resolve() (datasource, error) {
	ds, ok := datasources[s.Datasource]
	if !ok {
		return datasource{}, fmt.Errorf("--datasource must be prometheus, loki or tempo, got %q", s.Datasource)
	}
	return ds, nil
}

func (s *observabilityGlobals) connect(ctx context.Context, ds datasource) (string, func(), error) {
	return resolveMonitoringAddr(ctx, *s.addrs[s.Datasource], ds.addrEnv, ds.defaultAddr,
		monitoringNamespace, ds.podSelector, ds.port)
}

func newObservabilityCmd(g *Globals) *cobra.Command {
	shared := &observabilityGlobals{addrs: map[string]*string{}}

	cmd := &cobra.Command{
		Use:   "observability",
		Short: "Query live metrics, logs and traces (read-only)",
		Long: `Read-only queries against Prometheus, Loki and Tempo, so verifying what the
stack holds does not need a hand-rolled kubectl port-forward:

  observability query    run a PromQL, LogQL or TraceQL query
  observability metrics  read a backend's own /metrics, filtered by metric name

Every request is a GET against a read endpoint. An in-cluster .svc address is
not resolvable from a workstation, so it is reached through an automatic
port-forward to the backend's pod, the same way "cluster alerts" does it.`,
	}
	cmd.PersistentFlags().StringVar(&shared.Datasource, "datasource", "", "backend to read: prometheus, loki or tempo (required)")
	for _, name := range []string{"prometheus", "loki", "tempo"} {
		shared.addrs[name] = cmd.PersistentFlags().String(name+"-addr", "",
			name+" base URL; an in-cluster .svc address is reached by an automatic port-forward (env "+datasources[name].addrEnv+")")
	}

	cmd.AddCommand(newObservabilityQueryCmd(g, shared))
	cmd.AddCommand(newObservabilityMetricsCmd(g, shared))
	return cmd
}

// ---------------------------------------------------------------------------
// observability query
// ---------------------------------------------------------------------------

type observabilityQueryOptions struct {
	Tenant  string
	Query   string
	TraceID string
	Since   time.Duration
	End     string
	Step    time.Duration
	Limit   int
}

func newObservabilityQueryCmd(g *Globals, shared *observabilityGlobals) *cobra.Command {
	opts := &observabilityQueryOptions{}
	cmd := &cobra.Command{
		Use:   "query",
		Short: "Run one PromQL, LogQL or TraceQL query",
		Long: `Run one query and print the result, one row per sample, log line, trace or span.

Loki and Tempo are multi-tenant, so --tenant is required for them and is sent
as X-Scope-OrgID. There is no default: a query against the wrong tenant returns
nothing, which looks exactly like a query with no matches. Prometheus is shared
by every tenant and has no such header, so --tenant is refused there rather
than ignored.

Instant or range:

  a PromQL query, or a LogQL metric query, is evaluated once at --end unless
  --since is given, which makes it a range query stepped by --step
  a LogQL log query (one starting with "{") and a TraceQL search always cover
  a range, the last hour unless --since says otherwise

For Tempo, --trace-id looks up one trace and prints its spans; it replaces
--query. A trace that belongs to another tenant is reported the same as one
that does not exist, because Tempo does not distinguish them.

An empty result exits zero and says so. Exits non-zero only when the query
could not be answered.`,
		Example: `  platformctl observability query --datasource prometheus --query 'up == 0'
  platformctl observability query --datasource prometheus --query 'sum(up)' --since 6h --step 10m
  platformctl observability query --datasource loki --tenant platform --query '{namespace="argocd"} |= "ERROR"'
  platformctl observability query --datasource loki --tenant platform --query 'sum by (node) (count_over_time({job="integrations/talos/kernel"}[24h]))'
  platformctl observability query --datasource tempo --tenant jdwlabs --query '{ status = error }' --since 24h
  platformctl observability query --datasource tempo --tenant jdwlabs --trace-id 2f3e0cee77ae5dc9c17ade3689eb2e54`,
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runObservabilityQuery(cmd, g, shared, opts)
		},
	}
	cmd.Flags().StringVar(&opts.Tenant, "tenant", "", "tenant to query as, sent as X-Scope-OrgID (required for loki and tempo)")
	cmd.Flags().StringVar(&opts.Query, "query", "", "PromQL, LogQL or TraceQL expression")
	cmd.Flags().StringVar(&opts.TraceID, "trace-id", "", "look up one trace by its hex id (tempo only)")
	cmd.Flags().DurationVar(&opts.Since, "since", 0, "query the range of this length ending at --end")
	cmd.Flags().StringVar(&opts.End, "end", "", "RFC3339 end of the range, or the instant to evaluate at (default now)")
	cmd.Flags().DurationVar(&opts.Step, "step", 0, "resolution of a range query (default about 60 points across the range)")
	cmd.Flags().IntVar(&opts.Limit, "limit", observabilityDefaultLimit,
		fmt.Sprintf("most rows to return, up to %d", observabilityMaxLimit))
	return cmd
}

// validate checks every flag combination up front, so a mistake is refused
// before a port-forward is opened.
func (o *observabilityQueryOptions) validate(name string, ds datasource, now time.Time) (monitoring.Window, error) {
	var w monitoring.Window
	switch {
	case ds.tenanted && o.Tenant == "":
		return w, fmt.Errorf("--tenant is required for %s", name)
	case !ds.tenanted && o.Tenant != "":
		return w, fmt.Errorf("--tenant does not apply to %s: every tenant shares it, so the result would not be limited to %s", name, o.Tenant)
	case o.TraceID != "" && name != "tempo":
		return w, fmt.Errorf("--trace-id applies to tempo only")
	case (o.Query == "") == (o.TraceID == ""):
		if name == "tempo" {
			return w, fmt.Errorf("pass exactly one of --query and --trace-id")
		}
		return w, fmt.Errorf("--query is required")
	case o.TraceID != "" && (o.Since != 0 || o.End != ""):
		return w, fmt.Errorf("--since and --end do not apply to a --trace-id lookup")
	case o.Since < 0 || o.Step < 0:
		return w, fmt.Errorf("--since and --step must be positive")
	case name == "tempo" && o.Step != 0:
		return w, fmt.Errorf("--step does not apply to tempo")
	}
	if err := validateLimit(o.Limit); err != nil {
		return w, err
	}
	if ds.tenanted {
		if err := monitoring.ValidateTenant(o.Tenant); err != nil {
			return w, err
		}
	}
	if o.TraceID != "" {
		return w, monitoring.ValidateTraceID(o.TraceID)
	}

	w.End = now
	if o.End != "" {
		end, err := time.Parse(time.RFC3339, o.End)
		if err != nil {
			return w, fmt.Errorf("--end is not an RFC3339 time: %w", err)
		}
		w.End = end
	}
	since := o.Since
	if since == 0 && (name == "tempo" || name == "loki" && isLogQuery(o.Query)) {
		since = observabilityDefaultSince
	}
	if since == 0 {
		if o.Step != 0 {
			return w, fmt.Errorf("--step needs --since: this query is evaluated once")
		}
		return w, nil
	}
	w.Start = w.End.Add(-since)
	w.Step = o.Step
	if w.Step == 0 {
		w.Step = defaultStep(since)
	}
	return w, nil
}

// isLogQuery reports whether a LogQL expression returns lines rather than
// numbers, which it does when it opens with a stream selector. A log query
// wrapped in parentheses is missed; Loki then refuses the instant query by
// name, and --since is the way past it.
func isLogQuery(expr string) bool {
	return strings.HasPrefix(strings.TrimSpace(expr), "{")
}

// defaultStep aims at about 60 points, no finer than 15s: below the scrape
// interval a series only repeats itself.
func defaultStep(since time.Duration) time.Duration {
	return max(15*time.Second, time.Duration(math.Ceil(since.Seconds()/60))*time.Second)
}

func validateLimit(limit int) error {
	if limit < 1 || limit > observabilityMaxLimit {
		return fmt.Errorf("--limit must be between 1 and %d, got %d", observabilityMaxLimit, limit)
	}
	return nil
}

func runObservabilityQuery(cmd *cobra.Command, g *Globals, shared *observabilityGlobals, opts *observabilityQueryOptions) error {
	out := cmd.OutOrStdout()
	const usage = "Run `platformctl observability query --help` for the flags each datasource takes"

	ds, err := shared.resolve()
	if err != nil {
		return reportCLIError(out, err, usage)
	}
	window, err := opts.validate(shared.Datasource, ds, time.Now())
	if err != nil {
		return reportCLIError(out, err, usage)
	}

	addr, stop, err := shared.connect(cmd.Context(), ds)
	defer stop()
	if err != nil {
		return reportCLIError(out, err, "Set "+ds.addrEnv+" to reach "+shared.Datasource+" directly, or check KUBECONFIG")
	}

	rep, err := fetchReport(cmd.Context(), shared.Datasource, addr, window, opts)
	if err != nil {
		return reportCLIError(out, err, "Check the query syntax, and the backend with `platformctl cluster status`")
	}
	rep.phase = "observability-query"
	rep.header = [][2]string{{"datasource", shared.Datasource}}
	if ds.tenanted {
		rep.header = append(rep.header, [2]string{"tenant", opts.Tenant})
	}
	return rep.print(out, g, shared.Datasource)
}

func fetchReport(ctx context.Context, name, addr string, w monitoring.Window, opts *observabilityQueryOptions) (*observabilityReport, error) {
	switch {
	case opts.TraceID != "":
		trace, err := monitoring.NewTempoClient(addr).Trace(ctx, opts.Tenant, opts.TraceID)
		if err != nil {
			return nil, err
		}
		rep := &observabilityReport{noun: "span", fields: []string{"spanID", "parentID", "service", "name", "start", "duration", "status"}}
		for _, s := range trace.Spans {
			rep.rows = append(rep.rows, []string{s.SpanID, s.ParentID, s.Service, s.Name,
				s.Start.Format(time.RFC3339Nano), s.Duration.String(), s.Status})
		}
		if trace.Partial != "" {
			rep.warnings = append(rep.warnings, trace.Partial)
		}
		rep.truncate(opts.Limit)
		return rep, nil

	case name == "tempo":
		traces, err := monitoring.NewTempoClient(addr).Search(ctx, opts.Tenant, opts.Query, w, opts.Limit)
		if err != nil {
			return nil, err
		}
		rep := &observabilityReport{noun: "trace", fields: []string{"traceID", "rootService", "rootName", "start", "duration"}}
		for _, t := range traces {
			rep.rows = append(rep.rows, []string{t.TraceID, t.RootService, t.RootName,
				t.Start.Format(time.RFC3339Nano), t.Duration.String()})
		}
		rep.limited(opts.Limit)
		return rep, nil
	}

	var res *monitoring.QueryResult
	var err error
	if name == "loki" {
		res, err = monitoring.NewLokiClient(addr).Query(ctx, opts.Tenant, opts.Query, w, opts.Limit)
	} else {
		res, err = monitoring.NewPrometheusClient(addr).Query(ctx, opts.Query, w)
	}
	if err != nil {
		return nil, err
	}
	rep := &observabilityReport{noun: "sample", fields: []string{"time", "series", "value"}, warnings: res.Warnings}
	if res.ResultType == "streams" {
		rep.noun, rep.fields = "line", []string{"time", "stream", "line"}
	}
	for _, s := range res.Samples {
		rep.rows = append(rep.rows, []string{s.Time.Format(time.RFC3339Nano), formatSeries(s.Labels), s.Value})
	}
	if res.ResultType == "streams" {
		rep.limited(opts.Limit)
	} else {
		rep.truncate(opts.Limit)
	}
	return rep, nil
}

// formatSeries renders labels in the notation a selector uses, sorted so equal
// series always print the same.
func formatSeries(labels map[string]string) string {
	names := make([]string, 0, len(labels))
	for n := range labels {
		if n != "__name__" {
			names = append(names, n)
		}
	}
	sort.Strings(names)
	pairs := make([]string, 0, len(names))
	for _, n := range names {
		pairs = append(pairs, n+"="+strconv.Quote(labels[n]))
	}
	return labels["__name__"] + "{" + strings.Join(pairs, ",") + "}"
}

// ---------------------------------------------------------------------------
// observability metrics
// ---------------------------------------------------------------------------

type observabilityMetricsOptions struct {
	Names []string
	Limit int
}

func newObservabilityMetricsCmd(g *Globals, shared *observabilityGlobals) *cobra.Command {
	opts := &observabilityMetricsOptions{}
	cmd := &cobra.Command{
		Use:   "metrics",
		Short: "Read a backend's own /metrics, filtered by metric name",
		Long: `Read the /metrics page the Prometheus, Loki or Tempo process serves about
itself, and print the samples of the metrics named by --name.

This is what the process exports right now, whether or not Prometheus scrapes
it, so it settles whether a rule names a metric that really exists. A histogram
or summary is selected by its base name and prints its _bucket, _sum and _count
series.

Finding nothing exits zero, says so, and lists the exported names that contain
the one asked for.`,
		Example: `  platformctl observability metrics --datasource tempo --name tempo_distributor_spans_received_total
  platformctl observability metrics --datasource loki --name loki_build_info --name loki_ingester_memory_streams`,
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runObservabilityMetrics(cmd, g, shared, opts)
		},
	}
	cmd.Flags().StringArrayVar(&opts.Names, "name", nil, "metric name to report (required, repeatable)")
	cmd.Flags().IntVar(&opts.Limit, "limit", observabilityDefaultLimit,
		fmt.Sprintf("most rows to return, up to %d", observabilityMaxLimit))
	return cmd
}

func runObservabilityMetrics(cmd *cobra.Command, g *Globals, shared *observabilityGlobals, opts *observabilityMetricsOptions) error {
	out := cmd.OutOrStdout()
	const usage = "Run `platformctl observability metrics --help` for usage"

	ds, err := shared.resolve()
	if err != nil {
		return reportCLIError(out, err, usage)
	}
	if err := validateLimit(opts.Limit); err != nil {
		return reportCLIError(out, err, usage)
	}
	if len(opts.Names) == 0 {
		return reportCLIError(out, fmt.Errorf("--name is required: the full page runs to thousands of series"), usage)
	}
	for _, n := range opts.Names {
		if n == "" {
			return reportCLIError(out, fmt.Errorf("--name must not be empty"), usage)
		}
	}

	addr, stop, err := shared.connect(cmd.Context(), ds)
	defer stop()
	if err != nil {
		return reportCLIError(out, err, "Set "+ds.addrEnv+" to reach "+shared.Datasource+" directly, or check KUBECONFIG")
	}
	page, err := monitoring.FetchMetrics(cmd.Context(), addr)
	if err != nil {
		return reportCLIError(out, err, "Check the backend with `platformctl cluster status`")
	}

	rep := &observabilityReport{
		phase:  "observability-metrics",
		noun:   "sample",
		header: [][2]string{{"datasource", shared.Datasource}},
		fields: []string{"name", "labels", "value"},
	}
	for _, n := range opts.Names {
		samples := page.Select(n)
		for _, s := range samples {
			rep.rows = append(rep.rows, []string{s.Name, s.Labels, s.Value})
		}
		if len(samples) == 0 {
			rep.warnings = append(rep.warnings, missingMetricWarning(page, n))
		}
	}
	rep.truncate(opts.Limit)
	return rep.print(out, g, shared.Datasource)
}

func missingMetricWarning(page *monitoring.Metrics, name string) string {
	const most = 10
	similar := page.NamesContaining(name)
	switch {
	case len(similar) == 0:
		return fmt.Sprintf("%s is not exported, and no exported name contains it", name)
	case len(similar) > most:
		return fmt.Sprintf("%s is not exported; %d names contain it, starting with: %s", name, len(similar), strings.Join(similar[:most], " "))
	default:
		return fmt.Sprintf("%s is not exported; names that contain it: %s", name, strings.Join(similar, " "))
	}
}

// ---------------------------------------------------------------------------
// shared: output
// ---------------------------------------------------------------------------

// observabilityReport is a result reduced to one table, whatever backend it
// came from.
type observabilityReport struct {
	phase    string
	noun     string
	header   [][2]string
	fields   []string
	rows     [][]string
	warnings []string
}

// truncate drops the rows past limit and says how many there were. A cut that
// went unmentioned would read as the complete answer.
func (r *observabilityReport) truncate(limit int) {
	if total := len(r.rows); total > limit {
		r.rows = r.rows[:limit]
		r.warnings = append(r.warnings, fmt.Sprintf("showing %d of %d %ss; raise --limit or narrow the query", limit, total, r.noun))
	}
}

// limited is truncate for a backend that applied the limit itself and does not
// say how much more there was.
func (r *observabilityReport) limited(limit int) {
	if len(r.rows) >= limit {
		r.warnings = append(r.warnings, fmt.Sprintf("--limit %d reached; there may be more %ss", limit, r.noun))
	}
}

func (r *observabilityReport) print(out io.Writer, g *Globals, name string) error {
	summary := fmt.Sprintf("%d %s(s)", len(r.rows), r.noun)

	if g.JSON {
		em := NewEmitter(out, g.JSON)
		for _, row := range r.rows {
			detail := make(map[string]string, len(row))
			for i, f := range r.fields {
				detail[f] = row[i]
			}
			em.Emit(Event{Phase: r.phase, Name: name, Status: "info", Message: r.noun, Detail: detail})
		}
		detail := map[string]string{}
		for _, h := range r.header {
			detail[h[0]] = h[1]
		}
		if len(r.warnings) > 0 {
			detail["warnings"] = strings.Join(r.warnings, "; ")
		}
		em.Emit(Event{Phase: r.phase, Name: "summary", Status: "ok", Message: summary, Detail: detail})
		return nil
	}

	for _, h := range append(r.header, [2]string{"count", summary}) {
		if err := display.ToonScalar(out, h[0], h[1]); err != nil {
			return err
		}
	}
	if len(r.warnings) > 0 {
		if err := display.ToonList(out, "warnings", r.warnings); err != nil {
			return err
		}
	}
	if len(r.rows) == 0 {
		return display.ToonScalar(out, "result", "no matching "+r.noun+"s")
	}
	return display.ToonTable(out, r.noun+"s", r.fields, r.rows)
}
