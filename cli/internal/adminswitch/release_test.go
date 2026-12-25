package adminswitch

import (
	"os"
	"os/exec"
	"strings"
	"testing"

	"sigs.k8s.io/yaml"
)

// Runs the workflow's own guard against a throwaway repository: a tag can be
// put on any commit, and only one on main may be published.
func TestReleaseRefusesACommitThatIsNotOnMain(t *testing.T) {
	data, err := os.ReadFile("../../../.github/workflows/release-admin-page-switch.yml")
	if err != nil {
		t.Fatal(err)
	}
	var wf struct {
		Jobs map[string]struct {
			Steps []struct {
				Uses string         `json:"uses"`
				Run  string         `json:"run"`
				With map[string]any `json:"with"`
			} `json:"steps"`
		} `json:"jobs"`
	}
	if err := yaml.Unmarshal(data, &wf); err != nil {
		t.Fatal(err)
	}
	steps := wf.Jobs["build-and-push"].Steps
	for _, step := range steps {
		if strings.Contains(step.Run, "${{") {
			t.Errorf("expression pasted into a shell script, pass it through env:\n%s", step.Run)
		}
	}
	// Second step: after the checkout, before anything is built or signed in to.
	if len(steps) < 2 || !strings.Contains(steps[1].Run, "merge-base --is-ancestor") {
		t.Fatal("no guard straight after the checkout")
	}
	if depth, ok := steps[0].With["fetch-depth"]; !ok || depth != float64(0) {
		t.Fatalf("the guard needs full history, fetch-depth = %v", depth)
	}

	dir := t.TempDir()
	git := func(in string, args ...string) string {
		t.Helper()
		cmd := exec.Command("git", append([]string{"-c", "user.name=t", "-c", "user.email=t@t",
			"-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null"}, args...)...)
		cmd.Dir = in
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git(dir, "init", "-q", "-b", "main", "origin")
	origin := dir + "/origin"
	git(origin, "commit", "-q", "--allow-empty", "-m", "merged")
	merged := git(origin, "rev-parse", "HEAD")
	git(origin, "commit", "-q", "--allow-empty", "-m", "later")
	git(origin, "checkout", "-q", "-b", "side")
	git(origin, "commit", "-q", "--allow-empty", "-m", "unreviewed")
	unreviewed := git(origin, "rev-parse", "HEAD")
	// Git prefers a tag to a branch of the same name, and anyone who can push
	// can create one.
	git(origin, "tag", "main", unreviewed)
	git(dir, "clone", "-q", "origin", "work")

	for sha, allowed := range map[string]bool{merged: true, unreviewed: false} {
		cmd := exec.Command("bash", "-eo", "pipefail", "-c", steps[1].Run)
		cmd.Dir = dir + "/work"
		cmd.Env = append(os.Environ(), "GITHUB_SHA="+sha)
		out, err := cmd.CombinedOutput()
		if (err == nil) != allowed {
			t.Errorf("commit allowed = %v, want %v:\n%s", err == nil, allowed, out)
		}
	}
}
