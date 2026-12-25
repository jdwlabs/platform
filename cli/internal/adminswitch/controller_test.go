package adminswitch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	clienttesting "k8s.io/client-go/testing"
)

const (
	testPath = ".github/workflows/admin-page-access.yml"
	testEnv  = "admin-page-access"
	ownerID  = 42
)

var start = time.Date(2027, 1, 10, 12, 0, 0, 0, time.UTC)

type fakeRun struct {
	Run
	approver   string
	approverID int64
	state      string
	env        string
	approvedAt time.Time
	jobs       int
	jobResult  string
	// requester started the run; the switch does not read it.
	requester string
	// earlier is the review state an earlier attempt left in the history.
	earlier string
}

type fakeGitHub struct {
	runs    []*fakeRun
	status  int
	headers map[string]string
	hang    bool
	body    string
	// failChecks breaks only the per-run endpoints.
	failChecks bool
	etag       string
	calls      []string
	// emptyReviews answers that many review requests with an empty list.
	emptyReviews int
}

func (f *fakeGitHub) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.calls = append(f.calls, r.URL.Path)
	if r.Header.Get("Authorization") != "" {
		panic("the switch must not send a token")
	}
	if f.hang {
		<-r.Context().Done()
		return
	}
	for k, v := range f.headers {
		w.Header().Set(k, v)
	}
	if f.status != 0 {
		w.WriteHeader(f.status)
		return
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	last := parts[len(parts)-1]
	if last == "runs" {
		if f.body != "" {
			_, _ = io.WriteString(w, f.body)
			return
		}
		q := r.URL.Query()
		if q.Get("branch") != "main" || q.Get("event") != "workflow_dispatch" {
			panic("unexpected query " + r.URL.RawQuery)
		}
		if f.etag != "" {
			w.Header().Set("ETag", f.etag)
			if r.Header.Get("If-None-Match") == f.etag {
				w.WriteHeader(http.StatusNotModified)
				return
			}
		}
		type listed struct {
			Run
			Actor map[string]string `json:"actor"`
		}
		runs := []listed{}
		for _, run := range f.runs {
			runs = append(runs, listed{run.Run, map[string]string{"login": run.requester}})
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"workflow_runs": runs})
		return
	}
	if f.failChecks {
		w.WriteHeader(http.StatusBadGateway)
		return
	}
	id, _ := strconv.ParseInt(parts[len(parts)-2], 10, 64)
	for _, run := range f.runs {
		if run.ID != id {
			continue
		}
		if last == "approvals" {
			reviews := []map[string]any{}
			if f.emptyReviews > 0 {
				f.emptyReviews--
				_ = json.NewEncoder(w).Encode(reviews)
				return
			}
			if run.earlier != "" {
				reviews = append(reviews, map[string]any{
					"state":        run.earlier,
					"user":         map[string]any{"login": run.approver, "id": run.approverID},
					"environments": []any{map[string]any{"name": run.env}},
				})
			}
			if run.state != "" {
				reviews = append(reviews, map[string]any{
					"state":        run.state,
					"user":         map[string]any{"login": run.approver, "id": run.approverID},
					"environments": []any{map[string]any{"name": run.env}},
				})
			}
			_ = json.NewEncoder(w).Encode(reviews)
			return
		}
		jobs := []any{}
		for range run.jobs {
			jobs = append(jobs, map[string]any{"status": "completed", "conclusion": run.jobResult, "completed_at": run.approvedAt})
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"total_count": len(jobs), "jobs": jobs})
		return
	}
	w.WriteHeader(http.StatusNotFound)
}

