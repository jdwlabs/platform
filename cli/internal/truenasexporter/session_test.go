package truenasexporter

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/jdwlabs/platform/internal/truenas"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	dto "github.com/prometheus/client_model/go"
)

// fakeNAS speaks just enough of the middleware's JSON-RPC to log in, expire a
// session, reject a key and go away, over the real transport.
type fakeNAS struct {
	server *httptest.Server

	mu        sync.Mutex
	down      bool
	rejectKey bool
	hang      bool
	idleLimit time.Duration // 0: never closes an idle connection
	dials     int
	logins    int
	open      map[*websocket.Conn]bool // value: session still authenticated
}

func newFakeNAS(t *testing.T) *fakeNAS {
	t.Helper()
	n := &fakeNAS{open: map[*websocket.Conn]bool{}}
	n.server = httptest.NewTLSServer(http.HandlerFunc(n.handle))
	t.Cleanup(n.server.Close)
	return n
}

func (n *fakeNAS) handle(w http.ResponseWriter, r *http.Request) {
	n.mu.Lock()
	down := n.down
	n.mu.Unlock()
	if down {
		http.Error(w, "starting up", http.StatusServiceUnavailable)
		return
	}
	conn, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
	if err != nil {
		return
	}
	n.mu.Lock()
	n.open[conn] = false
	n.mu.Unlock()
	defer func() {
		n.mu.Lock()
		delete(n.open, conn)
		n.mu.Unlock()
		_ = conn.Close()
	}()

	for {
		n.mu.Lock()
		idleLimit := n.idleLimit
		n.mu.Unlock()
		if idleLimit > 0 {
			_ = conn.SetReadDeadline(time.Now().Add(idleLimit))
		}
		var req struct {
			ID     int64  `json:"id"`
			Method string `json:"method"`
		}
		if conn.ReadJSON(&req) != nil {
			return
		}
		resp := map[string]any{"jsonrpc": "2.0", "id": req.ID}
		n.mu.Lock()
		if n.hang {
			n.mu.Unlock()
			continue
		}
		switch {
		case req.Method == "auth.login_with_api_key":
			n.logins++
			n.open[conn] = !n.rejectKey
			resp["result"] = !n.rejectKey
		case !n.open[conn]:
			resp["error"] = map[string]any{
				"code":    -32001,
				"message": "Method call error",
				"data":    json.RawMessage(`{"error":207,"errname":"ENOTAUTHENTICATED"}`),
			}
		default:
			resp["result"] = []any{}
		}
		n.mu.Unlock()
		if conn.WriteJSON(resp) != nil {
			return
		}
	}
}

func (n *fakeNAS) dial(ctx context.Context) (truenas.Caller, error) {
	n.mu.Lock()
	n.dials++
	n.mu.Unlock()
	c, err := truenas.Dial(ctx, strings.TrimPrefix(n.server.URL, "https://"), "key",
		truenas.TLSOptions{SkipVerify: true})
	if err != nil {
		return nil, err
	}
	return c, nil
}

func (n *fakeNAS) set(f func()) {
	n.mu.Lock()
	defer n.mu.Unlock()
	f()
}

func (n *fakeNAS) expireSessions() {
	n.set(func() {
		for c := range n.open {
			n.open[c] = false
		}
	})
}

func (n *fakeNAS) reboot() {
	n.set(func() {
		n.down = true
		for c := range n.open {
			_ = c.Close()
		}
	})
}

func (n *fakeNAS) counts() (dials, logins, open int) {
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.dials, n.logins, len(n.open)
}

// openSettled waits for the server to notice sockets the client has closed.
func (n *fakeNAS) openSettled(want int) int {
	var open int
	for range 200 {
		if _, _, open = n.counts(); open == want {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	return open
}

type clock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *clock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *clock) advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

func newTestSession(t *testing.T, n *fakeNAS) (*Session, *clock) {
	t.Helper()
	clk := &clock{t: time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)}
	s := NewSession(n.dial, nil)
	s.now = clk.now
	t.Cleanup(func() { _ = s.Close() })
	return s, clk
}

// tick advances the clock in Maintain-sized steps, as Run would.
func tick(s *Session, clk *clock, d time.Duration) {
	for elapsed := time.Duration(0); elapsed < d; elapsed += maintainInterval {
		clk.advance(maintainInterval)
		s.Maintain(context.Background())
	}
}

func call(s *Session) error {
	return s.Call(context.Background(), "pool.query", nil, nil)
}

func gauge(t *testing.T, s *Session, name string) float64 {
	t.Helper()
	reg := prometheus.NewRegistry()
	reg.MustRegister(s)
	families, err := reg.Gather()
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range families {
		if f.GetName() == name {
			return metricValue(f.GetMetric()[0])
		}
	}
	t.Fatalf("no metric %s", name)
	return 0
}

