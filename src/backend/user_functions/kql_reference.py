"""
KQL Reference Tool - Provides FinOps Hub query examples on demand
Instead of loading 3K tokens into every prompt, this tool makes KQL queries available only when needed.
"""

import os
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Cache the KQL content globally after first load
_kql_cache: Optional[str] = None


def get_kql_reference(query_topic: str = "") -> str:
    """
    Look up a missing KQL schema, formula, or advanced query pattern after ADX is selected.

    Not needed for routine cost totals, service rankings, trends, forecasts, or
    known KQL already in context. Use query_costs or the dedicated forecast/KPI
    tool directly for supported questions. This lookup is not an ADX prerequisite.
    
    Args:
        query_topic: Optional topic to focus on (e.g., "cost summary", "savings", "commitments")
                    If empty, returns all available query categories.
    
    Returns:
        str: KQL query examples and guidance relevant to the topic
    
    Example usage by agent:
        - Custom FOCUS savings formula is unknown: get_kql_reference("savings")
        - Required ADX columns are unknown: get_kql_reference("cost summary")
        - Reference categories are explicitly requested: get_kql_reference("")
    """
    global _kql_cache
    
    try:
        # Load and cache on first use
        if _kql_cache is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            kql_path = os.path.join(base_dir, "agent_instructions", "finops-hub-queries.md")
            
            if not os.path.exists(kql_path):
                logger.warning(f"KQL reference file not found: {kql_path}")
                return "KQL reference documentation is currently unavailable. Use general KQL syntax for Azure Data Explorer queries."
            
            with open(kql_path, encoding="utf-8") as f:
                _kql_cache = f.read()
            
            logger.info(f"✅ Loaded KQL reference ({len(_kql_cache)} chars)")
        
        # If no specific topic, return table of contents + guidance
        if not query_topic or query_topic.strip() == "":
            # Extract just the TOC and introduction (first ~500 chars)
            lines = _kql_cache.split('\n')
            toc_end = 0
            for i, line in enumerate(lines):
                if '## Cost Overview and Summaries' in line:
                    toc_end = i
                    break
            
            intro = '\n'.join(lines[:toc_end]) if toc_end > 0 else _kql_cache[:1000]
            
            return f"""{intro}

**Available Query Categories:**
- Cost Overview and Summaries - Monthly costs, resource counts, trending
- Time-based Cost Analysis - Daily/monthly patterns, forecasting
- Resource and Service Breakdowns - By resource group, service, region
- Savings and Discount Analysis - Commitments, negotiated discounts
- Commitment Discount Analysis - Reservations, savings plans
- Azure Hybrid Benefit Analysis - License optimization
- Data Ingestion and Quality - Data freshness, completeness

**To get specific queries, call this tool again with a topic:**
Example: get_kql_reference("cost summary") or get_kql_reference("savings")
"""
        
        # Search for relevant section based on topic
        topic_lower = query_topic.lower()
        
        # FinOps abbreviation expansion — resolve common abbreviations to searchable terms
        _FINOPS_ABBREVIATIONS = {
            "esr": "effective savings rate",
            "payg": "pay-as-you-go",
            "ri": "reservation committed",
            "sp": "savings plan",
            "ahb": "hybrid benefit",
            "isf": "instance size flexibility",
            "focus": "focus cost",
            "tco": "total cost ownership",
            "mom": "monthly trend",
            "cogs": "cost goods",
        }
        
        # Expand abbreviations into additional search terms
        search_terms = [topic_lower]
        for abbr, expansion in _FINOPS_ABBREVIATIONS.items():
            if abbr in topic_lower.split():
                search_terms.append(expansion)
        
        sections = _kql_cache.split('## ')
        
        relevant_sections = []
        for section in sections:
            section_header = section.split('\n')[0].lower()
            # Match against headers AND section content for better recall
            for term in search_terms:
                if (term in section_header or 
                    any(keyword in section_header for keyword in term.split()) or
                    # Also search section body for exact term matches (catches abbreviations in content)
                    (len(term) <= 5 and term.upper() in section)):  # Short terms: case-sensitive in body
                    relevant_sections.append('## ' + section)
                    break  # Don't add same section twice
        
        if relevant_sections:
            result = '\n\n'.join(relevant_sections)
            logger.info(f"Found {len(relevant_sections)} relevant KQL sections for topic: {query_topic}")
            return result
        else:
            # Fallback: return first 3 sections as examples
            logger.info(f"No specific match for '{query_topic}', returning overview")
            overview_sections = sections[:4]  # Header + 3 sections
            return '## '.join(overview_sections) + "\n\n**Tip:** Available topics include: cost overview, savings, commitments, resource breakdown, time-based analysis"
            
    except Exception as e:
        logger.error(f"Error loading KQL reference: {e}")
        return f"Error accessing KQL reference: {str(e)}. Use standard KQL syntax for Azure Data Explorer."


# Export for agent_runner to register
__all__ = ['get_kql_reference']
