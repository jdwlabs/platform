package cli

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	"github.com/jdwlabs/platform/internal/bootstrap"
	"github.com/jdwlabs/platform/internal/bootstrap/heal"
	"github.com/jdwlabs/platform/internal/cluster"
	"github.com/jdwlabs/platform/internal/helm"
	"github.com/jdwlabs/platform/internal/k8s"
	"github.com/jdwlabs/platform/internal/tenants"
)

func newBootstrapCmd(g *Globals) *cobra.Command {
	cmd := &cobra.Command{
		Use:   "bootstrap",
		Short: "Cluster bootstrap operations",
		RunE: func(cmd *cobra.Command, args []string) error {
			return runCascade(cmd.Context(), g, cmd.OutOrStdout(), 0)
		},
	}
	cmd.AddCommand(newBootstrapVerifyCmd(g))
	cmd.AddCommand(newBootstrapHealCmd(g))
	cmd.AddCommand(newBootstrapPhaseCmd(g))
	cmd.AddCommand(newBootstrapSeedCmd(g))
	return cmd
}

func newBootstrapPhaseCmd(g *Globals) *cobra.Command {
	return &cobra.Command{
		Use:   "phase <number>",
		Short: "Run a single bootstrap phase by number",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			num, err := strconv.Atoi(args[0])
			if err != nil || num < 1 {
				return fmt.Errorf("phase must be a positive number")
			}
			return runCascade(cmd.Context(), g, cmd.OutOrStdout(), num)
		},
	}
}

// runCascade builds the phase list and runs the cascade. If phaseNum > 0, only
// that phase is run; if 0, all phases run in order.
func runCascade(ctx context.Context, g *Globals, w io.Writer, phaseNum int) error {
	kc := testKubeClient
	dc := testDynamicClient
	if kc == nil {
		var err error
		kc, err = k8s.NewClient()
		if err != nil {
			return fmt.Errorf("kube client: %w", err)
		}
	}
	if dc == nil {
		var err error
		dc, err = k8s.NewDynamic()
		if err != nil {
			return fmt.Errorf("dynamic client: %w", err)
		}
	}

	vaultAddr := os.Getenv("PLATFORMCTL_VAULT_ADDR")
	if vaultAddr == "" {
		vaultAddr = "http://vault.vault.svc:8200" // auto port-forward when in-cluster DNS
	}
	restCfg, err := k8s.NewRestConfig()
	if err != nil {
		return fmt.Errorf("rest config: %w", err)
	}
	resolver := bootstrap.NewVaultAddrResolver(vaultAddr, restCfg, kc)
	defer resolver.Stop()

	tenantNames, err := collectTenantNames("tenants")
	if err != nil {
		return fmt.Errorf("collect tenants: %w", err)
	}

	em := NewEmitter(w, g.JSON)
	if g.Session != nil {
		em.SetSession(g.Session)
	}

	vaultInit := bootstrap.NewVaultInitPhase(kc, dc, resolver, ".secrets")
	vaultInit.SetOnEvent(func(status, msg string) {
		em.Emit(Event{Phase: "bootstrap", Name: "vault-init", Status: status, Message: msg})
	})

	rootApply := bootstrap.NewRootApplyPhase(kc, dc, g.Branch, "bootstrap/root-app.yaml")
	rootApply.SetOnEvent(func(status, msg string) {
		em.Emit(Event{Phase: "bootstrap", Name: "root-apply", Status: status, Message: msg})
	})

	converge := bootstrap.NewConvergePhase(kc, dc)
	converge.SetOnEvent(func(status, msg string) {
		em.Emit(Event{Phase: "bootstrap", Name: "converge", Status: status, Message: msg})
	})

	vaultSeed := bootstrap.NewVaultSeedPhase(resolver, g.NonInteractive, "kv", tenantNames, nil)
	vaultSeed.SetOnEvent(func(status, msg string) {
		em.Emit(Event{Phase: "bootstrap", Name: "vault-seed", Status: status, Message: msg})
	})

	valuesPath := "tenants/platform/services/argo-cd/values.yaml"
	allPhases := []bootstrap.Phase{
		bootstrap.NewArgocdInstallPhase(kc, helm.ExecRunner{}, valuesPath),
		rootApply,
		vaultInit,
		vaultSeed,
		bootstrap.NewBackupsInitPhase(resolver, g.NonInteractive, "kv"),
		converge,
	}

	if phaseNum > len(allPhases) {
		return fmt.Errorf("phase must be 1..%d", len(allPhases))
	}

	phases := allPhases
	if phaseNum > 0 {
		phases = []bootstrap.Phase{allPhases[phaseNum-1]}
	}

	// Pre-flight: ensure Longhorn SA+RBAC exist before ArgoCD fires the PreSync hook.
	// Idempotent — safe on every run. Only runs for full bootstrap (not single-phase).
	if phaseNum == 0 {
		em.Emit(Event{Phase: "bootstrap", Name: "longhorn-preflight", Status: "progressing", Message: "ensuring longhorn-service-account exists"})
		if err := heal.LonghornFreshInstall(ctx, kc, dc); err != nil {
			em.Emit(Event{Phase: "bootstrap", Name: "longhorn-preflight", Status: "progressing", Message: fmt.Sprintf("warn: %v (continuing)", err)})
		} else {
			em.Emit(Event{Phase: "bootstrap", Name: "longhorn-preflight", Status: "ok", Message: "longhorn SA+RBAC ready"})
		}
	}

	opts := bootstrap.CascadeOptions{
		OnEvent: func(phase, name, status, message string) {
			em.Emit(Event{Phase: phase, Name: name, Status: status, Message: message})
			if g.Session != nil {
				switch status {
				case "ok", "failed", "broken":
					g.Session.RecordPhase(name, status, message)
				}
			}
		},
	}

	if err := bootstrap.RunCascade(ctx, phases, opts); err != nil {
		return err
	}

	// Final health snapshot — only for full bootstrap runs.
	// Phase 6 (converge) already waited for the cluster to be healthy;
	// this prints the full layer view so the operator can confirm state.
	if phaseNum == 0 {
		checks := cluster.AllChecks(kc, dc)
		layers := cluster.RunChecks(ctx, checks)
		if g.JSON {
			_ = cluster.PrintJSON(w, layers)
		} else {
			fmt.Fprintln(w)
			cluster.PrintResults(w, layers, g.NoColor)
			fmt.Fprintln(w)
		}
	}
	return nil
}

