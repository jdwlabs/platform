# ADR: Enforcing `jdwillmsen-prd` — the flow inventory, and why it lands in two steps

Status: accepted, step 1 only. Extends
[chained-cilium-rollout-corrections](0017-chained-cilium-rollout-corrections.md)
and [cilium-managed-endpoint-coverage](0028-cilium-managed-endpoint-coverage.md).
The engine, the `enforce` flag and the coverage precondition all stand. This
record adds the namespace those records did not cover, and the one thing their
rollouts did not have: a way to see what enforcement would drop before it
drops it.

## Problem

`jdwillmsen-prd` is the last tenant namespace not enforcing. It runs a
Minecraft Bedrock server people play on, and its tenant file said outright
that nobody knew whether the scoped egress rule covered the server's sign-in
path.

The four namespaces enforced so far each run one or two HTTP services with a
database behind them, and three of the four attempts on them still
crashlooped a workload before a root cause was found. This namespace is a
different shape: a UDP game port reached through a NodePort, six CronJobs and
a sync hook that drive the server through the cluster's API, long-lived
sessions between eight workloads, and a caller on the LAN. Enforcing it the
way the others were enforced, by setting the flag and watching, would find its
gaps by locking players out.

## What was read

Three sources, reconciled against each other.

**The chart.** `charts/minecraft-fwb` in the tenant's deployment repo at
`593e304`, rendered with the four value files its Application names. It ships
no NetworkPolicy today; the one it carries for the map's browser checks is
behind a switch that is off.

**The cluster**, read only: pods, Services, endpoints, policies,
CiliumEndpoints, the agent's own configuration.

**Traffic.** Hubble, from the `cilium-agent` pods on the two nodes the
namespace runs on. There is no relay, and each agent's ring holds 4095 flows —
about ninety seconds at the rate measured — so history does not exist and
everything below was captured by following the stream:

| Window (UTC) | Length | Covers |
|---|---|---|
| 2026-10-12 14:50–15:31 | 41 min | steady state, eight volume-recovery runs, one hourly version check |
| 2026-10-13 02:05–04:08 | 2 h 3 min | steady state, the map being served, two version checks, the nightly backup, one deploy with its sync hook, and the agent signing in again after Postgres restarted under it |

**Not observed:** the 16:40 scheduled restart, and with it the server
downloading a release and the bots signing in to Xbox Live again; the 05:40
census; the map fetching its icons, though it was replaced inside the second
window and made no connection out in the eighteen minutes left of it; a player asking
the agent a question; a player joining from a new address. The first capture
was meant to span the restart and was cut short an hour before it. Those rows
are marked *chart* below: they are what the chart says happens, not what was
seen.

A third capture, on 2026-12-24 16:38–17:05 on both nodes, spanned the 16:40
restart: the server came back after two container restarts, and both bots, the
agent and the join probe signalled it again and held sessions to the end of the
window. It was the first capture with the server on NetherNet, and it found two
flows the first two could not have: the signaling dial through a node port, and
the clients' attempt on the public address. No person joined during it.

## How the engine classifies what arrives

Four facts decide which rules can work at all. Each was read off live flows.

1. **A Service address is already a pod address when policy sees it.** The
   agent's connection to `…-rw.database:5432` is judged as a connection to the
   Postgres pod. Rules select pods, not Service addresses.
2. **The API server is a node, and an `ipBlock` does not match a node.** A Job
   dialling `kubernetes.default:443` is judged as TCP 6443 to a control-plane
   node carrying `reserved:kube-apiserver`. `PolicyCIDRMatchMode` is empty, so
   no CIDR rule selects it; only the `kube-apiserver` entity does, and vanilla
   NetworkPolicy cannot name an entity.
3. **A player is whichever node they came in through.** The game Services are
   `externalTrafficPolicy: Cluster`, so kube-proxy rewrites the source of
   everything entering a NodePort. Traffic that entered at a node other than
   the server's arrives as that node's tunnel address, `10.244.N.0`, with the
   identity `cidr:10.244.0.0/16, reserved:world`. That is what was seen
   arriving on the game port, once a minute, in every window. Traffic entering
   at the server's own node arrives as the bridge address `10.244.N.1`, which
   `allow-kubelet-probes` already admits on every port — by accident, not by
   design.
4. **Kubelet probes are still `world`**, arriving from each node's bridge
   address as the comment in `kubelet-probe-policy.yaml` records, and still
   admitted by `allow-kubelet-probes`. Nothing changes there.

