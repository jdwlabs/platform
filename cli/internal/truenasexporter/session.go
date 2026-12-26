package truenasexporter

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/jdwlabs/platform/internal/truenas"
	"github.com/prometheus/client_golang/prometheus"
)

const (
	// TrueNAS stops honouring a session 30 days after its login, so renewing
	// at 14 leaves over two weeks of retries while the old session still works.
	renewAfter = 14 * 24 * time.Hour
	// Every dial can spend an authentication attempt, and repeated failures
	// are what invalidate a key (docs/adr/0025).
	minDialGap = 2 * time.Hour
	// A rebooting NAS drops the socket well before its middleware can judge a
	// key again, and an error answered to a login is treated as a rejection.
	lostSettle = 5 * time.Minute

	maintainInterval = time.Minute
	// The NAS closes a WebSocket that has carried nothing for 60 seconds, and
	// scrapes are minutes apart. Three pings fit in that window, so one delayed
	// ping does not cost the session.
	keepAliveInterval = 20 * time.Second
	dialTimeout       = 20 * time.Second
)

var errNoSession = errors.New("no TrueNAS session")

// DialFunc opens a connection and logs in to it, once.
type DialFunc func(context.Context) (truenas.Caller, error)

// Session is a truenas.Caller that keeps one logged-in connection alive across
// the middleware's session lifetime, lost sockets and an unreachable NAS. Once
// the API key is rejected it never dials again.
//
// It is also a prometheus.Collector for its own login state.
type Session struct {
	dial    DialFunc
	onLogin func(reason string, err error)
	now     func() time.Time

	keepAliveEvery time.Duration

	// mu is held for the whole of each call, so a connection is never swapped
	// out or closed under a call in flight. It is not held while dialing.
	mu          sync.Mutex
	conn        truenas.Caller
	closed      bool
	rejected    bool
	expired     bool
	lastOK      bool
	startedAt   time.Time
	lastAttempt time.Time
	lostAt      time.Time
	lostErr     error // what ended the connection; set with lostAt
}

// NewSession builds a Session with no connection yet; the first Maintain call
// dials. onLogin, if not nil, is told the outcome of every attempt.
func NewSession(dial DialFunc, onLogin func(reason string, err error)) *Session {
	if onLogin == nil {
		onLogin = func(string, error) {}
	}
	return &Session{dial: dial, onLogin: onLogin, now: time.Now, keepAliveEvery: keepAliveInterval}
}

// Call sends one request on the current connection. It never dials.
func (s *Session) Call(ctx context.Context, method string, params []any, out any) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.conn == nil {
		return fmt.Errorf("%s: %w", method, errNoSession)
	}
	// The WebSocket library panics after repeated reads of a failed socket, and
	// a crash restarts the process, which dials with no gap and forgets a
	// rejection.
	if !s.lostAt.IsZero() {
		return fmt.Errorf("%s: %w", method, s.lostErr)
	}
	err := s.conn.Call(ctx, method, params, out)
	switch {
	case errors.Is(err, truenas.ErrNotAuthenticated):
		s.expired = true
	case errors.Is(err, truenas.ErrConnectionLost):
		s.lostAt = s.now()
		s.lostErr = err
	}
	return err
}

// Close closes the connection and stops any further dialing.
func (s *Session) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.closed = true
	if s.conn == nil {
		return nil
	}
	err := s.conn.Close()
	s.conn = nil
	return err
}

// Run calls Maintain, and keeps the connection from going idle, until ctx is
// done.
func (s *Session) Run(ctx context.Context) {
	ticker := time.NewTicker(maintainInterval)
	defer ticker.Stop()
	keepAlive := time.NewTicker(s.keepAliveEvery)
	defer keepAlive.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			s.Maintain(ctx)
		case <-keepAlive.C:
			// Call records a lost connection and its cause itself, and every
			// scrape until the next login reports both.
			_ = s.Call(ctx, "core.ping", nil, nil)
		}
	}
}

