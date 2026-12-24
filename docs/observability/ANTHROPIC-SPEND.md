# Anthropic API spend

`anthropic-spend-exporter` reads the Claude Console's cost report every 30
minutes and exports what the current billing cycle has cost. The **Anthropic
spend** dashboard shows it by workspace and model.

The report gains a day only after that UTC day ends, so every figure here runs
up to a day behind.

## Before the first sync

The pod needs two values in Vault and cannot start without them. Seed both
before the service is first synced, or the Application sits Degraded and the
exporter alerts fire.

1. Get a key that may read the organization's cost report. An individual
   Console account cannot create one: set up an organization first (Console,
   **Settings**, **Organization**), then create the key under **Admin keys**. A
   key scoped to one workspace does not work.
2. Seed the key, then the day of the month the credit renews (1 to 31; a day
   the month does not have falls back to its last day):

   ```bash
   platformctl bootstrap seed anthropic-spend --field admin-key --from-file ./admin-key
   rm ./admin-key
   echo <day> | platformctl bootstrap seed anthropic-spend --field billing-cycle-day --from-file -
   ```

   `platformctl` has to be built from a tree that has the `anthropic-spend`
   spec; an older binary refuses the name.

The credit size is `CREDIT_BUDGET_USD` in the
[Deployment](../../tenants/platform/services/anthropic-spend-exporter/postInstall/deployment.yaml).

The exporter's own check that it works:

```bash
kubectl -n monitoring logs deploy/anthropic-spend-exporter
```

`refresh failed` with status 401 or 403 means the key is wrong for this
report. No such line means the first read succeeded.

## Alerts

| Alert | Severity | Goes to | What to do |
| --- | --- | --- | --- |
| `AnthropicCreditSpend` | warning at 80%, critical at 100% | Discord | Find the workspace or model on the dashboard and slow it down, or accept the spend. |
| `AnthropicCreditExpiringUnused` | info | Discord | Under 50% is used with 5 days left. Move work onto the API if there is some worth doing. |
| `AnthropicSpendExporterStale` | warning | AI-SRE relay | No successful read for 2 hours. Check the log as above; re-seed the key if it was revoked. |
| `AnthropicSpendExporterTargetDown` | warning | AI-SRE relay | Check the pod, Service and ServiceMonitor in `monitoring`. |

The credit alerts skip the relay because there is no fault for it to
investigate. The route matches the `AnthropicCredit` prefix, so a new budget
alert has to keep it.
