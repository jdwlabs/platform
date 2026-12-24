package bootstrap

import (
	"context"
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/jdwlabs/platform/internal/prompt"
	"github.com/jdwlabs/platform/internal/vault"
)

// client returns a lazily-built vault client, auto-forwarded and auto-tokened
// by the resolver on first use.
func (p *VaultSeedPhase) client(ctx context.Context) (*vault.Client, error) {
	if p.c == nil {
		var err error
		p.c, err = p.resolver.NewClient(ctx, "")
		if err != nil {
			return nil, err
		}
	}
	return p.c, nil
}

type seedField struct {
	Name     string
	EnvVar   string
	Secret   bool
	Optional bool // skip silently when env var not set
}

type seedSpec struct {
	Path   string
	Fields []seedField
}

// staticSeedSpecs holds platform-wide kv paths. Field names must match the
// `property:` keys in each service's ExternalSecret. Tenant-scoped paths are
// added by NewVaultSeedPhase based on the discovered tenant list.
var staticSeedSpecs = map[string]seedSpec{
	"porkbun": {Path: "porkbun", Fields: []seedField{
		{"api-key", "PLATFORMCTL_PORKBUN_API_KEY", true, false},
		{"secret-key", "PLATFORMCTL_PORKBUN_SECRET_KEY", true, false},
	}},
	"grafana": {Path: "grafana", Fields: []seedField{
		{"admin-user", "PLATFORMCTL_GRAFANA_ADMIN_USER", false, false},
		{"admin-password", "PLATFORMCTL_GRAFANA_ADMIN_PASSWORD", true, false},
	}},
	"longhorn": {Path: "longhorn", Fields: []seedField{
		{"htpasswd_string", "PLATFORMCTL_LONGHORN_HTPASSWD", true, false},
	}},
	"alertmanager": {Path: "alertmanager", Fields: []seedField{
		{"discord_webhook_url", "PLATFORMCTL_ALERTMANAGER_DISCORD_WEBHOOK", true, false},
		{"htpasswd_string", "PLATFORMCTL_ALERTMANAGER_HTPASSWD", true, false},
	}},
	"usersrole": {Path: "usersrole", Fields: []seedField{
		{"jwt_key_non", "PLATFORMCTL_USERSROLE_JWT_KEY_NON", true, false},
		{"jwt_key_prd", "PLATFORMCTL_USERSROLE_JWT_KEY_PRD", true, false},
	}},
	"argocd-dex": {Path: "argocd-dex", Fields: []seedField{
		{"admin-password-hash", "PLATFORMCTL_ARGOCD_DEX_ADMIN_PASSWORD_HASH", true, false},
		{"headlamp-client-secret", "PLATFORMCTL_ARGOCD_DEX_HEADLAMP_CLIENT_SECRET", true, false},
		{"github-client-id", "PLATFORMCTL_ARGOCD_DEX_GITHUB_CLIENT_ID", false, false},
		{"github-client-secret", "PLATFORMCTL_ARGOCD_DEX_GITHUB_CLIENT_SECRET", true, false},
		// Required by the dex-secrets ExternalSecret, but optional here so a
		// partial re-seed (e.g. rotating only the admin password) does not
		// demand the Google credentials; merge semantics in Apply keep the
		// existing values intact.
		{"google-client-id", "PLATFORMCTL_ARGOCD_DEX_GOOGLE_CLIENT_ID", false, true},
		{"google-client-secret", "PLATFORMCTL_ARGOCD_DEX_GOOGLE_CLIENT_SECRET", true, true},
	}},
	"grafana-gitsync": {Path: "grafana-gitsync", Fields: []seedField{
		{"app-id", "PLATFORMCTL_GRAFANA_GITSYNC_APP_ID", false, false},
		{"installation-id", "PLATFORMCTL_GRAFANA_GITSYNC_INSTALLATION_ID", false, false},
		{"private-key", "PLATFORMCTL_GRAFANA_GITSYNC_PRIVATE_KEY", true, false},
	}},
	// jdwlabs-agent-bot's GitHub App identity (docs/adr/0018), mirroring
	// grafana-gitsync's shape above: an App/installation ID pair and a
	// private key that the consumer mints its own short-lived installation
	// tokens from, rather than a single long-lived static token. This is the
	// only spec that carries the App identity into cluster Vault — the App ID
	// and a path to the same private key also live in
	// ~/.config/jdwlabs/agent-app-identity.env (setup-agentic-app-identity.sh)
	// for local `gh pr create` use, and as AGENT_APP_ID/AGENT_APP_PRIVATE_KEY
	// GitHub Actions secrets on all four repos for CI use — three separate
	// consumers of one App, none of which read this path.
	"agent-bot": {Path: "agent-bot", Fields: []seedField{
		{"app-id", "PLATFORMCTL_AGENT_BOT_APP_ID", false, false},
		{"installation-id", "PLATFORMCTL_AGENT_BOT_INSTALLATION_ID", false, false},
		{"private-key", "PLATFORMCTL_AGENT_BOT_PRIVATE_KEY", true, false},
	}},
	"truenas-csi": {Path: "truenas-csi", Fields: []seedField{
		{"api_key", "PLATFORMCTL_TRUENAS_CSI_API_KEY", true, false},
	}},
	// A separate, least-privilege key for the metrics poller: the built-in
	// "Readonly Admin" role on a dedicated local user, not the "truenas-csi"
	// key above (Full Admin, and an authentication attempt against it is a
	// mutation with a cluster-wide provisioning blast radius per
	// docs/adr/0025-truenas-metrics-what-the-graphite-push-can-and-cannot-carry.md).
	// A scraping exporter calling pool/dataset/disk read methods every scrape
	// interval must not be the thing that can take provisioning down.
	"truenas-prometheus": {Path: "truenas-prometheus", Fields: []seedField{
		{"api_key", "PLATFORMCTL_TRUENAS_PROMETHEUS_API_KEY", true, false},
	}},
	// The official truenas-csi driver's own API key — deliberately not the
	// "truenas-csi" path above, which democratic-csi's key already occupies
	// and --truenas-use-csi-api-key reads by name; one key shared across two
	// CSI control planes would double a blast radius that already takes every
	// class of provisioning down at once when invalidated (docs/adr/0029).
	// Optional so a bootstrap neither prompts for it nor overwrites it while
	// the parallel install is still a proof of concept; seed it explicitly:
	//   platformctl bootstrap seed truenas-csi-driver --from-file <path>
	"truenas-csi-driver": {Path: "truenas-csi-driver", Fields: []seedField{
		{"api_key", "PLATFORMCTL_TRUENAS_CSI_DRIVER_API_KEY", true, true},
	}},
	// Phase 5 captures this block on a fresh cluster; the spec exists so it can
	// also be re-supplied later without hand-writing KV, which is what rotating
	// the Drive OAuth credential needs. Optional, so a bootstrap that is not
	// rotating it neither prompts nor overwrites.
	"rclone-gdrive": {Path: "rclone-gdrive", Fields: []seedField{
		{"rclone_conf", "PLATFORMCTL_RCLONE_CONF", true, true},
	}},
	// LLM gateway credentials. Every field is optional so a partial re-seed
	// (e.g. adding one provider key) merges over what's already in Vault.
	"litellm": {Path: "litellm", Fields: []seedField{
		{"master_key", "PLATFORMCTL_LITELLM_MASTER_KEY", true, true},
		{"anthropic_api_key", "PLATFORMCTL_LITELLM_ANTHROPIC_API_KEY", true, true},
		{"openrouter_api_key", "PLATFORMCTL_LITELLM_OPENROUTER_API_KEY", true, true},
		{"nvidia_api_key", "PLATFORMCTL_LITELLM_NVIDIA_API_KEY", true, true},
	}},
	// Reads the organization's cost report for anthropic-spend-exporter. Kept
	// apart from litellm's anthropic_api_key, which can spend but not report.
	// Optional because the cluster runs without it: a rebuild must not stop to
	// ask for a key that only a budget dashboard needs. Seed each explicitly:
	//   platformctl bootstrap seed anthropic-spend --field admin-key --from-file <path>
	"anthropic-spend": {Path: "anthropic-spend", Fields: []seedField{
		{"admin-key", "PLATFORMCTL_ANTHROPIC_SPEND_ADMIN_KEY", true, true},
		{"billing-cycle-day", "PLATFORMCTL_ANTHROPIC_SPEND_BILLING_CYCLE_DAY", false, true},
	}},
	// Shared by the holmes and ai-sre-relay ExternalSecrets. litellm_key is
	// optional: it is normally seeded alongside the litellm service, and merge
	// semantics in Apply keep it intact when only the relay creds are seeded.
	"holmes": {Path: "holmes", Fields: []seedField{
		{"litellm_key", "PLATFORMCTL_HOLMES_LITELLM_KEY", true, true},
		{"discord_webhook_url", "PLATFORMCTL_HOLMES_DISCORD_WEBHOOK", true, false},
		{"jira_url", "PLATFORMCTL_HOLMES_JIRA_URL", false, false},
		{"jira_email", "PLATFORMCTL_HOLMES_JIRA_EMAIL", false, false},
		{"jira_api_token", "PLATFORMCTL_HOLMES_JIRA_API_TOKEN", true, false},
		{"github_token", "PLATFORMCTL_HOLMES_GITHUB_TOKEN", true, false},
		// Bearer token the Alertmanager receiver presents to the relay's
		// /webhook. Both sides read this one property, so they cannot drift
		// apart into a permanent 401.
		{"webhook_token", "PLATFORMCTL_HOLMES_WEBHOOK_TOKEN", true, false},
		// Read-only (os:reader) talosconfig file content for the talos
		// toolset. Optional: seeded separately from the relay creds, so a
		// partial re-seed must not prompt for it.
		{"talosconfig", "PLATFORMCTL_HOLMES_TALOSCONFIG", true, true},
	}},
}

