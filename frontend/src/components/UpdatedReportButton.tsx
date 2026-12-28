import { Button, Spinner } from '@fluentui/react-components';
import { ArrowClockwise24Regular } from '@fluentui/react-icons';

export default function UpdatedReportButton({
  busy,
  active,
  onGenerate,
}: {
  busy: boolean;
  active: boolean;
  onGenerate: () => void;
}) {
  return (
    <Button
      icon={busy ? <Spinner size="tiny" /> : <ArrowClockwise24Regular />}
      disabled={busy || active}
      onClick={onGenerate}
      title="Fresh read-only data for the current week. Original preserved; no weekly notifications sent. Savings use your signed-in account."
    >
      {busy || active ? 'Updating report...' : 'Generate updated report'}
    </Button>
  );
}
