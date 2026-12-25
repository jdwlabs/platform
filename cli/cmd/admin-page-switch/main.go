// Command admin-page-switch opens admin pages on the public gateway for a
// bounded time, on the strength of workflow runs the owner approved. It reads a
// public repository without a token and writes HTTPRoutes in one namespace.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/jdwlabs/platform/internal/adminswitch"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/rest"
)

const (
	environment  = "admin-page-access"
	workflowFile = "admin-page-access.yml"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	if err := run(logger); err != nil {
		logger.Error("exiting", "error", err.Error())
		os.Exit(1)
	}
}

func run(logger *slog.Logger) error {
	repo, owner, namespace := os.Getenv("GITHUB_REPO"), os.Getenv("OWNER_LOGIN"), os.Getenv("ROUTE_NAMESPACE")
	if repo == "" || owner == "" || namespace == "" {
		return errors.New("GITHUB_REPO, OWNER_LOGIN and ROUTE_NAMESPACE must all be set")
	}
	ownerID, err := strconv.ParseInt(os.Getenv("OWNER_ID"), 10, 64)
	if err != nil || ownerID <= 0 {
		return errors.New("OWNER_ID must be the numeric GitHub account ID of OWNER_LOGIN")
	}
	// Not fatal when missing: the switch must still run to close pages, and it
	// refuses to open any.
	pod := adminswitch.Pod{Name: os.Getenv("POD_NAME"), UID: types.UID(os.Getenv("POD_UID"))}
	if pod.Name == "" || pod.UID == "" {
		logger.Error("POD_NAME and POD_UID are not both set; no page will open")
	}
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return err
	}
	cfg.Timeout = 15 * time.Second
	client, err := dynamic.NewForConfig(cfg)
	if err != nil {
		return err
	}

	controller := &adminswitch.Controller{
		GitHub: &adminswitch.GitHub{
			BaseURL:  "https://api.github.com",
			Repo:     repo,
			Workflow: workflowFile,
			Client:   &http.Client{Timeout: 15 * time.Second},
			Now:      time.Now,
		},
		Rules: &adminswitch.Rules{
			Owner:       owner,
			OwnerID:     ownerID,
			Environment: environment,
			Path:        ".github/workflows/" + workflowFile,
		},
		Routes: adminswitch.Routes{Client: client, Namespace: namespace, Owner: pod},
		Now:    time.Now,
		Log:    logger,
	}
	controller.Register(prometheus.DefaultRegisterer)

	mux := http.NewServeMux()
	mux.Handle("/metrics", promhttp.Handler())
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		if !controller.Healthy() {
			http.Error(w, "reconcile loop stalled", http.StatusServiceUnavailable)
		}
	})
	srv := &http.Server{Addr: ":8080", Handler: mux, ReadHeaderTimeout: 5 * time.Second}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	go func() {
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			logger.Error("metrics server exited", "error", err.Error())
			stop()
		}
	}()
	controller.Run(ctx)

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return srv.Shutdown(shutdownCtx)
}