// VaultSeedPhase writes kv secrets for all platform and tenant paths.
type VaultSeedPhase struct {
	resolver       *VaultAddrResolver
	c              *vault.Client // lazily built by client()
	nonInteractive bool
	mount          string
	tenants        []string
	selected       []string // if non-empty, run only these spec keys
	fields         []string // if non-empty, seed only these fields of the single selected spec
	valueSource    *SeedValueSource
	onEvent        func(status, msg string)
}

func NewVaultSeedPhase(resolver *VaultAddrResolver, nonInteractive bool, mount string, tenants, selected []string) *VaultSeedPhase {
	return &VaultSeedPhase{resolver: resolver, nonInteractive: nonInteractive, mount: mount, tenants: tenants, selected: selected}
}

func (p *VaultSeedPhase) SetOnEvent(f func(status, msg string)) { p.onEvent = f }

// SelectFields narrows the seed to individual fields of the one selected spec,
// so a single property can be written without re-supplying — or being prompted
// for — every other field at that path.
func (p *VaultSeedPhase) SelectFields(fields []string) { p.fields = fields }

// SetValueSource makes the seed read its one value from a file or stdin
// instead of a terminal, which is what lets an automated caller rotate a
// credential at all.
func (p *VaultSeedPhase) SetValueSource(src *SeedValueSource) { p.valueSource = src }