type harness struct {
	t      *testing.T
	gh     *fakeGitHub
	server *httptest.Server
	kube   *dynamicfake.FakeDynamicClient
	ctl    *Controller
	now    time.Time
	nextID int64
	pod    Pod
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	h := &harness{t: t, gh: &fakeGitHub{}, now: start, pod: Pod{Name: "switch-a", UID: "uid-a"}}
	h.server = httptest.NewServer(h.gh)
	t.Cleanup(h.server.Close)
	h.kube = dynamicfake.NewSimpleDynamicClientWithCustomListKinds(runtime.NewScheme(),
		map[schema.GroupVersionResource]string{HTTPRouteResource: "HTTPRouteList"})
	h.restart()
	return h
}

// restart keeps the cluster and GitHub and loses everything held in memory.
func (h *harness) restart() {
	clock := func() time.Time { return h.now }
	h.ctl = &Controller{
		GitHub: &GitHub{BaseURL: h.server.URL, Repo: "o/r", Workflow: "admin-page-access.yml",
			Client: &http.Client{Timeout: 200 * time.Millisecond}, Now: clock},
		Rules:  &Rules{Owner: "owner", OwnerID: ownerID, Environment: testEnv, Path: testPath},
		Routes: Routes{Client: h.kube, Namespace: "admin-switch", Owner: h.pod},
		Now:    clock,
		Log:    slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	h.ctl.Register(prometheus.NewRegistry())
}

// dispatch adds a run approved by the owner now.
func (h *harness) dispatch(title string) *fakeRun {
	h.nextID++
	run := &fakeRun{
		Run: Run{ID: h.nextID, RunAttempt: 1, Event: "workflow_dispatch", Status: "completed", Conclusion: "success",
			HeadBranch: "main", Path: testPath, DisplayTitle: title,
			CreatedAt: h.now.Add(-time.Minute), UpdatedAt: h.now},
		approver: "owner", approverID: ownerID, state: "approved", env: testEnv, approvedAt: h.now, jobs: 1, jobResult: "success",
	}
	h.gh.runs = append([]*fakeRun{run}, h.gh.runs...)
	return run
}

// after advances the clock and ticks once.
func (h *harness) after(d time.Duration) {
	h.now = h.now.Add(d)
	h.ctl.Tick(context.Background())
}

func (h *harness) routes() []unstructured.Unstructured {
	h.t.Helper()
	list, err := h.ctl.Routes.list(context.Background())
	if err != nil {
		h.t.Fatal(err)
	}
	return list
}

func (h *harness) open() string {
	names := []string{}
	for _, r := range h.routes() {
		names = append(names, r.GetName())
	}
	sort.Strings(names)
	return strings.Join(names, ",")
}

func (h *harness) want(open string) {
	h.t.Helper()
	if got := h.open(); got != open {
		h.t.Fatalf("at %s: open pages = %q, want %q", h.now.Format("15:04:05"), got, open)
	}
}

func TestOpensAndClosesAtTheLimit(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.want("grafana")

	route := h.routes()[0]
	if got := route.GetAnnotations()[AnnotationExpiresAt]; got != "2027-01-10T12:30:00Z" {
		t.Fatalf("expires-at = %q", got)
	}
	hosts, _, _ := unstructured.NestedStringSlice(route.Object, "spec", "hostnames")
	if len(hosts) != 1 || hosts[0] != "grafana.jdwlabs.com" {
		t.Fatalf("hostnames = %v", hosts)
	}

	h.after(30*time.Minute - time.Second)
	h.want("grafana")
	h.after(time.Second)
	h.want("")
	h.after(PollInterval)
	h.want("")
}

func TestExpiryNeedsNoPoll(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.after(30*time.Minute - 30*time.Second)
	calls := len(h.gh.calls)
	h.after(30 * time.Second)
	h.want("")
	if len(h.gh.calls) != calls {
		t.Fatal("expiry should not have waited for a poll")
	}
}

func TestLonghornAlwaysCarriesItsAuthFilter(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open longhorn 30m")
	h.after(0)
	rules, _, _ := unstructured.NestedSlice(h.routes()[0].Object, "spec", "rules")
	filters := rules[0].(map[string]any)["filters"].([]any)
	ref := filters[0].(map[string]any)["extensionRef"].(map[string]any)
	if ref["kind"] != "AuthenticationFilter" || ref["name"] != "longhorn-auth" {
		t.Fatalf("filter = %v", ref)
	}
}

func TestRefusedRuns(t *testing.T) {
	cases := map[string]func(*fakeRun){
		"failed":              func(r *fakeRun) { r.Conclusion = "failure" },
		"cancelled":           func(r *fakeRun) { r.Conclusion = "cancelled" },
		"waiting":             func(r *fakeRun) { r.Status, r.Conclusion = "waiting", "" },
		"other event":         func(r *fakeRun) { r.Event = "push" },
		"other branch":        func(r *fakeRun) { r.HeadBranch = "feature" },
		"other workflow":      func(r *fakeRun) { r.Path = ".github/workflows/evil.yml" },
		"path with ref":       func(r *fakeRun) { r.Path = testPath + "@refs/heads/x" },
		"re-run":              func(r *fakeRun) { r.RunAttempt = 2 },
		"no approval":         func(r *fakeRun) { r.state = "" },
		"wrong approver":      func(r *fakeRun) { r.approver, r.approverID = "agent-bot", 7 },
		"reused login":        func(r *fakeRun) { r.approverID = 7 },
		"approver without id": func(r *fakeRun) { r.approverID = 0 },
		"id under other name": func(r *fakeRun) { r.approver = "renamed" },
		"approved days later": func(r *fakeRun) { r.CreatedAt = r.approvedAt.Add(-5 * 24 * time.Hour) },
		"no creation time":    func(r *fakeRun) { r.CreatedAt = time.Time{} },
		"rejected":            func(r *fakeRun) { r.state = "rejected" },
		"pending review":      func(r *fakeRun) { r.state = "pending" },
		"other environment":   func(r *fakeRun) { r.env = "non" },
		"no job":              func(r *fakeRun) { r.jobs = 0 },
		"extra job":           func(r *fakeRun) { r.jobs = 2 },
		"failed job":          func(r *fakeRun) { r.jobResult = "failure" },
		"job without time":    func(r *fakeRun) { r.approvedAt = time.Time{} },
		"dbui":                func(r *fakeRun) { r.DisplayTitle = "admin-page open dbui 30m" },
		"unknown page":        func(r *fakeRun) { r.DisplayTitle = "admin-page open alertmanager 30m" },
		"too long":            func(r *fakeRun) { r.DisplayTitle = "admin-page open grafana 240m" },
		"odd duration":        func(r *fakeRun) { r.DisplayTitle = "admin-page open grafana 45m" },
		"trailing text":       func(r *fakeRun) { r.DisplayTitle = "admin-page open grafana 30m please" },
		"trailing newline":    func(r *fakeRun) { r.DisplayTitle = "admin-page open grafana 30m\n" },
		"leading text":        func(r *fakeRun) { r.DisplayTitle = "x admin-page open grafana 30m" },
		"two requests":        func(r *fakeRun) { r.DisplayTitle = "admin-page open grafana 30m\nadmin-page open vault 30m" },
		"default run name":    func(r *fakeRun) { r.DisplayTitle = "Admin page access" },
		"long ago":            func(r *fakeRun) { r.approvedAt = r.approvedAt.Add(-31 * time.Minute) },
		"untouched for hours": func(r *fakeRun) { r.UpdatedAt = r.UpdatedAt.Add(-3 * time.Hour) },
	}
	for name, breakIt := range cases {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			breakIt(h.dispatch("admin-page open grafana 30m"))
			h.after(0)
			h.want("")
		})
	}
}