func metricValue(m *dto.Metric) float64 { return m.GetGauge().GetValue() }

func assertCounts(t *testing.T, n *fakeNAS, dials, logins int) {
	t.Helper()
	gotDials, gotLogins, _ := n.counts()
	if gotDials != dials || gotLogins != logins {
		t.Fatalf("dials, logins = %d, %d; want %d, %d", gotDials, gotLogins, dials, logins)
	}
}

func TestSession_ExpiredSessionRecovers(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())
	if err := call(s); err != nil {
		t.Fatal(err)
	}

	clk.advance(3 * time.Hour)
	n.expireSessions()
	if err := call(s); err == nil {
		t.Fatal("call on an expired session succeeded")
	}
	s.Maintain(context.Background())

	if err := call(s); err != nil {
		t.Fatalf("after re-login: %v", err)
	}
	assertCounts(t, n, 2, 2)
	if open := n.openSettled(1); open != 1 {
		t.Fatalf("%d connections open, want the old one closed", open)
	}
}

func TestSession_RejectedKeyIsTriedExactlyOnce(t *testing.T) {
	n := newFakeNAS(t)
	n.set(func() { n.rejectKey = true })
	s, clk := newTestSession(t, n)

	s.Maintain(context.Background())
	tick(s, clk, 40*24*time.Hour)

	assertCounts(t, n, 1, 1)
	if got := gauge(t, s, "truenas_exporter_dial_ok"); got != 0 {
		t.Fatalf("dial_ok = %v, want 0", got)
	}
}

func TestSession_RejectedRenewalKeepsOldSessionAndStops(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())

	n.set(func() { n.rejectKey = true })
	clk.advance(renewAfter)
	s.Maintain(context.Background())

	if err := call(s); err != nil {
		t.Fatalf("old session stopped serving: %v", err)
	}
	if got := gauge(t, s, "truenas_exporter_dial_ok"); got != 0 {
		t.Fatalf("dial_ok = %v, want 0", got)
	}
	n.expireSessions()
	_ = call(s)
	tick(s, clk, 40*24*time.Hour)
	assertCounts(t, n, 2, 2)
}

func TestSession_DownNASIsDialedNoMoreThanOncePerGap(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())

	n.reboot()
	if err := call(s); err == nil {
		t.Fatal("call on a dropped connection succeeded")
	}
	clk.advance(minDialGap)

	var at []time.Duration
	start := clk.now()
	seen, _, _ := n.counts()
	for range 10 * 60 {
		_ = call(s)
		clk.advance(maintainInterval)
		s.Maintain(context.Background())
		if dials, _, _ := n.counts(); dials != seen {
			seen = dials
			at = append(at, clk.now().Sub(start))
		}
	}
	if len(at) != 5 {
		t.Fatalf("%d attempts in 10h at %v, want 5", len(at), at)
	}
	for i := 1; i < len(at); i++ {
		if at[i]-at[i-1] < minDialGap {
			t.Fatalf("attempts %v apart, want at least %v", at[i]-at[i-1], minDialGap)
		}
	}

	n.set(func() { n.down = false })
	tick(s, clk, minDialGap)
	if err := call(s); err != nil {
		t.Fatalf("after the NAS returned: %v", err)
	}
}

func TestSession_LostConnectionWaitsForTheNASToSettle(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())
	clk.advance(minDialGap)

	n.reboot()
	_ = call(s)
	tick(s, clk, lostSettle-maintainInterval)
	assertCounts(t, n, 1, 1)

	n.set(func() { n.down = false })
	tick(s, clk, 2*maintainInterval)
	assertCounts(t, n, 2, 2)
	if err := call(s); err != nil {
		t.Fatal(err)
	}
}

// A call that times out leaves the socket open for writes and failed for reads,
// and the WebSocket library panics on the 1000th read of a failed socket.
func TestSession_HungNASNeverReadsTheDeadSocketAgain(t *testing.T) {
	n := newFakeNAS(t)
	s, _ := newTestSession(t, n)
	s.Maintain(context.Background())

	reg := prometheus.NewRegistry()
	reg.MustRegister(s, s.Gate(New(s, nil)))
	metrics := promhttp.HandlerFor(reg, promhttp.HandlerOpts{})

	n.set(func() { n.hang = true })
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	if err := s.Call(ctx, "pool.query", nil, nil); !errors.Is(err, truenas.ErrConnectionLost) {
		t.Fatalf("call to a hung NAS: %v", err)
	}

	for range 1500 {
		if err := call(s); !errors.Is(err, truenas.ErrConnectionLost) {
			t.Fatalf("call on a dead socket: %v", err)
		}
	}
	for range 300 {
		rec := httptest.NewRecorder()
		metrics.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("/metrics returned %d: %s", rec.Code, rec.Body)
		}
	}
}

