/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useId, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import ReactMarkdown from 'react-markdown';
import env from '../config/env';
import { resolveDownloadLink } from '../utils/downloadLinks';
import { useTheme } from '../contexts/ThemeContext';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeHighlight from 'rehype-highlight';
import 'highlight.js/styles/github.css';
import './ChatBubble.css';
import { agentEmojis, agentIcons } from '../constants/agents';
import 'katex/dist/katex.min.css';
import rehypeKatex from 'rehype-katex';
import { remarkAutoCode } from '../utils/codeBlockDetector';
import './jzy-markdown.css';
import { Citation } from '../utils/citationUtils';
import CitationHandler from './CitationHandler';
import GenerativeUI from './GenerativeUI';
import { ContentSegment } from '../utils/uiBlockParser';
import { isCompactValue, withBreakHints } from '../utils/tableText';
import { isBlockedChartUrl } from '../utils/mcpResourceHtml';
import McpAppFrame, { McpUiResourceMeta } from './McpAppFrame';
import { Button } from '@fluentui/react-components';
import { Speaker224Regular, SpeakerMute24Regular, ArrowDownload24Regular, ZoomIn24Regular, Dismiss24Regular, Copy24Regular, ThumbLike24Regular, ThumbDislike24Regular, Checkmark24Regular } from '@fluentui/react-icons';
import ConfidenceBadge, { parseConfidenceLevel } from './ConfidenceBadge';
import AnomalySummaryBanner, { AnomalySummaryPayload } from './AnomalySummaryBanner';
import type { ConfidenceLevel } from './ConfidenceBadge';
import type { MessageFeedbackCategory, MessageFeedbackResult, MessageFeedbackSubmission, ReplyIdentity } from '../services/api';

/**
 * Markdown table column metadata.
 *
 * Built once per `<table>` render by the table override below and consumed by
 * the `td` override to look up the column name for each cell. Cells are keyed
 * by their hast node identity (stable across the same render).
 */
interface MarkdownTableContextValue {
  columns: string[];
  cellColumnIndex: WeakMap<object, number>;
}

const MarkdownTableContext = React.createContext<MarkdownTableContextValue | null>(null);

/** Extract concatenated text content from a hast node tree. */
function hastText(node: any): string {
  if (!node) return '';
  if (node.type === 'text') return node.value || '';
  if (Array.isArray(node.children)) return node.children.map(hastText).join('');
  return '';
}

function buildTableContext(tableNode: any): MarkdownTableContextValue {
  const columns: string[] = [];
  const cellColumnIndex = new WeakMap<object, number>();
  if (!tableNode || !Array.isArray(tableNode.children)) {
    return { columns, cellColumnIndex };
  }

  // Locate header row (thead → first tr) and body rows (tbody → tr)
  let headerRow: any = null;
  const bodyRows: any[] = [];
  for (const section of tableNode.children) {
    if (section.tagName === 'thead' && Array.isArray(section.children)) {
      const tr = section.children.find((c: any) => c.tagName === 'tr');
      if (tr && !headerRow) headerRow = tr;
    } else if (section.tagName === 'tbody' && Array.isArray(section.children)) {
      for (const tr of section.children) {
        if (tr.tagName === 'tr') bodyRows.push(tr);
      }
    } else if (section.tagName === 'tr') {
      // GFM tables can have bare <tr> children in some renderers.
      if (!headerRow) headerRow = section;
      else bodyRows.push(section);
    }
  }

  if (headerRow && Array.isArray(headerRow.children)) {
    for (const th of headerRow.children) {
      if (th && (th.tagName === 'th' || th.tagName === 'td')) {
        columns.push(hastText(th).trim());
      }
    }
  }

  for (const tr of bodyRows) {
    if (!Array.isArray(tr.children)) continue;
    let idx = 0;
    for (const td of tr.children) {
      if (td && td.tagName === 'td') {
        cellColumnIndex.set(td, idx);
        idx += 1;
      }
    }
  }

  return { columns, cellColumnIndex };
}

function parsePercent(text: string): number | null {
  const m = text.replace(/[,%\s]/g, '').match(/-?\d+(?:\.\d+)?/);
  if (!m) return null;
  let v = parseFloat(m[0]);
  if (!Number.isFinite(v)) return null;
  // Heuristic: values in 0..1 are treated as ratios; everything else as percent.
  if (Math.abs(v) <= 1 && /\./.test(m[0])) v = v * 100;
  return Math.max(0, Math.min(100, v));
}

function normalizeColumnName(name: string): string {
  return name.toLowerCase().replace(/[\s_]+/g, ' ').trim();
}



interface ChatBubbleProps {
  /** Reuse the live-chat content surface in reports without message chrome. */
  contentOnly?: boolean;
  role: 'user' | 'agent' | 'system' | 'assistant';
  agent?: string;
  content: string;
  sources?: string[];
  citations?: Citation[];
  onSpeak?: (text: string) => void;
  onStopSpeaking?: () => void;
  isSpeaking?: boolean;
  chartData?: string; // Base64 encoded chart image
  chartFormat?: string; // e.g., "png_base64"
  chartType?: string; // e.g., "time_series_anomaly"
  segments?: ContentSegment[]; // Interleaved text + block segments
  mcpUiResources?: Record<string, string>; // chartUrl/toolName → resourceUri
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  mcpUiData?: Record<string, { toolInput?: Record<string, unknown>; toolResult?: any; meta?: McpUiResourceMeta; html?: string }>;
  onMcpSelection?: (selection: { type: string; value: unknown }) => void;
  /** Proxies `tools/call` requests from interactive MCP App views to the backend. */
  onMcpToolCall?: (toolName: string, args: Record<string, unknown>) => Promise<unknown>;
  /** Anomaly cost-impact summary attached via the `anomaly_summary` SSE event. */
  anomalySummary?: AnomalySummaryPayload;
  /** Detection confidence reported alongside the anomaly summary. */
  anomalyConfidence?: ConfidenceLevel;
  messageIndex?: number;
  reply?: ReplyIdentity | null;
  onFeedback?: (feedback: MessageFeedbackSubmission) => Promise<MessageFeedbackResult | void>;
}

