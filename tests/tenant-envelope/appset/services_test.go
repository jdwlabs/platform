// Package appset evaluates the Go templates of each tenant's services
// ApplicationSet with the options Argo CD gives them. Helm renders the set but
// never runs those templates.
package appset

import (
	"bytes"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"text/template"

	"sigs.k8s.io/yaml"
)

const root = "../../.."

type appSet struct {
	Kind     string `json:"kind"`
	Metadata struct {
		Name string `json:"name"`
	} `json:"metadata"`
	Spec struct {
		GoTemplateOptions []string `json:"goTemplateOptions"`
		Generators        []struct {
			List struct {
				Elements []map[string]any `json:"elements"`
			} `json:"list"`
		} `json:"generators"`
		Template      map[string]any `json:"template"`
		TemplatePatch string         `json:"templatePatch"`
	} `json:"spec"`
}

func servicesSet(t *testing.T, values string) appSet {
	t.Helper()
	out, err := exec.Command("helm", "template", "t", filepath.Join(root, "helm-charts/tenant-envelope"), "-f", values).Output()
	if err != nil {
		t.Fatalf("helm template %s: %v", values, err)
	}
	for _, doc := range strings.Split(string(out), "\n---") {
		var set appSet
		// Other kinds do not fit the struct, so only the match has to decode.
		err := yaml.Unmarshal([]byte(doc), &set)
		if set.Kind == "ApplicationSet" && strings.HasSuffix(set.Metadata.Name, "-services") {
			if err != nil {
				t.Fatalf("%s: %v", values, err)
			}
			return set
		}
	}
	t.Fatalf("%s: no services ApplicationSet", values)
	return appSet{}
}

// The Sprig functions the set's templates call, with Sprig's behaviour. Defined
// here because the library brings in a large dependency tree. A template that
// calls another function fails to parse until it is added.
var funcs = template.FuncMap{
	"get": func(d map[string]any, key string) any {
		if v, ok := d[key]; ok {
			return v
		}
		return ""
	},
	"toString": func(v any) string { return fmt.Sprint(v) },
}

func execute(options []string, text string, params map[string]any) (string, error) {
	parsed, err := template.New("").Funcs(funcs).Option(options...).Parse(text)
	if err != nil {
		return "", err
	}
	var out bytes.Buffer
	err = parsed.Execute(&out, params)
	return out.String(), err
}

func walk(node any, visit func(string) error) error {
	switch v := node.(type) {
	case string:
		return visit(v)
	case []any:
		for _, child := range v {
			if err := walk(child, visit); err != nil {
				return err
			}
		}
	case map[string]any:
		for _, child := range v {
			if err := walk(child, visit); err != nil {
				return err
			}
		}
	}
	return nil
}

// render returns the entry's sources, after every template in the set has run.
func render(set appSet, entry map[string]any) ([]map[string]any, error) {
	err := walk(set.Spec.Template, func(text string) error {
		out, err := execute(set.Spec.GoTemplateOptions, text, entry)
		if err == nil && strings.Contains(out, "<no value>") {
			err = &noValue{text}
		}
		return err
	})
	if err != nil {
		return nil, err
	}
	out, err := execute(set.Spec.GoTemplateOptions, set.Spec.TemplatePatch, entry)
	if err != nil {
		return nil, err
	}
	if strings.Contains(out, "<no value>") {
		return nil, &noValue{"templatePatch"}
	}
	var patch struct {
		Spec struct {
			Sources []map[string]any `json:"sources"`
		} `json:"spec"`
	}
	err = yaml.Unmarshal([]byte(out), &patch)
	return patch.Spec.Sources, err
}

type noValue struct{ template string }

func (e *noValue) Error() string { return "<no value> rendered by " + e.template }

func TestEveryTenantEntryRenders(t *testing.T) {
	files, err := filepath.Glob(filepath.Join(root, "tenants/*/tenant.yaml"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no tenant files: %v", err)
	}
	for _, file := range files {
		raw, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		var tenant struct {
			Services []map[string]any `json:"services"`
		}
		if err := yaml.Unmarshal(raw, &tenant); err != nil {
			t.Fatalf("%s: %v", file, err)
		}
		if len(tenant.Services) == 0 {
			continue
		}
		set := servicesSet(t, file)
		entries := set.Spec.Generators[0].List.Elements
		if len(entries) != len(tenant.Services) {
			t.Fatalf("%s: %d entries generated, %d declared", file, len(entries), len(tenant.Services))
		}
		for _, entry := range entries {
			if sources, err := render(set, entry); err != nil || len(sources) == 0 {
				t.Errorf("%s: %v: %d sources, %v", file, entry["name"], len(sources), err)
			}
		}
	}
}

var (
	common = map[string]any{"name": "x", "namespace": "x", "syncWave": 0}
	chart  = with(common, map[string]any{"postInstall": false, "repo": "https://example.invalid", "revision": "1", "chart": "c"})
	// A chart held in git names a path instead of a chart.
	gitChart = with(common, map[string]any{"postInstall": false, "repo": "https://example.invalid", "revision": "1", "chartPath": "p"})
	raw      = with(common, map[string]any{"rawManifests": true})
)

func with(base, extra map[string]any) map[string]any {
	out := maps.Clone(base)
	maps.Copy(out, extra)
	return out
}

func fixtureSet(t *testing.T) appSet {
	t.Helper()
	values := filepath.Join(t.TempDir(), "values.yaml")
	if err := os.WriteFile(values, []byte("name: fixture\nservices:\n  - {name: x, namespace: x}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return servicesSet(t, values)
}

func TestOptionalFieldsMayBeAbsent(t *testing.T) {
	set := fixtureSet(t)
	for label, c := range map[string]struct {
		entry   map[string]any
		sources int
	}{
		"registry chart without rawManifests or chartPath": {chart, 2},
		"git chart without chart or rawManifests":          {gitChart, 2},
		"raw manifests without repo, chart or postInstall": {raw, 1},
		"registry chart with postInstall":                  {with(chart, map[string]any{"postInstall": true}), 3},
	} {
		if sources, err := render(set, c.entry); err != nil || len(sources) != c.sources {
			t.Errorf("%s: %d sources, want %d, error %v", label, len(sources), c.sources, err)
		}
	}
}

func TestMissingRequiredFieldFails(t *testing.T) {
	set := fixtureSet(t)
	for label, c := range map[string]struct {
		entry    map[string]any
		required []string
	}{
		"registry chart": {chart, []string{"name", "namespace", "syncWave", "postInstall", "repo", "revision", "chart"}},
		"git chart":      {gitChart, []string{"name", "namespace", "syncWave", "postInstall", "repo", "revision"}},
		"raw manifests":  {raw, []string{"name", "namespace", "syncWave"}},
	} {
		for _, field := range c.required {
			entry := maps.Clone(c.entry)
			delete(entry, field)
			want := `map has no entry for key "` + field + `"`
			if _, err := render(set, entry); err == nil || !strings.Contains(err.Error(), want) {
				t.Errorf("%s without %s: want %s, got %v", label, field, want, err)
			}
		}
	}
}
