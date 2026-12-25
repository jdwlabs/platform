package adminswitch

import (
	"context"
	"log/slog"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
)

const (
	// PollInterval spends half of the unauthenticated hourly allowance on the
	// run list, leaving the rest for checking new runs.
	PollInterval = 2 * time.Minute
	// TickInterval is how often expiry is enforced, which needs no GitHub.
	TickInterval = 15 * time.Second

	tickTimeout = 60 * time.Second
)

// Controller keeps the temporary routes matching the approved requests.
type Controller struct {
	GitHub *GitHub
	Rules  *Rules
	Routes Routes
	Now    func() time.Time
	Log    *slog.Logger

	nextPoll time.Time
	lastTick atomic.Int64

	lastSuccess prometheus.Gauge
	started     prometheus.Gauge
	expiry      *prometheus.GaugeVec
	errors      *prometheus.CounterVec
}

// Register creates the controller's metrics.
func (c *Controller) Register(reg prometheus.Registerer) {
	c.lastSuccess = prometheus.NewGauge(prometheus.GaugeOpts{
		Name: "admin_switch_github_last_success_timestamp_seconds",
		Help: "Time of the last complete read of the approved runs; 0 until the first.",
	})
	c.started = prometheus.NewGauge(prometheus.GaugeOpts{
		Name: "admin_switch_start_timestamp_seconds",
		Help: "Time this process started.",
	})
	c.expiry = prometheus.NewGaugeVec(prometheus.GaugeOpts{
		Name: "admin_switch_open_page_expiry_timestamp_seconds",
		Help: "Expiry of each temporary route that exists.",
	}, []string{"page", "host"})
	c.errors = prometheus.NewCounterVec(prometheus.CounterOpts{
		Name: "admin_switch_errors_total",
		Help: "Failures by the system that returned them.",
	}, []string{"source"})
	reg.MustRegister(c.lastSuccess, c.started, c.expiry, c.errors)
	c.errors.WithLabelValues("github")
	c.errors.WithLabelValues("kubernetes")
	c.started.Set(float64(c.Now().Unix()))
}

// Healthy reports whether the loop is still turning.
func (c *Controller) Healthy() bool {
	return c.Now().Sub(time.Unix(c.lastTick.Load(), 0)) < 3*time.Minute
}

// Run ticks until the context ends.
func (c *Controller) Run(ctx context.Context) {
	ticker := time.NewTicker(TickInterval)
	defer ticker.Stop()
	for {
		c.Tick(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// Tick closes whatever has run out and, when a poll is due, reconciles with the
// approved runs. Nothing is ever opened without a successful read in the same
// tick.
func (c *Controller) Tick(ctx context.Context) {
	ctx, cancel := context.WithTimeout(ctx, tickTimeout)
	defer cancel()
	now := c.Now()
	c.lastTick.Store(now.Unix())

	c.expire(ctx, now)
	if !now.Before(c.nextPoll) {
		c.nextPoll = now.Add(PollInterval)
		c.reconcile(ctx)
	}
	c.observe(ctx)
}

func (c *Controller) kubeError(msg string, err error, args ...any) {
	c.errors.WithLabelValues("kubernetes").Inc()
	c.Log.Error(msg, append(args, "error", err.Error())...)
}

func (c *Controller) remove(ctx context.Context, route unstructured.Unstructured, why string) bool {
	if err := c.Routes.delete(ctx, route.GetName(), route.GetUID()); err != nil {
		c.kubeError("could not close page", err, "page", route.GetName())
		return false
	}
	c.Log.Info("closed page", "page", route.GetName(), "reason", why)
	return true
}

func (c *Controller) expire(ctx context.Context, now time.Time) {
	routes, err := c.Routes.list(ctx)
	if err != nil {
		c.kubeError("could not list routes", err)
		return
	}
	for _, route := range routes {
		if g, ok := stamp(route); !ok || !live(g, now) {
			c.remove(ctx, route, "expired or unrecognised")
		}
	}
}

func (c *Controller) reconcile(ctx context.Context) {
	runs, err := c.GitHub.ListRuns(ctx)
	if err != nil {
		c.errors.WithLabelValues("github").Inc()
		c.Log.Warn("could not read runs; nothing new will open", "error", err.Error())
		return
	}
	decision, errs := c.Rules.Decide(ctx, c.GitHub, runs, c.Now())
	for _, err := range errs {
		c.errors.WithLabelValues("github").Inc()
		c.Log.Warn("could not check a run", "error", err.Error())
	}
	for _, id := range decision.Early {
		c.Log.Warn("refusing a run approved in the future; check the cluster clock", "run", id)
	}
	if len(errs) == 0 {
		c.lastSuccess.Set(float64(c.Now().Unix()))
	}

	routes, err := c.Routes.list(ctx)
	if err != nil {
		c.kubeError("could not list routes", err)
		return
	}
	present := map[string]bool{}
	for _, route := range routes {
		name := route.GetName()
		have, ok := stamp(route)
		want, wanted := decision.Open[name]
		keep := false
		switch {
		// A route left by an earlier pod is replaced, so that the running one
		// owns it.
		case !ok || !c.Routes.owns(route):
		case wanted && have.RunID == want.RunID:
			keep = equality.Semantic.DeepEqual(route.Object["spec"], c.Routes.build(want).Object["spec"]) &&
				have.ExpiresAt.Equal(want.ExpiresAt.Truncate(time.Second))
		case !wanted:
			keep = decision.Unknown[have.RunID]
		}
		// A changed route is replaced, not edited, so that its creation time
		// always belongs to the request it serves.
		if keep || !c.remove(ctx, route, "not wanted or replaced") {
			present[name] = true
		}
	}
	for name, grant := range decision.Open {
		if present[name] {
			continue
		}
		if err := c.Routes.create(ctx, grant); err != nil {
			c.kubeError("could not open page", err, "page", name)
			continue
		}
		c.Log.Info("opened page", "page", name, "host", Pages[name].Host, "run", grant.RunID, "expires", grant.ExpiresAt.UTC().Format(time.RFC3339))
	}
}

func (c *Controller) observe(ctx context.Context) {
	routes, err := c.Routes.list(ctx)
	if err != nil {
		c.kubeError("could not list routes", err)
		return
	}
	c.expiry.Reset()
	for _, route := range routes {
		if g, ok := stamp(route); ok {
			c.expiry.WithLabelValues(g.Page, Pages[g.Page].Host).Set(float64(g.ExpiresAt.Unix()))
		}
	}
}