func TestOwnerLoginIsCaseInsensitive(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m").approver = "OWNER"
	h.after(0)
	h.want("grafana")
}

// The approver may be a different account from the one that starts runs; only
// the configured owner's approval counts either way.
func TestApproverMayDifferFromRequester(t *testing.T) {
	const requester, approver = "requester-account", "approver-account"
	const requesterID, approverID = 1001, 1002
	for name, tc := range map[string]struct {
		reviewedBy string
		id         int64
		open       string
	}{
		"approved by the approver":  {approver, approverID, "grafana"},
		"approved by the requester": {requester, requesterID, ""},
	} {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.ctl.Rules.Owner, h.ctl.Rules.OwnerID = approver, approverID
			run := h.dispatch("admin-page open grafana 30m")
			run.requester, run.approver, run.approverID = requester, tc.reviewedBy, tc.id
			h.after(0)
			h.want(tc.open)
		})
	}
}

func TestWindowRunsFromApprovalNotFromDispatch(t *testing.T) {
	h := newHarness(t)
	run := h.dispatch("admin-page open grafana 30m")
	run.CreatedAt = h.now.Add(-maxApprovalWait)
	h.after(0)
	h.want("grafana")
	h.after(30*time.Minute - time.Second)
	h.want("grafana")
}

func TestLateApprovalOpensNothing(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open vault 120m").CreatedAt = h.now.Add(-maxApprovalWait - time.Second)
	h.after(0)
	h.want("")
}

