/**
 * CopilotContext - AG-UI Inspired State Management
 * 
 * This context provides copilot-like features:
 * - Shared state between UI and agent (like useCoAgent)
 * - Frontend tool registration (like useCopilotAction)
 * - Thinking/activity state management
 * - Human-in-the-loop confirmations
 * 
 * Inspired by AG-UI protocol: https://github.com/ag-ui-protocol/ag-ui
 */

import { useState, useCallback, useRef, ReactNode } from 'react';

// Types for frontend actions (similar to AG-UI tool definitions)
export interface FrontendActionParameter {
  name: string;
  type: 'string' | 'number' | 'boolean' | 'object' | 'array';
  description?: string;
  required?: boolean;
  enum?: string[];
}

export interface FrontendAction {
  name: string;
  description: string;
  parameters?: FrontendActionParameter[];
  handler: (args: Record<string, unknown>) => Promise<unknown> | unknown;
  render?: (props: ActionRenderProps) => ReactNode;
  requiresConfirmation?: boolean;
}

export interface ActionRenderProps {
  args: Record<string, unknown>;
  status: 'pending' | 'executing' | 'complete' | 'error';
  result?: unknown;
  error?: Error;
  respond?: (response: unknown) => void;
}

export interface ToolActivity {
  call_id: string;
  tool_name: string;
  source: 'Toolbox' | 'Tool';
  target_tool?: string;
  phase: 'running' | 'completed' | 'failed' | 'awaiting_approval' | 'rejected';
  inputs: Record<string, string | number | boolean | null>;
  result_summary?: string;
  duration_ms?: number;
  input_payload?: string;
  result_payload?: string;
  input_payload_truncated?: boolean;
  result_payload_truncated?: boolean;
}

// AG-UI protocol step (mirrors Step { description, status } from ag-ui-protocol/ag-ui)
export interface ThinkingStep {
  id: string;
  description: string;
  status: 'pending' | 'completed' | 'failed';
  /** @deprecated alias kept for backwards compat — use description */
  content: string;
  timestamp: number;
  tool?: string;
  activity?: ToolActivity;
}

// Pending confirmation request
export interface ConfirmationRequest {
  id: string;
  actionName: string;
  args: Record<string, unknown>;
  description: string;
  resolve: (approved: boolean) => void;
}

// Agent state that can be shared with the UI
export interface AgentState {
  currentTool?: string;
  currentStep?: string;
  data?: Record<string, unknown>;
  [key: string]: unknown;
}

// Context value type
export interface CopilotContextValue {
  // State synchronization (like useCoAgent)
  agentState: AgentState;
  setAgentState: (state: Partial<AgentState> | ((prev: AgentState) => AgentState)) => void;
  
  // Frontend actions (like useCopilotAction)
  registerAction: (action: FrontendAction) => void;
  unregisterAction: (name: string) => void;
  executeAction: (name: string, args: Record<string, unknown>) => Promise<unknown>;
  getAvailableActions: () => FrontendAction[];
  
  // Thinking/activity state
  thinkingSteps: ThinkingStep[];
  addThinkingStep: (step: Omit<ThinkingStep, 'id' | 'timestamp'>) => string;
  updateThinkingStep: (id: string, updates: Partial<ThinkingStep>) => void;
  clearThinkingSteps: () => void;
  
  // Human-in-the-loop
  pendingConfirmation: ConfirmationRequest | null;
  requestConfirmation: (actionName: string, args: Record<string, unknown>, description: string) => Promise<boolean>;
  
  // Chat state
  isAgentThinking: boolean;
  setIsAgentThinking: (thinking: boolean) => void;
}

// Context instance imported from separate file for fast-refresh compatibility
import { CopilotContext } from './copilotContextInstance';

// Re-export context for consumers
export { CopilotContext };

