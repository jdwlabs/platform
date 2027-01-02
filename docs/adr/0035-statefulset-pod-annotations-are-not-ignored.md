# ADR: Argo CD compares StatefulSet pod-template annotations

Status: accepted. Supersedes the statement in ADR 0011 that StatefulSets
"already ignore the whole pod annotation map".

## Problem

Both tenant ApplicationSets ignored `.spec.template.metadata.annotations` on
StatefulSets. With `RespectIgnoreDifferences=true`, Argo CD writes the live
value of an ignored path back on every apply. A config change therefore reached
the ConfigMap, the `checksum/config` annotation never moved, the pod never
restarted, and the app read Synced and Healthy.

## Decision

Remove the entry and add no replacement. No StatefulSet that Argo CD manages
carries an annotation that needs an ignore:

- `kubectl.kubernetes.io/restartedAt`, written by `kubectl rollout restart`,
  and `reloader.stakater.com/last-reloaded-from` are absent from the rendered
  manifest and owned by another field manager, so Server-Side Apply leaves them
  in place (verified for Deployments in ADR 0016).
- The `operator.prometheus.io/*` annotations are on StatefulSets that the
  prometheus-operator creates, which Argo CD does not apply.

An annotation that a controller overwrites on a key git also renders is the
case that needs an ignore. Add it by exact key, never the whole map;
`tools/tests/test_appset_annotation_ignores.py` enforces this.

## Consequences

A checksum or any other rendered annotation change now rolls the StatefulSet,
unless its `updateStrategy` is `OnDelete` (ADR 0007). The first sync after this
change restarts every StatefulSet whose live checksum is stale.
