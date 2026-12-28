# user_functions/download_generator.py

import json
import math
from typing import List, Dict, Any, Optional
from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions
from utils.azure_clients import get_resource_graph_client
from user_functions.resource_graph import get_subscriptions
from utils.file_generator import generate_downloadable_file, get_download_url


def generate_resource_download(data: List[Dict[str, Any]], file_format: str = "csv", filename_prefix: str = "Haris_export", session_id: Optional[str] = None) -> str:
    """
    Generate a downloadable file from resource data and return the download information.
    
    This function is designed to be called by the Haris agent when users request
    downloadable files for query results.
    
    Args:
        data: List of dictionaries containing the resource data
        file_format: Either "csv" or "json" 
        filename_prefix: Prefix for the generated filename
        session_id: Optional session ID for file tracking and cleanup
    
    Returns:
        str: JSON string with download information including URL and filename
    """
    try:
        if not data:
            return json.dumps({
                "error": "No data provided to generate download file",
                "success": False
            })
        
        # Generate the file with session tracking
        filename = generate_downloadable_file(data, file_format, filename_prefix, session_id)
        download_url = get_download_url(filename)
        
        result = {
            "success": True,
            "filename": filename,
            "download_url": download_url,
            "file_format": file_format,
            "record_count": len(data),
            "session_id": session_id,
            "message": f"✅ Successfully generated {file_format.upper()} file with {len(data)} records. Use the download URL to get your file."
        }
        
        print(f"✅ Generated downloadable file: {filename} ({len(data)} records) for session: {session_id}")
        return json.dumps(result)
        
    except Exception as e:
        error_result = {
            "success": False,
            "error": str(e),
            "message": f"❌ Failed to generate downloadable file: {str(e)}"
        }
        print(f"❌ Error generating download file: {e}")
        return json.dumps(error_result)


_ADVISOR_QUERY = """advisorresources
| where type =~ 'microsoft.advisor/recommendations'
| where tostring(properties.category) =~ 'Cost'
| project
    recommendationId=coalesce(tostring(name), tostring(properties.recommendationTypeId)),
    category='Cost',
    impact=tostring(properties.impact),
    problem=tostring(properties.shortDescription.problem),
    annualSavings=coalesce(toreal(properties.extendedProperties.annualSavingsAmount), toreal(properties.extendedProperties.savingsAmount) * 12, 0.0),
    savingsCurrency=tostring(properties.extendedProperties.savingsCurrency),
    impactedResourceId=coalesce(tostring(properties.resourceMetadata.resourceId), tostring(id))"""

_MAX_ADVISOR_ROWS = 5000

def _safe_number(value):
    if value is None:
        return 0.0
    try:
        number = float(value)
        return number if math.isfinite(number) else 0.0
    except (TypeError, ValueError):
        return 0.0

def _compact_advisor_row(row):
    properties = row.get('properties') if isinstance(row.get('properties'), dict) else {}
    extended = properties.get('extendedProperties') if isinstance(properties.get('extendedProperties'), dict) else {}
    resource_metadata = properties.get('resourceMetadata') if isinstance(properties.get('resourceMetadata'), dict) else {}
    short_description = properties.get('shortDescription') if isinstance(properties.get('shortDescription'), dict) else {}
    annual = row.get('annualSavings') or row.get('annualSavingsAmount')
    if annual is None:
        annual = extended.get('annualSavingsAmount')
    if annual is None:
        monthly = row.get('savingsAmount') or extended.get('savingsAmount')
        annual = _safe_number(monthly) * 12 if monthly is not None else 0.0
    recommendation_id = row.get('recommendationId') or row.get('name') or properties.get('recommendationTypeId')
    currency = row.get('savingsCurrency') or extended.get('savingsCurrency')
    return {
        'recommendationId': str(recommendation_id or ''),
        'category': 'Cost',
        'impact': str(row.get('impact') or properties.get('impact') or ''),
        'problem': str(row.get('problem') or short_description.get('problem') or ''),
        'annualSavings': _safe_number(annual),
        'savingsCurrency': str(currency or ''),
        'impactedResourceId': str(row.get('impactedResourceId') or resource_metadata.get('resourceId') or row.get('id') or '')
    }

def generate_advisor_recommendations_json(subscriptions=None, session_id=None):
    try:
        target_subscriptions = subscriptions or get_subscriptions()
        if not target_subscriptions:
            return json.dumps({'success': False, 'error': 'No Azure subscriptions are available.'})
        client = get_resource_graph_client()
        options = QueryRequestOptions(top=1000, result_format='objectArray')
        request = QueryRequest(query=_ADVISOR_QUERY, subscriptions=target_subscriptions, options=options)
        compact_rows = []
        skip_token = None
        while len(compact_rows) < _MAX_ADVISOR_ROWS:
            if skip_token:
                options = QueryRequestOptions(skip_token=skip_token, top=1000, result_format='objectArray')
                request = QueryRequest(query=_ADVISOR_QUERY, subscriptions=target_subscriptions, options=options)
            result = client.resources(request)
            raw_data = getattr(result, 'data', None)
            if raw_data is None:
                raw_data = []
            elif not isinstance(raw_data, list):
                raw_data = [raw_data]
            for item in raw_data:
                if len(compact_rows) >= _MAX_ADVISOR_ROWS:
                    break
                if isinstance(item, dict):
                    compact_rows.append(_compact_advisor_row(item))
                elif hasattr(item, '__dict__'):
                    compact_rows.append(_compact_advisor_row(vars(item)))
            skip_token = getattr(result, 'skip_token', None)
            if not skip_token:
                break
        if not compact_rows:
            return json.dumps({'success': False, 'error': 'No Advisor cost recommendations were returned.'})
        filename = generate_downloadable_file(compact_rows, 'json', 'advisor_recommendations', session_id)
        download_url = get_download_url(filename)
        return json.dumps({'success': True, 'filename': filename, 'download_url': download_url, 'record_count': len(compact_rows)})
    except Exception:
        return json.dumps({'success': False, 'error': 'Advisor export failed. Azure Resource Graph could not complete the request.'})


def generate_azure_resource_csv(resource_data: List[Dict[str, Any]], session_id: Optional[str] = None) -> str:
    """
    Specifically generate a CSV download for Azure resource data.
    
    Args:
        resource_data: List of Azure resource dictionaries
        session_id: Optional session ID for file tracking and cleanup
    
    Returns:
        str: JSON string with CSV download information
    """
    return generate_resource_download(resource_data, "csv", "azure_resources", session_id)


def generate_azure_resource_json(resource_data: List[Dict[str, Any]], session_id: Optional[str] = None) -> str:
    """
    Specifically generate a JSON download for Azure resource data.
    
    Args:
        resource_data: List of Azure resource dictionaries
        session_id: Optional session ID for file tracking and cleanup
    
    Returns:
        str: JSON string with JSON download information
    """
    return generate_resource_download(resource_data, "json", "azure_resources", session_id)