export function CopilotProvider({ children }: { children: ReactNode }) {
  // Agent state (shared between UI and agent)
  const [agentState, setAgentStateInternal] = useState<AgentState>({});
  
  // Frontend actions registry
  const actionsRef = useRef<Map<string, FrontendAction>>(new Map());
  const [, forceUpdate] = useState({});
  
  // Thinking steps
  const [thinkingSteps, setThinkingSteps] = useState<ThinkingStep[]>([]);
  
  // Confirmation state
  const [pendingConfirmation, setPendingConfirmation] = useState<ConfirmationRequest | null>(null);
  
  // Chat state
  const [isAgentThinking, setIsAgentThinking] = useState(false);
  
  // Set agent state (with partial updates)
  const setAgentState = useCallback((stateOrUpdater: Partial<AgentState> | ((prev: AgentState) => AgentState)) => {
    setAgentStateInternal(prev => {
      if (typeof stateOrUpdater === 'function') {
        return stateOrUpdater(prev);
      }
      return { ...prev, ...stateOrUpdater };
    });
  }, []);
  
  // Register a frontend action
  const registerAction = useCallback((action: FrontendAction) => {
    actionsRef.current.set(action.name, action);
    forceUpdate({});
    console.log(`🔧 Registered frontend action: ${action.name}`);
  }, []);
  
  // Unregister a frontend action
  const unregisterAction = useCallback((name: string) => {
    actionsRef.current.delete(name);
    forceUpdate({});
    console.log(`🔧 Unregistered frontend action: ${name}`);
  }, []);
  
  // Request human confirmation
  const requestConfirmation = useCallback((
    actionName: string, 
    args: Record<string, unknown>, 
    description: string
  ): Promise<boolean> => {
    return new Promise((resolve) => {
      const request: ConfirmationRequest = {
        id: `confirm-${Date.now()}`,
        actionName,
        args,
        description,
        resolve: (approved: boolean) => {
          setPendingConfirmation(null);
          resolve(approved);
        }
      };
      setPendingConfirmation(request);
    });
  }, []);
  
  // Execute a frontend action
  const executeAction = useCallback(async (name: string, args: Record<string, unknown>) => {
    const action = actionsRef.current.get(name);
    if (!action) {
      throw new Error(`Action "${name}" not found`);
    }
    
    console.log(`🚀 Executing frontend action: ${name}`, args);
    
    // Check if confirmation is required
    if (action.requiresConfirmation) {
      const confirmed = await requestConfirmation(name, args, action.description);
      if (!confirmed) {
        console.log(`❌ Action "${name}" cancelled by user`);
        return { cancelled: true };
      }
    }
    
    try {
      const result = await action.handler(args);
      console.log(`✅ Action "${name}" completed:`, result);
      return result;
    } catch (error) {
      console.error(`❌ Action "${name}" failed:`, error);
      throw error;
    }
  }, [requestConfirmation]);
  
  // Get available actions (for agent introspection)
  const getAvailableActions = useCallback(() => {
    return Array.from(actionsRef.current.values());
  }, []);
  
  // Add a thinking step
  const addThinkingStep = useCallback((step: Omit<ThinkingStep, 'id' | 'timestamp'>) => {
    const id = `step-${Date.now()}-${Math.random().toString(36).substring(7)}`;
    const newStep: ThinkingStep = {
      ...step,
      id,
      timestamp: Date.now(),
      // Ensure description always has a value (backwards compat with content)
      description: step.description || step.content,
      content: step.content || step.description,
    };
    setThinkingSteps(prev => [...prev, newStep]);
    return id;
  }, []);
  
  // Update a thinking step
  const updateThinkingStep = useCallback((id: string, updates: Partial<ThinkingStep>) => {
    setThinkingSteps(prev => 
      prev.map(step => step.id === id ? { ...step, ...updates } : step)
    );
  }, []);
  
  // Clear thinking steps
  const clearThinkingSteps = useCallback(() => {
    setThinkingSteps([]);
  }, []);
  
  const value: CopilotContextValue = {
    agentState,
    setAgentState,
    registerAction,
    unregisterAction,
    executeAction,
    getAvailableActions,
    thinkingSteps,
    addThinkingStep,
    updateThinkingStep,
    clearThinkingSteps,
    pendingConfirmation,
    requestConfirmation,
    isAgentThinking,
    setIsAgentThinking
  };
  
  return (
    <CopilotContext.Provider value={value}>
      {children}
    </CopilotContext.Provider>
  );
}
