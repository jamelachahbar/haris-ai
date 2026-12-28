/**
 * Suggestion helpers for structured backend-driven follow-up suggestions.
 *
 * Separated from QuickSuggestions component for Vite fast-refresh compatibility.
 */

export type SuggestionCategory =
  | 'deepen_analysis'
  | 'explain_evidence'
  | 'take_next_action'
  | 'generate_artifact'
  | string;

export interface Suggestion {
  id?: string;
  title: string;
  message: string;
  icon?: string;
  category: SuggestionCategory;
}

interface SuggestionEventPayload {
  type: 'follow_up_suggestions';
  suggestions?: Suggestion[];
}

function isSuggestion(value: unknown): value is Suggestion {
  if (!value || typeof value !== 'object') {
    return false;
  }

  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.title === 'string' &&
    typeof candidate.message === 'string' &&
    typeof candidate.category === 'string'
  );
}

export function parseSuggestionEventPayload(content?: string): Suggestion[] {
  if (!content) {
    return [];
  }

  try {
    const payload = JSON.parse(content) as SuggestionEventPayload;
    if (payload.type !== 'follow_up_suggestions' || !Array.isArray(payload.suggestions)) {
      return [];
    }

    return payload.suggestions.filter(isSuggestion).map((suggestion) => ({
      id: suggestion.id,
      title: suggestion.title,
      message: suggestion.message,
      icon: suggestion.icon,
      category: suggestion.category,
    }));
  } catch {
    return [];
  }
}

export function getEmptyStateSuggestions(): Suggestion[] {
  return [
    {
      title: 'Cost overview',
      message: 'Show me a cost overview of my Azure subscriptions',
      category: 'deepen_analysis',
    },
    {
      title: 'Resource summary',
      message: 'What resources do I have in Azure?',
      category: 'deepen_analysis',
    },
    {
      title: 'Recommendations',
      message: 'What Azure Advisor recommendations do I have?',
      category: 'take_next_action',
    },
  ];
}