// Maintain makes at most one login attempt, and only if one is due. The old
// connection keeps serving until the new one is logged in.
func (s *Session) Maintain(ctx context.Context) {
	reason := s.claimDial()
	if reason == "" {
		return
	}

	dialCtx, cancel := context.WithTimeout(ctx, dialTimeout)
	defer cancel()
	conn, err := s.dial(dialCtx)

	s.mu.Lock()
	s.lastOK = err == nil
	switch {
	case errors.Is(err, truenas.ErrAPIKeyRejected):
		s.rejected = true
	case err != nil:
	case s.closed:
		_ = conn.Close()
	default:
		if s.conn != nil {
			// The replacement is already logged in; a failure to close the
			// socket it replaces changes nothing.
			_ = s.conn.Close()
		}
		s.conn = conn
		s.startedAt = s.now()
		s.expired = false
		s.lostAt = time.Time{}
		s.lostErr = nil
	}
	s.mu.Unlock()

	s.onLogin(reason, err)
}

// claimDial returns why a dial is due, or "" if none is. A non-empty answer
// records the attempt, so minDialGap also keeps a second caller from dialing
// while this one is still in flight.
func (s *Session) claimDial() string {
	s.mu.Lock()
	defer s.mu.Unlock()

	now := s.now()
	if s.closed || s.rejected {
		return ""
	}
	if !s.lastAttempt.IsZero() && now.Sub(s.lastAttempt) < minDialGap {
		return ""
	}

	var reason string
	switch {
	case s.conn == nil:
		reason = "no session"
	case s.expired:
		reason = "session expired"
	case !s.lostAt.IsZero():
		if now.Sub(s.lostAt) >= lostSettle {
			reason = "connection lost"
		}
	case now.Sub(s.startedAt) >= renewAfter:
		reason = "planned renewal"
	}
	if reason != "" {
		s.lastAttempt = now
	}
	return reason
}

// Gate holds c back until a login has succeeded, so that a NAS never reached
// reads as a failed login rather than as every sub-collector failing.
func (s *Session) Gate(c prometheus.Collector) prometheus.Collector {
	return gated{Collector: c, session: s}
}

type gated struct {
	prometheus.Collector
	session *Session
}

func (g gated) Collect(ch chan<- prometheus.Metric) {
	g.session.mu.Lock()
	ready := g.session.conn != nil
	g.session.mu.Unlock()
	if ready {
		g.Collector.Collect(ch)
	}
}

var (
	dialOKDesc = prometheus.NewDesc(
		"truenas_exporter_dial_ok",
		"1 if a login to the TrueNAS middleware has succeeded and the API key has "+
			"not been rejected since; 0 otherwise. A rejected key is never retried.",
		nil, nil,
	)
	lastLoginDesc = prometheus.NewDesc(
		"truenas_exporter_last_login_success",
		"1 if the most recent login attempt succeeded, 0 if it failed.",
		nil, nil,
	)
	sessionStartDesc = prometheus.NewDesc(
		"truenas_exporter_session_start_time_seconds",
		"Unix time of the login behind the current session. Absent until one succeeds.",
		nil, nil,
	)
)

// Describe implements prometheus.Collector.
func (s *Session) Describe(ch chan<- *prometheus.Desc) {
	ch <- dialOKDesc
	ch <- lastLoginDesc
	ch <- sessionStartDesc
}

// Collect implements prometheus.Collector.
func (s *Session) Collect(ch chan<- prometheus.Metric) {
	s.mu.Lock()
	defer s.mu.Unlock()
	ch <- prometheus.MustNewConstMetric(dialOKDesc, prometheus.GaugeValue,
		boolFloat(!s.startedAt.IsZero() && !s.rejected))
	ch <- prometheus.MustNewConstMetric(lastLoginDesc, prometheus.GaugeValue, boolFloat(s.lastOK))
	if !s.startedAt.IsZero() {
		ch <- prometheus.MustNewConstMetric(sessionStartDesc, prometheus.GaugeValue,
			float64(s.startedAt.Unix()))
	}
}