// Closing is safe however late it comes.
func TestLateCloseAllStillCloses(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 120m")
	h.after(0)
	h.want("grafana")
	h.now = h.now.Add(time.Hour)
	h.dispatch("admin-page close-all").CreatedAt = h.now.Add(-50 * time.Minute)
	h.after(0)
	h.want("")
}

func TestUnsetOwnerIDMatchesNobody(t *testing.T) {
	h := newHarness(t)
	h.ctl.Rules.OwnerID = 0
	h.dispatch("admin-page open grafana 30m").approverID = 0
	h.after(0)
	h.want("")
}

func TestApprovalTimeAheadOfOurClockCannotExtendTheWindow(t *testing.T) {
	h := newHarness(t)
	run := h.dispatch("admin-page open grafana 120m")
	run.approvedAt = h.now.Add(10 * time.Hour)
	run.CreatedAt = run.approvedAt.Add(-time.Minute)
	h.after(0)
	h.want("")
}

// A cluster clock an hour behind GitHub's used to push the limit forward at
// every poll.
func TestSlowClockCannotStretchTheWindow(t *testing.T) {
	h := newHarness(t)
	run := h.dispatch("admin-page open grafana 30m")
	run.approvedAt = h.now.Add(time.Hour)
	run.CreatedAt = run.approvedAt.Add(-time.Minute)
	openFor := time.Duration(0)
	for range 4 * 60 {
		h.after(TickInterval)
		h.after(45 * time.Second)
		if h.open() != "" {
			openFor += time.Minute
		}
	}
	if openFor > 30*time.Minute+clockTolerance {
		t.Fatalf("a 30 minute request stayed open %s", openFor)
	}
}

func TestEarlyRefusalIsNotKept(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m").approvedAt = h.now.Add(10 * time.Minute)
	h.after(0)
	h.want("")
	calls := len(h.gh.calls)
	h.after(PollInterval)
	if got := len(h.gh.calls) - calls; got != 1 {
		t.Fatalf("waiting out a slow clock cost %d calls a poll, want 1", got)
	}
	h.after(8 * time.Minute)
	h.want("grafana")
}

func TestSmallClockDifferenceStillOpens(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m").approvedAt = h.now.Add(clockTolerance)
	h.after(0)
	h.want("grafana")
}

func TestRerunCloseAllStillClosesAfterARestart(t *testing.T) {
	for name, earlier := range map[string]string{"after an approval": "approved", "after a rejection": "rejected"} {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.dispatch("admin-page open grafana 120m")
			h.after(0)
			h.now = h.now.Add(time.Minute)
			closing := h.dispatch("admin-page close-all")
			closing.RunAttempt, closing.earlier = 2, earlier
			h.restart()
			h.after(0)
			h.want("")
		})
	}
}

