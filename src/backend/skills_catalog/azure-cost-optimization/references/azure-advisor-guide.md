# Azure Advisor Cost Recommendations Guide

## Overview
Azure Advisor provides automated recommendations for cost optimization. This guide helps interpret and prioritize Advisor recommendations.

## Recommendation Categories

### 1. Reserved Capacity
**What it is**: Purchase 1 or 3-year commitments for predictable workloads
**Typical savings**: 30-72% vs pay-as-you-go
**Best for**:
- VMs running 24/7 for production workloads
- SQL databases with steady usage
- Cosmos DB with consistent throughput

**How to evaluate**:
- Review resource uptime (should be >80%)
- Check business roadmap (will resource exist for commitment period?)
- Compare 1-year vs 3-year ROI

### 2. Right-Size or Shutdown Underutilized Resources
**What it is**: Reduce VM size or shutdown unused resources
**Typical savings**: 20-50% per resource
**Metrics to check**:
- CPU: <5% average = shutdown candidate, <30% = resize candidate
- Memory: <40% average = resize candidate
- Network: <10 Mbps = possible idle resource

**Risk assessment**:
- Low risk: Dev/test environments
- Medium risk: Non-critical applications
- High risk: Production databases, critical services

### 3. Delete Unattached Resources
**What it is**: Remove orphaned disks, public IPs, NICs
**Typical savings**: $5-$500/month per resource
**Common scenarios**:
- Disks left after VM deletion
- Public IPs from deleted load balancers
- Network interfaces from deleted VMs

**Safe deletion checklist**:
- ✓ Verify no snapshots reference the disk
- ✓ Check no automation expects the resource
- ✓ Confirm resource age >30 days (avoid recent changes)

### 4. Configure Auto-Scale
**What it is**: Dynamically adjust capacity based on load
**Typical savings**: 20-40% during off-peak hours
**Best for**:
- Web applications with variable traffic
- Batch processing workloads
- Development environments

**Configuration guidelines**:
- Set minimum instances to handle baseline load
- Set maximum to prevent cost overruns
- Use metric-based rules (CPU >70% = scale out)

### 5. Azure Hybrid Benefit
**What it is**: Use existing Windows/SQL licenses on Azure
**Typical savings**: Up to 40% on Windows VMs, 55% on SQL
**Eligibility**:
- Software Assurance active on licenses
- License type matches (Standard, Datacenter, etc.)
- Core count available (2 cores on-prem = 1 core in Azure)

## Prioritization Matrix

| Category | Impact | Effort | Priority |
|----------|--------|--------|----------|
| Delete unattached resources | Medium | Low | **High** |
| Shutdown idle VMs | High | Low | **High** |
| Right-size VMs | High | Medium | **Medium** |
| Configure auto-scale | Medium | Medium | **Medium** |
| Reserved capacity | Very High | High | **Medium** |
| Hybrid benefit | High | Low-Medium | **High** |

## Implementation Strategy

### Week 1: Quick Wins
- Delete orphaned resources
- Shutdown clearly idle VMs
- Apply hybrid benefit where applicable

### Week 2-3: Right-Sizing
- Analyze utilization data
- Test right-sizing in dev/test
- Schedule maintenance windows for prod

### Week 4+: Strategic Optimization
- Model Reserved Instance purchases
- Implement auto-scaling
- Set up cost monitoring and alerts

## Common Pitfalls

1. **Over-aggressive downsizing**: Always test in non-prod first
2. **Ignoring business context**: Dev resources may look idle but are needed
3. **Reserved Instance overcommitment**: Start with 50% coverage, expand gradually
4. **Neglecting to monitor**: Recommendations change as workloads evolve

## Measurement

Track these metrics to measure optimization success:
- **Total monthly cost**: Absolute spend reduction
- **Cost per resource**: Efficiency improvement
- **Waste percentage**: (Idle resources cost / Total cost) × 100
- **Coverage ratio**: Reserved capacity / Total eligible usage
