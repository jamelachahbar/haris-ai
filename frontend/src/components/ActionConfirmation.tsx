/**
 * ActionConfirmation - AG-UI Inspired Human-in-the-Loop Dialog
 * 
 * Shows confirmation dialogs when agents request actions that need
 * user approval, similar to CopilotKit's HITL patterns.
 */

import React, { useId } from 'react';
import {
  Button,
  Dialog,
  DialogActions,
  DialogBody,
  DialogContent,
  DialogSurface,
  DialogTitle,
} from '@fluentui/react-components';
import { ConfirmationRequest } from '../contexts/CopilotContext';
import './ActionConfirmation.css';

export type ApprovalAction = Pick<ConfirmationRequest, 'id' | 'actionName' | 'args'>;

interface ActionConfirmationProps {
  request: ConfirmationRequest | (Pick<ConfirmationRequest, 'description' | 'resolve'> & { actions: ApprovalAction[] });
  /** Closing without a decision keeps the request pending so it can be reopened. */
  onDismiss?: () => void;
}

const ActionConfirmation: React.FC<ActionConfirmationProps> = ({ request, onDismiss }) => {
  const descriptionId = useId();
  const actions = 'actions' in request ? request.actions : [request];
  const grouped = actions.length > 1;

  return (
    <Dialog
      open
      modalType="modal"
      onOpenChange={(_, data) => {
        if (!data.open) onDismiss?.();
      }}
    >
      <DialogSurface className="action-confirmation-dialog" aria-describedby={descriptionId}>
        <DialogBody>
          <DialogTitle className="confirmation-title">
            <span className="confirmation-title-row">
              <svg
                aria-hidden="true"
                focusable="false"
                className="confirmation-icon"
                width="20"
                height="20"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
              >
                <rect x="3" y="11" width="18" height="10" rx="2" />
                <circle cx="12" cy="5" r="3" />
                <line x1="12" y1="8" x2="12" y2="11" />
                <circle cx="8" cy="16" r="1" fill="currentColor" />
                <circle cx="16" cy="16" r="1" fill="currentColor" />
              </svg>
              Action confirmation
            </span>
          </DialogTitle>

          <DialogContent className="confirmation-body">
            <p id={descriptionId} className="confirmation-description">{request.description}</p>
            {actions.map(({ id, actionName, args }, index) => (
              <div key={id} className="confirmation-action" role="group" aria-label={actionName}>
                <div className="confirmation-action-name">
                  <span className="action-label">{grouped ? `Action ${index + 1}:` : 'Action:'}</span>
                  <span className="action-value">{actionName}</span>
                </div>
                <div className="param-item">
                  <span className="param-key">Request ID</span>
                  <code className="param-value" style={{ overflowWrap: 'anywhere' }}>{id}</code>
                </div>
                <span className="params-label">{Object.keys(args).length ? 'Parameters:' : 'No parameters'}</span>
                {Object.entries(args).map(([key, value]) => (
                  <div key={key} className="param-item">
                    <span className="param-key">{key}</span>
                    <pre className="param-value">{typeof value === 'string' ? value : JSON.stringify(value, null, 2)}</pre>
                  </div>
                ))}
              </div>
            ))}
          </DialogContent>

          <DialogActions className="confirmation-footer">
          {onDismiss && (
            <Button
              type="button"
              appearance="subtle"
              className="confirmation-btn confirmation-later"
              onClick={onDismiss}
            >
              Decide later
            </Button>
          )}
          <Button
            type="button"
            className="confirmation-btn confirmation-reject"
            onClick={() => request.resolve(false)}
          >
            {grouped ? 'Reject all' : 'Reject'}
          </Button>
          <Button
            type="button"
            appearance="primary"
            className="confirmation-btn confirmation-approve"
            onClick={() => request.resolve(true)}
          >
            {grouped ? 'Approve all' : 'Approve'}
          </Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
};

export default ActionConfirmation;
