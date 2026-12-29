# Reading Savings Measurements

> [!WARNING]
> Savings Ledger is experimental. Don't use it with production resources or data, and don't use its numbers as financial
> statements.

## What the numbers mean

| Number | Meaning |
| --- | --- |
| Estimated opportunity | What you could save. Nothing is saved yet |
| Observed difference | The cost before and after a change. It doesn't prove that the change caused it |
| Monthly projection | The observed difference, extended to a month. It isn't an amount on your bill |

Haris doesn't confirm savings with your finance team's figures. You have to do that yourself.

## How Haris measures

- It compares complete days in UTC, without the day of the change, and waits 72 hours for the bill to settle.
- It needs costs in USD for exactly that resource.
- Fewer than seven days gives a provisional result. Seven days is Haris's own rule, not a FinOps standard.
- Missing cost data doesn't count as a day without cost.
- A negative number means the cost went up. Haris keeps showing it.

## Avoid counting savings twice

- Several recommendations for the same resource are alternatives. Don't add them up.
- If two changes overlap in time, look at the combined result once. Haris leaves conflicts it recognizes out of the total,
  but can miss some.
- Compare full resource IDs, not names. A resource that was deleted and created again can have the same ID.

## Before you report savings

1. Agree on the resources, the period, the currency, and actual or amortized cost.
2. Check that demand and performance were comparable.
3. Check reservations and savings plans. A smaller VM may free up a commitment without lowering what you pay.
4. Compare with the bill, and subtract the cost of the work and tools.

## Further reading

- [Azure Cost Management data](https://learn.microsoft.com/azure/cost-management-billing/costs/understand-cost-mgt-data)
- [Amortized reservation costs](https://learn.microsoft.com/azure/cost-management-billing/reservations/view-amortized-costs)
- FinOps Foundation: [Usage Optimization](https://www.finops.org/framework/capabilities/usage-optimization/) and
  [Unit Economics](https://www.finops.org/framework/capabilities/unit-economics/), used under CC BY 4.0
  ([terms](https://www.finops.org/introduction/how-to-use/)). The rules on this page are Haris's own.