## The inventory

*Today* is the rule that would admit the flow if the namespace enforced with
the tiers as they are. *Step 1* is the rule this change adds.

### Into the namespace

| From | To | Port | Seen | Today | Step 1 |
|---|---|---|---|---|---|
| Players, through a NodePort on another node | game server | UDP 31132 | hubble | **denied** | `allow-game-ingress` |
| Players, through the server's own node | game server | UDP 31132 | chart | `allow-kubelet-probes`, by accident | `allow-game-ingress` |
| Players and in-cluster clients, NetherNet | game server | TCP 31132, UDP 31160–31179 | hubble | **denied** | `allow-game-nethernet-ingress` |
| Players | crew-lab server | UDP 31136 (RakNet for now); TCP 31136 and UDP 31140–31159 (NetherNet) | chart | **denied** | `allow-lab-game-ingress` |
| Players | proving grounds server | TCP 31200, UDP 31210–31229 | chart | **denied** | `allow-proving-grounds-game-ingress` |
| Players | seed server (scaled to zero) | TCP 31300, UDP 31310–31329 | chart | **denied** | `allow-seed-game-ingress` |
| Prometheus | all seven scrape targets: 8080, 8766, 9090, 9101, 9102, 9103 | TCP | hubble | `allow-monitoring-ingress` | — |
| Gateway | map | TCP 8080 | hubble | `allow-ingress-controller` | — |
| Kubelet | every probed container | TCP | hubble | `allow-kubelet-probes` | — |

### Inside the namespace

Every row is **denied** today, at both ends: the `default` tier has no rule
for a namespace's own pods. All are admitted by `allow-same-namespace`.

| From | To | Port | Seen |
|---|---|---|---|
| agent, both bots, join probe | game server | UDP 31132 | hubble, before NetherNet |
| game server, from UDP 31160–31179 | agent, both bots | UDP, any port | hubble |
| agent, map | console bridge (in the server pod) | TCP 8766 | hubble |
| agent | server monitor (in the server pod) | TCP 8080 | hubble |
| agent | map internal | TCP 9090 | hubble |
| agent | backup exporter | TCP 9101 | hubble |
| both bots, map | agent | TCP 9090 | hubble |
| crew units | crew-lab game server | UDP 31136 | hubble |

The join probe's handshake is larger than the pod network's MTU and arrives
as two fragments. The second carries no port. An all-ports rule between the
namespace's pods admits it without depending on fragment tracking; that is one
of the reasons the rule is not written port by port.

### Out of the namespace

| From | To | Port | Seen | Today | Step 1 |
|---|---|---|---|---|---|
| agent, both bots, join probe | the server's node port, at a node address | TCP 31134 | hubble | **denied** — a node is not matched by an `ipBlock` | `allow-nethernet-signaling-egress` |
| agent, both bots | the public address the server advertises | UDP 19160–19179 | hubble | **denied** | none, on purpose |
| crew-control | Prometheus, `monitoring` | TCP 9090 | chart — metric history, not seen | **denied** — the tier opens only 4317 there | `allow-crew-control-metrics-egress` |
| every pod | CoreDNS | UDP 53 | hubble | `allow-dns-egress` | — |
| agent | Postgres, `database` | TCP 5432 | hubble | `allow-database-monitoring-egress` | — |
| backup, census, restore, scheduled restart, version check, volume recovery, sync hook | API server | TCP 6443 | hubble for volume recovery, version check, backup and the sync hook; chart for census, restore and the scheduled restart | **denied** | `allow-job-kube-apiserver-egress` |
| game server | Microsoft (`4.150.223.110`, `.112`, `.113`, `20.184.175.9`, `.12`) | TCP 443 | hubble | `allow-external-egress` | — |
| version check | GitHub API | TCP 443 | hubble | `allow-external-egress` | — |
| version check's candidate server | Microsoft and its CDN, to download the release | TCP 443 | hubble | `allow-external-egress` | — |
| agent | Xbox Live and Minecraft sign-in (six Microsoft addresses in `20.201.0.0/16`, `40.122.0.0/16`, `150.171.110.0/24`, `23.213.0.0/16`) | TCP 443 | hubble, once | `allow-external-egress` | — |
| both bots | Xbox Live and Minecraft sign-in | TCP 443 | chart | `allow-external-egress` | — |
| map | `api.github.com`, `raw.githubusercontent.com` for icons | TCP 443 | chart — a fresh map pod made no such call while watched | `allow-external-egress` | — |
| agent | inference host, `192.168.1.50` | TCP 8000 | chart | **denied** — the external allow excludes the LAN | `allow-agent-inference-egress` |

