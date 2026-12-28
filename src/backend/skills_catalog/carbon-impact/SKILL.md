---
name: carbon-impact
description: Use for Azure emissions and carbon-impact questions when local
  Emissions Impact export or demo FOCUS data is available.
---

# Carbon impact

Call `get_carbon_impact` for carbon totals; do not calculate or relabel results yourself.

- Prefer configured `HARIS_EMISSIONS_IMPACT_EXPORT_PATH` (or
  `EMISSIONS_IMPACT_EXPORT_PATH`) CSV/Parquet. kgCO2e values are reported, not
  estimated. Invalid paths/columns return errors; never substitute estimates.
- Without an export, demo mode reads local FOCUS. Live mode estimates from
  Azure Cost Management regional cost aggregates. kWh uses a deterministic
  regional proxy; otherwise cost uses a coarse regional proxy. Always label
  results estimates, never actual/measured emissions.
- Cost and carbon include provenance (`source`, `scope`, `window`, `currency`,
  `as_of`). Factors are illustrative, not provider-specific; cost proxies ignore
  service/SKU mix and time changes. Mixed-currency cost proxies are not summed;
  unknown regions use a disclosed default factor.
- If the tool returns `error`, disclose the missing or invalid source. Do not
  infer emissions from absent data.

Example: “Estimated 12 kgCO2e from regional Azure costs; this coarse proxy is
not measured Azure emissions.”