func collectTenantNames(root string) ([]string, error) {
	matches, err := filepath.Glob(filepath.Join(root, "*", "tenant.yaml"))
	if err != nil {
		return nil, fmt.Errorf("glob tenant files: %w", err)
	}
	var names []string
	for _, m := range matches {
		t, err := tenants.LoadFile(m)
		if err != nil {
			return nil, err
		}
		if t.Name == "platform" {
			continue
		}
		names = append(names, t.Name)
	}
	return names, nil
}

type verifyGate struct {
	phase int
	name  string
	run   func(ctx context.Context) error
}

func newBootstrapVerifyCmd(g *Globals) *cobra.Command {
	return &cobra.Command{
		Use:   "verify",
		Short: "Run verification gates against the cluster",
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			em := NewEmitter(os.Stdout, g.JSON)
			if g.Session != nil {
				em.SetSession(g.Session)
			}

			kc := testKubeClient
			dc := testDynamicClient
			if kc == nil {
				var err error
				kc, err = k8s.NewClient()
				if err != nil {
					return fmt.Errorf("build kube client: %w", err)
				}
			}
			if dc == nil {
				var err error
				dc, err = k8s.NewDynamic()
				if err != nil {
					return fmt.Errorf("build dynamic client: %w", err)
				}
			}

			gates := []verifyGate{
				{1, "argocd-ready", func(ctx context.Context) error {
					return bootstrap.VerifyArgocdReady(ctx, kc)
				}},
				{2, "root-applied", func(ctx context.Context) error {
					return bootstrap.VerifyRootApplied(ctx, kc, dc)
				}},
				{3, "vault-initialized", func(ctx context.Context) error {
					return bootstrap.VerifyVaultInitialized(ctx, kc, dc)
				}},
				{4, "external-secrets-synced", func(ctx context.Context) error {
					return bootstrap.VerifyExternalSecretsSynced(ctx, kc, dc)
				}},
				{5, "backups-configured", func(ctx context.Context) error {
					return bootstrap.VerifyBackupsConfigured(ctx, kc)
				}},
				{6, "all-healthy", func(ctx context.Context) error {
					return bootstrap.VerifyAllHealthy(ctx, kc, dc)
				}},
			}

			var firstErr error
			for _, gate := range gates {
				phase := fmt.Sprintf("phase-%d", gate.phase)
				if err := gate.run(ctx); err != nil {
					em.Emit(Event{Phase: phase, Name: gate.name, Status: "fail", Message: err.Error()})
					if firstErr == nil {
						firstErr = err
					}
				} else {
					em.Emit(Event{Phase: phase, Name: gate.name, Status: "ok", Message: "verified"})
				}
			}
			return firstErr
		},
	}
}

