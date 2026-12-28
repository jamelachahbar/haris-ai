/**
 * QuickSuggestions - AG-UI Inspired Suggestion Chips
 * 
 * Provides contextual, clickable prompt suggestions
 * similar to CopilotKit's suggestions feature.
 */

import React, { useState } from 'react';
import { Suggestion } from '../utils/suggestionHelpers';
import './QuickSuggestions.css';

// Re-export Suggestion for convenience
export type { Suggestion };

interface QuickSuggestionsProps {
  suggestions: Suggestion[];
  onSelect: (message: string) => void;
  isVisible?: boolean;
  maxVisible?: number;
  showCategories?: boolean;
  compact?: boolean;
}

const QuickSuggestions: React.FC<QuickSuggestionsProps> = ({
  suggestions,
  onSelect,
  isVisible = true,
  maxVisible = 6,
  showCategories = false,
  compact = false
}) => {
  const [showAll, setShowAll] = useState(false);

  if (!isVisible || suggestions.length === 0) {
    return null;
  }

  // Group by category if enabled
  const grouped = showCategories
    ? suggestions.reduce((acc, s) => {
        const cat = s.category || 'General';
        if (!acc[cat]) acc[cat] = [];
        acc[cat].push(s);
        return acc;
      }, {} as Record<string, Suggestion[]>)
    : { '': suggestions };

  const visibleSuggestions = showAll ? suggestions : suggestions.slice(0, maxVisible);
  const hasMore = suggestions.length > maxVisible;

  if (showCategories && Object.keys(grouped).length > 1) {
    return (
      <div className={`quick-suggestions ${compact ? 'compact' : ''}`}>
        {Object.entries(grouped).map(([category, items]) => (
          <div key={category} className="suggestion-category">
            {category && (
              <div className="suggestion-category-label">{category}</div>
            )}
            <div className="suggestion-chips">
              {items.slice(0, compact ? 3 : maxVisible).map((suggestion, idx) => (
                <button
                  key={idx}
                  className="suggestion-chip"
                  onClick={() => onSelect(suggestion.message)}
                  title={suggestion.message}
                >
                  {suggestion.icon && (
                    <span className="chip-icon">{suggestion.icon}</span>
                  )}
                  <span className="chip-text">{suggestion.title}</span>
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
    );
  }

  return (
    <div className={`quick-suggestions ${compact ? 'compact' : ''}`}>
      <div className="suggestion-chips">
        {visibleSuggestions.map((suggestion, idx) => (
          <button
            key={idx}
            className="suggestion-chip"
            onClick={() => onSelect(suggestion.message)}
            title={suggestion.message}
          >
            {suggestion.icon && (
              <span className="chip-icon">{suggestion.icon}</span>
            )}
            <span className="chip-text">{suggestion.title}</span>
          </button>
        ))}
        
        {hasMore && !showAll && (
          <button 
            className="suggestion-chip suggestion-more"
            onClick={() => setShowAll(true)}
          >
            <span className="chip-text">+{suggestions.length - maxVisible} more</span>
          </button>
        )}
        
        {showAll && hasMore && (
          <button 
            className="suggestion-chip suggestion-less"
            onClick={() => setShowAll(false)}
          >
            <span className="chip-text">Show less</span>
          </button>
        )}
      </div>
    </div>
  );
};

export default QuickSuggestions;
