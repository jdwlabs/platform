package adminswitch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const (
	maxBody      = 8 << 20
	runsPageSize = 30
)

// Run is the part of a workflow run the switch reads.
type Run struct {
	ID           int64     `json:"id"`
	RunAttempt   int       `json:"run_attempt"`
	Event        string    `json:"event"`
	Status       string    `json:"status"`
	Conclusion   string    `json:"conclusion"`
	HeadBranch   string    `json:"head_branch"`
	Path         string    `json:"path"`
	DisplayTitle string    `json:"display_title"`
	CreatedAt    time.Time `json:"created_at"`
	UpdatedAt    time.Time `json:"updated_at"`
}

type review struct {
	State string `json:"state"`
	User  struct {
		Login string `json:"login"`
		ID    int64  `json:"id"`
	} `json:"user"`
	Environments []struct {
		Name string `json:"name"`
	} `json:"environments"`
}

type job struct {
	Status      string    `json:"status"`
	Conclusion  string    `json:"conclusion"`
	CompletedAt time.Time `json:"completed_at"`
}

// GitHub reads a public repository without a token. Unauthenticated callers get
// 60 requests an hour per source address, shared with everything behind it.
type GitHub struct {
	BaseURL  string
	Repo     string
	Workflow string // file name, e.g. admin-page-access.yml
	Client   *http.Client
	Now      func() time.Time

	etag         string
	cached       []Run
	blockedUntil time.Time
}

var errRateLimited = errors.New("GitHub rate limit in force")

// ListRuns returns the newest dispatched runs of the workflow on main.
func (g *GitHub) ListRuns(ctx context.Context) ([]Run, error) {
	q := url.Values{
		"branch":   {"main"},
		"event":    {"workflow_dispatch"},
		"per_page": {strconv.Itoa(runsPageSize)},
	}
	path := fmt.Sprintf("/repos/%s/actions/workflows/%s/runs?%s", g.Repo, g.Workflow, q.Encode())
	var body struct {
		WorkflowRuns *[]Run `json:"workflow_runs"`
	}
	etag, notModified, err := g.get(ctx, path, g.etag, &body)
	if err != nil {
		return nil, err
	}
	if notModified {
		return g.cached, nil
	}
	if body.WorkflowRuns == nil {
		return nil, errors.New("GitHub run list has no workflow_runs field")
	}
	g.etag, g.cached = etag, *body.WorkflowRuns
	return g.cached, nil
}

func (g *GitHub) reviews(ctx context.Context, runID int64) ([]review, error) {
	var out []review
	_, _, err := g.get(ctx, fmt.Sprintf("/repos/%s/actions/runs/%d/approvals", g.Repo, runID), "", &out)
	return out, err
}

func (g *GitHub) jobs(ctx context.Context, runID int64) ([]job, error) {
	var out struct {
		Jobs []job `json:"jobs"`
	}
	_, _, err := g.get(ctx, fmt.Sprintf("/repos/%s/actions/runs/%d/jobs", g.Repo, runID), "", &out)
	return out.Jobs, err
}

func (g *GitHub) get(ctx context.Context, path, etag string, into any) (string, bool, error) {
	if g.Now().Before(g.blockedUntil) {
		return "", false, errRateLimited
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimSuffix(g.BaseURL, "/")+path, nil)
	if err != nil {
		return "", false, err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	req.Header.Set("User-Agent", "admin-page-switch")
	if etag != "" {
		req.Header.Set("If-None-Match", etag)
	}
	resp, err := g.Client.Do(req)
	if err != nil {
		return "", false, err
	}
	defer func() { _ = resp.Body.Close() }()

	switch {
	case resp.StatusCode == http.StatusNotModified && etag != "":
		return etag, true, nil
	case resp.StatusCode != http.StatusOK:
		g.backOff(resp)
		return "", false, fmt.Errorf("GitHub GET %s: %s", path, resp.Status)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxBody))
	if err != nil {
		return "", false, err
	}
	if err := json.Unmarshal(data, into); err != nil {
		return "", false, fmt.Errorf("GitHub GET %s: %w", path, err)
	}
	return resp.Header.Get("ETag"), false, nil
}

// backOff stops asking until the window resets: further requests cannot
// succeed and can extend the block.
func (g *GitHub) backOff(resp *http.Response) {
	now := g.Now()
	if s, err := strconv.Atoi(resp.Header.Get("Retry-After")); err == nil && s > 0 {
		g.blockedUntil = now.Add(time.Duration(s) * time.Second)
	} else if resp.Header.Get("X-RateLimit-Remaining") == "0" {
		if unix, err := strconv.ParseInt(resp.Header.Get("X-RateLimit-Reset"), 10, 64); err == nil {
			g.blockedUntil = time.Unix(unix, 0)
		}
	}
	if limit := now.Add(time.Hour); g.blockedUntil.After(limit) {
		g.blockedUntil = limit
	}
}
