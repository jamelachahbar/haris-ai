---
name: azure-commitment-savings-analysis
category: cost-analysis
description: Runs proven reservation and savings plan analysis queries to identify commitment discount opportunities, compare 1-year vs 3-year savings, and summarize actionable Azure savings recommendations without searching the FinOps Toolkit repo.
author: llm
tags:
  - reservations
  - savings-plan
  - advisor
  - commitment-discounts
  - cost-analysis
  - ri
  - utilization
  - coverage
---

# azure-commitment-savings-analysis

## Purpose
Use this skill when the user wants to analyze Azure commitment discount opportunities using established savings-analysis queries and helper tools.

This skill is for:
- Reserved Instance opportunity analysis
- Savings Plan opportunity analysis
- 1-year vs 3-year savings comparisons
- Existing RI / Savings Plan coverage checks
- Commitment utilization validation
- Commitment-based savings recommendations

## When to use
Trigger this skill for prompts like:
- "run savings analysis for my subscription"
- "show RI and savings plan opportunities"
- "compare 1 year vs 3 year reservation savings"
- "analyze commitment discount opportunities in Azure"
- "should we buy reservations or savings plans?"
- "check if we already have RI or savings plan coverage"

## Workflow
1. Run Azure Advisor commitment recommendation queries for:
   - P1Y
   - P3Y
2. Summarize reservation and savings plan opportunities by solution
3. Optionally run coverage checks to determine whether current spend is already covered by:
   - Reservation
   - SavingsPlan
   - Spot
   - OnDemand
4. Optionally run commitment utilization checks for existing purchases
5. Compare recommendation savings against existing effective coverage
6. Summarize:
   - top commitment opportunities
   - likely best term
   - whether current estate is under-covered or already covered
   - next actions

## Core query pattern
Primary recommendation query pattern uses Azure Advisor recommendation data:

```kql
advisorresources
| where type =~ 'microsoft.advisor/recommendations'
| where tostring(properties.category) == 'Cost'
| where tostring(properties.shortDescription.solution) contains 'Reserved Instance'
   or tostring(properties.shortDescription.solution) contains 'savings plan'
| extend recommendationTypeId = tostring(properties.recommendationTypeId)
       , reservedResourceType = tostring(properties.extendedProperties.reservedResourceType)
       , lookbackPeriod = strcat('Last ', tostring(properties.extendedProperties.lookbackPeriod), ' days')
       , term = tostring(properties.extendedProperties.term)
       , subscriptionId = tostring(properties.extendedProperties.subId)
       , savingsAmount = todouble(properties.extendedProperties.savingsAmount)
       , currency = tostring(properties.extendedProperties.currency)
       , solution = tostring(properties.shortDescription.solution)
| where term == 'P1Y' and lookbackPeriod == 'Last 30 days'
| summarize Savings = sum(savingsAmount) by solution, currency
| order by Savings desc