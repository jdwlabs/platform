package adminswitch

import (
	"os"
	"slices"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"

	"sigs.k8s.io/yaml"
)

// The workflow's run name and choices are what the controller parses, and
// nothing else links the two files.
func TestWorkflowAgreesWithTheController(t *testing.T) {
	data, err := os.ReadFile("../../../.github/workflows/admin-page-access.yml")
	if err != nil {
		t.Fatal(err)
	}
	var wf struct {
		RunName     string         `json:"run-name"`
		Permissions map[string]any `json:"permissions"`
		Jobs        map[string]struct {
			Environment string `json:"environment"`
		} `json:"jobs"`
		// The YAML 1.1 reader turns the key "on" into true.
		On struct {
			Dispatch struct {
				Inputs map[string]struct {
					Options []string `json:"options"`
				} `json:"inputs"`
			} `json:"workflow_dispatch"`
		} `json:"true"`
	}
	if err := yaml.Unmarshal(data, &wf); err != nil {
		t.Fatal(err)
	}

	pages := []string{}
	for key := range Pages {
		pages = append(pages, key)
	}
	sort.Strings(pages)
	offered := slices.Sorted(slices.Values(wf.On.Dispatch.Inputs["page"].Options))
	if !slices.Equal(offered, pages) {
		t.Errorf("workflow offers %v, controller knows %v", offered, pages)
	}

	for _, page := range offered {
		for _, m := range wf.On.Dispatch.Inputs["minutes"].Options {
			title := "admin-page open " + page + " " + m + "m"
			req, ok := ParseRequest(title)
			minutes, _ := strconv.Atoi(m)
			if !ok || req.Page != page || req.Duration != time.Duration(minutes)*time.Minute {
				t.Errorf("%q parses as %+v, %v", title, req, ok)
			}
		}
	}
	for _, want := range []string{"'admin-page close-all'", "format('admin-page open {0} {1}m', inputs.page, inputs.minutes)"} {
		if !strings.Contains(wf.RunName, want) {
			t.Errorf("run-name %q lacks %q", wf.RunName, want)
		}
	}
	if wf.Permissions == nil || len(wf.Permissions) != 0 {
		t.Errorf("permissions = %v, want {}", wf.Permissions)
	}
	if len(wf.Jobs) != 1 {
		t.Errorf("%d jobs; the controller accepts exactly one", len(wf.Jobs))
	}
	for name, job := range wf.Jobs {
		if job.Environment != "admin-page-access" {
			t.Errorf("job %s environment = %q", name, job.Environment)
		}
	}
}
