// Package monitoring reads live state from Prometheus, Alertmanager, Loki and
// Tempo over their HTTP APIs.
//
// This is the read path AGENTS.md's binary contract needed and did not have:
// cluster status only asserted that the alertmanager-config Secret exists,
// which says nothing about whether an alert fires, where it routes, or
// whether the metric a rule references is ever scraped at all. Nothing here
// mutates — every request is a GET against a read endpoint.
package monitoring

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

const maxErrorBody = 400

// maxResponseBody bounds what one response may hold in memory. A caller can now
// supply its own query, so the size is no longer ours to predict. A larger
// response is an error, never a truncated result. A var so a test can lower it.
var maxResponseBody int64 = 64 << 20

// httpClient does one GET against base+path and decodes the JSON body into
// out. Shared by every client here, which otherwise speak unrelated response
// envelopes.
type httpClient struct {
	base string
	http *http.Client
}

func newHTTPClient(base string) *httpClient {
	return &httpClient{
		base: strings.TrimRight(base, "/"),
		http: &http.Client{Timeout: 30 * time.Second},
	}
}

func (c *httpClient) get(ctx context.Context, path string, out any) error {
	return c.getWithHeaders(ctx, path, nil, out)
}

func (c *httpClient) getWithHeaders(ctx context.Context, path string, h http.Header, out any) error {
	body, err := c.fetch(ctx, path, h)
	if err != nil {
		return err
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(body, out); err != nil {
		return fmt.Errorf("decode response from %s%s: %w", c.base, path, err)
	}
	return nil
}

func (c *httpClient) fetch(ctx context.Context, path string, h http.Header) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.base+path, nil)
	if err != nil {
		return nil, fmt.Errorf("build request: %w", err)
	}
	for k, v := range h {
		req.Header[k] = v
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("reach %s: %w", c.base, err)
	}
	defer func() { _ = resp.Body.Close() }()

	body, readErr := io.ReadAll(io.LimitReader(resp.Body, maxResponseBody+1))
	if resp.StatusCode >= 300 {
		return nil, &statusError{Base: c.base, Code: resp.StatusCode, Body: trimBody(body)}
	}
	if readErr != nil {
		return nil, fmt.Errorf("read response from %s%s: %w", c.base, path, readErr)
	}
	if int64(len(body)) > maxResponseBody {
		return nil, fmt.Errorf("response from %s is larger than %d bytes; narrow the query", c.base, maxResponseBody)
	}
	return body, nil
}

// statusError is a non-2xx answer, typed so a caller can tell "not found" from
// a failure.
type statusError struct {
	Base string
	Code int
	Body string
}

func (e *statusError) Error() string {
	return fmt.Sprintf("unexpected response from %s: HTTP %d: %s", e.Base, e.Code, e.Body)
}

func trimBody(b []byte) string {
	s := strings.TrimSpace(string(b))
	if s == "" {
		return "(empty response)"
	}
	if len(s) > maxErrorBody {
		return s[:maxErrorBody] + fmt.Sprintf("... (truncated, %d bytes total)", len(s))
	}
	return s
}