func TestEmptyReviewReplyDoesNotLoseACloseAll(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 120m")
	h.after(0)
	h.now = h.now.Add(time.Minute)
	h.dispatch("admin-page close-all")
	h.gh.emptyReviews = 1
	h.after(PollInterval)
	h.want("grafana")
	h.after(PollInterval)
	h.want("")
}

func TestUnapprovedCloseAllStopsBeingRechecked(t *testing.T) {
	h := newHarness(t)
	h.gh.etag = `W/"a"`
	h.dispatch("admin-page open grafana 120m")
	h.dispatch("admin-page close-all").approver = "someone-else"
	h.after(0)
	for range 10 {
		h.after(PollInterval)
	}
	calls := len(h.gh.calls)
	h.after(PollInterval)
	if got := len(h.gh.calls) - calls; got != 1 {
		t.Fatalf("a quiet poll made %d calls, want 1", got)
	}
	checks := 0
	for _, c := range h.gh.calls {
		if strings.HasSuffix(c, "/runs/2/approvals") {
			checks++
		}
	}
	if checks < 2 || checks > 4 {
		t.Fatalf("the close-all was checked %d times, want 2 to 4", checks)
	}
}

func TestRouteIsOwnedByThisPod(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	refs := h.routes()[0].GetOwnerReferences()
	if len(refs) != 1 || refs[0].APIVersion != "v1" || refs[0].Kind != "Pod" ||
		refs[0].Name != "switch-a" || refs[0].UID != "uid-a" {
		t.Fatalf("owners = %+v", refs)
	}
	if refs[0].BlockOwnerDeletion != nil || refs[0].Controller != nil {
		t.Fatalf("owner must not block deletion or claim control: %+v", refs[0])
	}
}

func TestNothingOpensWithoutAPodIdentity(t *testing.T) {
	for name, pod := range map[string]Pod{"no name": {UID: "uid-a"}, "no UID": {Name: "switch-a"}} {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.pod = pod
			h.restart()
			h.dispatch("admin-page open grafana 30m")
			h.after(0)
			h.want("")
		})
	}
}

func TestReplacementPodTakesOverTheRoute(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.pod = Pod{Name: "switch-b", UID: "uid-b"}
	h.restart()
	h.after(0)
	h.want("grafana")
	if refs := h.routes()[0].GetOwnerReferences(); len(refs) != 1 || refs[0].UID != "uid-b" {
		t.Fatalf("owners = %+v", refs)
	}
}

func TestCloseAll(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 120m")
	h.dispatch("admin-page open vault 60m")
	h.after(0)
	h.want("grafana,vault")

	h.now = h.now.Add(time.Minute)
	h.dispatch("admin-page close-all")
	h.after(PollInterval)
	h.want("")

	// A later request opens again, and only that one.
	h.now = h.now.Add(5 * time.Minute)
	h.dispatch("admin-page open argocd 30m")
	h.after(PollInterval)
	h.want("argocd")
}

func TestCloseAllHoldsForARequestStillWaiting(t *testing.T) {
	h := newHarness(t)
	waiting := h.dispatch("admin-page open vault 30m")
	waiting.Status, waiting.Conclusion = "waiting", ""
	h.now = h.now.Add(2 * time.Minute)
	h.dispatch("admin-page close-all")
	h.after(0)

	h.now = h.now.Add(2 * time.Minute)
	waiting.Status, waiting.Conclusion, waiting.approvedAt, waiting.UpdatedAt = "completed", "success", h.now, h.now
	h.after(0)
	h.want("")
}

func TestUnapprovedCloseAllDoesNothing(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.now = h.now.Add(time.Minute)
	h.dispatch("admin-page close-all").approver = "someone-else"
	h.after(PollInterval)
	h.want("grafana")
}

func TestCloseSurvivesTheRunBeingRemoved(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 120m")
	h.after(0)
	h.now = h.now.Add(time.Minute)
	h.dispatch("admin-page close-all")
	h.after(PollInterval)
	h.gh.runs = h.gh.runs[1:]
	h.after(PollInterval)
	h.want("")
}