In the first two windows nothing left the cluster on any port but 443, and
nothing left it over UDP. The third, across a restart, added only the two rows
above: the server's start used nothing but DNS and TCP 443.

**The public address attempt is left refused.** The server sends first to each
client's pod address, and the session stays there for as long as it was
watched. The client's own attempt on the advertised public address went out
once, was answered, and carried nothing afterwards. Losing the attempt costs
the bots nothing.

**Whether the gateway loops that traffic back is unresolved.** The deployment
repo's `docs/minecraft-nethernet-public-route.md` says it does not. The third
capture shows the attempt answered within about a millisecond, and packets
arriving on the server's gameplay port through its node at the same moment,
which looks like loopback. That is inferred from timing; nothing was captured
at the gateway. No rule here rests on either answer, but whether a LAN player
needs one may.

**The crew lab on NetherNet is not covered.** The lab runs RakNet today. Its
six signed-in units would, on NetherNet, signal at a node's address on TCP
31137, which needs the same kind of rule as the bots' 31134. Add it in the
change that moves the lab back, before that merges.

**A player the server has to reach first has no rule.** Over NetherNet the
server also sends to the addresses a client offers. A player outside the
cluster whose own packets reach the server is answered as a reply and needs
nothing. One who only works because the server sent first, which would be a
player on the LAN if the gateway stopped looping traffic back, would be
refused. A rule for that is UDP from the server to any address and any port.
It is not added without a capture of a person joining from the LAN that shows
it is needed.

What goes to storage does not appear: the volumes are mounted by the kubelet,
on the node, and no pod opens a connection to TrueNAS. ExternalSecrets are
resolved by an operator in another namespace through the API; no pod here
talks to Vault.

## What enforcing as-is would have done

Three things, none of them subtle:

- **Every in-cluster session with the server would end.** The agent, both
  bots, the join probe and the map all lose the server and each other.
- **Every Job would fail at its first API call.** Volume recovery runs every
  five minutes. The backup would stop. The sync hook is a PreSync Job, so the
  tenant's Application could no longer sync at all — including the sync that
  would carry a fix.
- **Players entering through any node but the server's own would be
  dropped.** Those entering through the server's node would keep working,
  which is the kind of partial failure that reads as a client problem.

## Decision

**1. The envelope gains two per-namespace lists, `extraNetworkPolicies` and
`extraCiliumNetworkPolicies`, rendered as written.** No existing option could
express any of the four gaps, and the tenant cannot ship the policies itself:
its AppProject denies both kinds, which is what keeps isolation
governance-owned. Typed switches were considered — one for same-namespace
traffic, one for the API — and would have needed two more, shaped around one
chart's labels and ports, for the game port and the inference host. A list in
a code-owner-gated file is less template for the same review.

Every other tenant renders byte-for-byte what it rendered before; the lists
are absent there and the loops emit nothing.

**2. Same-namespace traffic is admitted whole, not pair by pair.** The pairs
are the deployment chart's, they change when it changes, and a pair missing
here is an outage only a platform change can end. The namespace is the unit
the tenant model isolates.

**3. The game port names no source.** After the NodePort rewrite the only
sources that could be named are node addresses, and anything that can reach a
node's port arrives as one. A list of them would restrict nothing and would
lock players out the day a node is added.

**4. API access is for Job pods only, on 6443 only.** Only their service
accounts are bound to anything. The entity without a port would open every
port on the control-plane nodes.

**5. It lands in two steps, and this change is the first.** Policies only add.
While the allow-all pair is rendered, every rule above can be applied, read
back and watched matching real traffic with nothing depending on it. Step 2 is
one line.

What makes step 1 more than a formality is that Hubble reports *how* a flow
was admitted. A verdict carries a match type, and a flow admitted only by an
allow-all rule reports `all`. Run today, the filter in the rollout below
returns exactly the two cross-boundary gaps the inventory predicts — Jobs to
the API server, and players through another node — and nothing else. After
step 1 it should return nothing. That is the per-namespace audit mode
[0017](0017-chained-cilium-rollout-corrections.md) found Cilium does not have.

