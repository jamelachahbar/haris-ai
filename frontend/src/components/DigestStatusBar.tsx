import { Button, MessageBar, MessageBarActions, MessageBarBody } from '@fluentui/react-components';
import { Dismiss20Regular } from '@fluentui/react-icons';
import type { JobRunStatus } from '../api/harnessApi';
import { formatDate } from '../utils/weeklyDigest';
import './DigestStatusBar.css';

export type DigestNotice = { kind: 'success' | 'error' | 'warning' | 'info'; text: string };

export default function DigestStatusBar({
  notice,
  run,
  previousReportShown,
  canRetry,
  retryDisabled,
  onRetry,
  onDismiss,
}: {
  notice: DigestNotice;
  run: JobRunStatus | null;
  previousReportShown: boolean;
  canRetry: boolean;
  retryDisabled: boolean;
  onRetry: () => void;
  onDismiss: () => void;
}) {
  return (
    <>
      <MessageBar intent={notice.kind} layout="multiline" className="digest-status">
        <MessageBarBody>
          <span className="digest-status__text">{notice.text}</span>
          {previousReportShown && (
            <span className="digest-status__secondary">The previous successful report is still shown.</span>
          )}
        </MessageBarBody>
        <MessageBarActions
          containerAction={
            <Button
              appearance="transparent"
              aria-label="Dismiss status"
              title="Hide for this session"
              icon={<Dismiss20Regular />}
              onClick={onDismiss}
            />
          }
        >
          {canRetry && (
            <Button onClick={onRetry} disabled={retryDisabled}>
              Retry
            </Button>
          )}
        </MessageBarActions>
      </MessageBar>
      {run && (
        <details className="digest-status__details">
          <summary>Details</summary>
          <div>
            <dl className="digest-status__grid">
              <dt>Status</dt><dd>{run.status}</dd>
              <dt>Stage</dt><dd>{run.stage || '—'}</dd>
              <dt>Last updated</dt><dd>{formatDate(run.updated_at, '—')}</dd>
              <dt>Attempt</dt><dd>{run.attempt} of {run.max_attempts}</dd>
              <dt>Run ID</dt><dd>{run.run_id}</dd>
              <dt>Correlation ID</dt><dd>{run.correlation_id || '—'}</dd>
              {run.error?.code && <><dt>Failure code</dt><dd>{run.error.code}</dd></>}
            </dl>
            {run.error?.message && <p className="digest-status__note">{run.error.message}</p>}
            {run.notification_error && <p className="digest-status__note">{run.notification_error}</p>}
          </div>
        </details>
      )}
    </>
  );
}
