package adminswitch

import (
	"maps"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

const manifests = "../../../tenants/platform/services/admin-page-switch/postInstall/"

// Vault is only for the private network. The controller still knows the page,
// so the manifests are what keep it from being opened.
var withheld = []string{"vault"}

func deployedPages() map[string]Page {
	pages := maps.Clone(Pages)
	for _, key := range withheld {
		delete(pages, key)
	}
	return pages
}

// The page table is repeated in the admission policy and the grants, which is
// what makes them a limit on the controller. These keep the copies agreeing.
func TestAdmissionPolicyMatchesThePages(t *testing.T) {
	data, err := os.ReadFile(manifests + "admission-policy.yaml")
	if err != nil {
		t.Fatal(err)
	}
	entry := regexp.MustCompile(`'([a-z-]+)': \{'host': '([^']*)', 'namespace': '([^']*)', 'service': '([^']*)', 'port': '(\d+)', 'filter': '([^']*)'\}`)
	got := map[string]Page{}
	for _, m := range entry.FindAllStringSubmatch(string(data), -1) {
		port, _ := strconv.ParseInt(m[5], 10, 64)
		got[m[1]] = Page{Key: m[1], Host: m[2], Namespace: m[3], Service: m[4], Port: port, AuthFilter: m[6]}
	}
	pages := deployedPages()
	if len(got) != len(pages) {
		t.Fatalf("policy lists %d pages, want %d", len(got), len(pages))
	}
	for key, page := range pages {
		if got[key] != page {
			t.Errorf("%s: policy %+v, controller %+v", key, got[key], page)
		}
	}
}

func TestReferenceGrantsCoverExactlyThePages(t *testing.T) {
	data, err := os.ReadFile(manifests + "referencegrants.yaml")
	if err != nil {
		t.Fatal(err)
	}
	granted := []string{}
	for _, doc := range strings.Split(string(data), "\n---\n") {
		ns := regexp.MustCompile(`(?m)^  namespace: (\S+)$`).FindStringSubmatch(doc)
		svc := regexp.MustCompile(`(?m)^      kind: Service\n      name: (\S+)$`).FindStringSubmatch(doc)
		if ns == nil || svc == nil {
			t.Fatalf("a grant without a namespace or a named Service:\n%s", doc)
		}
		granted = append(granted, ns[1]+"/"+svc[1])
	}
	wanted := []string{}
	for _, p := range deployedPages() {
		wanted = append(wanted, p.Namespace+"/"+p.Service)
	}
	slices.Sort(granted)
	slices.Sort(wanted)
	if wanted = slices.Compact(wanted); !slices.Equal(granted, wanted) {
		t.Errorf("grants %v, pages %v", granted, wanted)
	}
}
