import React from 'react';

const COMPACT_LENGTH = 24;

/** Short single-token values (names, regions, amounts) read best unbroken. */
export function isCompactValue(text: string): boolean {
  const value = text.trim();
  return value.length > 0 && value.length <= COMPACT_LENGTH && !/\s/.test(value);
}

/** Lets long identifiers (resource IDs, provider types, URLs) wrap after `/`, `.` and `_` instead of mid-word. */
export function withBreakHints(text: string): React.ReactNode {
  if (text.length <= COMPACT_LENGTH || !/[/._]/.test(text)) return text;
  return text.split(/(?<=[/._])/).flatMap((part, index) => index === 0 ? [part] : [<wbr key={index} />, part]);
}