func TestUncheckableCloseAllCloses(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.now = h.now.Add(time.Minute)
	h.dispatch("admin-page close-all")
	h.gh.failChecks = true
	h.after(PollInterval)
	h.want("")
}

func TestCheckedCloseAllClosesAnUncheckableOpening(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 120m")
	h.after(0)
	h.now = h.now.Add(time.Minute)
	closing := h.dispatch("admin-page close-all")
	h.restart()
	h.ctl.Rules.cache = map[int64]verdict{closing.ID: {approved: true, at: h.now, attempt: 1}}
	h.gh.failChecks = true
	h.after(0)
	h.want("")
}

func TestRenewalReplacesTheRoute(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.now = h.now.Add(20 * time.Minute)
	h.dispatch("admin-page open grafana 60m")
	h.kube.ClearActions()
	h.after(0)
	verbs := []string{}
	for _, a := range h.kube.Actions() {
		if a.GetVerb() != "list" {
			verbs = append(verbs, a.GetVerb())
		}
	}
	if strings.Join(verbs, ",") != "delete,create" {
		t.Fatalf("writes = %v", verbs)
	}
	h.after(59 * time.Minute)
	h.want("grafana")
	h.after(time.Minute)
	h.want("")
}

func TestSteadyStateWritesNothingAndUsesOneCall(t *testing.T) {
	h := newHarness(t)
	h.gh.etag = `W/"a"`
	h.dispatch("admin-page open grafana 120m")
	h.after(0)
	h.kube.ClearActions()
	calls := len(h.gh.calls)
	h.after(PollInterval)
	h.want("grafana")
	if got := len(h.gh.calls) - calls; got != 1 {
		t.Fatalf("a quiet poll made %d calls, want 1", got)
	}
	for _, a := range h.kube.Actions() {
		if a.GetVerb() != "list" {
			t.Fatalf("unexpected write %s", a.GetVerb())
		}
	}
}

func TestGitHubFailures(t *testing.T) {
	failures := map[string]func(*fakeGitHub){
		"403":       func(f *fakeGitHub) { f.status = http.StatusForbidden },
		"429":       func(f *fakeGitHub) { f.status = http.StatusTooManyRequests },
		"500":       func(f *fakeGitHub) { f.status = http.StatusInternalServerError },
		"404":       func(f *fakeGitHub) { f.status = http.StatusNotFound },
		"timeout":   func(f *fakeGitHub) { f.hang = true },
		"not JSON":  func(f *fakeGitHub) { f.body = "<html>" },
		"no field":  func(f *fakeGitHub) { f.body = `{"message":"odd"}` },
		"truncated": func(f *fakeGitHub) { f.body = `{"workflow_runs":[{` },
	}
	for name, fail := range failures {
		t.Run(name, func(t *testing.T) {
			t.Run("opens nothing", func(t *testing.T) {
				h := newHarness(t)
				h.dispatch("admin-page open grafana 30m")
				fail(h.gh)
				h.after(0)
				h.want("")
				if v := testutil.ToFloat64(h.ctl.lastSuccess); v != 0 {
					t.Fatalf("last success = %v", v)
				}
			})
			t.Run("still closes on time across a restart", func(t *testing.T) {
				h := newHarness(t)
				h.dispatch("admin-page open grafana 30m")
				h.after(0)
				fail(h.gh)
				h.restart()
				h.after(29 * time.Minute)
				h.want("grafana")
				h.after(time.Minute)
				h.want("")
			})
		})
	}
}

func TestExpiredWhileDownIsClosedOnStart(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.restart()
	h.gh.status = http.StatusInternalServerError
	h.after(3 * time.Hour)
	h.want("")
}