It has a blind spot, and it is stated here so nobody trusts it past it: a rule
that names a peer but no port also reports `all` while the pair is present.
The filter therefore leaves out the peers such rules cover — the namespace
itself, `monitoring`, `nginx-gateway`, the kubelet addresses — and those are
verified by the test added with this change and by the drop query in step 2.

## Rollout

Commands are read-only. `$AGENT` is the `cilium-agent` pod on the node the
server runs on; repeat on the node running the rest of the namespace.

### Step 1 — the allows (this change)

Changes no verdict. After `governance-jdwillmsen` syncs:

1. This record's ten policies exist beside the envelope's own, and the Cilium
   ones are valid:
   `kubectl -n jdwillmsen-prd get networkpolicy,ciliumnetworkpolicy`
2. The engine took the port rules, the range included. On the server's
   endpoint, ingress entries for `31132/UDP`, `31132/TCP` and
   `31160-31179/UDP`:
   `kubectl -n kube-system exec $AGENT -c cilium-agent -- cilium-dbg endpoint list`
   for the endpoint ID, then `… cilium-dbg bpf policy get <id>`.
3. Nothing is admitted by the allow-all pair alone. Follow for at least ten
   minutes, so that a volume-recovery run falls inside it:

   ```
   kubectl -n kube-system exec $AGENT -c cilium-agent -- \
     hubble observe --follow --namespace jdwillmsen-prd --type policy-verdict -o jsonpb \
   | jq -r '.flow
     | select(.policy_match_type == 4)
     | select((.traffic_direction == "EGRESS" and .source.namespace == "jdwillmsen-prd")
           or (.traffic_direction == "INGRESS" and .destination.namespace == "jdwillmsen-prd"))
     | (if .traffic_direction == "EGRESS" then .destination else .source end) as $peer
     | select($peer.namespace != "jdwillmsen-prd")
     | select(.traffic_direction == "EGRESS"
           or (($peer.namespace // "") | IN("monitoring", "nginx-gateway") | not))
     | select(.traffic_direction == "EGRESS"
           or (($peer.labels // []) | any(test("^cidr:10\\.244\\.[0-9]+\\.1/32$")) | not))
     | [.traffic_direction, (.source.pod_name // "outside"), (.destination.pod_name // "outside"),
        ((.l4 // {}) | to_entries | map("\(.key)/\(.value.destination_port // "-")") | join(","))]
     | @tsv'
   ```

   Any line is a flow step 2 would drop. It prints no address.
4. **Step 2 waits for all of the following**, with this command running:
   - a 16:40 restart and the sign-ins after it;
   - the nightly jobs, 03:50–08:30: backup, census, lab restart and field
     rebuild;
   - a join from the LAN and one from the internet on each running NetherNet
     server, today the main server and proving grounds;
   - the egress test below, passed.

   The only lines the command may print are egress from the agent and the bots
   to UDP 19160–19179, the attempt left refused above. An egress line from a
   game server is the server sending first to a player. A LAN join will
   probably print one, since both sides try; a passed egress test settles it.

**The egress test** is the one that decides whether a LAN player needs a rule.
It changes the live namespace, so it needs the owner's OK. With nobody on
proving grounds:

```
kubectl apply -f docs/break-glass/jdwillmsen-prd-deny-player-egress.yaml
kubectl -n jdwillmsen-prd get ciliumnetworkpolicy test-deny-player-egress
```

Once it reads `VALID True`, join proving grounds from a device on the LAN that
was not connected, and stay a few minutes. Then remove it, pass or fail:

```
kubectl delete -f docs/break-glass/jdwillmsen-prd-deny-player-egress.yaml
```

A join that works and holds means the server need not send first. A join that
fails, and works once the policy is gone, means step 2 would lock that player
out: it needs an egress rule first.

*Rollback:* revert the commit. Nothing depends on the policies.

### Step 2 — `enforce: true`

One line in `tenants/jdwillmsen/tenant.yaml`. Open its revert before merging
it: the path is code-owner gated, so a revert written during an outage waits
on a review, and the earlier attempts on other namespaces were each reverted
inside about ninety seconds.

Not during the 03:50–08:30 job window, nor within the half hour before 16:40,
and **with nobody online**. A session the server opened first would probably
drop the moment the pair goes. Test joins afterwards.

Immediately after sync:

