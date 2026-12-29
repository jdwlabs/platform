# ADR: Opening an admin page on demand, through an approved workflow run

Status: accepted.

## Problem

The admin pages are to leave the public listener, but the owner sometimes
needs one from a device that is not on the private network. A route kept in Git
needs a reviewed change each time, and nothing closes it if it is forgotten. A
switch page of our own is a new public door.

## Decision

- A `workflow_dispatch` workflow, gated by an environment only the owner can
  approve, records the request in its run name. It holds no credential.
- A controller in the cluster reads those runs from the public API, without a
  token, and keeps a temporary `HTTPRoute` in the `admin-switch` namespace
  until the run's limit, at most 2 hours. Nothing inbound is added. The
  controller's pod owns each route, so none outlives a pod that is deleted and
  not replaced. A replacement opens a request again if it is still in its
  window.
- Vault is not among the pages; it is only for the private network. It has no
  grant and the admission policy does not list it.
- Closed is the default. A page opens only on a successful read and a complete
  check of the run; expiry is stored on the route and needs no GitHub.
- Three limits hold even if the controller is compromised: its RBAC covers
  routes in one namespace; a `ReferenceGrant` per allowed Service means no
  other backend resolves; and a `ValidatingAdmissionPolicy` fixes each route's
  hostname, backend, listener and auth filter, and refuses an expiry more than
  125 minutes after the route's creation.

The admission policy is needed because the grants alone do not stop a route in
that namespace from taking another hostname, or from serving Longhorn without
its password.

## Details that follow from the API

- The review history has no approval time, so the window runs from the
  completion of the gated job, which starts only after the approval and takes
  seconds. A completion more than 30 minutes after the request opens nothing, so
  a wait timer or a slow job cannot open a page days later.
- The approver is matched on login and account number, because a login can be
  taken by somebody else after a rename.
- A re-run cannot open a page: its review history cannot be separated from the
  earlier attempt's. A close-all counts on any attempt, since closing is safe.
- A close-all that looks unapproved is asked about again for a few minutes, in
  case the answer was stale.
- An approval more than 2 minutes ahead of the cluster's clock is refused until
  the clock catches up, so a slow clock cannot lengthen a window.
- Each poll is one request, 30 an hour of the 60 an unauthenticated address
  gets. Checking a new run costs two more, and each repeat check of a close-all
  up to two.

## Consequences

The switch protects against outsiders and mistakes. Anything holding the
approver's GitHub login can open a page through it. Anyone who can merge to
`main`, repository admins who can bypass its rules included, can go around it by
adding a public route or naming another approver, and so can anything holding
cluster-admin. The Discord notice shows each opening through the switch but does
not prevent it, and it does not show a way around. The approver is `jdwlabs-root`,
an account kept apart from the everyday login that agents also use. It must never
be signed in where agents run. That separation stops an agent from approving its
own request, not one that merges a change with an administrator's login.

Closing removes the route, not a connection already open. The gateway ends that
one within 5 minutes of the reload (see [OPERATIONS.md](../OPERATIONS.md)). If the
switch's node dies, its routes stay until a replacement pod
starts and closes them on time. Anyone who can delete workflow runs could remove a
close-all record, which after a controller restart would let the earlier request run to
its own limit and no further. It needs GitHub and the cluster, so it is not a
recovery path.
