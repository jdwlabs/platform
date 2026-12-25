// Package adminswitch opens an admin page on the public gateway for a bounded
// time, on the strength of an approved workflow run, and closes it again.
// Every doubt resolves towards closed.
package adminswitch

import (
	"regexp"
	"strconv"
	"time"
)

// MaxWindow is the longest any page may stay open, whatever a run asks for.
const MaxWindow = 120 * time.Minute

// Page is one admin page that may be opened.
type Page struct {
	Key        string
	Host       string
	Namespace  string
	Service    string
	Port       int64
	AuthFilter string
}

// Pages is the whole set that can be opened. A page is reachable only if it is
// also covered by a ReferenceGrant and the admission policy in Git, so adding
// an entry here alone opens nothing. The raw database login is deliberately
// absent.
var Pages = map[string]Page{
	"grafana": {Key: "grafana", Host: "grafana.jdwlabs.com", Namespace: "monitoring", Service: "platform-grafana", Port: 80},
	// Proves the switch while Grafana's permanent route still owns the real name.
	"grafana-trial": {Key: "grafana-trial", Host: "grafana-trial.jdwlabs.com", Namespace: "monitoring", Service: "platform-grafana", Port: 80},
	"argocd":        {Key: "argocd", Host: "argocd.jdwlabs.com", Namespace: "argocd", Service: "argocd-server", Port: 80},
	"vault":         {Key: "vault", Host: "vault.jdwlabs.com", Namespace: "vault", Service: "platform-vault-ui", Port: 8200},
	// Longhorn has no login of its own, so its route is never built without
	// the basic-auth filter.
	"longhorn": {Key: "longhorn", Host: "longhorn.jdwlabs.com", Namespace: "longhorn-system", Service: "longhorn-frontend", Port: 80, AuthFilter: "longhorn-auth"},
	"headlamp": {Key: "headlamp", Host: "dashboard.jdwlabs.com", Namespace: "headlamp", Service: "platform-headlamp", Port: 80},
}

// Request is what a run's name asks for.
type Request struct {
	CloseAll bool
	Page     string
	Duration time.Duration
}

var requestPattern = regexp.MustCompile(`\Aadmin-page (?:(close-all)|open ([a-z-]+) (30|60|120)m)\z`)

// ParseRequest reads a run name. Anything that is not exactly one of the forms
// the workflow writes is refused.
func ParseRequest(title string) (Request, bool) {
	m := requestPattern.FindStringSubmatch(title)
	if m == nil {
		return Request{}, false
	}
	if m[1] != "" {
		return Request{CloseAll: true}, true
	}
	if _, known := Pages[m[2]]; !known {
		return Request{}, false
	}
	minutes, err := strconv.Atoi(m[3])
	if err != nil {
		return Request{}, false
	}
	return Request{Page: m[2], Duration: min(time.Duration(minutes)*time.Minute, MaxWindow)}, true
}
