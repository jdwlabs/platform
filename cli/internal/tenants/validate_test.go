package tenants

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestValidate(t *testing.T) {
	tests := []struct {
		name      string
		path      string
		wantErr   bool
		errSubstr string
	}{
		{"valid", "valid-tenant.yaml", false, ""},
		{"missing name", "missing-name.yaml", true, "missing field: name"},
		{"service missing fields", "service-missing-fields.yaml", true, "missing fields"},
		{"service no chart", "service-no-chart.yaml", true, `must have either "chart" or "chartPath"`},
		{"observability valid", "observability-valid.yaml", false, ""},
		{"observability bad access", "observability-bad-access.yaml", true, `access must be "view" or "edit"`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := ValidateFile(filepath.Join("testdata", tc.path))
			if tc.wantErr && err == nil {
				t.Fatalf("want error containing %q, got nil", tc.errSubstr)
			}
			if !tc.wantErr && err != nil {
				t.Fatalf("unexpected: %v", err)
			}
			if tc.wantErr && err != nil {
				if !contains(err.Error(), tc.errSubstr) {
					t.Fatalf("err %q missing substring %q", err.Error(), tc.errSubstr)
				}
			}
		})
	}
}

func TestValidate_BrandColor(t *testing.T) {
	const want = "brandColor must be a quoted #rrggbb hex color"
	tests := []struct {
		name    string
		line    string
		wantErr bool
	}{
		{"lower case", `brandColor: "#06b6d4"`, false},
		{"upper case", `brandColor: "#06B6D4"`, false},
		{"missing", "", true},
		{"unquoted is a YAML comment", "brandColor: #06b6d4", true},
		{"no hash", `brandColor: "06b6d4"`, true},
		{"shorthand", `brandColor: "#0bd"`, true},
		{"with alpha", `brandColor: "#06b6d4ff"`, true},
		{"not hex", `brandColor: "#06b6dg"`, true},
		{"named color", `brandColor: cyan`, true},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "tenant.yaml")
			doc := "name: demo\n" + tc.line + "\nnamespaces:\n  - name: demo\nservices: []\n"
			if err := os.WriteFile(path, []byte(doc), 0o600); err != nil {
				t.Fatal(err)
			}
			err := ValidateFile(path)
			if !tc.wantErr && err != nil {
				t.Fatalf("unexpected: %v", err)
			}
			if tc.wantErr && (err == nil || !contains(err.Error(), want)) {
				t.Fatalf("want error containing %q, got %v", want, err)
			}
		})
	}
}

// Two misspellings of gitSyncFolder in one block. Each one silently drops the
// key and leaves that tenant's synced folder readable by every Grafana user,
// and reporting only the first costs an edit-and-rerun cycle to find the other.
func TestValidate_ReportsEveryUnknownKeyAtOnce(t *testing.T) {
	err := ValidateFile(filepath.Join("testdata", "observability-unknown-keys.yaml"))
	if err == nil {
		t.Fatal("want an error for two unmodelled keys, got nil")
	}
	for _, key := range []string{"observability.grafana.gitsyncFolder", "observability.grafana.gitSyncFoldr"} {
		if !contains(err.Error(), key) {
			t.Errorf("err %q does not name %s", err.Error(), key)
		}
	}
	if !contains(err.Error(), "gitSyncFolder") {
		t.Errorf("err %q must list the valid names to correct them to", err.Error())
	}
}

func TestValidateDir_AllPass(t *testing.T) {
	tmp := t.TempDir()
	raw, err := os.ReadFile(filepath.Join("testdata", "valid-tenant.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	tenantDir := filepath.Join(tmp, "demo")
	if err := os.MkdirAll(tenantDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(tenantDir, "tenant.yaml"), raw, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := ValidateDir(tmp); err != nil {
		t.Fatalf("ValidateDir: %v", err)
	}
}

func contains(haystack, needle string) bool {
	for i := 0; i+len(needle) <= len(haystack); i++ {
		if haystack[i:i+len(needle)] == needle {
			return true
		}
	}
	return false
}

// The chart reads these keys by exact name, so a spelling the decoder forgives
// here still breaks generation.
func TestValidate_ServiceKeys(t *testing.T) {
	const entry = `name: demo
brandColor: "#06b6d4"
namespaces:
  - name: demo
services:
  - name: svc
    namespace: demo
    repo: https://example.invalid
    revision: "1"
    chart: c
    postInstall: false
    syncWave: 0
`
	tests := []struct {
		name string
		doc  string
		want string
	}{
		{"every key the chart reads", entry + "    chartPath: p\n    rawManifests: false\n", ""},
		{"lower-case syncWave", strings.Replace(entry, "syncWave", "syncwave", 1), `unknown key "syncwave" (write it as "syncWave")`},
		{"lower-case postInstall", strings.Replace(entry, "postInstall", "postinstall", 1), `write it as "postInstall"`},
		{"capitalised revision", strings.Replace(entry, "revision", "Revision", 1), `write it as "revision"`},
		{"lower-case chartPath", entry + "    chartpath: p\n", `write it as "chartPath"`},
		{"lower-case rawManifests", entry + "    rawmanifests: true\n", `write it as "rawManifests"`},
		{"unknown key", entry + "    syncWaves: 1\n", `unknown key "syncWaves" (valid keys: chart, chartPath,`},
		{"two at once", entry + "    chartpath: p\n    extra: 1\n", `unknown key "extra"`},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "tenant.yaml")
			if err := os.WriteFile(path, []byte(tc.doc), 0o600); err != nil {
				t.Fatal(err)
			}
			err := ValidateFile(path)
			if tc.want == "" {
				if err != nil {
					t.Fatalf("unexpected: %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("want error containing %q, got %v", tc.want, err)
			}
		})
	}
}

func TestValidate_RepoTenants(t *testing.T) {
	if err := ValidateDir(filepath.Join("..", "..", "..", "tenants")); err != nil {
		t.Fatal(err)
	}
}
