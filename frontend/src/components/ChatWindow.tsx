import { useState, useRef, useEffect, useMemo, useCallback } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import ChatBubble from './ChatBubble';
import type { AnomalySummaryPayload } from './AnomalySummaryBanner';
import type { ConfidenceLevel } from './ConfidenceBadge';
import TypingBubble from './TypingBubble';
import ContextUsageBar, { ContextUsage } from './ContextUsageBar';
import ThinkingSteps from './ThinkingSteps';
import { completeThinkingSteps, expireAwaitingApprovals, mergeThinkingSteps, reduceThinkingSteps } from '../utils/thinkingSteps';
import QuickSuggestions from './QuickSuggestions';
import ActionConfirmation, { type ApprovalAction } from './ActionConfirmation';
import { extractContentSegments } from '../utils/uiBlockParser';
import {
  getEmptyStateSuggestions,
  parseSuggestionEventPayload,
  type Suggestion,
} from '../utils/suggestionHelpers';
import { CopilotProvider, type ThinkingStep } from '../contexts/CopilotContext';
import './ChatWindow.css';
import { Send24Regular, Mic24Regular, MicOff24Regular } from '@fluentui/react-icons';
import { Citation, formatCitationsForMarkdown } from '../utils/citationUtils';
import { speechService } from '../services/speechService';
import env from '../config/env';
import { EventSourcePolyfill } from 'event-source-polyfill';
import McpAppFrame from './McpAppFrame';
import { callMcpAppTool } from '../api/mcpAppsApi';
import EvidenceDrawer from './EvidenceDrawer';
import { checkSession, broadcastSessionExpired } from '../utils/sessionManager';
import { setWorkInProgress } from '../utils/idleActivity';
import { useAuth } from '../contexts/AuthContext';
import { eventSourceHeaders } from '../auth/tokenProvider';
import { extractEvidence, isToolResultEvent, mergeEvidence, type EvidenceItem } from '../utils/evidence';
import { consumeChatPrefill } from '../api/harnessApi';
import type { InsightChatPrefill } from '../api/harnessApi';
import { messageFeedbackAPI, type ReplyIdentity } from '../services/api';
import { mcpServersApi } from '../api/platformApi';
import WeeklyDigestReady from './WeeklyDigestReady';
import { useFeatures } from '../contexts/FeatureContext';
import { Button, Menu, MenuItem, MenuList, MenuPopover, MenuTrigger } from '@fluentui/react-components';
import { ArrowRight16Regular, Cloud20Regular, Dismiss16Regular, MoreHorizontal20Regular } from '@fluentui/react-icons';

interface VoiceSettings {
  voiceEnabled: boolean;
  provider: 'browser' | 'backend';
  selectedVoice: string;
  speechRate: number;
  speechPitch: number;
  speechVolume: number;
  autoSpeak: boolean;
}


interface ApiResponse extends Partial<ReplyIdentity> {
  content?: string;
  role?: string;
  agent?: string;
  event?: string;
  sources?: string[];
  citations?: Citation[];
  chart_included?: boolean;
  chart?: {
    image_base64?: string;
    [key: string]: unknown;
  };
  chart_data?: string;
  chart_format?: string;
  chart_type?: string;
  context_usage?: ContextUsage;
  token_usage?: {
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
  };
  [key: string]: unknown;
}

function approvalBatch(payloads: unknown[]): ApprovalAction[] {
  const ids = new Set<string>();
  return payloads.map(payload => {
    const item = typeof payload === 'string' ? JSON.parse(payload) : payload;
    const { request_id: id, function_name: actionName } = item;
    if (typeof id !== 'string' || !id.trim() || ids.has(id) || typeof actionName !== 'string' || !actionName.trim()) {
      throw new Error('Invalid approval batch');
    }
    ids.add(id);
    let args = item.arguments ?? {};
    if (typeof args === 'string') {
      try { args = JSON.parse(args); } catch { args = { raw: args }; }
    }
    if (!args || typeof args !== 'object' || Array.isArray(args)) args = { raw: args };
    return { id, actionName, args };
  });
}

async function fetchPendingApprovals(sessionId: string, signal: AbortSignal): Promise<ApprovalAction[]> {
  const baseUrl = import.meta.env.DEV ? '' : env.BACKEND_URL;
  const response = await fetch(`${baseUrl}/api/approval-pending?sessionId=${encodeURIComponent(sessionId)}`, {
    credentials: 'include', cache: 'no-store', signal,
    headers: { 'X-Requested-With': 'XMLHttpRequest' },
  });
  if (!response.ok) throw new Error('Unable to recover approvals');
  return approvalBatch((await response.json()).requests);
}

type ChatMessage = {
  role: 'user' | 'agent' | 'assistant' | 'system';
  notice?: boolean;
  reply?: ReplyIdentity;
  agent: string;
  content: string;
  sources?: string[];
  processedContent?: string;
  citations?: Citation[];
  chartData?: string; // Base64 encoded chart image
  chartFormat?: string; // e.g., "png_base64"
  chartType?: string; // e.g., "time_series_anomaly"
  anomalySummary?: AnomalySummaryPayload;
  anomalyConfidence?: ConfidenceLevel;
  // MCP Apps: chart interactive-UI resources that belong to THIS message only.
  // Scoped per-message (not global) so an interactive chart never re-renders
  // into a previous turn's bubble. Keyed by chartUrl/toolName → resourceUri.
  mcpUiResources?: Record<string, string>;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  mcpUiData?: Record<string, { toolInput?: Record<string, unknown>; toolResult?: any; meta?: any; html?: string }>;
  // Provenance of the tool calls that produced this answer (Evidence drawer).
  evidence?: EvidenceItem[];
};

/* -- Prompt suggestion categories for first-run experience -- */
/** A plain prompt, or a short chip label that sends a longer prompt (used for interactive widgets). */
type StarterPrompt = string | { label: string; prompt: string };

interface PromptCategory {
  title: string;
  icon: React.ReactNode;
  prompts: StarterPrompt[];
}

const starterLabel = (starter: StarterPrompt) => (typeof starter === 'string' ? starter : starter.label);
const starterText = (starter: StarterPrompt) => (typeof starter === 'string' ? starter : starter.prompt);

const interactive = (label: string, prompt: string): StarterPrompt => ({
  label: `\u2728 ${label}`,
  prompt: `${prompt} Render it as an interactive widget with render_widget.`,
});

const CostIcon = () => (
  <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
    <path d="M10 2v1.5M10 16.5V18" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
    <path d="M13.5 6.5C13.5 5.12 11.93 4 10 4S6.5 5.12 6.5 6.5C6.5 7.88 8.07 9 10 9s3.5 1.12 3.5 2.5S11.93 14 10 14s-3.5-1.12-3.5-2.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
  </svg>
);

const ReservationIcon = () => (
  <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
    <rect x="3" y="4" width="14" height="12" rx="2" stroke="currentColor" strokeWidth="1.5"/>
    <path d="M3 8h14M7 4v-1M13 4v-1" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
  </svg>
);

const AnomalyIcon = () => (
  <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
    <path d="M2 14l4-3 3 2 4-6 5 4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
    <circle cx="13" cy="7" r="2" stroke="currentColor" strokeWidth="1.5"/>
  </svg>
);

const LearnIcon = () => (
  <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
    <path d="M10 3L2 7l8 4 8-4-8-4z" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round"/>
    <path d="M4 9v5c0 1.5 2.69 3 6 3s6-1.5 6-3V9" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
  </svg>
);

