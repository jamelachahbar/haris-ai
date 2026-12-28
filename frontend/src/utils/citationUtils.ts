export interface Citation {
  id: string;
  reindex_id?: string;
  filepath?: string;
  url?: string;
  title?: string;
  snippet?: string;
  section?: string; // Added explicitly for clarity
  content?: string; // Content from the backend
  chunkId?: string;
  part_index?: number;
  document_name?: string;
  filename?: string; // Backend sometimes includes this
  file_name?: string; // Added for consistency with CitationHandler
  source_info?: string; // Backend sometimes includes this
}

/**
 * Formats citations for display in the citation panel
 */
export function formatCitationsForMarkdown(citations: Citation[]): string {
  if (!citations || citations.length === 0) return '';

  const citationLines = citations.map(citation => {
    const id = citation.reindex_id || citation.id;
    const titleText = citation.title || 'Untitled Document';
    
    // Get a short description from the snippet if available
    let description = '';
    if (citation.snippet) {
      // Clean and trim the snippet to create a concise description
      description = `: ${citation.snippet.replace(/\n/g, ' ').trim()}`;
      if (description.length > 100) {
        description = `${description.substring(0, 97)}...`;
      }
    }    // Format document source info
    const docInfo = [];
      // Use document_name if available, otherwise extract from filepath
    if (citation.document_name) {
      docInfo.push(`**Document**: ${citation.document_name}`);
    } else if (citation.filepath) {
      const pathParts = citation.filepath.split(/[/\\]/);
      const fileName = pathParts[pathParts.length - 1];
      docInfo.push(`**Document**: ${fileName}`);
    }
    
    // Add filepath info if available
    if (citation.filepath) {
      const pathParts = citation.filepath.split(/[/\\]/);
      // Show path without filename
      if (pathParts.length > 1) {
        const dirPath = pathParts.slice(0, -1).join('/');
        docInfo.push(`**Path**: ${dirPath}`);
      }
    }
    
    // Add chunk info if available
    if (citation.chunkId) {
      docInfo.push(`**Chunk**: ${citation.chunkId}`);
    }

    // Format citation line
    let citationLine = `[${id}] ${titleText}${description}`;
    
    // Add document info if available
    if (docInfo.length > 0) {
      citationLine += `\n    ${docInfo.join(' | ')}`;
    }

    return citationLine;
  });

  return `## 📚 Citations and References\n${citationLines.join('\n\n')}`;
}

/**
 * Converts API Citation format to CitationData format used by CitationHandler
 */
export function convertToCitationData(citations: Citation[]) {
  if (!citations || citations.length === 0) return [];
  
  console.log('Converting citations to CitationData format:', citations.length);
  
  return citations.map((citation, index) => {    // Get a reasonable title - prefer document_name, then title, then extract from filepath
    let title = citation.document_name || citation.title || '';
    let fileName = citation.filename || citation.file_name || ''; // Use filename if provided
    
    // Extract filename from path with support for both / and \ path separators if filepath exists
    if (!fileName && citation.filepath) {
      const pathParts = citation.filepath.split(/[/\\]/);
      fileName = pathParts[pathParts.length - 1] || '';
      
      // If no title yet, use filename as title
      if (!title) {
        title = fileName;
      }
    }
    
    // If we have a URL but no title yet, extract domain as title
    if (!title && citation.url) {
      try {
        const url = new URL(citation.url);
        title = url.hostname;
      } catch {
        title = citation.url || '';
      }
    }
    
    // Further title extraction from content if necessary
    if (!title && citation.content) {
      // Try to extract a meaningful title from content
      // First look for a filename pattern
      const fileNameMatch = citation.content.match(/(\w+[-_]?\w+\.(pdf|docx|xlsx|html?|md|json|txt|csv))/i);
      if (fileNameMatch) {
        title = fileNameMatch[0];
      } else {
        // Otherwise use the first 40 chars of content as the title
        title = citation.content.substring(0, 40) + (citation.content.length > 40 ? '...' : '');
      }
    }
    
    // Ensure we have a title
    const finalTitle = title || 'Document ' + (index + 1);
    
    // Determine if this is an educational resource
    const isEducational: boolean | undefined = 
      finalTitle.toLowerCase().includes('focus') || 
      finalTitle.toLowerCase().includes('finops') ||
      (citation.source_info && 
       (citation.source_info.toLowerCase().includes('educational') ||
        citation.source_info.toLowerCase().includes('framework'))) ? 
      true : undefined;
    
    // Look for file path in local sources only
    // Only use the filepath if it's a local path (not an external URL)
    // This ensures we only use local file references
    const filepath = citation.filepath && !citation.filepath.startsWith('http') 
      ? citation.filepath 
      : undefined;
    
    console.log(`Citation ${index + 1} converted:`, {
      id: citation.reindex_id || citation.id,
      title: finalTitle.substring(0, 30) + (finalTitle.length > 30 ? '...' : ''),
      isEducational,
      hasFilePath: !!filepath,
      hasContent: !!(citation.content || citation.snippet)
    });
    
    return {
      id: citation.reindex_id || citation.id,
      title: finalTitle,
      section: citation.section || (citation.part_index ? `Part ${citation.part_index}` : undefined),
      filepath: filepath,
      content: citation.content || citation.snippet || undefined,
      chunkId: citation.chunkId || undefined,
      isEducational: isEducational,
      document_name: finalTitle,
      file_name: fileName,
      sourceInfo: citation.source_info // Include source_info in case needed
    };
  });
}
