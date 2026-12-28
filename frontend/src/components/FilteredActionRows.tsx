import { memo, useMemo, type ReactNode } from 'react';
import type { ActionProposal } from '../api/harnessApi';
import { filterActionProposals, type ActionListFilter } from '../utils/actionCenter';

interface FilteredActionRowsProps {
  items: ActionProposal[];
  filter: ActionListFilter;
  renderRow: (proposal: ActionProposal) => ReactNode;
}

function FilteredActionRows({
  items,
  filter,
  renderRow,
}: FilteredActionRowsProps) {
  const filtered = useMemo(() => filterActionProposals(items, filter), [items, filter]);
  return <>{filtered.map(renderRow)}</>;
}

export default memo(FilteredActionRows);