// fieldValue supplies one field's value from whichever source is in play. The
// value never reaches an event or an error message: a credential echoed once
// is a credential in a log, a scrollback and a session transcript.
func (p *VaultSeedPhase) fieldValue(f seedField, specName string) (string, error) {
	if p.valueSource != nil {
		return p.valueSource.Read()
	}
	return promptField(f, specName, p.nonInteractive)
}

// SeedSpecKeys lists every spec key this binary knows, given the tenant list.
func SeedSpecKeys(tenants []string) []string {
	specs := buildSeedSpecs(tenants)
	keys := make([]string, 0, len(specs))
	for k := range specs {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// SeedFieldNames lists the fields of one spec.
func SeedFieldNames(tenants []string, spec string) ([]string, error) {
	s, ok := buildSeedSpecs(tenants)[spec]
	if !ok {
		return nil, unknownSpecError(tenants, spec)
	}
	names := make([]string, 0, len(s.Fields))
	for _, f := range s.Fields {
		names = append(names, f.Name)
	}
	return names, nil
}

// ValidateSeedSelection rejects a spec key or field name this binary does not
// know, before any Vault connection is made.
//
// The alternative is worse than an error: an unknown key selects an empty spec,
// which writes nothing and still reports success, so a binary older than the
// seed spec it was asked to write silently skips the very field the operator
// came for.
func ValidateSeedSelection(tenants, selected, fields []string) error {
	specs := buildSeedSpecs(tenants)
	for _, key := range selected {
		if _, ok := specs[key]; !ok {
			return unknownSpecError(tenants, key)
		}
	}
	if len(fields) == 0 {
		return nil
	}
	if len(selected) != 1 {
		return fmt.Errorf("--field needs exactly one spec argument, got %d", len(selected))
	}
	known, err := SeedFieldNames(tenants, selected[0])
	if err != nil {
		return err
	}
	for _, f := range fields {
		if !contains(known, f) {
			return fmt.Errorf("spec %s has no field %s; valid: %s",
				selected[0], f, strings.Join(known, ", "))
		}
	}
	return nil
}

func unknownSpecError(tenants []string, key string) error {
	return fmt.Errorf("unknown seed spec %s; valid: %s", key, strings.Join(SeedSpecKeys(tenants), ", "))
}

func contains(haystack []string, needle string) bool {
	for _, h := range haystack {
		if h == needle {
			return true
		}
	}
	return false
}

func (p *VaultSeedPhase) warn(msg string) {
	if p.onEvent != nil {
		p.onEvent("progressing", "warn: "+msg)
	} else {
		fmt.Fprintln(os.Stderr, "warn:", msg)
	}
}

func (p *VaultSeedPhase) Name() string { return "vault-seed" }
func (p *VaultSeedPhase) Number() int  { return 4 }

func (p *VaultSeedPhase) Detect(ctx context.Context) (State, error) {
	c, err := p.client(ctx)
	if err != nil {
		return StateUnknown, err
	}
	if _, err := c.GetKV(ctx, p.mount, "porkbun"); err != nil {
		return StateNotStarted, nil
	}
	// Platform paths seeded. Warn about any tenant paths that are missing so
	// the operator knows to run `bootstrap seed <tenant>-github-app` etc.
	for _, t := range p.tenants {
		path := t + "-github-app"
		if _, err := c.GetKV(ctx, p.mount, path); err != nil {
			p.warn(fmt.Sprintf("kv/%s/%s missing — run: platformctl bootstrap seed %s", p.mount, path, path))
		}
	}
	return StateAlreadyDone, nil
}

func (p *VaultSeedPhase) Apply(ctx context.Context) error {
	c, err := p.client(ctx)
	if err != nil {
		return err
	}
	specs := p.buildSpecs()
	keys := p.keysToRun(specs)
	sort.Strings(keys)
	if err := ValidateSeedSelection(p.tenants, p.selected, p.fields); err != nil {
		return err
	}
	for _, name := range keys {
		spec := specs[name]
		fields := spec.Fields
		if len(p.fields) > 0 {
			fields = filterFields(fields, p.fields)
		}
		values := map[string]any{}
		for _, f := range fields {
			v, err := p.fieldValue(f, name)
			if err != nil {
				return fmt.Errorf("seed %s/%s: %w", spec.Path, f.Name, err)
			}
			if v == "" {
				continue
			}
			if err := validateSeedValue(name, f.Name, v); err != nil {
				return fmt.Errorf("seed %s/%s: %w", spec.Path, f.Name, err)
			}
			values[f.Name] = v
		}
		if len(values) == 0 {
			// Only reachable when every selected field is Optional and unset. It
			// is reported rather than skipped quietly, because "nothing to write"
			// and "wrote what you asked for" are indistinguishable otherwise.
			p.warn(fmt.Sprintf("kv/%s/%s: no values supplied, nothing written", p.mount, spec.Path))
			continue
		}
		// KV-v2 Put replaces the whole secret; merge over any existing fields
		// so partial re-seeds (e.g. adding relay creds to an already-seeded
		// path) don't wipe fields owned by other services.
		existing, err := c.GetKV(ctx, p.mount, spec.Path)
		if err == nil {
			for k, v := range existing {
				if _, set := values[k]; !set {
					values[k] = v
				}
			}
		}
		if err := c.PutKV(ctx, p.mount, spec.Path, values); err != nil {
			return fmt.Errorf("put kv %s: %w", spec.Path, err)
		}
		p.reportWrites(spec.Path, fields, values, existing)
	}
	return nil
}

// reportWrites names every field written and whether it replaced an existing
// value. Overwriting a live credential and creating a new one look identical in
// a bare success message, and only one of the two is safe to repeat blindly.
func (p *VaultSeedPhase) reportWrites(path string, fields []seedField, values map[string]any, existing map[string]any) {
	if p.onEvent == nil {
		return
	}
	for _, f := range fields {
		if _, written := values[f.Name]; !written {
			continue
		}
		verb := "created"
		if _, had := existing[f.Name]; had {
			verb = "updated"
		}
		p.onEvent("ok", fmt.Sprintf("kv/%s/%s %s %s", p.mount, path, f.Name, verb))
	}
}

// validateSeedValue rejects a value Vault would happily store but its consumer
// would only choke on at runtime — for a backup credential that means the next
// scheduled run, hours later, with the operator long gone.
func validateSeedValue(spec, field, value string) error {
	if spec == "rclone-gdrive" && field == "rclone_conf" {
		return validateRcloneBlock(value)
	}
	return nil
}

func filterFields(all []seedField, wanted []string) []seedField {
	out := make([]seedField, 0, len(wanted))
	for _, f := range all {
		if contains(wanted, f.Name) {
			// A field named explicitly is wanted whether or not the spec marks it
			// Optional, so the Optional skip must not swallow it.
			f.Optional = false
			out = append(out, f)
		}
	}
	return out
}

func (p *VaultSeedPhase) Verify(ctx context.Context) error {
	c, err := p.client(ctx)
	if err != nil {
		return err
	}
	if _, err := c.GetKV(ctx, p.mount, "porkbun"); err != nil {
		return fmt.Errorf("vault-seed verify: kv/%s/porkbun not seeded: %w", p.mount, err)
	}
	return nil
}

func (p *VaultSeedPhase) buildSpecs() map[string]seedSpec { return buildSeedSpecs(p.tenants) }

func buildSeedSpecs(tenants []string) map[string]seedSpec {
	out := map[string]seedSpec{}
	for k, v := range staticSeedSpecs {
		out[k] = v
	}
	for _, t := range tenants {
		u := toEnvKey(t)
		// Every tenant-scoped path is optional, because a tenant is not obliged
		// to deploy the service that consumes one: github-app belongs to an ARC
		// runner set, and the runner sets are dormant. Marking these required
		// made a full seed demand credentials for paths nothing references, so
		// the run blocked on a prompt that had no correct answer. A field named
		// explicitly via --field is still written regardless.
		out[t+"-github-app"] = seedSpec{Path: t + "-github-app", Fields: []seedField{
			{"github_app_id", "PLATFORMCTL_" + u + "_GITHUB_APP_ID", false, true},
			{"github_app_installation_id", "PLATFORMCTL_" + u + "_GITHUB_INSTALLATION_ID", false, true},
			{"github_app_private_key", "PLATFORMCTL_" + u + "_GITHUB_PRIVATE_KEY", true, true},
		}}
		out[t+"-ai-keys"] = seedSpec{Path: t + "-ai-keys", Fields: []seedField{
			{"openai_api_key", "PLATFORMCTL_" + u + "_OPENAI_API_KEY", true, true},
			{"anthropic_api_key", "PLATFORMCTL_" + u + "_ANTHROPIC_API_KEY", true, true},
			{"openrouter_api_key", "PLATFORMCTL_" + u + "_OPENROUTER_API_KEY", true, true},
			{"nvidia_api_key", "PLATFORMCTL_" + u + "_NVIDIA_API_KEY", true, true},
		}}
		out[t+"-discord-bot-token"] = seedSpec{Path: t + "-discord-bot-token", Fields: []seedField{
			{"token", "PLATFORMCTL_" + u + "_DISCORD_BOT_TOKEN", true, true},
		}}
	}
	return out
}

func (p *VaultSeedPhase) keysToRun(specs map[string]seedSpec) []string {
	if len(p.selected) > 0 {
		return p.selected
	}
	keys := make([]string, 0, len(specs))
	for k := range specs {
		keys = append(keys, k)
	}
	return keys
}

func promptField(f seedField, specName string, nonInteractive bool) (string, error) {
	if f.Optional && os.Getenv(f.EnvVar) == "" {
		return "", nil
	}
	label := fmt.Sprintf("[%s] %s", specName, f.Name)
	if f.Secret {
		return prompt.Secret(label, f.EnvVar, nonInteractive)
	}
	return prompt.String(label, f.EnvVar, nonInteractive)
}

func toEnvKey(s string) string {
	return strings.ToUpper(strings.ReplaceAll(s, "-", "_"))
}