function tryRenderJsonTable(jsonString: string): JSX.Element | null {
  try {
    const parsed = JSON.parse(jsonString.trim());

    if (!Array.isArray(parsed) || parsed.length === 0 || typeof parsed[0] !== 'object') {
      return null;
    }

    const headers = Object.keys(parsed[0]);
    const isNumeric = (v: unknown) => /^[\s$€£¥₹]*[\d,.]+[%]?\s*$/.test(String(v ?? '').trim());

    return (
      <div className="jzy-table-wrap">
        <table className="jzy-table">
          <thead>
            <tr>
              {headers.map((key) => (
                <th key={key}>{key}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {parsed.map((row, idx) => (
              <tr key={idx}>
                {headers.map((key) => {
                  const val = String(row[key] ?? '');
                  return (
                    <td key={key} style={isNumeric(val) ? { textAlign: 'right', fontVariantNumeric: 'tabular-nums' } : undefined}>
                      {val}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
    // eslint-disable-next-line @typescript-eslint/no-unused-vars
  } catch (e) {
    return null;
  }
}

function feedbackNote(result: MessageFeedbackResult | void): string {
  const skills = result?.skills;
  if (!Array.isArray(skills)) return 'Thanks for your feedback';
  if (!skills.length) return 'Saved. This answer used no skill, so the skill leaderboard does not change.';
  return `Saved. Counts for ${skills.join(', ')}.`;
}

const ChatBubble: React.FC<ChatBubbleProps> = ({ 
  contentOnly = false,
  role, 
  agent = 'TeamLeader', 
  content, 
  sources = [], 
  citations = [],
  onSpeak,
  onStopSpeaking,
  isSpeaking = false,
  chartData,
  chartFormat,
  chartType,
  segments = [],
  mcpUiResources = {},
  mcpUiData = {},
  onMcpSelection,
  onMcpToolCall,
  anomalySummary,
  anomalyConfidence,
  messageIndex,
  reply,
  onFeedback,
}) => {
  const isUser = role === 'user';
  const { isDark } = useTheme();
  const [enlargedChart, setEnlargedChart] = useState<{src: string, alt: string} | null>(null);
  const [copied, setCopied] = useState(false);
  const [feedback, setFeedback] = useState<'up' | 'down' | null>(null);
  const [feedbackDialogOpen, setFeedbackDialogOpen] = useState(false);
  const [feedbackCategory, setFeedbackCategory] = useState<MessageFeedbackCategory | ''>('');
  const [feedbackReason, setFeedbackReason] = useState('');
  const [feedbackSaving, setFeedbackSaving] = useState(false);
  const [feedbackError, setFeedbackError] = useState('');
  const [feedbackSaved, setFeedbackSaved] = useState('');
  const feedbackFormId = useId();

  const submitFeedback = async (
    rating: 'up' | 'down',
    category?: MessageFeedbackCategory,
    reason?: string,
  ) => {
    if (!onFeedback || !reply || feedbackSaving) return;
    setFeedbackSaving(true);
    setFeedbackError('');
    setFeedbackSaved('');
    try {
      const result = await onFeedback({
        message_id: reply.reply_id,
        reply_seq: reply.reply_seq,
        ...(messageIndex !== undefined && { message_index: messageIndex }),
        rating,
        category,
        reason: reason?.trim() || undefined,
      });
      setFeedback(rating);
      setFeedbackDialogOpen(false);
      setFeedbackSaved(feedbackNote(result));
    } catch {
      setFeedbackError('Could not save feedback. Please try again.');
    } finally {
      setFeedbackSaving(false);
    }
  };

  // Chart utility functions
  const downloadChart = (imageSrc: string, altText: string) => {
    try {
      const link = document.createElement('a');
      link.href = imageSrc;
      link.download = `${altText.replace(/[^a-z0-9]/gi, '_').toLowerCase()}_chart.png`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      console.log('Chart downloaded:', altText);
    } catch (error) {
      console.error('Failed to download chart:', error);
      window.open(imageSrc, '_blank');
    }
  };

  const openChartModal = (imageSrc: string, altText: string) => {
    setEnlargedChart({ src: imageSrc, alt: altText });
  };

  const closeChartModal = () => {
    setEnlargedChart(null);
  };

  // Close the chart modal on Escape and prevent background scrolling.
  React.useEffect(() => {
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && enlargedChart) closeChartModal();
    };
    if (enlargedChart) {
      document.addEventListener('keydown', handleEscape);
      document.body.style.overflow = 'hidden'; // Prevent background scrolling
    }
    
    return () => {
      document.removeEventListener('keydown', handleEscape);
      document.body.style.overflow = 'unset';
    };
  }, [enlargedChart]);

  // Log for debugging
  if (citations && citations.length > 0) {
    console.log(
      `ChatBubble rendering with ${citations.length} citations:`,
      citations.map((c) => ({ id: c.id, title: c.title || c.document_name })),
    );
  }

  // Debug chart data
  if (chartData) {
    console.log('📊 ChatBubble received chart data:', {
      chartDataLength: chartData.length,
      chartFormat,
      chartType,
      chartDataPreview: chartData.substring(0, 50) + '...'
    });
  }

  // Debug markdown content for embedded charts (only log once per unique content)
  const contentHash = content.substring(0, 100); // Simple hash for deduplication
  if (content.includes('data:image/png;base64,') && !(window as any).loggedCharts?.has(contentHash)) {
    if (!(window as any).loggedCharts) (window as any).loggedCharts = new Set();
    (window as any).loggedCharts.add(contentHash);
    console.log('🖼️ Markdown image detected in content:', {
      contentLength: content.length,
      imageStart: content.indexOf('data:image/png;base64,'),
      imagePreview: content.substring(content.indexOf('data:image/png;base64,'), content.indexOf('data:image/png;base64,') + 50) + '...'
    });
  }
  const cleanedContent = useMemo(() => {
    let processed = content;

    // Debug: Check for base64 content before any processing
    if (processed.includes('data:image/png;base64,')) {
      console.log('📋 Raw content contains base64 before processing:', {
        hasBase64: true,
        base64Start: processed.indexOf('data:image/png;base64,'),
        base64Preview: processed.substring(processed.indexOf('data:image/png;base64,'), processed.indexOf('data:image/png;base64,') + 100) + '...'
      });
    }

    // Clean up service references
    if (content.includes('Service1.') || content.includes('Service2.')) {
      processed = processed.replace(/Service\d+\./g, '');
    }

    // Strip markdown directive/container markers (:::writing, :::note, etc.)
    // These are not supported by react-markdown + remarkGfm and render as raw text.
    processed = processed.replace(/^:::[\w-]*\s*$/gm, '');

    // Remove citation section from content if it will be rendered separately
    if (citations && citations.length > 0) {
      // Remove the citations section
      if (processed.includes('## 📚 Citations and References')) {
        processed = processed.split('## 📚 Citations and References')[0].trim();
      }

      // Remove legacy citation formats to avoid duplication
      // Match patterns like (Source: doc), (Reference: doc), etc.
      processed = processed.replace(/\((?:Source|Reference|From|Ref|Citation):?\s*([^)]+)\)/gi, '');

      // Remove standalone citation lines at the end of the content
      processed = processed.replace(/(?:Source|Reference|From|Ref|Citation)s?:[ \t]+([^\n]+)(?:\n|$)/gi, '');

      // Clean up any empty lines at the end
      processed = processed.replace(/\n+$/g, '');
    }

    // Debug: Check if base64 content survived processing
    if (content.includes('data:image/png;base64,') && processed.includes('data:image/png;base64,')) {
      console.log('✅ Base64 content survived cleanedContent processing');
    } else if (content.includes('data:image/png;base64,') && !processed.includes('data:image/png;base64,')) {
      console.log('❌ Base64 content was removed during cleanedContent processing!');
    }

    return processed.trim();
  }, [content, citations]);

  // Extract base64 images and direct chart links for rendering
  const base64Images = useMemo(() => {
    const images: Array<{src: string, alt: string}> = [];
    
    // Check for chartData prop as PRIMARY source (prevents duplicates)
    if (chartData) {
      console.log('📊 Using chart data from props (PRIMARY SOURCE - prevents duplicates):', {
        chartDataLength: chartData.length,
        chartFormat,
        chartType,
        chartDataPreview: chartData.substring(0, 50) + '...'
      });
      
      // Add chart from props as the ONLY source
      images.push({
        alt: chartType || 'Chart from props',
        src: `data:image/${chartFormat || 'png'};base64,${chartData}`
      });
      
      // IMPORTANT: Early return to prevent duplicate processing
      console.log('✅ Using props-based chart data exclusively - skipping content extraction to prevent duplicates');
      return images;
    }
    
    // FALLBACK: Only extract from content if no chartData props available
    console.log('🔍 No chart props found, extracting from content as fallback...');
    
    // NEW: Enhanced detection for backend-generated charts (matplotlib, seaborn, etc.)
    const chartLinkPatterns = [
      /📊\s*([^-\n]+)\s*-\s*\(Rendered below\)/gi,
      /📊\s*([^-\n]+)\s*-\s*\([^)]*below[^)]*\)/gi,
      /Here's a chart[^:]*:\s*📊\s*([^\n]+)/gi,
      /chart showing[^:]*:\s*📊\s*([^\n]+)/gi,
      /Visual Chart:\s*([^\n]+)/gi,
      /Here's the chart:\s*([^\n]+)/gi
    ];
    
    const allImageUrls = [
      // Base64 data URLs only — all other image URLs (docs, CDN, backend charts)
      // are rendered inline by the markdown img handler and should NOT be extracted here
      ...(content.match(/data:image\/[^;]+;base64,[A-Za-z0-9+/=]+/g) || [])
    ];
    
    // Remove duplicates
    const uniqueImageUrls = [...new Set(allImageUrls)];
    
    console.log('🔍 Backend chart detection:', {
      totalUrls: uniqueImageUrls.length,
      urlTypes: {
        standardImages: uniqueImageUrls.filter(url => /\.(png|jpg|jpeg|gif|svg|webp)$/i.test(url)).length,
        base64: uniqueImageUrls.filter(url => url.startsWith('data:image/')).length,
        cloudStorage: uniqueImageUrls.filter(url => /blob\.core\.windows\.net|s3.*\.amazonaws\.com|storage\.googleapis\.com/.test(url)).length
      },
      urls: uniqueImageUrls.slice(0, 3) // Show first 3 URLs for debugging
    });
    
    // Add all detected image URLs (these come from backend tools like matplotlib)
    uniqueImageUrls.forEach((imageUrl, index) => {
      const isBase64 = imageUrl.startsWith('data:image/');
      
      const urlType = isBase64 ? 'base64' : 
                     imageUrl.includes('blob.core.windows.net') ? 'Azure' :
                     imageUrl.includes('amazonaws.com') ? 'AWS' :
                     imageUrl.includes('googleapis.com') ? 'Google Cloud' : 
                     imageUrl.includes('microsoft.com') ? 'Microsoft Docs' : 'Direct URL';
      
      console.log(`📊 Adding backend chart ${index + 1} (${urlType}):`, imageUrl.substring(0, 100) + '...');
      
      // Use the URL directly — let the browser handle CORS.
      // The onError handler on the <img> will hide it if it fails.
      images.push({
        alt: `Chart ${index + 1} (${urlType})`,
        src: imageUrl
      });
    });
    
    chartLinkPatterns.forEach((pattern, patternIndex) => {
      let match;
      while ((match = pattern.exec(content)) !== null) {
        const chartTitle = match[1]?.trim() || `Chart ${images.length + 1}`;
        console.log(`📊 Detected HARIS chart reference (pattern ${patternIndex + 1}):`, {
          title: chartTitle,
          fullMatch: match[0],
          contentAround: content.substring(Math.max(0, match.index - 50), match.index + match[0].length + 50)
        });
        
        // Only add placeholder if we haven't already added direct URLs
        if (uniqueImageUrls.length === 0) {
          images.push({
            alt: chartTitle,
            src: 'data:image/svg+xml;base64,' + btoa(`
              <svg xmlns="http://www.w3.org/2000/svg" width="400" height="200" viewBox="0 0 400 200">
                <rect width="400" height="200" fill="#f8f9fa" stroke="#dee2e6" stroke-width="2" rx="8"/>
                <text x="200" y="80" text-anchor="middle" fill="#6c757d" font-family="Arial, sans-serif" font-size="14">
                  ${chartTitle}
                </text>
                <text x="200" y="105" text-anchor="middle" fill="#6c757d" font-family="Arial, sans-serif" font-size="12">
                  Chart detected but not yet converted to base64
                </text>
                <text x="200" y="125" text-anchor="middle" fill="#495057" font-family="Arial, sans-serif" font-size="11">
                  HARIS provided a direct link - conversion needed
                </text>
                <circle cx="50" cy="150" r="8" fill="#007bff"/>
                <circle cx="120" cy="130" r="8" fill="#28a745"/>
                <circle cx="190" cy="140" r="8" fill="#ffc107"/>
                <circle cx="260" cy="120" r="8" fill="#dc3545"/>
                <circle cx="330" cy="160" r="8" fill="#6f42c1"/>
              </svg>
            `)
          });
        }
      }
    });
    
    // Multiple regex patterns to catch different formats
    const patterns = [
      /!\[([^\]]*)\]\((data:image\/[^;]+;base64,[^)]+)\)/g,  // Standard markdown
      /\[([^\]]*)\]\s*\((data:image\/[^;]+;base64,[^)]+)\)/g,  // Markdown without !
      /(data:image\/png;base64,[A-Za-z0-9+/=]+)/g,        // Raw base64 URLs - PNG specific
      /(data:image\/[^;\s]+;base64,[A-Za-z0-9+/=]{100,})/g // Any image format with long base64
    ];
    
    // Also search for any occurrence of base64 data in the content
    const base64Matches = content.match(/data:image\/[^;]+;base64,[A-Za-z0-9+/=]+/g);
    if (base64Matches) {
      console.log('🔍 Found raw base64 matches:', base64Matches.length);
      base64Matches.forEach((match, index) => {
        images.push({
          alt: `Chart ${index + 1}`,
          src: match
        });
        console.log(`✅ Added raw base64 match ${index + 1}:`, {
          srcLength: match.length,
          srcPreview: match.substring(0, 50) + '...'
        });
      });
    }
    
    patterns.forEach((regex, index) => {
      let match;
      const patternName = ['Standard markdown', 'Markdown without !', 'Raw base64'][index];
      
      while ((match = regex.exec(content)) !== null) {
        const alt = match[1] || 'Chart';
        const src = match[2] || match[1];  // For raw URLs, the data is in match[1]
        
        // Enhanced debugging for base64 data
        console.log(`🎯 ${patternName} - Extracted base64 image:`, {
          alt,
          srcLength: src.length,
          srcPreview: src.substring(0, 50) + '...',
          isValidDataUrl: src.startsWith('data:image/'),
          hasBase64: src.includes('base64,'),
          base64DataLength: src.split('base64,')[1]?.length || 0,
          imageFormat: src.match(/data:image\/([^;]+)/)?.[1] || 'unknown'
        });
        
        // Validate the base64 data
        try {
          const base64Data = src.split('base64,')[1];
          if (base64Data && base64Data.length > 100) {
            images.push({ alt, src });
            console.log(`✅ Valid base64 image added to render queue from ${patternName}`);
          } else {
            console.error(`❌ Invalid base64 data from ${patternName} - too short or missing:`, base64Data?.length);
          }
        } catch (error) {
          console.error(`❌ Error validating base64 data from ${patternName}:`, error);
        }
      }
    });
    
    console.log(`📊 Total base64 images to render: ${images.length}`);
    return images;
  }, [content, chartData, chartFormat, chartType]);

  // Remove base64 images and direct chart URLs from markdown content to prevent duplication
  const contentWithoutBase64Images = useMemo(() => {
    let processed = cleanedContent;
    
    // Remove direct chart URLs that we've extracted to prevent duplication
    if (base64Images.length > 0) {
      base64Images.forEach((image, index) => {
        if (!image.src.startsWith('data:image/')) {
          // This is a direct URL, remove it from content
          const urlToRemove = image.src;
          console.log(`🔄 Removing direct URL ${index + 1} from content:`, urlToRemove.substring(0, 80) + '...');
          
          // Remove the URL in various markdown formats
          processed = processed.replace(new RegExp(`!\\[([^\\]]*)\\]\\(\\s*${urlToRemove.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\)`, 'g'), '');
          processed = processed.replace(new RegExp(`\\[([^\\]]*)\\]\\s*\\(\\s*${urlToRemove.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\)`, 'g'), '');
          // Also remove raw URLs
          processed = processed.replace(new RegExp(urlToRemove.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'g'), '');
        }
      });
    }
    
    // Always try to remove base64 content regardless of extraction method
    if (processed.includes('data:image/')) {
      // Enhanced replacement patterns to catch more formats
      const replacements = [
        { pattern: /!\[([^\]]*)\]\(data:image\/[^;]+;base64,[^)]+\)/g, name: 'Standard markdown' },
        { pattern: /\[([^\]]*)\]\s*\(data:image\/[^;]+;base64,[^)]+\)/g, name: 'Markdown without !' },
        { pattern: /data:image\/png;base64,[A-Za-z0-9+/=]+/g, name: 'Raw base64 PNG' },
        { pattern: /data:image\/[^;\s]+;base64,[A-Za-z0-9+/=]{100,}/g, name: 'Raw base64 any format' },
        // Additional patterns for different formats
        { pattern: /!\[([^\]]*)\]\s*\(\s*data:image[^)]+\)/g, name: 'Markdown with spaces' },
        { pattern: /\[([^\]]*)\]\s*\(\s*data:image[^)]+\)/g, name: 'Brackets with spaces' }
      ];
      
      replacements.forEach(({ pattern, name }) => {
        const matches = [...processed.matchAll(pattern)];
        if (matches.length > 0) {
          console.log(`🔄 Replacing ${matches.length} ${name} patterns`);
          processed = processed.replace(pattern, (match, alt) => {
            const placeholder = `📊 **Chart: ${alt || 'Resource Cost Outliers Chart'}** _(Chart rendered below)_`;
            console.log(`   Replaced: ${match.substring(0, 100)}... -> ${placeholder}`);
            return placeholder;
          });
        }
      });
      
      // Fallback: Remove any remaining standalone base64 data URLs
      if (processed.includes('data:image/')) {
        console.log('🔄 Applying fallback base64 removal...');
        processed = processed.replace(/data:image\/[^;\s]+;base64,[A-Za-z0-9+/=]+/g, '📊 **Chart** _(Rendered below)_');
      }
      
      console.log('✅ Content processing complete, remarkGfm will handle other markdown features');
    }
    
    return processed;
  }, [cleanedContent, base64Images]);

  const jsonTable = role === 'user' ? tryRenderJsonTable(cleanedContent) : null;

  // Shared ReactMarkdown components config — used by all text segments
  const markdownComponents: Record<string, React.ComponentType<any>> = useMemo(() => ({
    // eslint-disable-next-line @typescript-eslint/no-unused-vars -- strip mdast node from the DOM anchor
    a: ({ node, ...props }: any) => {
      const link = resolveDownloadLink(props.href, window.location.origin, env.BACKEND_URL || '');
      return (
        <a {...props} href={link.href} target="_blank" rel="noopener noreferrer">
          {link.filename ? `Download ${link.filename}` : props.children}
        </a>
      );
    },
    // eslint-disable-next-line @typescript-eslint/no-unused-vars -- strip mdast node so it is not spread onto <img>
    img: ({ node, ...props }: any) => {
      let imageSrc = props.src || '';
      const backendUrl = env.BACKEND_URL || '';
      const isRelativeBackendUrl = imageSrc.startsWith('/static/');
      if (isRelativeBackendUrl) {
        imageSrc = backendUrl ? `${backendUrl}${imageSrc}` : imageSrc;
      }
      const isResourceGraphIcon = imageSrc === '/Resource-Graph-Explorer.svg' && props.alt === 'Resource Graph Explorer';
      const isAdxIcon = imageSrc === '/adx.png' && props.alt === 'Azure Data Explorer';
      const isBase64Chart = imageSrc?.startsWith('data:image/') && imageSrc?.includes('base64,');
      const isBackendChart = isRelativeBackendUrl || imageSrc?.includes('/static/charts/');
      const isCdnTransformedChart = imageSrc?.includes('/api/proxy/image');

      // MCP Apps: find matching resourceUri for this image
      const matchedResourceUri = Object.keys(mcpUiResources).find(key =>
        imageSrc.includes(key) || key.includes(imageSrc)
      );
      const resourceUri = matchedResourceUri ? mcpUiResources[matchedResourceUri] : undefined;
      const mcpExtra = matchedResourceUri ? mcpUiData[matchedResourceUri] : undefined;

      if (isBlockedChartUrl(imageSrc, window.location.origin, backendUrl)) {
        return <span>External chart blocked.</span>;
      }
      if (isResourceGraphIcon || isAdxIcon) {
        return <img {...props} style={{ width: '30px', height: '18px', display: 'inline', verticalAlign: 'middle' }} />;
      }
      if (isBase64Chart) {
        return (
          <div className="backend-chart-container" style={{ margin: '16px 0', textAlign: 'center', isolation: 'isolate', contain: 'style layout paint', colorScheme: 'normal' }}>
            <img {...props} style={{ maxWidth: '100%', height: 'auto', borderRadius: '6px', border: '1px solid #e0e0e0', boxShadow: '0 2px 8px rgba(0,0,0,0.1)', display: 'block', margin: '0 auto', filter: 'none', imageRendering: 'auto', mixBlendMode: 'normal', isolation: 'isolate', transform: 'none', opacity: '1', objectFit: 'contain' as const }} draggable={false} loading="lazy" decoding="async" />
          </div>
        );
      }
      if (isCdnTransformedChart) {
        // URL is already proxied (/api/proxy/image?url=...) by the backend
        const chartUrl = imageSrc.includes('/api/proxy/image')
          ? (backendUrl ? `${backendUrl}${imageSrc}` : imageSrc)
          : `${backendUrl}/api/proxy/image?url=${encodeURIComponent(imageSrc)}`;
        const staticChart = (
          <div className="backend-chart-container" style={{ margin: '16px 0', textAlign: 'center', isolation: 'isolate' }}>
            <img
              src={chartUrl}
              alt={props.alt || 'Chart'}
              style={{ maxWidth: '100%', height: 'auto', borderRadius: '6px', border: '1px solid #e0e0e0', boxShadow: '0 2px 8px rgba(0,0,0,0.1)', display: 'block', margin: '0 auto', cursor: 'pointer' }}
              loading="lazy"
              decoding="async"
              onClick={() => openChartModal(chartUrl, props.alt || 'Chart')}
            />
            <div style={{ marginTop: '8px', display: 'flex', gap: '8px', justifyContent: 'center' }}>
              <button onClick={() => downloadChart(chartUrl, props.alt || 'Chart')} style={{ padding: '4px 12px', borderRadius: '6px', border: '1px solid #e0e0e0', background: 'var(--surface, #fff)', cursor: 'pointer', fontSize: '13px', display: 'flex', alignItems: 'center', gap: '4px' }}>
                <ArrowDownload24Regular style={{ width: 16, height: 16 }} /> Download
              </button>
              <button onClick={() => openChartModal(chartUrl, props.alt || 'Chart')} style={{ padding: '4px 12px', borderRadius: '6px', border: '1px solid #e0e0e0', background: 'var(--surface, #fff)', cursor: 'pointer', fontSize: '13px', display: 'flex', alignItems: 'center', gap: '4px' }}>
                <ZoomIn24Regular style={{ width: 16, height: 16 }} /> Zoom
              </button>
            </div>
          </div>
        );
        if (resourceUri) {
          return (
            <div className="backend-chart-container" style={{ margin: '16px 0', isolation: 'isolate' }}>
              <McpAppFrame resourceUri={resourceUri} onUserSelection={onMcpSelection} onToolCall={onMcpToolCall} inlineHtml={mcpExtra?.html} fallbackContent={staticChart} toolInput={mcpExtra?.toolInput} toolResult={mcpExtra?.toolResult} resourceMeta={mcpExtra?.meta} />
            </div>
          );
        }
        return staticChart;
      }
      // Static chart image element — used as primary render or as fallback for McpAppFrame
      const staticChartImg = (
        <img src={imageSrc} alt={props.alt || 'Chart'} style={{ maxWidth: '100%', height: 'auto', borderRadius: '6px', border: '1px solid #e0e0e0', boxShadow: '0 2px 8px rgba(0,0,0,0.1)', display: 'block', margin: '0 auto' }} loading="lazy" decoding="async" />
      );

      if (isBackendChart || /\/(?:api\/)?charts\/[0-9a-f-]{8,}(?:\.png)?(?:[?#]|$)/i.test(imageSrc)) {
        // MCP App first, static chart as fallback
        if (resourceUri) {
          return (
            <div className="backend-chart-container" style={{ margin: '16px 0', isolation: 'isolate' }}>
              <McpAppFrame resourceUri={resourceUri} onUserSelection={onMcpSelection} onToolCall={onMcpToolCall} inlineHtml={mcpExtra?.html} fallbackContent={staticChartImg} toolInput={mcpExtra?.toolInput} toolResult={mcpExtra?.toolResult} resourceMeta={mcpExtra?.meta} />
            </div>
          );
        }
        return (
          <div className="backend-chart-container" style={{ margin: '16px 0', textAlign: 'center', isolation: 'isolate' }}>
            {staticChartImg}
          </div>
        );
      }
      // Generic images: MCP App first if available, static image as fallback
      if (resourceUri) {
        return <McpAppFrame resourceUri={resourceUri} onUserSelection={onMcpSelection} onToolCall={onMcpToolCall} inlineHtml={mcpExtra?.html} fallbackContent={<img {...props} src={imageSrc} style={{ maxWidth: '100%', borderRadius: 6, marginTop: 8 }} alt={props.alt || 'image'} />} toolInput={mcpExtra?.toolInput} toolResult={mcpExtra?.toolResult} resourceMeta={mcpExtra?.meta} />;
      }
      return <img {...props} src={imageSrc} style={{ maxWidth: '100%', borderRadius: 6, marginTop: 8 }} alt={props.alt || 'image'} />;
    },
    pre: ({ children, node }: any) => {
      // Block code rendering — all fenced code blocks flow through here
      const codeNode = node?.children?.[0];
      const classNames = codeNode?.properties?.className || [];
      const langMatch = classNames.find?.((c: string) => c?.startsWith?.('language-'));
      const language = langMatch ? langMatch.replace('language-', '') : '';

      // Extract raw text from hast for the copy button
      const extractText = (n: any): string => {
        if (!n) return '';
        if (n.type === 'text') return n.value || '';
        if (n.children) return n.children.map(extractText).join('');
        return '';
      };
      const codeText = extractText(codeNode || node).replace(/\n$/, '');

      // JSON table special rendering
      if (language === 'json') {
        try {
          const parsed = JSON.parse(codeText);
          if (parsed && typeof parsed === 'object' && typeof parsed.summary === 'string' && Array.isArray(parsed.preview)) {
            const headers = Object.keys(parsed.preview[0] || {});
            return (
              <div style={{ margin: '1em 0' }}>
                <div style={{ marginBottom: '1em' }}><strong>Summary</strong><p>{parsed.summary}</p></div>
                <div className="jzy-table-wrap">
                  <table className="jzy-table">
                    <thead><tr>{headers.map((h: string) => <th key={h}>{h}</th>)}</tr></thead>
                    <tbody>{parsed.preview.map((row: any, i: number) => <tr key={i}>{headers.map((h: string) => <td key={h}>{String(row[h] ?? '')}</td>)}</tr>)}</tbody>
                  </table>
                </div>
              </div>
            );
          }
        // eslint-disable-next-line @typescript-eslint/no-unused-vars
        } catch (e) { /* fall through to normal code block */ }
      }

      return (
        <div className="jzy-code-wrapper">
          <div className="jzy-code-header">
            <span>{language || 'code'}</span>
            <button className="jzy-code-copy-btn" onClick={() => { navigator.clipboard.writeText(codeText); }} aria-label="Copy code">
              <Copy24Regular style={{ width: 14, height: 14 }} /> Copy
            </button>
          </div>
          <pre className="jzy-code-block">{children}</pre>
        </div>
      );
    },
    code: ({ className, children }: any) => {
      // Inline code only — block code is rendered by the pre handler above
      return <code className={className}>{children}</code>;
    },
    details: ({ children }: any) => <details style={{ marginTop: 8 }}>{children}</details>,
    summary: ({ children }: any) => <summary style={{ cursor: 'pointer', fontWeight: 600 }}>{children}</summary>,
    table: ({ children, node }: any) => {
      // Build a column-name → cell-node map so the td override can render
      // typed cells (confidence badge, driver share bar, correlated change tag).
      const ctx = buildTableContext(node);
      return (
        <MarkdownTableContext.Provider value={ctx}>
          <div className="jzy-table-wrap">
            <table className="jzy-table">{children}</table>
          </div>
        </MarkdownTableContext.Provider>
      );
    },
    thead: ({ children }: any) => <thead>{children}</thead>,
    tbody: ({ children }: any) => <tbody>{children}</tbody>,
    tr: ({ children }: any) => <tr>{children}</tr>,
    th: ({ children }: any) => <th>{children}</th>,
    td: ({ children, ...props }: any) => {
      const text = String(props.node?.children?.[0]?.type === 'text' ? props.node.children[0].value : children ?? '');
      const trimmed = text.trim();
      // react-markdown renders 	d as a component, so the hook runs in render scope.
      // eslint-disable-next-line react-hooks/rules-of-hooks
      const ctx = React.useContext(MarkdownTableContext);
      let columnName: string | undefined;
      if (ctx && props.node) {
        const idx = ctx.cellColumnIndex.get(props.node);
        if (idx !== undefined && idx < ctx.columns.length) {
          columnName = normalizeColumnName(ctx.columns[idx]);
        }
      }

      // Typed cell renderers — keyed by normalised column name.
      if (columnName) {
        if (columnName === 'detection confidence' || columnName === 'confidence') {
          return (
            <td>
              <ConfidenceBadge level={parseConfidenceLevel(trimmed)} compact />
            </td>
          );
        }
        if (columnName === 'driver share' || columnName === 'share') {
          const pct = parsePercent(trimmed);
          if (pct !== null) {
            return (
              <td>
                <span className="jzy-driver-share-bar">
                  <span className="jzy-driver-share-track">
                    <span
                      className="jzy-driver-share-fill"
                      style={{ width: `${pct}%` }}
                      aria-hidden="true"
                    />
                  </span>
                  <span className="jzy-driver-share-label">{pct.toFixed(0)}%</span>
                </span>
              </td>
            );
          }
        }
        if (columnName === 'correlated change' || columnName === 'change') {
          return (
            <td>
              <span className="correlated-change">{children}</span>
            </td>
          );
        }
      }

      const isNumeric = /^[\s$€£¥₹]*[\d,.]+[%]?\s*$/.test(trimmed);
      const isLongText = trimmed.length > 50;
      return (
        <td className={isLongText ? 'jzy-td-wrap' : isCompactValue(trimmed) ? 'jzy-td-compact' : undefined} data-align={isNumeric ? 'right' : undefined} style={isNumeric ? { textAlign: 'right', fontVariantNumeric: 'tabular-nums' } : undefined}>
          {typeof children === 'string' ? withBreakHints(children) : children}
        </td>
      );
    },
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }), [JSON.stringify(mcpUiResources), onMcpSelection, onMcpToolCall]);

  return (
    <div className={contentOnly ? 'agent-report-content' : `jzy-chat-bubble ${isUser ? 'jzy-user' : 'jzy-agent'}`}>
      {!contentOnly && <div className="jzy-chat-meta">
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', width: '100%' }}>
          <span className={`jzy-chat-role jzy-tag-${role}`}>
            {isUser ? (
              'You'
            ) : (
              <>
                {agentIcons[agent] ? (
                  <span className="jzy-agent-avatar">
                    <img 
                      src={agentIcons[agent]} 
                      alt={agent} 
                      className="jzy-agent-avatar-img"
                    />
                  </span>
                ) : (
                  agentEmojis[agent] ? `${agentEmojis[agent]} ` : ''
                )}
                {agent}
              </>
            )}
          </span>
          
          {/* AG-UI inspired: Message action buttons for agent messages */}
          {!isUser && (
            <div style={{ display: 'flex', alignItems: 'center', gap: '2px' }}>
              {/* Copy button */}
              <Button
                appearance="subtle"
                size="small"
                onClick={() => {
                  navigator.clipboard.writeText(content).then(() => {
                    setCopied(true);
                    setTimeout(() => setCopied(false), 2000);
                  });
                }}
                disabled={!content.trim()}
                aria-label={copied ? 'Copied!' : 'Copy message'}
                title={copied ? 'Copied!' : 'Copy to clipboard'}
                style={{
                  minWidth: '28px',
                  width: '28px',
                  height: '28px',
                  borderRadius: '50%',
                  color: copied ? '#22c55e' : '#5f6368',
                  transition: 'color 0.2s ease'
                }}
              >
                {copied ? <Checkmark24Regular style={{ width: '14px', height: '14px' }} /> : <Copy24Regular style={{ width: '14px', height: '14px' }} />}
              </Button>
              {reply !== null && <>
              <Button
                appearance="subtle"
                size="small"
                onClick={() => void submitFeedback('up')}
                disabled={!reply || !onFeedback || feedbackSaving}
                aria-label="Helpful"
                aria-pressed={feedback === 'up'}
                title={onFeedback ? 'This was helpful' : 'Feedback is available in live chat'}
                style={{
                  minWidth: '28px',
                  width: '28px',
                  height: '28px',
                  borderRadius: '50%',
                  color: feedback === 'up' ? '#22c55e' : '#5f6368',
                  transition: 'color 0.2s ease'
                }}
              >
                <ThumbLike24Regular style={{ width: '14px', height: '14px' }} />
              </Button>
              <Button
                appearance="subtle"
                size="small"
                onClick={() => {
                  if (!onFeedback) return;
                  setFeedbackCategory('');
                  setFeedbackError('');
                  setFeedbackDialogOpen(true);
                }}
                disabled={!reply || !onFeedback || feedbackSaving}
                aria-label="Not helpful"
                aria-pressed={feedback === 'down'}
                title={onFeedback ? 'Tell us what was wrong' : 'Feedback is available in live chat'}
                style={{
                  minWidth: '28px',
                  width: '28px',
                  height: '28px',
                  borderRadius: '50%',
                  color: feedback === 'down' ? '#ef4444' : '#5f6368',
                  transition: 'color 0.2s ease'
                }}
              >
                <ThumbDislike24Regular style={{ width: '14px', height: '14px' }} />
              </Button>
              </>}
              {onFeedback && feedbackSaved && <span className="jzy-feedback-status" role="status">{feedbackSaved}</span>}
              {onFeedback && feedbackError && !feedbackDialogOpen && <span className="jzy-feedback-error" role="alert">Feedback was not saved</span>}
              {/* Speaker button */}
              {onSpeak && (
                <Button
                  appearance="subtle"
                  size="small"
                  onClick={() => isSpeaking ? onStopSpeaking?.() : onSpeak(content)}
                  disabled={!content.trim()}
                  aria-label={isSpeaking ? "Stop speaking" : "Read message aloud"}
                  style={{
                    minWidth: '28px',
                    width: '28px',
                    height: '28px',
                    borderRadius: '50%',
                    color: isSpeaking ? '#ff4444' : '#5f6368'
                  }}
                >
                  {isSpeaking ? <SpeakerMute24Regular style={{ width: '14px', height: '14px' }} /> : <Speaker224Regular style={{ width: '14px', height: '14px' }} />}
                </Button>
              )}
            </div>
          )}
        </div>
        {feedbackDialogOpen && onFeedback && (
          <form
            className="jzy-feedback-form"
            data-testid="feedback-form"
            aria-labelledby={`${feedbackFormId}-title`}
            onSubmit={event => {
              event.preventDefault();
              if (feedbackCategory) void submitFeedback('down', feedbackCategory, feedbackReason);
            }}
          >
            <h3 id={`${feedbackFormId}-title`}>What could be better?</h3>
            <p>Choose the main issue. Your note is optional and helps us improve Haris.</p>
            <label className="jzy-feedback-label" htmlFor={`${feedbackFormId}-category`}>Reason</label>
            <select
              id={`${feedbackFormId}-category`}
              className="jzy-feedback-select"
              value={feedbackCategory}
              onChange={event => setFeedbackCategory(event.target.value as MessageFeedbackCategory | '')}
              required
            >
              <option value="">Choose a reason</option>
              <option value="incorrect">Incorrect answer</option>
              <option value="incomplete">Missing important detail</option>
              <option value="unclear">Hard to understand</option>
              <option value="irrelevant">Did not answer my question</option>
              <option value="outdated">Outdated information</option>
              <option value="unsafe">Unsafe or inappropriate</option>
              <option value="other">Other</option>
            </select>
            <label className="jzy-feedback-label" htmlFor={`${feedbackFormId}-detail`}>Additional detail (optional)</label>
            <textarea
              id={`${feedbackFormId}-detail`}
              className="jzy-feedback-textarea"
              value={feedbackReason}
              onChange={event => setFeedbackReason(event.target.value.slice(0, 1000))}
              maxLength={1000}
              rows={3}
            />
            {feedbackError && <p className="jzy-feedback-error" role="alert">{feedbackError}</p>}
            <div className="jzy-feedback-form-actions">
              <Button type="button" appearance="subtle" onClick={() => setFeedbackDialogOpen(false)} disabled={feedbackSaving}>Cancel</Button>
              <Button type="submit" appearance="primary" disabled={!feedbackCategory || feedbackSaving}>
                {feedbackSaving ? 'Sending…' : 'Send feedback'}
              </Button>
            </div>
          </form>
        )}
      </div>}
      <div className="jzy-chat-content">
        <AnomalySummaryBanner summary={anomalySummary} confidence={anomalyConfidence} />
        {jsonTable ? (
          jsonTable
        ) : (
          <>
            {/* Render interleaved content segments: text → markdown, block → GenerativeUI */}
            {segments.length > 0 ? (
              segments.map((seg, segIdx) =>
                seg.kind === 'text' ? (
                  <ReactMarkdown
                    key={`seg-${segIdx}`}
                    children={seg.text}
                    remarkPlugins={[remarkGfm, [remarkMath, { singleDollarTextMath: false }], remarkAutoCode]}
                    rehypePlugins={[[rehypeHighlight, { detect: true }], rehypeKatex]}
                    components={markdownComponents}
                  />
                ) : (
                  <GenerativeUI key={`seg-${segIdx}`} block={seg.block} />
                )
              )
            ) : (
              <ReactMarkdown
                children={contentWithoutBase64Images}
                remarkPlugins={[remarkGfm, [remarkMath, { singleDollarTextMath: false }], remarkAutoCode]}
                rehypePlugins={[[rehypeHighlight, { detect: true }], rehypeKatex]}
                components={markdownComponents}
              />
            )}

          {Object.entries(mcpUiResources)
            .filter(([key]) => !content.includes(key))
            .map(([key, resourceUri]) => {
              const mcpExtra = mcpUiData[key];
              const toolResultContent = typeof mcpExtra?.toolResult?.content === 'string'
                ? mcpExtra.toolResult.content
                : Array.isArray(mcpExtra?.toolResult?.content)
                  ? mcpExtra.toolResult.content.map((item: unknown) => typeof item === 'object' && item !== null && 'text' in item ? String((item as { text?: unknown }).text || '') : '').join('\n')
                  : '';
              const chartUrl = /https?:\/\/[^\s'"}\]]+|\/api\/(?:charts\/|proxy\/image\?url=)[^\s'"}\]]+/i.exec(toolResultContent)?.[0]
                || (/^https?:\/\/[^\s]+$|^\/api\/(?:charts\/|proxy\/image\?url=)/i.test(key) ? key : undefined);
              if (chartUrl && isBlockedChartUrl(chartUrl, window.location.origin, env.BACKEND_URL || '')) {
                return <span key={`mcp-chart-${key}`}>External chart blocked.</span>;
              }
              const staticFallback = chartUrl ? (
                <img
                  src={chartUrl}
                  alt="Chart"
                  loading="lazy"
                  decoding="async"
                  style={{ maxWidth: '100%', height: 'auto', borderRadius: '6px', display: 'block', margin: '16px auto' }}
                />
              ) : null;
              return (
                <div key={`mcp-chart-${key}`} className="backend-chart-container" style={{ margin: '16px 0', isolation: 'isolate' }}>
                  <McpAppFrame
                    resourceUri={resourceUri}
                    onUserSelection={onMcpSelection} onToolCall={onMcpToolCall} inlineHtml={mcpExtra?.html}
                    fallbackContent={staticFallback}
                    toolInput={mcpExtra?.toolInput}
                    toolResult={mcpExtra?.toolResult}
                    resourceMeta={mcpExtra?.meta}
                  />
                </div>
              );
            })}
          
          {/* MCP Apps: Non-chart standalone UIs (e.g., ask_user_choice) now render as native chips above input bar in ChatWindow */}

          {/* Render extracted base64 images - React optimized */}
          {base64Images.length > 0 && (
            <section role="group" aria-label="Charts and visualizations">
              <div style={{ 
                marginTop: '16px', 
                padding: '8px', 
                backgroundColor: isDark ? '#1e2a3a' : '#f0f8ff', 
                borderRadius: '4px', 
                fontSize: '12px',
                color: isDark ? '#e8eaed' : 'inherit',
                border: isDark ? '1px solid #3c4043' : '1px solid #d0e7ff'
              }}>
                📊 Displaying {base64Images.length} chart{base64Images.length > 1 ? 's' : ''}
              </div>
              {base64Images.map((image, index) => {
                // Generate stable key from image content
                const imageKey = `chart-${index}-${image.src.slice(-20)}`;
                
                return (
                  <figure 
                    key={imageKey} 
                    className="backend-chart-container"
                    style={{ 
                      margin: '16px 0', 
                      textAlign: 'center',
                      padding: '8px',
                      backgroundColor: isDark ? '#303134' : '#fafafa',
                      borderRadius: '8px',
                      // CRITICAL: Complete CSS isolation for backend charts
                      filter: 'none !important',
                      isolation: 'isolate',
                      colorScheme: 'normal',
                      contain: 'style layout paint',
                      // Prevent any CSS cascade interference
                      position: 'relative',
                      zIndex: 'auto',
                      // Reset any inherited transformations
                      transform: 'none',
                      transformStyle: 'flat'
                    }}
                    // Prevent context menu on charts to maintain integrity
                    onContextMenu={(e) => e.preventDefault()}
                  >
                    {/* Chart interaction buttons */}
                    <div style={{
                      position: 'absolute',
                      top: '12px',
                      right: '12px',
                      display: 'flex',
                      gap: '4px',
                      zIndex: 10,
                      opacity: 0.8,
                      transition: 'opacity 0.2s ease'
                    }}
                    onMouseEnter={(e) => (e.currentTarget.style.opacity = '1')}
                    onMouseLeave={(e) => (e.currentTarget.style.opacity = '0.8')}
                    >
                      <Button
                        appearance="subtle"
                        size="small"
                        onClick={() => downloadChart(image.src, image.alt || `Chart_${index + 1}`)}
                        aria-label="Download chart"
                        title="Download chart as PNG"
                        style={{
                          minWidth: '28px',
                          width: '28px',
                          height: '28px',
                          borderRadius: '50%',
                          backgroundColor: isDark ? 'rgba(48, 49, 52, 0.9)' : 'rgba(255, 255, 255, 0.9)',
                          border: isDark ? '1px solid rgba(255, 255, 255, 0.15)' : '1px solid rgba(0, 0, 0, 0.1)',
                          color: isDark ? '#9aa0a6' : '#5f6368'
                        }}
                      >
                        <ArrowDownload24Regular style={{ width: '14px', height: '14px' }} />
                      </Button>
                      <Button
                        appearance="subtle"
                        size="small"
                        onClick={() => openChartModal(image.src, image.alt || `Chart_${index + 1}`)}
                        aria-label="View chart fullscreen"
                        title="View chart in fullscreen"
                        style={{
                          minWidth: '28px',
                          width: '28px',
                          height: '28px',
                          borderRadius: '50%',
                          backgroundColor: isDark ? 'rgba(48, 49, 52, 0.9)' : 'rgba(255, 255, 255, 0.9)',
                          border: isDark ? '1px solid rgba(255, 255, 255, 0.15)' : '1px solid rgba(0, 0, 0, 0.1)',
                          color: isDark ? '#9aa0a6' : '#5f6368'
                        }}
                      >
                        <ZoomIn24Regular style={{ width: '14px', height: '14px' }} />
                      </Button>
                    </div>
                    <img 
                      src={image.src}
                      alt={image.alt || `Anomaly detection chart ${index + 1}`}
                      loading="lazy"
                      decoding="async"
                      referrerPolicy="no-referrer"
                      style={{ 
                        maxWidth: '100%', 
                        height: 'auto', 
                        borderRadius: '6px', 
                        border: isDark ? '1px solid #3c4043' : '1px solid #e0e0e0',
                        boxShadow: isDark ? '0 2px 8px rgba(0,0,0,0.3)' : '0 2px 8px rgba(0,0,0,0.1)',
                        display: 'block',
                        margin: '0 auto',
                        // CRITICAL: Complete backend chart styling preservation
                        filter: 'none !important',
                        imageRendering: 'auto',
                        colorAdjust: 'exact',
                        printColorAdjust: 'exact',
                        WebkitPrintColorAdjust: 'exact', // Safari support
                        // Prevent React/CSS from modifying the image
                        mixBlendMode: 'normal',
                        isolation: 'isolate',
                        // Additional protection against CSS inheritance
                        transform: 'none',
                        opacity: '1',
                        // Preserve original image characteristics
                        imageOrientation: 'none' as any,
                        objectFit: 'contain',
                        objectPosition: 'center'
                      }}
                      // Preserve original image quality and colors
                      draggable={false}
                      onLoad={(e) => {
                        const img = e.target as HTMLImageElement;
                        const isBase64 = image.src.startsWith('data:');
                        
                        // Ensure no CSS filters are applied that could change colors
                        img.style.filter = 'none';
                        img.style.imageRendering = 'auto';
                        
                        console.log(`✅ Chart ${index + 1} loaded with preserved styling:`, {
                          alt: image.alt,
                          type: isBase64 ? 'base64' : 'direct URL',
                          dimensions: `${img.naturalWidth}x${img.naturalHeight}`,
                          size: isBase64 ? `${(image.src.length / 1024).toFixed(1)}KB` : 'external',
                          url: isBase64 ? 'base64 data' : image.src,
                          stylingPreserved: true
                        });
                      }}
                      onError={(e) => {
                        const img = e.target as HTMLImageElement;
                        const isBase64 = image.src.startsWith('data:');
                        
                        console.error(`❌ Chart ${index + 1} failed to load:`, {
                          alt: image.alt,
                          type: isBase64 ? 'base64' : 'direct URL',
                          srcLength: image.src.length,
                          srcPrefix: image.src.substring(0, 100) + '...',
                          naturalDimensions: `${img.naturalWidth || 0}x${img.naturalHeight || 0}`,
                          currentSrc: img.currentSrc,
                          errorType: isBase64 ? 'base64_decode_error' : 'url_load_error'
                        });
                        
                        if (isBase64) {
                          // Validate base64 format
                          try {
                            const base64Match = image.src.match(/^data:image\/[^;]+;base64,(.+)$/);
                            if (base64Match) {
                              const base64Data = base64Match[1];
                              // Test base64 validity
                              atob(base64Data.substring(0, 100));
                              console.log('✅ Base64 format is valid');
                            } else {
                              console.error('❌ Invalid data URL format');
                            }
                          } catch (validationError) {
                            console.error('❌ Base64 validation failed:', validationError);
                          }
                        } else {
                          console.error(`❌ Chart ${index + 1} (direct URL) failed to load:`, {
                            alt: image.alt,
                            url: image.src.substring(0, 100) + '...'
                          });
                          // Hide the broken image and its container
                          const figure = img.closest('figure');
                          if (figure) {
                            (figure as HTMLElement).style.display = 'none';
                          }
                        }
                      }}
                    />
                    <figcaption style={{ 
                      fontSize: '12px', 
                      color: isDark ? '#9aa0a6' : '#666', 
                      marginTop: '8px', 
                      fontStyle: 'italic',
                      lineHeight: '1.4'
                    }}>
                      {image.alt || `Anomaly Detection Chart ${index + 1}`}
                    </figcaption>
                  </figure>
                );
              })}
            </section>
          )}
        
        {/* Chart Fullscreen Modal — rendered via portal to escape CSS containment */}
        {enlargedChart && createPortal(
          <div 
            style={{
              position: 'fixed',
              top: 0,
              left: 0,
              right: 0,
              bottom: 0,
              backgroundColor: 'rgba(0, 0, 0, 0.9)',
              zIndex: 10000,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: '20px',
              cursor: 'pointer'
            }}
            onClick={closeChartModal}
            role="dialog"
            aria-modal="true"
            aria-label="Chart fullscreen view"
          >
            {/* Close button */}
            <Button
              appearance="subtle"
              onClick={closeChartModal}
              aria-label="Close fullscreen view"
              style={{
                position: 'absolute',
                top: '20px',
                right: '20px',
                width: '40px',
                height: '40px',
                borderRadius: '50%',
                backgroundColor: 'rgba(255, 255, 255, 0.9)',
                color: '#333',
                zIndex: 10001
              }}
            >
              <Dismiss24Regular style={{ width: '20px', height: '20px' }} />
            </Button>
            
            {/* Download button in modal */}
            <Button
              appearance="subtle"
              onClick={(e) => {
                e.stopPropagation();
                downloadChart(enlargedChart.src, enlargedChart.alt);
              }}
              aria-label="Download chart"
              title="Download chart as PNG"
              style={{
                position: 'absolute',
                top: '20px',
                right: '80px',
                width: '40px',
                height: '40px',
                borderRadius: '50%',
                backgroundColor: 'rgba(255, 255, 255, 0.9)',
                color: '#333',
                zIndex: 10001
              }}
            >
              <ArrowDownload24Regular style={{ width: '20px', height: '20px' }} />
            </Button>
            
            {/* Enlarged chart */}
            <div 
              style={{
                maxWidth: '95vw',
                maxHeight: '95vh',
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center'
              }}
              onClick={(e) => e.stopPropagation()}
            >
              <img
                src={enlargedChart.src}
                alt={enlargedChart.alt}
                style={{
                  maxWidth: '100%',
                  maxHeight: '90vh',
                  objectFit: 'contain',
                  borderRadius: '8px',
                  boxShadow: '0 8px 32px rgba(0, 0, 0, 0.3)',
                  // Preserve backend chart styling in modal
                  filter: 'none !important',
                  imageRendering: 'auto',
                  colorAdjust: 'exact',
                  printColorAdjust: 'exact',
                  mixBlendMode: 'normal',
                  isolation: 'isolate'
                }}
                draggable={false}
              />
              <div style={{
                marginTop: '16px',
                color: 'white',
                fontSize: '14px',
                textAlign: 'center',
                maxWidth: '80%'
              }}>
                {enlargedChart.alt}
              </div>
              <div style={{
                marginTop: '8px',
                color: 'rgba(255, 255, 255, 0.7)',
                fontSize: '12px',
                textAlign: 'center'
              }}>
                Click outside to close • Press Esc to close
              </div>
            </div>
          </div>,
          document.body
        )}
        
        {sources.length > 0 && (
          <div className="jzy-chat-sources">
            <strong>📚 Sources:</strong>
            <ul>
              {sources.map((src, i) => (
                <li key={i}>
                  <a href={src} target="_blank" rel="noopener noreferrer">
                    [{i + 1}] {src}
                  </a>
                </li>
              ))}
            </ul>
          </div>
        )}{' '}
        {/* Render citations if available */}
        {citations && citations.length > 0 && (
          <div className="jzy-chat-citations">
            <CitationHandler content={cleanedContent} citations={citations} />
            {/* Debug info for citation data - only show in development */}
            {process.env.NODE_ENV === 'development' && (
              <div style={{ fontSize: '12px', padding: '8px', marginTop: '8px', backgroundColor: '#f0f0f0', borderRadius: '4px', border: '1px dashed #ccc' }}>
                <div>
                  <strong>Citation Debug:</strong> {citations.length} found
                </div>
                <div>
                  <strong>Fields:</strong> {citations.length > 0 ? Object.keys(citations[0]).join(', ') : 'none'}
                </div>
                <div style={{ maxHeight: '200px', overflow: 'auto', fontSize: '11px', marginTop: '4px', fontFamily: 'monospace' }}>
                  {citations.map((c, i) => (
                    <div key={i} style={{ marginBottom: '8px', padding: '4px', borderBottom: '1px dotted #ccc' }}>
                      <div>
                        <strong>
                          [{i + 1}] {c.document_name || c.title}
                        </strong>{' '}
                        (ID: {c.id})
                      </div>
                      {c.section && (
                        <div style={{ color: '#444' }}>
                          <strong>Section:</strong> {c.section}
                        </div>
                      )}
                      {c.filepath && (
                        <div style={{ color: '#444' }}>
                          <strong>Path:</strong> {c.filepath}
                        </div>
                      )}
                      {c.chunkId && (
                        <div style={{ color: '#444' }}>
                          <strong>Chunk:</strong> {c.chunkId}
                        </div>
                      )}
                      {c.content && (
                        <div style={{ marginTop: '4px', color: '#555', fontStyle: 'italic', padding: '4px', backgroundColor: '#f8f8f8', borderRadius: '2px', border: '1px solid #eee' }}>
                          <strong>Content:</strong> "{c.content.substring(0, 100)}..."
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
        </>
        )}
      </div>
      {/* AI disclaimer — per Microsoft Copilot UX: add friction at key moments */}
      {!isUser && !contentOnly && (
        <div className="jzy-ai-disclaimer">
          AI-generated content may be inaccurate. Verify important information.
        </div>
      )}
    </div>
  );
};

export default React.memo(ChatBubble);