const promptCategories: PromptCategory[] = [
  {
    title: 'Cost Overview',
    icon: <CostIcon />,
    prompts: [
      'Check my FinOps health',
      'What are my top 5 costly services over the last 30 days?',
      interactive('FinOps scorecard', 'Build a one-screen FinOps scorecard: KPI tiles for spend, month-over-month change, budget burn, tag coverage and commitment coverage, with red/amber/green states and a 30-day sparkline each.'),
      'Which resource groups cost the most this month?',
      'Show my cost by region for the last 30 days',
      'Show my cost trend over the last 6 months',
      'Forecast my month-end spend',
      interactive('Cost treemap with drill-down', 'Show a treemap of my last 30 days of cost by service, then resource group. Clicking a tile should ask you to analyze that resource group.'),
      interactive('Month-over-month waterfall', 'Make a month-over-month waterfall chart showing which services drove the change in my spend.'),
    ],
  },
  {
    title: 'Optimize & Save',
    icon: <ReservationIcon />,
    prompts: [
      'Show me the top 3 Azure Advisor cost recommendations',
      'Find unattached disks and idle resources wasting money',
      interactive('Reservation savings simulator', 'Create a reservation savings simulator for my top 5 VM SKUs: toggle 1-year vs 3-year and coverage percentage, and show monthly savings and the break-even month.'),
      'Which VMs in East US could be rightsized?',
      'What reservations or savings plans should I buy?',
      'List untagged resources',
      'How am I tracking against my budgets?',
      interactive('Budget scenario planner', 'Make a budget scenario planner: month-to-date spend, a forecast line, and a slider for a percentage cut on my top 3 services, showing the resulting month-end versus budget.'),
      interactive('Pareto chart', 'Create a Pareto chart of my services for the last 30 days: bars by cost, a cumulative percentage line, and a toggle between 80% and 95% cutoffs.'),
    ],
  },
  {
    title: 'AI & Anomalies',
    icon: <AnomalyIcon />,
    prompts: [
      'Do we need PTU for our Foundry models?',
      'Detect cost anomalies in the last 30 days and chart them',
      interactive('PTU break-even simulator', 'Build a PTU break-even simulator from my last 30 days of input, output and cached token volumes, with sliders for PTU units, PTU hourly price and traffic growth.'),
      'What is my cost per 1K tokens by model?',
      'Identify resource cost outliers for this month',
      'Suggest a cheaper model mix for my AI workloads',
      interactive('Cache-hit savings simulator', 'Build a cache-hit simulator for my Foundry models: show monthly token spend as the cached-input share moves from today\u2019s level to a slider value.'),
      interactive('Daily spend heatmap', 'Show a calendar heatmap of my daily spend for the last 90 days with anomaly days outlined; hovering a day shows its cost and top service.'),
    ],
  },
  {
    title: 'Plan & Learn',
    icon: <LearnIcon />,
    prompts: [
      'Do I have quota for 10 Standard_D4s_v5 VMs in East US 2?',
      'Explain the FinOps Framework in 5 bullets',
      interactive('VM price comparator', 'Compare Standard_D4s_v5, D4as_v5 and B4ms hourly prices across East US 2, West Europe and Sweden Central in a sortable table with a monthly-hours slider.'),
      'What\u2019s new in Azure cost management from Microsoft Ignite 2026?',
      'What is FOCUS and why should I care?',
      'What are the key FinOps personas and their responsibilities?',
      'How much does a Standard_D4s_v5 cost per hour in West Europe?',
    ],
  },
];

export default function ChatWindow() {
  const { sessionExpired, user, signedInWithEntra } = useAuth();
  const identity = user && !sessionExpired ? `${signedInWithEntra ? 'entra' : 'password'}:${String(user.tenant_id ?? 'default')}:${String(user.user_id ?? user.username)}` : 'signed-out';
  const location = useLocation();
  const navigate = useNavigate();
  const freshIntent = new URLSearchParams(location.search).get('new');
  const [chatKey, setChatKey] = useState(freshIntent ?? 'default');
  if (freshIntent && freshIntent !== chatKey) setChatKey(freshIntent);
  useEffect(() => {
    if (!freshIntent) return;
    const params = new URLSearchParams(location.search);
    params.delete('new');
    navigate({ pathname: location.pathname, search: params.toString(), hash: location.hash }, { replace: true, state: location.state });
  }, [freshIntent, location, navigate]);
  return <ChatWindowContent key={`${identity}:${chatKey}`} freshSession={!!freshIntent} />;
}