func newBootstrapHealCmd(g *Globals) *cobra.Command {
	var (
		stuckFinalizer       bool
		stuckKind            string
		stuckNamespace       string
		stuckName            string
		defaultProject       bool
		projectPath          string
		certApprover         bool
		tlsReissue           bool
		tlsNamespace         string
		orphanNamespaces     bool
		tenantsDir           string
		longhornFreshInstall bool
		stuckSync            bool
		stuckSyncApp         string
		all                  bool
	)

	cmd := &cobra.Command{
		Use:   "heal",
		Short: "Recovery primitives",
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			em := NewEmitter(os.Stdout, g.JSON)
			if g.Session != nil {
				em.SetSession(g.Session)
			}

			kc := testKubeClient
			dc := testDynamicClient
			if kc == nil {
				var err error
				kc, err = k8s.NewClient()
				if err != nil {
					return fmt.Errorf("build kube client: %w", err)
				}
			}
			if dc == nil {
				var err error
				dc, err = k8s.NewDynamic()
				if err != nil {
					return fmt.Errorf("build dynamic client: %w", err)
				}
			}

			runDefaultProject := defaultProject || all
			runCertApprover := certApprover || all
			runTLSReissue := tlsReissue || all
			runOrphanNamespaces := orphanNamespaces || all
			runLonghornFreshInstall := longhornFreshInstall || all

			if stuckFinalizer {
				opts := heal.StuckOptions{Namespace: stuckNamespace, Kind: stuckKind, Name: stuckName}
				if err := heal.StripStuck(ctx, dc, opts); err != nil {
					em.Emit(Event{Phase: "heal", Name: "stuck-finalizer", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "stuck-finalizer", Status: "ok",
					Message: fmt.Sprintf("stripped finalizers from %s/%s (%s)", stuckNamespace, stuckName, stuckKind)})
			}

			if runDefaultProject {
				if err := heal.ApplyDefaultProject(ctx, dc, projectPath); err != nil {
					em.Emit(Event{Phase: "heal", Name: "default-project", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "default-project", Status: "ok",
					Message: fmt.Sprintf("applied appproject/default from %s", projectPath)})
			}

			if runCertApprover {
				if err := heal.RefreshCertApprover(ctx, dc); err != nil {
					em.Emit(Event{Phase: "heal", Name: "cert-approver", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "cert-approver", Status: "ok",
					Message: "triggered hard refresh on application/platform-kubelet-serving-cert-approver"})
			}

			if runTLSReissue {
				deleted, err := heal.ReissueTLS(ctx, kc, tlsNamespace)
				if err != nil {
					em.Emit(Event{Phase: "heal", Name: "tls-reissue", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "tls-reissue", Status: "ok",
					Message: fmt.Sprintf("deleted %d cert-manager secrets in %s", len(deleted), tlsNamespace)})
			}

			if runOrphanNamespaces {
				allowed, err := buildAllowedNamespaces(tenantsDir)
				if err != nil {
					em.Emit(Event{Phase: "heal", Name: "orphan-namespaces", Status: "fail", Message: err.Error()})
					return err
				}
				deleted, err := heal.DeleteOrphanNamespaces(ctx, kc, allowed)
				if err != nil {
					em.Emit(Event{Phase: "heal", Name: "orphan-namespaces", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "orphan-namespaces", Status: "ok",
					Message: fmt.Sprintf("deleted %d orphan namespaces", len(deleted))})
			}

			if runLonghornFreshInstall {
				if err := heal.LonghornFreshInstall(ctx, kc, dc); err != nil {
					em.Emit(Event{Phase: "heal", Name: "longhorn-fresh-install", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "longhorn-fresh-install", Status: "ok",
					Message: "created longhorn-service-account + pre-upgrade CRB; triggered ArgoCD refresh"})
			}

			if stuckSync {
				if stuckSyncApp == "" {
					return fmt.Errorf("--stuck-sync requires --sync-app <name>")
				}
				if err := heal.TerminateStuckSync(ctx, dc, stuckSyncApp); err != nil {
					em.Emit(Event{Phase: "heal", Name: "stuck-sync", Status: "fail", Message: err.Error()})
					return err
				}
				em.Emit(Event{Phase: "heal", Name: "stuck-sync", Status: "ok",
					Message: fmt.Sprintf("terminated stuck sync operation on application/%s", stuckSyncApp)})
			}

			return nil
		},
	}

	cmd.Flags().BoolVar(&stuckFinalizer, "stuck-finalizer", false, "strip finalizers from a stuck ArgoCD resource")
	cmd.Flags().StringVar(&stuckKind, "kind", "applicationset", "resource kind (applicationset|application|appproject)")
	cmd.Flags().StringVar(&stuckNamespace, "namespace", "argocd", "namespace of the stuck resource")
	cmd.Flags().StringVar(&stuckName, "name", "", "name of the stuck resource")
	cmd.Flags().BoolVar(&defaultProject, "default-project", false, "create-or-update the ArgoCD default AppProject")
	cmd.Flags().StringVar(&projectPath, "project-path", "bootstrap/argocd/projects/default.yaml", "path to the AppProject manifest")
	cmd.Flags().BoolVar(&certApprover, "cert-approver", false, "trigger hard refresh on application/kubelet-serving-cert-approver")
	cmd.Flags().BoolVar(&tlsReissue, "tls-reissue", false, "delete cert-manager TLS secrets to trigger reissuance")
	cmd.Flags().StringVar(&tlsNamespace, "tls-namespace", "cert-manager", "namespace to scan for cert-manager TLS secrets")
	cmd.Flags().BoolVar(&orphanNamespaces, "orphan-namespaces", false, "delete tenant-labeled namespaces not found in any tenant.yaml")
	cmd.Flags().StringVar(&tenantsDir, "tenants-dir", "tenants", "directory containing per-tenant subdirectories")
	cmd.Flags().BoolVar(&longhornFreshInstall, "longhorn-fresh-install", false, "create longhorn SA + RBAC so the pre-upgrade hook can run on a fresh cluster")
	cmd.Flags().BoolVar(&stuckSync, "stuck-sync", false, "terminate a stuck ArgoCD sync operation (e.g. Helm hook Job deleted before ArgoCD observed completion)")
	cmd.Flags().StringVar(&stuckSyncApp, "sync-app", "", "ArgoCD application name for --stuck-sync")
	cmd.Flags().BoolVar(&all, "all", false, "run all heal operations (except --stuck-finalizer/--stuck-sync which require a target)")
	return cmd
}

func newBootstrapSeedCmd(g *Globals) *cobra.Command {
	var (
		fields              []string
		fromFile            string
		keepTrailingNewline bool
	)
	cmd := &cobra.Command{
		Use:   "seed [spec-key...]",
		Short: "Seed Vault kv paths, bypassing phase detection",
		Long: `Seed one or more Vault kv paths directly. Useful for seeding optional paths
that were skipped during bootstrap, or re-seeding after field name corrections.
Values merge over any existing fields at the path, so a partial re-seed never
wipes fields owned by other services. With no arguments, all specs are seeded.
Spec keys match tenant names and static paths: porkbun, grafana, longhorn,
alertmanager, usersrole, argocd-dex, grafana-gitsync, truenas-csi, litellm,
holmes, rclone-gdrive, rclone-offsite, <tenant>-github-app, <tenant>-ai-keys,
<tenant>-discord-bot-token.

--field seeds individual properties of one spec, so a single new field can be
written without re-supplying — or being prompted for — the credentials already
at that path. It requires exactly one spec argument, and a field named
explicitly is written even where the spec marks it optional.

--from-file reads one field's value from a file, or from stdin when given "-",
so a seed runs with no terminal attached. It needs exactly one spec argument,
and exactly one field — named with --field, or inferred when the spec has only
one. It takes precedence over that field's PLATFORMCTL_* env var, since it names
the source explicitly. There is deliberately no --value flag: argv is readable by
every process on the host and is kept by the shell history, so a credential
passed that way outlives the rotation meant to retire it.

The bytes are stored exactly as given, except for one trailing line terminator,
which is dropped unless --keep-trailing-newline is passed. Quotes and leading,
interior or trailing whitespace are never stripped, because they can be part of
a secret; wrap nothing in quotes that the shell will not remove.

An unknown spec key or field name is an error, not a narrower seed: selecting a
spec this binary does not know would otherwise write nothing and still report
success, which is how a binary older than the spec it was asked to seed skips
the field silently.`,
		Example: `  platformctl bootstrap seed holmes --field webhook_token
  platformctl bootstrap seed truenas-csi --from-file ./api-key
  platformctl bootstrap seed holmes --field github_token --from-file -
  platformctl bootstrap seed grafana-gitsync
  platformctl bootstrap seed`,
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := cmd.Context()
			em := NewEmitter(os.Stdout, g.JSON)
			if g.Session != nil {
				em.SetSession(g.Session)
			}

			// Selection is validated before any Vault connection, so a typo costs
			// one error instead of a port-forward and a partial write.
			tenantNamesForValidation, err := collectTenantNames("tenants")
			if err != nil {
				return fmt.Errorf("collect tenants: %w", err)
			}
			fail := func(err error) error {
				em.Emit(Event{Phase: "seed", Name: "vault-seed", Status: "failed", Message: err.Error()})
				return reportSeedError(cmd, err)
			}
			if err := bootstrap.ValidateSeedSelection(tenantNamesForValidation, args, fields); err != nil {
				return fail(err)
			}
			valueSource, err := bootstrap.NewSeedValueSource(fromFile, keepTrailingNewline, tenantNamesForValidation, args, fields)
			if err != nil {
				return fail(err)
			}
			if valueSource != nil {
				fields = []string{valueSource.Field}
			}
			if err := bootstrap.PreflightSeedInput(tenantNamesForValidation, args, fields, valueSource, g.NonInteractive); err != nil {
				return fail(err)
			}

			vaultAddr := os.Getenv("PLATFORMCTL_VAULT_ADDR")
			if vaultAddr == "" {
				vaultAddr = "http://vault.vault.svc:8200"
			}
			kc := testKubeClient
			if kc == nil {
				var err error
				kc, err = k8s.NewClient()
				if err != nil {
					return fmt.Errorf("kube client: %w", err)
				}
			}
			restCfg, err := k8s.NewRestConfig()
			if err != nil {
				return fmt.Errorf("rest config: %w", err)
			}
			resolver := bootstrap.NewVaultAddrResolver(vaultAddr, restCfg, kc)
			defer resolver.Stop()

			tenantNames, err := collectTenantNames("tenants")
			if err != nil {
				return fmt.Errorf("collect tenants: %w", err)
			}

			phase := bootstrap.NewVaultSeedPhase(resolver, g.NonInteractive, "kv", tenantNames, args)
			phase.SelectFields(fields)
			phase.SetValueSource(valueSource)
			phase.SetOnEvent(func(status, msg string) {
				em.Emit(Event{Phase: "seed", Name: "vault-seed", Status: status, Message: msg})
			})
			em.Emit(Event{Phase: "seed", Name: "vault-seed", Status: "progressing", Message: "seeding vault kv paths"})
			if err := phase.Apply(ctx); err != nil {
				return fail(err)
			}
			em.Emit(Event{Phase: "seed", Name: "vault-seed", Status: "ok", Message: seedSummary(args, fields)})
			return nil
		},
	}
	cmd.Flags().StringArrayVar(&fields, "field", nil,
		"seed only this field of the single named spec, repeatable")
	cmd.Flags().StringVar(&fromFile, "from-file", "",
		`read the field value from this file, or from stdin when "-"; requires one spec and one field`)
	cmd.Flags().BoolVar(&keepTrailingNewline, "keep-trailing-newline", false,
		"store the value's trailing newline instead of dropping it")
	return cmd
}

// reportSeedError prints a refusal's own fix as the help line. The generic
// "run --help" fallback would point away from the flag the refusal just named.
func reportSeedError(cmd *cobra.Command, err error) error {
	var input *bootstrap.SeedInputError
	if !errors.As(err, &input) || len(input.Help()) == 0 {
		return err
	}
	return reportCLIError(cmd.OutOrStdout(), err, input.Help()...)
}

func seedSummary(specs, fields []string) string {
	switch {
	case len(fields) > 0:
		return fmt.Sprintf("seeded %d field(s) of %s: %s", len(fields), specs[0], strings.Join(fields, " "))
	case len(specs) > 0:
		return fmt.Sprintf("seeded %d spec(s): %s", len(specs), strings.Join(specs, " "))
	default:
		return "seeded every spec"
	}
}

// buildAllowedNamespaces reads all tenant.yaml files under dir and returns
// every declared namespace name as an allowed set.
func buildAllowedNamespaces(dir string) (map[string]bool, error) {
	matches, err := filepath.Glob(filepath.Join(dir, "*", "tenant.yaml"))
	if err != nil {
		return nil, fmt.Errorf("glob tenants: %w", err)
	}
	allowed := make(map[string]bool)
	for _, m := range matches {
		t, err := tenants.LoadFile(m)
		if err != nil {
			return nil, fmt.Errorf("load %s: %w", m, err)
		}
		for _, ns := range t.Namespaces {
			allowed[ns.Name] = true
		}
	}
	return allowed, nil
}
