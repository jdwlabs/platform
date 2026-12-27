// Command truenas-prometheus-exporter polls TrueNAS's JSON-RPC middleware
// for pool state, dataset capacity, disk temperature and active alerts
// (including SMART), and serves them on /metrics for Prometheus.
//
// It is deliberately not a platformctl subcommand: it is a long-running
// service, not an operator-invoked CLI action, and shipping it as a second
// small binary out of the same Go module keeps it on the already-audited
// truenas.Caller transport (cli/internal/truenas/transport.go) without
// dragging platformctl's Cobra command tree, Vault client or Kubernetes
// client-go dependency into a container that only ever talks to one NAS.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/jdwlabs/platform/internal/truenas"
	"github.com/jdwlabs/platform/internal/truenasexporter"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

const (
	addrEnv       = "TRUENAS_PROMETHEUS_ADDR"
	apiKeyEnv     = "TRUENAS_PROMETHEUS_API_KEY"
	listenEnv     = "TRUENAS_PROMETHEUS_EXPORTER_LISTEN"
	caFileEnv     = "TRUENAS_PROMETHEUS_CA_FILE"
	skipVerifyEnv = "TRUENAS_PROMETHEUS_INSECURE_SKIP_TLS_VERIFY"
	defaultListen = ":9124"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))

	addr := os.Getenv(addrEnv)
	apiKey := os.Getenv(apiKeyEnv)
	if addr == "" || apiKey == "" {
		logger.Error("missing configuration",
			"problem", "both "+addrEnv+" and "+apiKeyEnv+" must be set",
		)
		os.Exit(1)
	}
	listen := os.Getenv(listenEnv)
	if listen == "" {
		listen = defaultListen
	}
	tlsOpts := truenas.TLSOptions{
		CAFile:     os.Getenv(caFileEnv),
		SkipVerify: os.Getenv(skipVerifyEnv) == "true",
	}

	// A login attempt is a mutation (docs/adr/0025): four rejected ones in a
	// short window invalidated the truenas-csi key and took every class of
	// provisioning down. So a failed login never exits the process for
	// Kubernetes to retry; Session alone decides when another one is made, and
	// after a rejection none is. The probes only open the metrics port, so a
	// slow or unreachable NAS does not restart the pod, which would be an
	// attempt of its own.
	session := truenasexporter.NewSession(
		func(ctx context.Context) (truenas.Caller, error) {
			return truenas.Dial(ctx, addr, apiKey, tlsOpts)
		},
		func(reason string, err error) {
			switch {
			case err == nil:
				logger.Info("logged in to TrueNAS", "reason", reason)
			case errors.Is(err, truenas.ErrAPIKeyRejected):
				logger.Error("TrueNAS rejected the API key",
					"reason", reason,
					"error", err.Error(),
					"remedy", "fix the credential and redeploy — this process will not retry",
				)
			default:
				logger.Error("failed to connect to TrueNAS",
					"reason", reason,
					"error", err.Error(),
					"remedy", "check connectivity/TLS — this process retries, hours apart",
				)
			}
		},
	)
	session.Maintain(context.Background())

	collector := truenasexporter.New(session, func(name, msg string) {
		logger.Warn("sub-collector failed", "collector", name, "error", msg)
	})
	prometheus.MustRegister(session, session.Gate(collector))

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	go session.Run(ctx)
	defer func() { _ = session.Close() }()

	serve(ctx, logger, listen)
}

func serve(ctx context.Context, logger *slog.Logger, listen string) {
	mux := http.NewServeMux()
	mux.Handle("/metrics", promhttp.Handler())

	srv := &http.Server{
		Addr:              listen,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}

	go func() {
		logger.Info("serving metrics", "addr", listen)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Error("metrics server exited", "error", err.Error())
			os.Exit(1)
		}
	}()

	<-ctx.Done()

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = srv.Shutdown(shutdownCtx)
}