function ChatWindowContent({ freshSession }: { freshSession: boolean }) {
  const { sessionExpired, user, signedInWithEntra } = useAuth();
  const { features, loading: featureLoading } = useFeatures();
  const [input, setInput] = useState('');
  const owner = user && !sessionExpired ? `${signedInWithEntra ? 'entra' : 'password'}:${String(user.tenant_id ?? 'default')}:${String(user.user_id ?? user.username)}` : null;
  const [serverNames, setServerNames] = useState<Record<string, string>>({});
  useEffect(() => {
    let active = true;
    if (owner) {
      void mcpServersApi.list().then(data => {
        if (active) setServerNames(Object.fromEntries(data.custom.map(server => [server.key, server.name])));
      }).catch(() => {
        if (active) setServerNames({});
      });
    }
    return () => { active = false; };
  }, [owner]);
  const [digestReference, setDigestReference] = useState<(InsightChatPrefill & { owner: string }) | null>(null);
  const sendingRef = useRef(false);
  const discussDigest = (prefill: InsightChatPrefill) => {
    if (!owner || !features.weekly_insights) return;
    pendingSendRef.current = false;
    setDigestReference({ ...prefill, owner });
    setInput(prefill.prompt);
    inputRef.current?.focus();
  };
  useEffect(() => {
    if (digestReference && (digestReference.owner !== owner || !features.weekly_insights)) {
      setDigestReference(null);
      setInput('');
    }
  }, [owner, digestReference, features.weekly_insights]);
  const [sessionId] = useState(() => (!freshSession && localStorage.getItem(`haris.chatSession.${encodeURIComponent(owner ?? 'signed-out')}`)) || crypto.randomUUID());
  const sessionIdRef = useRef(sessionId);
  const activeStreamRef = useRef<EventSourcePolyfill | null>(null);
  const segmentHasText = useRef(false);
  const approvalFetchRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    if (owner) localStorage.setItem(`haris.chatSession.${encodeURIComponent(owner)}`, sessionIdRef.current);
    localStorage.setItem('sessionId', sessionIdRef.current);
    // Clear any cached agent names that might reference old branding
    localStorage.removeItem('lastAgentName');
    return () => {
      mountedRef.current = false;
      approvalFetchRef.current?.abort();
      activeStreamRef.current?.close();
      activeStreamRef.current = null;
    };
  }, [owner]);
  
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const containerRef = useRef<HTMLDivElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const [isTyping, setIsTyping] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  useEffect(() => {
    setWorkInProgress('chat-stream', isStreaming);
    return () => setWorkInProgress('chat-stream', false);
  }, [isStreaming]);
  const [typingMessage, setTypingMessage] = useState<string>('Analyzing your request...');
  const [contextUsage, setContextUsage] = useState<ContextUsage | null>(null);
  
  // AG-UI inspired copilot features
  const [thinkingSteps, setThinkingSteps] = useState<ThinkingStep[]>([]);
  const thinkingStepsRef = useRef<ThinkingStep[]>([]);
  const activityMessageIndexRef = useRef<number | null>(null);
  // AG-UI pattern: completed steps are snapshotted per-message so they persist
  // in conversation history as collapsible summaries (like AG-UI Dojo inline rendering).
  const [messageSteps, setMessageSteps] = useState<Record<number, ThinkingStep[]>>({});
  // Pending completed steps waiting to be attached to the next agent message
  const pendingStepSnapshot = useRef<ThinkingStep[] | null>(null);
  const [pendingApprovals, setPendingApprovals] = useState<ApprovalAction[] | null>(null);
  const [approvalDialogOpen, setApprovalDialogOpen] = useState(false);
  const approvalPendingRef = useRef<ApprovalAction[] | null>(null);
  const decisionInFlight = useRef(false);
  const [showSuggestions, setShowSuggestions] = useState(true);
  const [followUpSuggestions, setFollowUpSuggestions] = useState<Suggestion[]>([]);

  // MCP Apps: map chartUrl/toolName → resourceUri + enriched data for interactive iframes
  const [mcpUiResources, setMcpUiResources] = useState<Record<string, string>>({});
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const [mcpUiData, setMcpUiData] = useState<Record<string, { toolInput?: Record<string, unknown>; toolResult?: any; meta?: any; html?: string }>>({});
  // Chart interactive-UI resources for the CURRENT turn, stashed here because
  // the mcp_ui SSE event usually arrives before the agent's answer bubble is
  // created. Flushed onto that message as it streams in, so chart UIs are
  // scoped per-message and never leak into earlier bubbles.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const pendingMcpChartRef = useRef<{ resources: Record<string, string>; data: Record<string, any> }>({ resources: {}, data: {} });
  // Tool provenance for the CURRENT turn. Tool results usually stream in
  // before the answer bubble exists, so they are stashed here and attached
  // to the turn's agent message as it is created/updated.
  const pendingEvidenceRef = useRef<EvidenceItem[]>([]);

  // Records provenance carried by an SSE event. Returns true when the event is
  // a tool-result envelope that should not be rendered as chat text.
  const captureEvidence = useCallback((data: ApiResponse): boolean => {
    const items = extractEvidence(data);
    if (items.length) {
      pendingEvidenceRef.current = mergeEvidence(pendingEvidenceRef.current, items);
      setMessages(prev => {
        const lastMsg = prev[prev.length - 1];
        if (!lastMsg || (lastMsg.role !== 'agent' && lastMsg.role !== 'assistant')) return prev;
        return [...prev.slice(0, -1), { ...lastMsg, evidence: mergeEvidence(lastMsg.evidence, items) }];
      });
    }
    return isToolResultEvent(data);
  }, []);

  // Ref to trigger auto-send after MCP choice selection
  const pendingSendRef = useRef(false);

  // Stable callback for MCP user selections (avoids ChatBubble re-renders)
  const handleMcpSelection = useCallback((sel: { type: string; value: unknown }) => {
    const text = Array.isArray(sel.value) ? sel.value.join(', ') : String(sel.value ?? '');
    setInput(text);
    // Widget follow-ups are model-generated: let the user review and send them.
    if (sel.type === 'prompt') {
      inputRef.current?.focus();
      return;
    }
    pendingSendRef.current = true;
    // Clear non-chart MCP UI resources so the choice picker doesn't persist
    setMcpUiResources(prev => {
      const filtered: Record<string, string> = {};
      for (const [key, uri] of Object.entries(prev)) {
        if (/\/(?:api\/)?charts\/[0-9a-f-]{8,}/i.test(key)) {
          filtered[key] = uri;
        }
      }
      return filtered;
    });
  }, []);

  // Auto-send after MCP choice selection (fires once input state is updated)
  useEffect(() => {
    if (pendingSendRef.current && input.trim()) {
      pendingSendRef.current = false;
      handleSend();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [input]);

  // Cross-screen handoff: the Cost panel's "Analyze in chat" button stashes a
  // prompt in sessionStorage and navigates here (with ?new= to force a fresh
  // ChatWindow mount). On mount we pick it up, pre-fill the composer, and
  // auto-send it via the same pendingSendRef path the MCP picker uses — so the
  // agent immediately analyzes the just-uploaded dataset with no extra typing.
  useEffect(() => {
    const pending = sessionStorage.getItem('pendingChatPrompt');
    if (pending && pending.trim()) {
      sessionStorage.removeItem('pendingChatPrompt');
      setInput(pending);
      pendingSendRef.current = true;
      return;
    }
    // Insights inbox "Ask Haris about this": pre-fill only, the user sends.
    if (featureLoading) return;
    const prefill = consumeChatPrefill(owner);
    if (prefill && typeof prefill !== 'string' && !features.weekly_insights) return;
    if (prefill && (typeof prefill === 'string' ? prefill : prefill.prompt).trim()) {
      if (typeof prefill !== 'string' && owner) setDigestReference({ ...prefill, owner });
      setInput(typeof prefill === 'string' ? prefill : prefill.prompt);
      setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [featureLoading, features.weekly_insights, owner]);
  
  // Voice settings state
  const [voiceSettings, setVoiceSettings] = useState<VoiceSettings>({
    voiceEnabled: true,
    provider: 'browser',
    selectedVoice: '',
    speechRate: 1.0,
    speechPitch: 1.0,
    speechVolume: 1.0,
    autoSpeak: false,
  });
  
  // Speech functionality state
  const [isRecording, setIsRecording] = useState(false);
  const [isSpeaking, setIsSpeaking] = useState(false);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const [speechRecognition, setSpeechRecognition] = useState<any>(null);
  const [speechSynthesis] = useState(window.speechSynthesis);
  
  const inputRef = useRef<HTMLTextAreaElement>(null);

  // Load voice settings on component mount
  useEffect(() => {
    const loadVoiceSettings = () => {
      try {
        const savedSettings = localStorage.getItem('harisVoiceSettings');
        if (savedSettings) {
          const settings = JSON.parse(savedSettings);
          console.log('📢 Loaded voice settings for chat:', settings);
          setVoiceSettings(settings);
          
          // Apply settings to speech service
          speechService.setProvider(settings.provider);
          console.log(`🎤 Speech service configured for ${settings.provider} provider`);
        }
      } catch (error) {
        console.error('Error loading voice settings:', error);
      }
    };

    loadVoiceSettings();

    // Listen for voice settings changes from the modal
    const handleStorageChange = (e: StorageEvent) => {
      if (e.key === 'harisVoiceSettings') {
        loadVoiceSettings();
      }
    };

    window.addEventListener('storage', handleStorageChange);
    return () => window.removeEventListener('storage', handleStorageChange);
  }, []);

  // Scroll to bottom using container-level scrolling
  const scrollToBottom = (behavior: ScrollBehavior = 'smooth') => {
    const container = containerRef.current;
    if (container) {
      container.scrollTo({
        top: container.scrollHeight,
        behavior,
      });
    }
  };

  // Follow new output only while the reader is at the bottom; scrolling up pauses it.
  const followOutputRef = useRef(true);
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const onScroll = () => {
      followOutputRef.current = container.scrollHeight - container.scrollTop - container.clientHeight < 80;
    };
    container.addEventListener('scroll', onScroll, { passive: true });
    return () => container.removeEventListener('scroll', onScroll);
  }, []);

  // Auto-scroll to bottom when messages change or typing status changes
  useEffect(() => {
    // Small delay to ensure DOM has updated before scrolling
    if (messages.length === 0) return;
    const sentByUser = messages[messages.length - 1]?.role === 'user';
    if (sentByUser) followOutputRef.current = true;
    if (!followOutputRef.current) return;
    const timer = setTimeout(() => {
      if (followOutputRef.current) scrollToBottom(sentByUser ? 'smooth' : 'instant');
    }, 100);
    
    return () => clearTimeout(timer);
  }, [messages, isTyping, typingMessage]);

  // Initialize speech recognition
  useEffect(() => {
    if ('webkitSpeechRecognition' in window || 'SpeechRecognition' in window) {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const SpeechRecognition = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
      const recognition = new SpeechRecognition();
      
      recognition.continuous = false;
      recognition.interimResults = false;
      recognition.lang = 'en-US';
      
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      recognition.onresult = (event: any) => {
        const transcript = event.results[0][0].transcript;
        setInput(transcript);
        setIsRecording(false);
      };
      
      recognition.onerror = () => {
        setIsRecording(false);
      };
      
      recognition.onend = () => {
        setIsRecording(false);
      };
      
      setSpeechRecognition(recognition);
    }
  }, []);

  // Speech recognition functions
  const startRecording = () => {
    // Stop any ongoing speech before starting recording
    if (isSpeaking) {
      stopSpeaking();
    }
    
    if (speechRecognition && !isRecording) {
      setIsRecording(true);
      speechRecognition.start();
    }
  };

  const stopRecording = () => {
    if (speechRecognition && isRecording) {
      speechRecognition.stop();
      setIsRecording(false);
    }
  };

  // Enhanced Text-to-Speech function using voice settings
  const speakText = async (text: string) => {
    if (!voiceSettings.voiceEnabled) return;
    
    // Stop any ongoing speech before starting new speech
    if (isSpeaking) {
      console.log('🛑 Stopping current speech to start new speech');
      stopSpeaking();
      // Longer delay to ensure speech completely stops
      await new Promise(resolve => setTimeout(resolve, 200));
    }
    
    try {
      setIsSpeaking(true);
      console.log('🔊 Speaking with voice settings:', {
        voiceEnabled: voiceSettings.voiceEnabled,
        provider: voiceSettings.provider,
        voice: voiceSettings.selectedVoice,
        rate: voiceSettings.speechRate,
        pitch: voiceSettings.speechPitch,
        volume: voiceSettings.speechVolume
      });
      
      // Clean text for better speech (remove markdown, etc.)
      const cleanText = text
        .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1') // Remove markdown links
        .replace(/\*\*(.*?)\*\*/g, '$1') // Remove bold markdown
        .replace(/\*(.*?)\*/g, '$1') // Remove italic markdown
        .replace(/`(.*?)`/g, '$1') // Remove code markdown
        .replace(/#{1,6}\s/g, '') // Remove headers
        .replace(/\n+/g, '. ') // Replace newlines with pauses
        .trim();
      
      const options = {
        voice: voiceSettings.selectedVoice,
        rate: voiceSettings.speechRate,
        pitch: voiceSettings.speechPitch,
        volume: voiceSettings.speechVolume,
      };
      
      await speechService.synthesizeSpeech(cleanText, options);
      console.log('✅ Speech completed successfully');
    } catch (error) {
      // Handle aborted requests gracefully (not really an error)
      if (error instanceof Error && error.message.includes('cancelled')) {
        console.log('🛑 Speech was cancelled by user');
        return;
      }
      console.error('❌ Speech failed:', error);
    } finally {
      setIsSpeaking(false);
    }
  };

  const stopSpeaking = () => {
    console.log('🛑 Stopping speech...');
    
    // Stop speech service (handles both browser and backend)
    speechService.stopSpeech();
    
    // Also stop browser speech synthesis directly as backup
    if (speechSynthesis && isSpeaking) {
      speechSynthesis.cancel();
    }
    
    // Reset state
    setIsSpeaking(false);
    console.log('✅ Speech stopped and state reset');
  };

  const applyFollowUpSuggestions = useCallback((content?: string) => {
    const suggestions = parseSuggestionEventPayload(content);
    setFollowUpSuggestions(suggestions);
    setShowSuggestions(suggestions.length > 0);
  }, []);

  // Parse the `anomaly_summary` SSE envelope and scope it to the current turn.
  const attachAnomalySummaryToLatest = useCallback((content?: string) => {
    if (!content) return;
    let parsed: { summary?: AnomalySummaryPayload; detection_confidence?: ConfidenceLevel } | null = null;
    try {
      parsed = JSON.parse(content);
    } catch {
      return;
    }
    const summary = parsed?.summary;
    if (!summary || summary.available !== true) return;
    const confidence: ConfidenceLevel =
      parsed?.detection_confidence && ['high', 'medium', 'low', 'unknown'].includes(parsed.detection_confidence)
        ? parsed.detection_confidence
        : 'unknown';
    setIsTyping(false);
    setMessages(prev => {
      const last = prev[prev.length - 1];
      const canMerge = last && !last.notice && (last.role === 'agent' || last.role === 'assistant');
      const messageIndex = canMerge ? prev.length - 1 : prev.length;
      activityMessageIndexRef.current = messageIndex;
      if (!canMerge) {
        return [...prev, {
          role: 'agent', agent: 'Haris', content: '',
          anomalySummary: summary, anomalyConfidence: confidence,
          evidence: [...pendingEvidenceRef.current],
        }];
      }
      const next = prev.slice();
      next[messageIndex] = { ...last, anomalySummary: summary, anomalyConfidence: confidence };
      return next;
    });
  }, []);

  const attachMcpChart = useCallback((key: string, resourceUri: string, extra: NonNullable<ChatMessage['mcpUiData']>[string]) => {
    pendingMcpChartRef.current.resources[key] = resourceUri;
    pendingMcpChartRef.current.data[key] = extra;
    setIsTyping(false);
    setMessages(prev => {
      const last = prev[prev.length - 1];
      const canMerge = last && !last.notice && (last.role === 'agent' || last.role === 'assistant');
      const message: ChatMessage = canMerge ? last : { role: 'agent', agent: 'Haris', content: '' };
      activityMessageIndexRef.current = canMerge ? prev.length - 1 : prev.length;
      const next = {
        ...message,
        mcpUiResources: { ...(message.mcpUiResources || {}), [key]: resourceUri },
        mcpUiData: { ...(message.mcpUiData || {}), [key]: extra },
        evidence: mergeEvidence(message.evidence, pendingEvidenceRef.current),
      };
      return [...(canMerge ? prev.slice(0, -1) : prev), next];
    });
  }, []);

  const recordThinkingEvent = (data: ApiResponse) => {
    const nextSteps = reduceThinkingSteps(thinkingStepsRef.current, data);
    thinkingStepsRef.current = nextSteps;
    const messageIndex = activityMessageIndexRef.current;
    if (messageIndex !== null) {
      setMessageSteps(previous => ({ ...previous, [messageIndex]: mergeThinkingSteps(previous[messageIndex], nextSteps) }));
    } else {
      setThinkingSteps(nextSteps);
    }
  };

  const expireApprovalSteps = (reason: string) => {
    thinkingStepsRef.current = expireAwaitingApprovals(thinkingStepsRef.current, reason);
    if (pendingStepSnapshot.current) {
      pendingStepSnapshot.current = expireAwaitingApprovals(pendingStepSnapshot.current, reason);
    }
    const messageIndex = activityMessageIndexRef.current;
    if (messageIndex !== null) {
      setMessageSteps(previous => previous[messageIndex]
        ? { ...previous, [messageIndex]: expireAwaitingApprovals(previous[messageIndex], reason) }
        : previous);
    } else {
      setThinkingSteps(thinkingStepsRef.current);
    }
  };

  // ── Shared SSE event processor ────────────────────────────
  // Used by both the main EventSource handler and the approval continuation stream.
  const processSSEEvent = (data: ApiResponse) => {
    // Validate API response structure
    if (!data || typeof data !== 'object') {
      segmentHasText.current = false;
      console.error('Invalid API response');
      return;
    }
    if (data.event_type === 'error') segmentHasText.current = false;
    // Errors need to be read and acted on; as a system step they render as an endless "Processing...".
    if (data.event_type === 'error' && data.role === 'system') data = { ...data, role: 'agent' };

    // Tool provenance → Evidence drawer. Pure tool-result envelopes stop here.
    const evidenceOnly = captureEvidence(data);
    if (data.role === 'system' && (data.event_type === 'tool_call_start' || data.event_type === 'tool_result')) {
      recordThinkingEvent(data);
      return;
    }
    if (evidenceOnly) return;

    // Check if we have either content OR chart data
    const hasContent = data.content?.trim();
    const hasChartData = data.chart_included || data.chart || data.chart_data;

    if (!hasContent && !hasChartData) {
      return;
    }

    // Check for chart data in the response
    let chartData = null;

    if (data.chart_included && data.chart && data.chart.image_base64) {
      chartData = data.chart.image_base64;
    } else if (data.chart_included && data.chart_data) {
      chartData = data.chart_data;
    } else if (data.chart && typeof data.chart === 'object') {
      const chartKeys = Object.keys(data.chart);
      const base64Key = chartKeys.find(key =>
        typeof data.chart![key] === 'string' &&
        (data.chart![key] as string).startsWith('iVBORw0KGgo')
      );
      if (base64Key) {
        chartData = data.chart[base64Key];
      }
    }

    // Process citations
    let processedContent = data.content;
    let citations: Citation[] = [];

    const hasCitations = Array.isArray(data.citations) && data.citations.length > 0;

    if (hasCitations) {
      try {
        citations = (data.citations || []).map((citation: unknown, index: number) => {
          const citationObj = typeof citation === 'object' && citation !== null ? citation : {};
          const partialCitation = citationObj as Partial<Citation>;
          const content = partialCitation.content || ((citationObj as Record<string, unknown>)['content_sample'] as string) || partialCitation.snippet || '';
          const title = partialCitation.title || partialCitation.document_name || `Citation ${index + 1}`;
          return {
            ...citationObj,
            id: partialCitation.id || String(index + 1),
            reindex_id: String(index + 1),
            content,
            title,
          };
        });
        const formattedCitations = formatCitationsForMarkdown(citations);
        processedContent = `${data.content}\n\n${formattedCitations}`;
      } catch (error) {
        console.error('Error processing citations:', error);
        processedContent = data.content;
      }
    }

    const msg: ChatMessage = {
      role: (data.role as 'user' | 'agent' | 'assistant' | 'system') || 'agent',
      notice: data.event_type === 'error',
      agent: data.agent || 'Haris',
      content: processedContent || '',
      sources: data.sources || [],
      citations: citations && citations.length > 0 ? citations : undefined,
      chartData: chartData as string,
      chartFormat: data.chart_format,
      chartType: data.chart_type,
    };

    if (msg.citations === undefined && hasCitations) {
      msg.citations = processCitations((data.citations || []) as unknown as Record<string, unknown>[]);
    }

    if (msg.role === 'system') {
      if (data.event === 'token_usage' && data.context_usage) {
        setContextUsage(data.context_usage);
      } else {
        setIsTyping(true);
        setTypingMessage(msg.content);

        recordThinkingEvent(data);
      }
    } else {
      if (!msg.notice && hasContent && (msg.role === 'agent' || msg.role === 'assistant')) {
        segmentHasText.current = true;
      }
      // Agent response — mark thinking steps completed
      if (thinkingStepsRef.current.length > 0) {
        const completedSnapshot = completeThinkingSteps(thinkingStepsRef.current);
        pendingStepSnapshot.current = completedSnapshot;
        thinkingStepsRef.current = completedSnapshot;
        setThinkingSteps([]);
      }

      setShowSuggestions(true);

      const isStreamingChunk = data.streaming === true;
      // Coalesce all agent output for this turn into a single bubble.
      // A "turn" ends when the user sends another message (last msg becomes
      // role:'user'). Until then, append everything (streaming text, charts,
      // anomaly summary cards, follow-ups) to the same agent bubble so the
      // user sees one consolidated answer instead of multiple empty
      // bubbles between intermediate tool turns.
      if (isStreamingChunk) {
        setIsTyping(false);
      }
      setMessages(prev => {
        const lastMsg = prev[prev.length - 1];
        const canMerge = lastMsg && !lastMsg.reply && !lastMsg.notice && !msg.notice && (lastMsg.role === 'assistant' || lastMsg.role === 'agent');
        activityMessageIndexRef.current = canMerge ? prev.length - 1 : prev.length;
        if (canMerge) {
          if (pendingStepSnapshot.current) {
            const idx = prev.length - 1;
            const snapshot = pendingStepSnapshot.current;
            setMessageSteps(ms => ({ ...ms, [idx]: mergeThinkingSteps(ms[idx], snapshot) }));
            pendingStepSnapshot.current = null;
          }
          const mergedContent =
            isStreamingChunk
              ? (lastMsg.content || '') + (msg.content || '')
              : ((lastMsg.content || '') + (msg.content ? ((lastMsg.content || '').trim() ? '\n\n' : '') + msg.content : ''));
          return [
            ...prev.slice(0, -1),
            {
              ...lastMsg,
              content: mergedContent,
              citations: msg.citations ? [...(lastMsg.citations || []), ...msg.citations] : lastMsg.citations,
              chartData: msg.chartData || lastMsg.chartData,
              chartFormat: msg.chartFormat || lastMsg.chartFormat,
              chartType: msg.chartType || lastMsg.chartType,
              anomalySummary: msg.anomalySummary || lastMsg.anomalySummary,
              anomalyConfidence: msg.anomalyConfidence || lastMsg.anomalyConfidence,
              sources: msg.sources && msg.sources.length ? [...(lastMsg.sources || []), ...msg.sources] : lastMsg.sources,
              // Carry any chart interactive-UI resources captured for this turn.
              mcpUiResources: { ...(lastMsg.mcpUiResources || {}), ...pendingMcpChartRef.current.resources },
              mcpUiData: { ...(lastMsg.mcpUiData || {}), ...pendingMcpChartRef.current.data },
              evidence: pendingEvidenceRef.current.length ? mergeEvidence(lastMsg.evidence, pendingEvidenceRef.current) : lastMsg.evidence,
            }
          ];
        }
        if (pendingStepSnapshot.current) {
          const idx = prev.length;
          const snapshot = pendingStepSnapshot.current;
          setMessageSteps(ms => ({ ...ms, [idx]: mergeThinkingSteps(ms[idx], snapshot) }));
          pendingStepSnapshot.current = null;
        }
        // New agent bubble — attach any chart UI resources already received for
        // this turn so the interactive frame renders on the correct message.
        const pendingMcp = pendingMcpChartRef.current;
        const msgWithMcp = Object.keys(pendingMcp.resources).length
          ? { ...msg, mcpUiResources: { ...(msg.mcpUiResources || {}), ...pendingMcp.resources }, mcpUiData: { ...(msg.mcpUiData || {}), ...pendingMcp.data } }
          : msg;
        if (pendingEvidenceRef.current.length) {
          msgWithMcp.evidence = [...pendingEvidenceRef.current];
        }
        return [...prev, msgWithMcp];
      });
      if (!isStreamingChunk && voiceSettings.voiceEnabled && voiceSettings.autoSpeak && (msg.role === 'agent' || msg.role === 'assistant') && msg.content) {
        setTimeout(() => {
          speakText(msg.content);
        }, 500);
      }
    }
  };

  const handleSend = async () => {
    if (!input.trim() || isStreaming || isSpeaking || sendingRef.current || approvalPendingRef.current || decisionInFlight.current) return;
    sendingRef.current = true;
    try {
      await sendTurn();
    } finally {
      sendingRef.current = false;
    }
  };

  const sendTurn = async () => {
    segmentHasText.current = false;
    
    // Clear copilot features on new message
    thinkingStepsRef.current = [];
    pendingStepSnapshot.current = null;
    activityMessageIndexRef.current = null;
    setThinkingSteps([]);
    setShowSuggestions(false);
    setFollowUpSuggestions([]);
    approvalFetchRef.current?.abort();
    // Start a fresh chart-UI scope for this turn so prior charts never leak in.
    pendingMcpChartRef.current = { resources: {}, data: {} };
    pendingEvidenceRef.current = [];
    
    // In development mode, use relative URLs to work with Vite proxy
    // In production, use the configured backend URL
    const isDevelopment = import.meta.env.DEV;
    const baseUrl = isDevelopment ? '' : env.BACKEND_URL;
    
    // Pre-flight auth check — catch expired sessions BEFORE showing empty results
    const sessionStatus = await checkSession(baseUrl);
    if (!mountedRef.current) return;
    if (sessionStatus === 'expired') {
      broadcastSessionExpired();
      return;
    }
    if (sessionStatus === 'server-down') {
      setMessages((prev) => [
        ...prev,
        { role: 'user', agent: 'You', content: input },
        {
          role: 'agent',
          agent: 'Haris',
          content: 'The server is currently unavailable. Please check that the backend service is running and try again.',
        },
      ]);
      setInput('');
      return;
    }
    
    setMessages((prev) => [
      ...prev,
      {
        role: 'user',
        agent: 'You',
        content: input,
      },
    ]);    // Auto-scroll to bottom after sending message
    setTimeout(() => {
      scrollToBottom();
    }, 100);

    setIsTyping(true);
    setIsStreaming(true);
    const encodedPrompt = encodeURIComponent(input);
    
    console.log('🔍 Chat environment debug:', {
      isDevelopment,
      envBackendUrl: env.BACKEND_URL,
      baseUrl: baseUrl || '(relative URLs for proxy)',
      windowEnv: window._env_
    });
    
    let eventSource: EventSourcePolyfill | null = null;
    // Track whether we've received any messages (to suppress duplicate error on onerror)
    let hasReceivedMessage = false;
    const approvalRequests: unknown[] = [];
    
    try {
      const referenceParams = features.weekly_insights && digestReference && digestReference.owner === owner
        ? `&insightId=${encodeURIComponent(digestReference.insightId)}&reportVersion=${digestReference.reportVersion}` : '';
      const eventSourceUrl = `${baseUrl}/api/ask-stream?prompt=${encodedPrompt}&sessionId=${sessionIdRef.current}${referenceParams}`;
      // EventSource is XHR-based, so the fetch wrapper in tokenProvider does not
      // reach it; the bearer token has to be attached explicitly.
      const headers = await eventSourceHeaders();
      if (!mountedRef.current) return;
      eventSource = new EventSourcePolyfill(eventSourceUrl, {
        withCredentials: true,
        headers,
        // Increase heartbeat timeout to 15 minutes (default is 45 seconds)
        // This prevents "No activity within 45000 milliseconds" errors during long agent processing
        heartbeatTimeout: 900000,
      });
      activeStreamRef.current = eventSource;
      setDigestReference(null);
      
      eventSource.onopen = () => {
        console.log('✅ EventSource connection opened successfully');
      };
      
    } catch (error) {
      console.error('❌ Failed to create EventSource:', error);
      setIsTyping(false);
      setIsStreaming(false);
      return;
    }

    eventSource.onmessage = (event) => {
      if (!mountedRef.current || activeStreamRef.current !== eventSource) return;
      hasReceivedMessage = true;
      let data: ApiResponse;
      try {
        // Handle both string and object responses
        if (typeof event.data === 'string') {
          data = JSON.parse(event.data);
        } else if (typeof event.data === 'object' && event.data !== null) {
          data = event.data; // Already an object
        } else {
          console.error('Unexpected event data type:', typeof event.data);
          return;
        }
        
        if (data.content === '[DONE]') {
          activeStreamRef.current = null;
          eventSource.close();
          finishStream(approvalRequests, data);
          return;
        }

        // Handle MCP Apps interactive UI events
        if (data.role === 'mcp_ui') {
          try {
            const mcpUi = JSON.parse(data.content || '{}');
            if (mcpUi.resourceUri) {
              const key = mcpUi.chartUrl || mcpUi.toolName || mcpUi.resourceUri;
              // html: agent-generated widgets (render_widget) arrive inline, already validated by the backend
              const extra = { toolInput: mcpUi.toolInput, toolResult: mcpUi.toolResult, meta: mcpUi.meta, html: typeof mcpUi.html === 'string' ? mcpUi.html : undefined };
              if (mcpUi.chartUrl) {
                // Chart interactive UI — scope to THIS turn's message so it can
                // never re-render into an earlier bubble. Stash for messages
                // that stream in later, and attach to the current agent bubble
                // if it already exists.
                attachMcpChart(key, mcpUi.resourceUri, extra);
              } else {
                // Non-chart interactive UI (choice picker) — rendered above the
                // input bar for the current turn; kept global by design.
                setMcpUiResources(prev => ({ ...prev, [key]: mcpUi.resourceUri }));
                setMcpUiData(prev => ({ ...prev, [key]: extra }));
              }
            }
          } catch { /* ignore malformed mcp_ui event */ }
          return;
        }

        if (data.role === 'follow_up_suggestions') {
          applyFollowUpSuggestions(data.content);
          return;
        }

        if (data.role === 'anomaly_summary' || data.type === 'anomaly_summary') {
          attachAnomalySummaryToLatest(data.content);
          return;
        }

        // Handle tool-approval requests (human-in-the-loop)
        if (data.role === 'approval_request') {
          approvalRequests.push(data.content);
          return;
        }

        // Process the event through the shared handler
        processSSEEvent(data);

    } catch {
      approvalRequests.push(null);
      console.error('❌ Data processing error');
      console.error('❌ Event data type:', typeof event.data);
      
      // Try to handle malformed responses gracefully
      let fallbackContent = '';
      
      if (typeof event.data === 'string') {
        // If it's a string that looks like JSON but failed to parse, try to extract content
        if (event.data.includes('"content"')) {
          try {
            // Try to extract content with a more robust regex that handles multi-line content
            // Match from "content":" to the closing quote (accounting for escaped quotes)
            const contentMatch = event.data.match(/"content":\s*"((?:[^"\\]|\\.)*)"/s);
            if (contentMatch) {
              // Unescape the JSON string
              fallbackContent = contentMatch[1]
                .replace(/\\n/g, '\n')
                .replace(/\\r/g, '\r')
                .replace(/\\t/g, '\t')
                .replace(/\\"/g, '"')
                .replace(/\\\\/g, '\\');
            } else {
              // Try to find and extract just the content portion even if truncated
              const partialMatch = event.data.match(/"content":\s*"([\s\S]*)/);
              if (partialMatch) {
                // Content was truncated, extract what we have
                fallbackContent = partialMatch[1]
                  .replace(/\\n/g, '\n')
                  .replace(/\\r/g, '\r')
                  .replace(/\\t/g, '\t')
                  .replace(/\\"/g, '"')
                  .replace(/\\\\/g, '\\')
                  + '\n\n*Response was truncated due to size limits*';
              } else {
                fallbackContent = event.data;
              }
            }
          } catch {
            fallbackContent = event.data;
          }
        } else {
          fallbackContent = event.data;
        }
      } else if (typeof event.data === 'object' && event.data !== null) {
        // If it's an object but somehow failed processing, try to extract content
        fallbackContent = (event.data as Record<string, unknown>).content as string || JSON.stringify(event.data);
      } else {
        fallbackContent = String(event.data);
      }
      
      // Display the fallback content if we have any
      if (fallbackContent.trim()) {
        const agentMessage = {
          role: 'agent' as const,
          agent: 'Haris',
          content: fallbackContent,
        };
        setMessages((prev) => [...prev, agentMessage]);
        
        // Auto-speak agent response if enabled
        if (voiceSettings.voiceEnabled && voiceSettings.autoSpeak && agentMessage.content) {
          setTimeout(() => {
            console.log('🔊 Auto-speaking fallback agent response (will stop current speech if any)');
            speakText(agentMessage.content);
          }, 500);
        }
        
        // Auto-scroll after adding fallback message
        setTimeout(() => {
          if (followOutputRef.current) scrollToBottom();
        }, 100);
      }
    }
    };

    eventSource.onerror = (err) => {
      if (!mountedRef.current || activeStreamRef.current !== eventSource) return;
      activeStreamRef.current = null;
      eventSource.close();
      console.error('❌ Stream error:', err);
      finishStream([]);
      
      // EventSourcePolyfill exposes HTTP status on the error event object
      const errObj = err as unknown as Record<string, unknown>;
      const status = typeof errObj?.status === 'number' ? errObj.status : 0;
      
      console.error('❌ SSE error details:', {
        status,
        statusText: errObj?.statusText,
        readyState: eventSource?.readyState,
      });
      
      // 401/403 = session expired — show the session-expired banner
      if (status === 401 || status === 403) {
        console.warn('❌ SSE returned', status, '— session expired');
        broadcastSessionExpired();
        return;
      }

      // For any other error, show a helpful message
      // (don't check readyState — it's already CLOSED after the polyfill aborts)
      if (!hasReceivedMessage) {
        const errorMessage = status >= 500
          ? 'The server encountered an error. Please try again in a moment.'
          : status > 0
          ? `Request failed (HTTP ${status}). Please try again.`
          : 'Unable to reach the server. Please check your connection and try again.';
          
        setMessages((prev) => [
          ...prev,
          {
            role: 'agent',
            agent: 'Haris',
            content: errorMessage,
          },
        ]);
      } else {
        const reason = 'The stream was interrupted before the final answer. An action may have run and its outcome is unconfirmed; check before trying again.';
        processSSEEvent({ role: 'agent', event_type: 'error', content: reason } as ApiResponse);
      }
    };

    setInput('');

    // Focus back on the input field after sending
    setTimeout(() => {
      inputRef.current?.focus();
    }, 50);
  };

  // ── Tool approval response handler ──────────────────────────
  const presentApprovals = (actions: ApprovalAction[]) => {
    if (!actions.length || approvalPendingRef.current || !mountedRef.current) return;
    approvalPendingRef.current = actions;
    setPendingApprovals(actions);
    setApprovalDialogOpen(true);
  };

  const finishStream = (payloads: unknown[], terminal?: ApiResponse) => {
    if (!mountedRef.current) return;
    const { reply_seq, reply_id } = terminal ?? {};
    if (!payloads.length && terminal?.event_type === 'done' && segmentHasText.current &&
      typeof reply_seq === 'number' && Number.isSafeInteger(reply_seq) &&
        reply_seq > 0 && typeof reply_id === 'string' && /^reply:[0-9a-f]{32}$/.test(reply_id)) {
      setMessages(previous => {
        const last = previous.at(-1);
        if (!last || last.notice || last.reply || (last.role !== 'agent' && last.role !== 'assistant')) return previous;
        return [...previous.slice(0, -1), { ...last, reply: { reply_seq, reply_id } }];
      });
    }
    try {
      presentApprovals(approvalBatch(payloads));
    } catch {
      processSSEEvent({ role: 'agent', event_type: 'error', content: 'The approval batch was incomplete. No decision was sent. Reload to review pending actions.' });
    }
    if (!approvalPendingRef.current) {
      expireApprovalSteps('Approval is unavailable because the stream ended; its outcome may be unconfirmed.');
    }
    setTypingMessage('');
    setIsTyping(false);
    setIsStreaming(false);
  };

  useEffect(() => {
    if (freshSession || sendingRef.current) return;
    const controller = new AbortController();
    approvalFetchRef.current = controller;
    void fetchPendingApprovals(sessionIdRef.current, controller.signal)
      .then(actions => {
        if (!controller.signal.aborted) presentApprovals(actions);
      })
      .catch(() => { /* restoring is best effort; sending a message re-presents the approval */ });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const sendApprovalResponse = async (approved: boolean) => {
    if (!mountedRef.current || !pendingApprovals || approvalPendingRef.current !== pendingApprovals
        || decisionInFlight.current || activeStreamRef.current) return;
    decisionInFlight.current = true;
    segmentHasText.current = false;
    approvalPendingRef.current = null;
    setPendingApprovals(null);
    setApprovalDialogOpen(false);
    const controller = new AbortController();
    approvalFetchRef.current = controller;
    const { signal } = controller;
    setIsStreaming(true);
    setIsTyping(true);
    setTypingMessage(approved ? 'Running approved actions...' : 'Processing rejection...');

    const isDevelopment = import.meta.env.DEV;
    const baseUrl = isDevelopment ? '' : env.BACKEND_URL;
    const followUp: unknown[] = [];
    let terminal: ApiResponse | undefined;
    let refreshPending = false;

    const reportInterruptedApproval = (reason: string) => {
      expireApprovalSteps(reason);
      processSSEEvent({ role: 'agent', event_type: 'error', content: reason } as ApiResponse);
    };
    const interrupted = 'The approval stream was interrupted and its outcome is unconfirmed. Check whether the action took effect before trying again.';

    try {
      const response = await fetch(`${baseUrl}/api/approval-response`, {
        method: 'POST',
        signal,
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        body: JSON.stringify({
          sessionId: sessionIdRef.current,
          approved,
          request_ids: pendingApprovals.map(action => action.id),
        }),
      });

      if (signal.aborted) return;
      if (!response.ok) {
        refreshPending = response.status === 409 || response.status === 422;
        const reason = response.status === 403 ? 'Permission denied. Check your session before trying again.'
          : response.status === 404 ? 'This approval is no longer available. Check whether the action took effect.'
          : refreshPending ? 'The approval batch changed. Review any pending actions before deciding again.'
          : `The approval response failed (HTTP ${response.status}). Check whether the action took effect.`;
        reportInterruptedApproval(reason);
        return;
      }

      const reader = response.body!.getReader();
      const decoder = new TextDecoder();
      let buffer = '';

      const processLine = (line: string) => {
        if (!line.startsWith('data: ')) return;
        const jsonStr = line.slice(6).trim();
        if (!jsonStr) return;

        const eventData: ApiResponse = JSON.parse(jsonStr);

        if (eventData.content === '[DONE]') {
          terminal = eventData;
          return;
        }

        // Handle MCP Apps interactive UI events (approval response stream)
        if (eventData.role === 'mcp_ui') {
          try {
            const mcpUi = JSON.parse(eventData.content || '{}');
            if (mcpUi.resourceUri) {
              const key = mcpUi.chartUrl || mcpUi.toolName || mcpUi.resourceUri;
              // html: agent-generated widgets (render_widget) arrive inline, already validated by the backend
              const extra = { toolInput: mcpUi.toolInput, toolResult: mcpUi.toolResult, meta: mcpUi.meta, html: typeof mcpUi.html === 'string' ? mcpUi.html : undefined };
              if (mcpUi.chartUrl) {
                // Chart interactive UI — scope to THIS turn's message (same as
                // the primary stream handler) so it never leaks into an earlier
                // bubble on a re-render.
                attachMcpChart(key, mcpUi.resourceUri, extra);
              } else {
                setMcpUiResources(prev => ({ ...prev, [key]: mcpUi.resourceUri }));
                setMcpUiData(prev => ({ ...prev, [key]: extra }));
              }
            }
          } catch { /* ignore */ }
          return;
        }

        if (eventData.role === 'follow_up_suggestions') {
          applyFollowUpSuggestions(eventData.content);
          return;
        }

        if (eventData.role === 'anomaly_summary' || eventData.type === 'anomaly_summary') {
          attachAnomalySummaryToLatest(eventData.content);
          return;
        }

        // Handle nested approval requests
        if (eventData.role === 'approval_request') {
          followUp.push(eventData.content);
          return;
        }

        if (eventData.event_type === 'error') refreshPending = true;
        processSSEEvent(eventData);
      };

      while (true) {
        const { done, value } = await reader.read();
        if (signal.aborted) return;
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          processLine(line);
          if (terminal) break;
        }
        if (terminal) break;
      }

      // Process any remaining data in the buffer
      if (!terminal && buffer.trim()) {
        processLine(buffer + decoder.decode());
      }
      if (!terminal) reportInterruptedApproval(interrupted);
    } catch {
      if (!signal.aborted) reportInterruptedApproval(interrupted);
    } finally {
      if (!signal.aborted && refreshPending && !followUp.length) {
        try {
          const actions = await fetchPendingApprovals(sessionIdRef.current, signal);
          if (!signal.aborted) presentApprovals(actions);
        } catch {
          if (!signal.aborted) reportInterruptedApproval('Could not refresh pending approvals. Reload to review them.');
        }
      }
      if (!signal.aborted) {
        decisionInFlight.current = false;
        finishStream(terminal ? followUp : [], terminal);
      }
    }
  };

  // Remove scroll detection since we don't have internal scrolling
  // useEffect(() => {
  //   const container = containerRef.current;
  //   if (!container) return;
  //   
  //   const handleScroll = () => {
  //     const isNearBottom = Math.abs(container.scrollHeight - container.scrollTop - container.clientHeight) < 150;
  //     setShowScrollButton(!isNearBottom);
  //   };
  //   container.addEventListener('scroll', handleScroll);
  //   handleScroll();
  //   
  //   return () => {
  //     container.removeEventListener('scroll', handleScroll);
  //   };
  // }, []);

  // Update input rows based on content, but keep it compact and auto-expand
  const handleInputChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setInput(e.target.value);
    if (inputRef.current) {
      inputRef.current.style.height = 'auto';
      inputRef.current.style.height = Math.min(inputRef.current.scrollHeight, 120) + 'px';
    }
  };
  useEffect(() => {
    if (inputRef.current) {
      inputRef.current.style.height = 'auto';
      inputRef.current.style.height = Math.min(inputRef.current.scrollHeight, 120) + 'px';
    }
  }, [input]);

  // Focus input field on component mount
  useEffect(() => {
    setTimeout(() => {
      inputRef.current?.focus();
    }, 500);
  }, []);

  const visibleSuggestions = useMemo(() => {
    if (!showSuggestions || isStreaming) return [];
    if (messages.length === 0) {
      return getEmptyStateSuggestions();
    }
    return followUpSuggestions;
  }, [followUpSuggestions, isStreaming, messages.length, showSuggestions]);

  const selectStarterPrompt = (prompt: string) => {
    setInput(prompt);
    setTimeout(() => {
      inputRef.current?.focus();
      inputRef.current?.setSelectionRange(prompt.length, prompt.length);
    }, 50);
  };

  return (
    <CopilotProvider>
    <div className="jzy-chat-page">
      {/* Session expired banner */}
      {sessionExpired && (
        <div className="session-expired-banner" role="alert">
          <svg width="20" height="20" viewBox="0 0 20 20" fill="none" style={{ flexShrink: 0 }}>
            <circle cx="10" cy="10" r="9" stroke="currentColor" strokeWidth="1.5"/>
            <path d="M10 6v5M10 13.5v.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
          </svg>
          <span>Your session has expired.</span>
          <button
            className="session-expired-btn"
            onClick={() => { window.location.href = '/login'; }}
          >
            Sign in again
          </button>
        </div>
      )}
      <div
        ref={containerRef}
        id="chat-container"
        className="jzy-chat-container"
      >
        {messages.length === 0 ? (
          <div className="welcome-container">
            <div className="welcome-eyebrow"><Cloud20Regular aria-hidden="true" /> Your FinOps Guardian</div>
            <h1 className="welcome-title">
              Good decisions start<br />with <span>clear insights.</span>
            </h1>
            <div className="welcome-subtitle">
              Hello, I'm Haris. What would you like to explore today?
            </div>
            <WeeklyDigestReady owner={owner} onDiscuss={discussDigest} />
            <h2 className="welcome-section-title">A place to start</h2>
            <div className="category-grid">
              {promptCategories.map((category, catIdx) => (
                <div key={catIdx} className="category-card">
                  <div className="category-header">
                    <span className="category-icon">{category.icon}</span>
                    <span className="category-title">{category.title}</span>
                    {category.prompts.length > 3 && (
                      <Menu>
                        <MenuTrigger disableButtonEnhancement>
                          <Button className="category-more" appearance="subtle" size="small" icon={<MoreHorizontal20Regular />} aria-label={`More ${category.title} prompts`} title={`More ${category.title} prompts`} />
                        </MenuTrigger>
                        <MenuPopover>
                          <MenuList>
                            {category.prompts.slice(3).map(prompt => (
                              <MenuItem key={starterLabel(prompt)} onClick={() => selectStarterPrompt(starterText(prompt))}>{starterLabel(prompt)}</MenuItem>
                            ))}
                          </MenuList>
                        </MenuPopover>
                      </Menu>
                    )}
                  </div>
                  <div className="category-prompts">
                    {category.prompts.slice(0, 3).map((prompt, promptIdx) => (
                      <button
                        key={promptIdx}
                        className="prompt-chip"
                        type="button"
                        title={typeof prompt === 'string' ? undefined : prompt.prompt}
                        onClick={() => selectStarterPrompt(starterText(prompt))}
                      >
                        <span>{starterLabel(prompt)}</span><ArrowRight16Regular aria-hidden="true" />
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : (
          <div
            style={{
              maxWidth: 900,
              margin: '0 auto',
              display: 'flex',
              flexDirection: 'column',
              gap: 20,
              padding: '20px 24px',
            }}
            className="jzy-chat-messages"
            data-tour="chat-messages"
          >
            {' '}
            {messages.map((msg, idx) => {
              // Special handling for custom tool icons
              let processedContent = msg.content;
              if (msg.content?.includes('[RESOURCE_GRAPH_ICON]')) {
                // Replace the Resource Graph Explorer marker with a markdown image
                processedContent = msg.content.replace('[RESOURCE_GRAPH_ICON]', '![Resource Graph Explorer](/Resource-Graph-Explorer.svg)');
              } else if (msg.content?.includes('[ADX_ICON]')) {
                // Replace the ADX marker with a markdown image
                processedContent = msg.content.replace('[ADX_ICON]', '![Azure Data Explorer](/adx.png)');
              }

              return msg.role === 'agent' || msg.role === 'assistant' ? (
                <div key={idx}>
                  {/* AG-UI pattern: completed steps rendered inline above the message they belong to */}
                  {messageSteps[idx] && (
                    <ThinkingSteps steps={messageSteps[idx]} isCompleted={idx !== activityMessageIndexRef.current || !isStreaming} serverNames={serverNames} />
                  )}
                  <ChatBubble 
                    role={msg.role} 
                    agent={msg.agent} 
                    content={processedContent} 
                    segments={extractContentSegments(processedContent)}
                    sources={msg.sources} 
                    citations={msg.citations}
                    onSpeak={speakText}
                    onStopSpeaking={stopSpeaking}
                    isSpeaking={isSpeaking}
                    chartData={msg.chartData}
                    chartFormat={msg.chartFormat}
                    chartType={msg.chartType}
                    anomalySummary={msg.anomalySummary}
                    anomalyConfidence={msg.anomalyConfidence}
                    mcpUiResources={msg.mcpUiResources || {}}
                    mcpUiData={msg.mcpUiData || {}}
                    onMcpSelection={handleMcpSelection}
                    onMcpToolCall={callMcpAppTool}
                    reply={msg.reply ?? null}
                    onFeedback={msg.reply ? feedback => messageFeedbackAPI.submit(sessionId, feedback) : undefined}
                  />
                  <EvidenceDrawer evidence={msg.evidence} />
                  {/* Debug info - only show in development */}
                  {process.env.NODE_ENV === 'development' && msg.citations && msg.citations.length > 0 && (
                    <div style={{ fontSize: '11px', opacity: 0.6, marginTop: '2px', textAlign: 'right' }}>{msg.citations.length} citations</div>
                  )}
                </div>
              ) : (
                <ChatBubble 
                  key={idx} 
                  role={msg.role} 
                  agent={msg.agent} 
                  content={processedContent} 
                  sources={msg.sources} 
                  citations={msg.citations}
                  onSpeak={speakText}
                  onStopSpeaking={stopSpeaking}
                  isSpeaking={isSpeaking}
                  chartData={msg.chartData}
                  chartFormat={msg.chartFormat}
                  chartType={msg.chartType}
                  mcpUiResources={msg.mcpUiResources || {}}
                  mcpUiData={msg.mcpUiData || {}}
                  onMcpSelection={handleMcpSelection}
                  onMcpToolCall={callMcpAppTool}
                />
              );            }).concat(thinkingSteps.length > 0 && activityMessageIndexRef.current === null ? [
                <div key={messages.length}>
                  <ThinkingSteps steps={thinkingSteps} isCompleted={!isStreaming && !approvalPendingRef.current} serverNames={serverNames} />
                </div>,
              ] : [])}
            {/* MCP Apps: Non-chart interactive UIs rendered as native chips above input bar instead */}
            {isTyping && thinkingSteps.length === 0 && <TypingBubble message={typingMessage} />}
            {/* AG-UI inspired: Contextual Quick Suggestions after agent responses */}
            <div data-tour="quick-suggestions">
              {visibleSuggestions.length > 0 && (
                <QuickSuggestions
                  suggestions={visibleSuggestions}
                  onSelect={(text) => {
                    setInput(text);
                    setShowSuggestions(false);
                    setTimeout(() => inputRef.current?.focus(), 50);
                  }}
                />
              )}
            </div>
            {/* Context Usage Bar - shows after first response */}
            {contextUsage && (
              <div style={{ marginTop: '12px', marginBottom: '8px' }}>
                <ContextUsageBar contextUsage={contextUsage} showDetails={true} />
              </div>
            )}
            <div ref={messagesEndRef} style={{ height: '40px' }} /> {/* Reduced spacer for natural layout */}
          </div>
        )}
      </div>
      {/* AG-UI inspired: Action Confirmation overlay (portal, so it also shows on an empty restored chat) */}
      {pendingApprovals && approvalDialogOpen && (
        <ActionConfirmation
          request={{
            actions: pendingApprovals,
            description: pendingApprovals.length === 1 ? `Haris wants to run ${pendingApprovals[0].actionName}`
              : `Your decision applies to all ${pendingApprovals.length} actions.`,
            resolve: sendApprovalResponse,
          }}
          onDismiss={() => setApprovalDialogOpen(false)}
        />
      )}
      {pendingApprovals && !approvalDialogOpen && (
        <div className="approval-pending-bar" role="status">
          <span className="approval-pending-bar__text">
            <strong>Approval required:</strong> {pendingApprovals.length === 1
              ? <code>{pendingApprovals[0].actionName}</code> : `${pendingApprovals.length} actions`}
          </span>
          <Button appearance="primary" size="small" onClick={() => setApprovalDialogOpen(true)}>
            Review
          </Button>
        </div>
      )}
      {/* Input Bar */}
      <div className="jzy-chat-inputbar" data-tour="chat-input">
        {/* Auto-speak toggle */}
        <div className="jzy-autospeak-row">
          <label className="jzy-autospeak-label">
            <input
              type="checkbox"
              className="jzy-autospeak-checkbox"
              checked={voiceSettings.autoSpeak}
              onChange={(e) => {
                const newSettings = { ...voiceSettings, autoSpeak: e.target.checked };
                setVoiceSettings(newSettings);
                localStorage.setItem('harisVoiceSettings', JSON.stringify(newSettings));
              }}
            />
            Auto-speak responses {!voiceSettings.voiceEnabled ? '(Voice disabled)' : ''}
          </label>
        </div>
        
        {features.weekly_insights && digestReference?.owner === owner && digestReference && (
          <div className="digest-composer-reference" aria-label="Pinned report">
            <span title={digestReference.insightId}>Weekly digest · Version {digestReference.reportVersion}</span>
            <Button size="small" appearance="subtle" icon={<Dismiss16Regular />} aria-label="Remove report reference" onClick={() => setDigestReference(null)} />
          </div>
        )}
        <div className="jzy-chat-inputbar-inner">
          {/* MCP choice UI inside input bar — Claude Desktop style */}
          {(() => {
            const choiceEntries = Object.entries(mcpUiResources)
              .filter(([key]) => !/\/(?:api\/)?charts\/[0-9a-f-]{8,}/i.test(key));
            if (choiceEntries.length === 0) return null;
            return choiceEntries.map(([key, resourceUri]) => {
              const mcpExtra = mcpUiData[key];
              return (
                <div key={`choice-inline-${key}`} className="jzy-choice-frame-inline">
                  <McpAppFrame
                    resourceUri={resourceUri}
                    onUserSelection={handleMcpSelection}
                    onToolCall={callMcpAppTool}
                    inlineHtml={mcpExtra?.html}
                    toolInput={mcpExtra?.toolInput}
                    toolResult={mcpExtra?.toolResult}
                    resourceMeta={mcpExtra?.meta}
                  />
                </div>
              );
            });
          })()}
          <textarea
            ref={inputRef}
            className="jzy-chat-textarea"
            disabled={isStreaming || !!pendingApprovals}
            rows={1}
            value={input}
            placeholder={isSpeaking ? "Speech in progress..." : "Ask Haris anything... (Press Enter to send)"}
            onChange={handleInputChange}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                handleSend();
              }
              // Focus back on input after Escape
              if (e.key === 'Escape') {
                e.preventDefault();
                inputRef.current?.blur();
                setTimeout(() => inputRef.current?.focus(), 100);
              }
            }}
          />
          {/* Speaking indicator */}
          {isSpeaking && (
            <div className="jzy-speaking-indicator">
              <span className="jzy-speaking-dot" />
              Speaking...
            </div>
          )}
          {/* Microphone Button for Speech Recognition */}
          <button 
            type="button"
            className={`jzy-chat-mic-btn ${isRecording ? 'recording' : ''}`}
            onClick={isRecording ? stopRecording : startRecording}
            disabled={isStreaming || isSpeaking || !!pendingApprovals}
            aria-label={isRecording ? "Stop recording" : isSpeaking ? "Speech in progress" : "Start voice input"}
          >
            {isRecording ? <MicOff24Regular /> : <Mic24Regular />}
          </button>
          <button
            type="button"
            className="jzy-chat-send-btn"
            onClick={handleSend}
            disabled={!input.trim() || isStreaming || isSpeaking || !!pendingApprovals}
            aria-label={isSpeaking ? "Speech in progress" : "Send message"}
          >
            <Send24Regular />
          </button>
        </div>
      </div>
    </div>
    </CopilotProvider>
  );
}

// Helper function to thoroughly process citations
function processCitations(rawCitations: Record<string, unknown>[]): Citation[] {
  if (!Array.isArray(rawCitations) || rawCitations.length === 0) return [];

  console.log('Processing citations:', rawCitations.length);

  return rawCitations.map((citation: Record<string, unknown>, idx: number) => {
    // Extract core fields with type safety
    const id = (citation.id as string) || String(idx + 1);
    const reindex_id = String(idx + 1);

    // Try multiple field names for title
    const title = (citation.title as string) || (citation.document_name as string) || `Citation ${idx + 1}`;

    // Try multiple field names for content
    const content = (citation.content as string) || (citation.content_sample as string) || (citation.snippet as string) || '';

    // Extract document name with fallbacks
    const document_name = (citation.document_name as string) || (citation.title as string) || `Document ${idx + 1}`;

    // Extract filename with multiple strategies
    let file_name = (citation.file_name as string) || '';

    // If no direct filename, try to extract from filepath
    if (!file_name && citation.filepath) {
      const filepath = citation.filepath as string;
      const pathParts = filepath.split(/[/\\]/);
      file_name = pathParts[pathParts.length - 1] || '';
    }

    // If still no filename but we have a document name, try to extract filename pattern
    if (!file_name && document_name) {
      const filePattern = document_name.match(/(\w+[-_]?\w+\.(pdf|docx|xlsx|html?|md|json|txt|csv))/i);
      if (filePattern) {
        file_name = filePattern[0];
      }
    }

    // For debugging
    console.log(`Processed citation ${idx + 1}:`, {
      id,
      title: title.substring(0, 30) + (title.length > 30 ? '...' : ''),
      document_name: document_name.substring(0, 30) + (document_name.length > 30 ? '...' : ''),
      file_name,
    });

    return {
      id,
      reindex_id,
      title,
      content,
      section: (citation.section as string) || '',
      filepath: (citation.filepath as string) || '',
      chunkId: (citation.chunkId as string) || '',
      document_name,
      file_name,
      // Include any additional metadata that might be useful
      url: (citation.url as string) || '',
      source_info: (citation.source_info as string) || '',
    };
  });
}
