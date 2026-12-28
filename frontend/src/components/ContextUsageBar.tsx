import { useState, useEffect } from 'react';
import {
  Tooltip,
  ProgressBar,
  Badge,
  makeStyles,
  tokens,
  Text,
} from '@fluentui/react-components';
import { Info16Regular, Warning16Regular, ErrorCircle16Regular } from '@fluentui/react-icons';
import './ContextUsageBar.css';

export interface ContextUsage {
  current_tokens: number;
  max_tokens: number;
  percentage_used: number;
  message_count: number;
  summarized_count: number;
  compression_savings: number;
  tokens_remaining: number;
  status: 'ok' | 'warning' | 'critical';
}

interface ContextUsageBarProps {
  contextUsage: ContextUsage | null;
  showDetails?: boolean;
}

const useStyles = makeStyles({
  container: {
    display: 'flex',
    alignItems: 'center',
    gap: '8px',
    padding: '8px 12px',
    backgroundColor: tokens.colorNeutralBackground2,
    borderRadius: tokens.borderRadiusMedium,
    minWidth: '200px',
  },
  progressContainer: {
    flex: 1,
    display: 'flex',
    flexDirection: 'column',
    gap: '2px',
  },
  labelRow: {
    display: 'flex',
    justifyContent: 'space-between',
    alignItems: 'center',
    fontSize: tokens.fontSizeBase200,
  },
  okBar: {
    '& .fui-ProgressBar__bar': {
      backgroundColor: tokens.colorPaletteGreenForeground1,
    },
  },
  warningBar: {
    '& .fui-ProgressBar__bar': {
      backgroundColor: tokens.colorPaletteYellowForeground1,
    },
  },
  criticalBar: {
    '& .fui-ProgressBar__bar': {
      backgroundColor: tokens.colorPaletteRedForeground1,
    },
  },
  tooltipContent: {
    display: 'flex',
    flexDirection: 'column',
    gap: '4px',
    padding: '4px',
  },
  tooltipRow: {
    display: 'flex',
    justifyContent: 'space-between',
    gap: '16px',
  },
  tooltipLabel: {
    color: tokens.colorNeutralForeground2,
  },
  tooltipValue: {
    fontWeight: tokens.fontWeightSemibold,
  },
  warningMessage: {
    display: 'flex',
    alignItems: 'center',
    gap: '4px',
    marginTop: '4px',
    padding: '4px 8px',
    borderRadius: tokens.borderRadiusSmall,
    fontSize: tokens.fontSizeBase200,
  },
  warningYellow: {
    backgroundColor: tokens.colorPaletteYellowBackground2,
    color: tokens.colorPaletteYellowForeground2,
  },
  warningRed: {
    backgroundColor: tokens.colorPaletteRedBackground2,
    color: tokens.colorPaletteRedForeground2,
  },
});

function formatTokenCount(tokens: number): string {
  if (tokens >= 1000000) {
    return `${(tokens / 1000000).toFixed(1)}M`;
  } else if (tokens >= 1000) {
    return `${(tokens / 1000).toFixed(1)}K`;
  }
  return tokens.toString();
}

export default function ContextUsageBar({ contextUsage, showDetails = true }: ContextUsageBarProps) {
  const styles = useStyles();
  const [isVisible, setIsVisible] = useState(false);

  useEffect(() => {
    // Animate in when context usage changes
    if (contextUsage) {
      setIsVisible(true);
    }
  }, [contextUsage]);

  if (!contextUsage || !isVisible) {
    return null;
  }

  const getBarClass = () => {
    switch (contextUsage.status) {
      case 'critical':
        return styles.criticalBar;
      case 'warning':
        return styles.warningBar;
      default:
        return styles.okBar;
    }
  };

  const getStatusIcon = () => {
    switch (contextUsage.status) {
      case 'critical':
        return <ErrorCircle16Regular />;
      case 'warning':
        return <Warning16Regular />;
      default:
        return <Info16Regular />;
    }
  };

  const getStatusBadge = () => {
    switch (contextUsage.status) {
      case 'critical':
        return <Badge appearance="filled" color="danger">Critical</Badge>;
      case 'warning':
        return <Badge appearance="filled" color="warning">Warning</Badge>;
      default:
        return null;
    }
  };

  const tooltipContent = (
    <div className={styles.tooltipContent}>
      <div className={styles.tooltipRow}>
        <span className={styles.tooltipLabel}>Current:</span>
        <span className={styles.tooltipValue}>{formatTokenCount(contextUsage.current_tokens)} tokens</span>
      </div>
      <div className={styles.tooltipRow}>
        <span className={styles.tooltipLabel}>Maximum:</span>
        <span className={styles.tooltipValue}>{formatTokenCount(contextUsage.max_tokens)} tokens</span>
      </div>
      <div className={styles.tooltipRow}>
        <span className={styles.tooltipLabel}>Remaining:</span>
        <span className={styles.tooltipValue}>{formatTokenCount(contextUsage.tokens_remaining)} tokens</span>
      </div>
      <div className={styles.tooltipRow}>
        <span className={styles.tooltipLabel}>Messages:</span>
        <span className={styles.tooltipValue}>{contextUsage.message_count}</span>
      </div>
      {contextUsage.summarized_count > 0 && (
        <div className={styles.tooltipRow}>
          <span className={styles.tooltipLabel}>Summarized:</span>
          <span className={styles.tooltipValue}>{contextUsage.summarized_count} messages</span>
        </div>
      )}
      {contextUsage.compression_savings > 0 && (
        <div className={styles.tooltipRow}>
          <span className={styles.tooltipLabel}>Saved:</span>
          <span className={styles.tooltipValue}>{formatTokenCount(contextUsage.compression_savings)} tokens</span>
        </div>
      )}
    </div>
  );

  const progressValue = Math.min(contextUsage.percentage_used / 100, 1);

  return (
    <div className="context-usage-bar">
      <Tooltip
        content={tooltipContent}
        relationship="description"
        positioning="below"
      >
        <div className={styles.container}>
          {getStatusIcon()}
          <div className={styles.progressContainer}>
            <div className={styles.labelRow}>
              <Text size={200}>Context Window</Text>
              <Text size={200} weight="semibold">
                {contextUsage.percentage_used.toFixed(1)}%
              </Text>
            </div>
            <ProgressBar
              value={progressValue}
              className={getBarClass()}
              thickness="medium"
            />
          </div>
          {showDetails && getStatusBadge()}
        </div>
      </Tooltip>
      
      {contextUsage.status === 'warning' && showDetails && (
        <div className={`${styles.warningMessage} ${styles.warningYellow}`}>
          <Warning16Regular />
          <Text size={200}>Context window is filling up. Consider starting a new conversation.</Text>
        </div>
      )}
      
      {contextUsage.status === 'critical' && showDetails && (
        <div className={`${styles.warningMessage} ${styles.warningRed}`}>
          <ErrorCircle16Regular />
          <Text size={200}>Context limit approaching! Start a new conversation to avoid truncation.</Text>
        </div>
      )}
    </div>
  );
}