1. `allow-all-ingress` and `allow-all-egress` are gone from the namespace.
2. Drops, on both nodes, for fifteen minutes:
   `kubectl -n kube-system exec $AGENT -c cilium-agent -- hubble observe --follow --namespace jdwillmsen-prd --verdict DROPPED`
   The ICMPv6 `ff02::16` lines from Job pods are there today and are not
   policy.
3. What a player sees: a join from a device that was not connected; the two
   bots still in the player list; the map at its public hostname showing live
   positions; an `@server` question answered in chat, which is the only test
   of the inference rule there is.
4. The next volume-recovery Job completes — at most five minutes away — and
   the next hourly version check.
5. No restart count in the namespace moved, and neither
   `JdwillmsenMinecraftUnjoinable` nor `JdwillmsenMinecraftAgentSessionStale`
   is pending.

Then, on the day: the 16:40 restart and the sign-ins after it, the 04:00
backup, the 05:40 census, and the first deploy, whose hook is the first Job
that can block a sync.

*Rollback:* merge the revert. The envelope renders the pair again, traffic is
admitted on the next packet, and nothing needs restarting. Sessions that were
dropped reconnect by themselves; the bots and the agent retry.

**Break-glass.** A revert needs approval, CI and a sync, which is too slow with
people playing. With the owner's OK, and from an up-to-date checkout (the first
line because a deny left over from the egress test wins over any allow):

```
kubectl -n jdwillmsen-prd delete ciliumnetworkpolicy test-deny-player-egress --ignore-not-found
kubectl apply -f docs/break-glass/jdwillmsen-prd-allow-all.yaml
```

It admits everything in the namespace at once. Argo CD neither prunes nor
reports it: it carries no tracking mark for any application, and no AppProject
monitors orphaned resources. Merge the revert, wait for `allow-all-ingress`
and `allow-all-egress` to be back, then:

```
kubectl delete -f docs/break-glass/jdwillmsen-prd-allow-all.yaml
```

### What cannot be known before step 2

- **The nightly jobs.** The backup and the census were not in the restart
  capture, and the census has never been seen.
- **The crew controller's metric history.** Chart evidence only.
- **The other game servers.** The lab, proving grounds and seed ingress rules
  come from their Services; no player was seen on any of them.
- **The inference rule.** Never seen carrying traffic.
- **A player's first packets through a NodePort under a port-only rule.** The
  handshake probes for the path MTU with datagrams that can fragment, and the
  later fragments carry no port. Fragment tracking is on
  (`EnableIPv4FragmentsTracking`) and is what makes that work; it has not been
  exercised by this path while it mattered.
- **A player from outside the LAN**, if there is such a route. None was
  identifiable: every arrival looks like a node.
- **A player the server must reach first.** See above: there is no egress rule
  from a game server to a player, and no person has been watched joining since
  the server moved to NetherNet.

## Consequences

**The chart's labels are now an interface.** `allow-game-ingress` selects
`app: jdwillmsen-minecraft-fwb-prd-minecraft-bedrock` and the inference rule
selects the agent's. Renaming the release or the workloads in the deployment
repo silently unselects them, and under enforcement that is players locked
out. The flow table in `tests/tenant-envelope/flows.yaml` pins the labels on
this side; nothing pins them on the other.

**The map's browser checks cannot be turned on as designed.** The chart
refuses to render them until told the namespace enforces, because their own
NetworkPolicy is what confines the browser. After step 2 the namespace does
enforce, and that policy still cannot do its job, for two reasons that hold
whichever comes first. The tenant AppProject denies NetworkPolicy, so an
Application that renders one stops syncing — the whole game chart, not only
the checks. And policies only add: the namespace-wide allows here, the
same-namespace rule and the external allow among them, select the checks' pod
too, so it could reach the game server and the internet whatever its own
policy says. Setting `map.checks.networkPolicyEnforced` after step 2 would be
true and would not deliver what the switch promises. Confining one pod inside
an enforcing namespace needs the envelope to exempt it from the wide rules,
which is a separate decision.

**Every Job run mints a security identity**, because its `job-name` label is
part of it — one every five minutes from volume recovery alone. That is true
today and is why the API rule can select on the label at all. It is churn the
operator absorbs, not a fault, and it is recorded so the next person who sees
the identity count does not go looking for a leak.

**The envelope can now be widened per namespace by anyone who can change a
tenant file.** That file is code-owner gated, which is the control. The lists
can admit anything a policy can express, so the review of an entry is the
review of the flow it admits.
