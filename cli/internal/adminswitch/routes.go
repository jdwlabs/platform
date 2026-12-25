package adminswitch

import (
	"context"
	"errors"
	"strconv"
	"time"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
)

// HTTPRouteResource is the only resource the switch writes.
var HTTPRouteResource = schema.GroupVersionResource{Group: "gateway.networking.k8s.io", Version: "v1", Resource: "httproutes"}

// The expiry lives on the route so that it is enforced after a restart with
// GitHub out of reach.
const (
	annotationPrefix     = "admin-switch.jdwlabs.com/"
	AnnotationRunID      = annotationPrefix + "run-id"
	AnnotationApprovedAt = annotationPrefix + "approved-at"
	AnnotationExpiresAt  = annotationPrefix + "expires-at"
)

// Pod identifies the running switch, which owns every route it creates.
type Pod struct {
	Name string
	UID  types.UID
}

// Routes manages the temporary routes in the switch's own namespace. Nothing
// else is meant to live there, so anything unrecognised is removed.
type Routes struct {
	Client    dynamic.Interface
	Namespace string
	Owner     Pod
}

func (rt Routes) resource() dynamic.ResourceInterface {
	return rt.Client.Resource(HTTPRouteResource).Namespace(rt.Namespace)
}

func (rt Routes) list(ctx context.Context) ([]unstructured.Unstructured, error) {
	list, err := rt.resource().List(ctx, metav1.ListOptions{})
	if err != nil {
		return nil, err
	}
	return list.Items, nil
}

// owns reports whether this pod is the route's only owner.
func (rt Routes) owns(route unstructured.Unstructured) bool {
	refs := route.GetOwnerReferences()
	return len(refs) == 1 && refs[0].UID == rt.Owner.UID
}

func (rt Routes) create(ctx context.Context, g Grant) error {
	// Without an owner the route would outlive a pod that is never replaced.
	if rt.Owner.Name == "" || rt.Owner.UID == "" {
		return errors.New("pod name or UID unknown; refusing to open")
	}
	_, err := rt.resource().Create(ctx, rt.build(g), metav1.CreateOptions{})
	return err
}

func (rt Routes) delete(ctx context.Context, name string, uid types.UID) error {
	opts := metav1.DeleteOptions{}
	if uid != "" {
		opts.Preconditions = &metav1.Preconditions{UID: &uid}
	}
	err := rt.resource().Delete(ctx, name, opts)
	if apierrors.IsNotFound(err) {
		return nil
	}
	return err
}

func (rt Routes) build(g Grant) *unstructured.Unstructured {
	page := Pages[g.Page]
	rule := map[string]any{
		"matches": []any{map[string]any{
			"path": map[string]any{"type": "PathPrefix", "value": "/"},
		}},
		"backendRefs": []any{map[string]any{
			"group":     "",
			"kind":      "Service",
			"name":      page.Service,
			"namespace": page.Namespace,
			"port":      page.Port,
			"weight":    int64(1),
		}},
	}
	if page.AuthFilter != "" {
		rule["filters"] = []any{map[string]any{
			"type": "ExtensionRef",
			"extensionRef": map[string]any{
				"group": "gateway.nginx.org",
				"kind":  "AuthenticationFilter",
				"name":  page.AuthFilter,
			},
		}}
	}
	route := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "gateway.networking.k8s.io/v1",
		"kind":       "HTTPRoute",
		"metadata": map[string]any{
			"name":      page.Key,
			"namespace": rt.Namespace,
			"labels":    map[string]any{"app.kubernetes.io/managed-by": "admin-page-switch"},
			"annotations": map[string]any{
				AnnotationRunID:      strconv.FormatInt(g.RunID, 10),
				AnnotationApprovedAt: g.ApprovedAt.UTC().Format(time.RFC3339),
				AnnotationExpiresAt:  g.ExpiresAt.UTC().Format(time.RFC3339),
			},
		},
		"spec": map[string]any{
			"parentRefs": []any{map[string]any{
				"group":       "gateway.networking.k8s.io",
				"kind":        "Gateway",
				"name":        "platform-gateway",
				"namespace":   "nginx-gateway",
				"sectionName": "https",
			}},
			"hostnames": []any{page.Host},
			"rules":     []any{rule},
		},
	}}
	// Kubernetes then removes the route when this pod object goes. It does not
	// block the pod's deletion, and needs no further permission.
	if rt.Owner.Name != "" && rt.Owner.UID != "" {
		route.SetOwnerReferences([]metav1.OwnerReference{{
			APIVersion: "v1", Kind: "Pod", Name: rt.Owner.Name, UID: rt.Owner.UID,
		}})
	}
	return route
}

// stamp reads the route's own record of why and until when it is open.
func stamp(route unstructured.Unstructured) (Grant, bool) {
	a := route.GetAnnotations()
	id, err1 := strconv.ParseInt(a[AnnotationRunID], 10, 64)
	approved, err2 := time.Parse(time.RFC3339, a[AnnotationApprovedAt])
	expires, err3 := time.Parse(time.RFC3339, a[AnnotationExpiresAt])
	if _, known := Pages[route.GetName()]; !known || err1 != nil || err2 != nil || err3 != nil {
		return Grant{}, false
	}
	return Grant{Page: route.GetName(), RunID: id, ApprovedAt: approved, ExpiresAt: expires}, true
}

// live reports whether a stamped route may still exist. A stamp that claims
// more than the longest window was not written by this program.
func live(g Grant, now time.Time) bool {
	return g.ExpiresAt.After(now) &&
		g.ExpiresAt.Sub(g.ApprovedAt) <= MaxWindow &&
		!g.ExpiresAt.After(now.Add(MaxWindow))
}