func TestRateLimitStopsAsking(t *testing.T) {
	h := newHarness(t)
	h.gh.status = http.StatusForbidden
	h.gh.headers = map[string]string{
		"X-RateLimit-Remaining": "0",
		"X-RateLimit-Reset":     fmt.Sprint(start.Add(20 * time.Minute).Unix()),
	}
	h.after(0)
	calls := len(h.gh.calls)
	h.after(10 * time.Minute)
	if len(h.gh.calls) != calls {
		t.Fatal("asked again while limited")
	}
	h.gh.status = 0
	h.dispatch("admin-page open grafana 30m")
	h.after(11 * time.Minute)
	h.want("grafana")
}

func TestUncheckableRunKeepsItsRouteButOpensNone(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	h.restart()
	h.gh.failChecks = true
	h.dispatch("admin-page open vault 30m")
	h.after(0)
	h.want("grafana")
	if v := testutil.ToFloat64(h.ctl.lastSuccess); v != 0 {
		t.Fatalf("a partial read counted as success: %v", v)
	}
	h.after(30 * time.Minute)
	h.want("")
}

func TestForeignAndTamperedRoutesAreRemoved(t *testing.T) {
	good := map[string]string{
		AnnotationRunID:      "1",
		AnnotationApprovedAt: start.Format(time.RFC3339),
		AnnotationExpiresAt:  start.Add(time.Hour).Format(time.RFC3339),
	}
	cases := map[string]struct {
		name        string
		annotations map[string]string
	}{
		"unknown name":   {"dbui", good},
		"no annotations": {"grafana", nil},
		"bad expiry":     {"grafana", map[string]string{AnnotationRunID: "1", AnnotationApprovedAt: good[AnnotationApprovedAt], AnnotationExpiresAt: "never"}},
		"stretched expiry": {"grafana", map[string]string{AnnotationRunID: "1", AnnotationApprovedAt: good[AnnotationApprovedAt],
			AnnotationExpiresAt: start.Add(48 * time.Hour).Format(time.RFC3339)}},
		"future window": {"grafana", map[string]string{AnnotationRunID: "1",
			AnnotationApprovedAt: start.Add(47 * time.Hour).Format(time.RFC3339),
			AnnotationExpiresAt:  start.Add(48 * time.Hour).Format(time.RFC3339)}},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.gh.status = http.StatusInternalServerError
			route := h.ctl.Routes.build(Grant{Page: "grafana", RunID: 1, ApprovedAt: start, ExpiresAt: start.Add(time.Hour)})
			route.SetName(tc.name)
			route.SetAnnotations(tc.annotations)
			if _, err := h.ctl.Routes.resource().Create(context.Background(), route, metav1.CreateOptions{}); err != nil {
				t.Fatal(err)
			}
			h.after(0)
			h.want("")
		})
	}
}

func TestFailedDeleteIsRetried(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open grafana 30m")
	h.after(0)
	broken := true
	h.kube.PrependReactor("delete", "httproutes", func(clienttesting.Action) (bool, runtime.Object, error) {
		if broken {
			return true, nil, errors.New("apiserver unavailable")
		}
		return false, nil, nil
	})
	h.after(31 * time.Minute)
	h.want("grafana")
	if testutil.ToFloat64(h.ctl.errors.WithLabelValues("kubernetes")) == 0 {
		t.Fatal("the failure was not counted")
	}
	broken = false
	h.after(TickInterval)
	h.want("")
}

func TestOpenPagesAreExported(t *testing.T) {
	h := newHarness(t)
	h.dispatch("admin-page open headlamp 60m")
	h.after(0)
	got := testutil.ToFloat64(h.ctl.expiry.WithLabelValues("headlamp", "dashboard.jdwlabs.com"))
	if want := float64(start.Add(time.Hour).Unix()); got != want {
		t.Fatalf("expiry metric = %v, want %v", got, want)
	}
	h.after(time.Hour)
	if n := testutil.CollectAndCount(h.ctl.expiry); n != 0 {
		t.Fatalf("%d series left after closing", n)
	}
}