func TestSession_NASDownAtStartRecovers(t *testing.T) {
	n := newFakeNAS(t)
	n.set(func() { n.down = true })
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())

	reg := prometheus.NewRegistry()
	reg.MustRegister(s.Gate(New(s, nil)))
	if families, err := reg.Gather(); err != nil || len(families) != 0 {
		t.Fatalf("before a login: %d families, err %v; want none", len(families), err)
	}

	n.set(func() { n.down = false })
	tick(s, clk, minDialGap-maintainInterval)
	assertCounts(t, n, 1, 0)
	tick(s, clk, maintainInterval)
	assertCounts(t, n, 2, 1)
	if families, err := reg.Gather(); err != nil || len(families) == 0 {
		t.Fatalf("after a login: %d families, err %v", len(families), err)
	}
}

func TestSession_PlannedRenewal(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())
	first := gauge(t, s, "truenas_exporter_session_start_time_seconds")

	tick(s, clk, renewAfter-maintainInterval)
	assertCounts(t, n, 1, 1)

	// An unreachable NAS at renewal time costs nothing: the old session serves.
	n.set(func() { n.down = true })
	tick(s, clk, maintainInterval)
	assertCounts(t, n, 2, 1)
	if err := call(s); err != nil {
		t.Fatalf("old session stopped serving: %v", err)
	}
	if ok, last := gauge(t, s, "truenas_exporter_dial_ok"), gauge(t, s, "truenas_exporter_last_login_success"); ok != 1 || last != 0 {
		t.Fatalf("dial_ok, last_login_success = %v, %v; want 1, 0", ok, last)
	}

	n.set(func() { n.down = false })
	tick(s, clk, minDialGap)
	assertCounts(t, n, 3, 2)
	if got := gauge(t, s, "truenas_exporter_session_start_time_seconds"); got <= first {
		t.Fatalf("session start %v did not move from %v", got, first)
	}
	if open := n.openSettled(1); open != 1 {
		t.Fatalf("%d connections open, want the old one closed", open)
	}
}

func TestSession_ConcurrentScrapesAndRenewal(t *testing.T) {
	n := newFakeNAS(t)
	s, clk := newTestSession(t, n)
	s.Maintain(context.Background())

	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			for range 25 {
				if err := call(s); err != nil {
					t.Error(err)
					return
				}
			}
		})
	}
	clk.advance(renewAfter)
	for range 4 {
		wg.Go(func() { s.Maintain(context.Background()) })
	}
	wg.Wait()
	assertCounts(t, n, 2, 2)
}

func TestSession_KeepsAnIdleConnectionOpen(t *testing.T) {
	const idleLimit = 500 * time.Millisecond
	tests := []struct {
		name     string
		every    time.Duration
		wantLost bool
	}{
		{"pings inside the idle limit", idleLimit / 10, false},
		{"no ping before the idle limit", time.Hour, true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			n := newFakeNAS(t)
			n.set(func() { n.idleLimit = idleLimit })
			s := NewSession(n.dial, nil)
			s.keepAliveEvery = tt.every
			s.Maintain(context.Background())

			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan struct{})
			go func() { defer close(done); s.Run(ctx) }()
			t.Cleanup(func() { cancel(); <-done; _ = s.Close() })

			time.Sleep(3 * idleLimit)
			err := call(s)
			if lost := errors.Is(err, truenas.ErrConnectionLost); lost != tt.wantLost {
				t.Fatalf("call after %v idle: err = %v, want lost = %v", 3*idleLimit, err, tt.wantLost)
			}
			assertCounts(t, n, 1, 1)
		})
	}
}

func TestSession_KeepAliveFitsTheNASIdleLimit(t *testing.T) {
	const nasIdleLimit = 60 * time.Second
	s := NewSession(nil, nil)
	if s.keepAliveEvery+dialTimeout >= nasIdleLimit {
		t.Fatalf("a ping delayed by a dial comes after %v, past the NAS limit of %v",
			s.keepAliveEvery+dialTimeout, nasIdleLimit)
	}
}

func TestSession_LaterCallsReportWhyTheConnectionWasLost(t *testing.T) {
	n := newFakeNAS(t)
	s, _ := newTestSession(t, n)
	s.Maintain(context.Background())
	n.reboot()

	first := s.Call(context.Background(), "core.ping", nil, nil)
	if !errors.Is(first, truenas.ErrConnectionLost) {
		t.Fatalf("ping on a dropped connection: %v", first)
	}
	if err := call(s); err == nil || !strings.Contains(err.Error(), first.Error()) {
		t.Fatalf("later call = %v, want it to carry the cause %q", err, first)
	}
}
