# Interpreting Savings Measurements

> Savings Ledger is experimental and development-only. Do not use it with
> production workloads or production data. These measurement rules do not
> establish production readiness or financial certification.

## Estimates, Observations, and Financial Outcomes

- An estimated opportunity is a projection before an intervention, not money saved.
- An observed cost difference compares recorded costs before and after a change.
  It does not prove that the change caused the difference.
- A monthly run-rate projection extrapolates an observation. It is not the
  realized amount on an invoice.
- Finance-reconciled savings require an agreed cost basis, comparable workload,
  complete evidence, and review. Haris does not provide that certification.

## Read Results Conservatively

Use the full Azure resource ID, including subscription and resource group, when
comparing records. Names alone do not identify a resource. Recreated resources
can reuse an ID; resource-incarnation tracking is not implemented.

Alternative recommendations for one resource are not additive opportunities.
Overlapping measurements or other actions in the same observation period can
double-count a benefit. The ledger retains history and excludes classified
conflicts and provisional observations from attributed totals. Owner-visible
history does not establish tenant-wide completeness, and read-time conflict
detection is not transactional prevention of concurrent verification.

New measurements use complete UTC days, exclude the execution day, allow an
additional 72 hours for billing freshness, and require USD evidence for the
exact resource. Seven days is the current local qualification threshold, not a
FinOps standard or a confidence guarantee. Short or legacy windows remain
provisional. Missing or delayed observations are not confirmed zero-cost days;
open-period data can still be rerated after the waiting period.

A negative difference indicates an observed cost increase. Keep it visible and
investigate demand, runtime, configuration, and billing changes before drawing
conclusions.

## Before Claiming Savings or ROI

1. Agree the resource/workload boundary, baseline, observation period, currency,
   and actual-versus-amortized cost basis.
2. Compare representative demand and runtime, including performance and service
   levels. A seven-day comparison alone does not implement a counterfactual or
   workload-normalized causal model.
3. Account for reservations and savings plans. Rightsizing a covered VM may
   release commitment capacity without reducing the commitment payment.
4. Review sequential changes and overlapping windows once for the combined
   outcome. Later snapshots are alternative measurements, not additive savings.
5. Reconcile billing and include engineering, migration, tooling, and recurring
   costs before reporting net benefit or ROI. Unknown investment is not zero.

Versioned remeasurement, reviewed conflict resolution, demand-normalized
attribution, and finance-qualified ROI remain limitations, not promised features.

## Further Reading

- [Azure Cost Management data](https://learn.microsoft.com/azure/cost-management-billing/costs/understand-cost-mgt-data)
- [Amortized reservation costs](https://learn.microsoft.com/azure/cost-management-billing/reservations/view-amortized-costs)
- [FinOps Foundation Usage Optimization](https://www.finops.org/framework/capabilities/usage-optimization/)
- [FinOps Foundation Unit Economics](https://www.finops.org/framework/capabilities/unit-economics/)

The rules above describe Haris behavior and local measurement policy, not a
FinOps Foundation-prescribed algorithm. FinOps Framework references are attributed
to the FinOps Foundation under CC BY 4.0; see its
[usage guidance](https://www.finops.org/introduction/how-to-use/).