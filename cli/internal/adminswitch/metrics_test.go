package adminswitch

import (
	"os"
	"slices"
	"testing"

	"sigs.k8s.io/yaml"
)

// Each opening is announced separately only if the export carries the run ID.
// kube-state-metrics resolves a label path from the object's root only at
// resource level; under a gauge it starts at the gauge's own path, and the
// label is silently dropped.
func TestRunIDIsExportedOnEveryRouteMetric(t *testing.T) {
	data, err := os.ReadFile("../../../tenants/platform/services/kube-prometheus-stack/values.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var values struct {
		KSM struct {
			State struct {
				Config struct {
					Spec struct {
						Resources []struct {
							LabelsFromPath map[string][]string `json:"labelsFromPath"`
						} `json:"resources"`
					} `json:"spec"`
				} `json:"config"`
			} `json:"customResourceState"`
		} `json:"kube-state-metrics"`
	}
	if err := yaml.Unmarshal(data, &values); err != nil {
		t.Fatal(err)
	}
	resources := values.KSM.State.Config.Spec.Resources
	want := []string{"metadata", "annotations", AnnotationRunID}
	if len(resources) != 1 || !slices.Equal(resources[0].LabelsFromPath["run_id"], want) {
		t.Fatalf("resource-level run_id path wanted %v, got %+v", want, resources)
	}
}
