// src/components/GuidedTour.tsx
import {
  Joyride,
  type EventData,
  type Step,
  type TooltipRenderProps,
  STATUS,
  EVENTS,
  ACTIONS,
} from 'react-joyride';
import { useTour } from '../contexts/TourContext';
import { useTheme } from '../contexts/ThemeContext';
import HarisLogo from '../assets/Harislogo.png';
import './GuidedTour.css';

/* ── Tour steps ─────────────────────────────────────────────── */

const TOUR_STEPS: Step[] = [
  {
    target: 'body',
    placement: 'center',
    title: 'Meet Haris',
    content:
      "Hi! I'm Haris, your Azure FinOps copilot. I help you understand cloud costs, analyze spending trends, discover reservation savings, and optimize your Azure environment. Let me show you around.",
  },
  {
    target: '[data-tour="haris-logo"]',
    placement: 'bottom',
    isFixed: true,
    title: 'Home',
    content:
      'Click the Haris logo anytime to return to the home screen.',
  },
  {
    target: '[data-tour="new-chat-btn"]',
    placement: 'bottom',
    isFixed: true,
    title: 'New Chat',
    content:
      'Start a fresh conversation. Your previous messages stay in the current session — this creates a clean slate.',
  },
  {
    target: '[data-tour="user-menu"]',
    placement: 'bottom-end',
    isFixed: true,
    title: 'Settings & Preferences',
    content:
      'Access your profile, switch between light and dark mode, configure voice settings, and sign out here.',
  },
  {
    target: '[data-tour="chat-messages"]',
    placement: 'center',
    isFixed: true,
    title: 'Conversation History',
    content:
      'Your full conversation appears here. Haris can analyze cost data, generate charts, and surface recommendations — all inline in the chat.',
  },
  {
    target: '[data-tour="quick-suggestions"]',
    placement: 'top',
    isFixed: true,
    title: 'Suggested Prompts',
    content:
      "Not sure where to start? These contextual suggestions adapt as you chat. Pick one to instantly send it to Haris.",
  },
  {
    target: '[data-tour="chat-input"]',
    placement: 'top',
    isFixed: true,
    title: 'Ask Haris Anything',
    content:
      'Type your question here and press Enter (or click Send). You can also use the suggestion chips above the input to get started quickly.',
  },
];

/* ── Custom Tooltip ─────────────────────────────────────────── */

function TourTooltip({
  continuous,
  index,
  step,
  backProps,
  closeProps,
  primaryProps,
  skipProps,
  size,
}: TooltipRenderProps) {
  const isWelcome = index === 0;
  const isLast = index === size - 1;

  return (
    <div
      className={`tour-tooltip${isWelcome ? ' tour-tooltip--welcome' : ''}`}
      role="dialog"
      aria-label={`Tour step ${index + 1} of ${size}: ${step.title}`}
    >
      {/* Header */}
      <div className="tour-tooltip__header">
        <img src={HarisLogo} alt="" className="tour-tooltip__logo" />
        <span className="tour-tooltip__agent-name">Haris</span>
        <span className="tour-tooltip__step-badge">
          {index + 1} / {size}
        </span>
      </div>

      {/* Body */}
      <div className="tour-tooltip__body">
        {step.title && (
          <h3 className="tour-tooltip__title">{step.title as string}</h3>
        )}
        <p className="tour-tooltip__content">{step.content as string}</p>
      </div>

      {/* Progress dots */}
      <div className="tour-tooltip__progress" aria-hidden="true">
        {Array.from({ length: size }).map((_, i) => (
          <span
            key={i}
            className={`tour-tooltip__dot${
              i === index
                ? ' tour-tooltip__dot--active'
                : i < index
                ? ' tour-tooltip__dot--done'
                : ''
            }`}
          />
        ))}
      </div>

      {/* Footer */}
      <div className="tour-tooltip__footer">
        {/* Skip (only show if not last step) */}
        {!isLast && (
          <button {...skipProps} className="tour-btn tour-btn--skip">
            Skip tour
          </button>
        )}

        {/* Back */}
        {index > 0 && (
          <button {...backProps} className="tour-btn tour-btn--back">
            Back
          </button>
        )}

        {/* Next / Finish */}
        {continuous && (
          <button
            {...primaryProps}
            className={`tour-btn ${isLast ? 'tour-btn--finish' : 'tour-btn--next'}`}
          >
            {isWelcome ? "Let's go" : isLast ? 'Get started' : 'Next'}
          </button>
        )}

        {/* Close (non-continuous / last) */}
        {!continuous && (
          <button {...closeProps} className="tour-btn tour-btn--next">
            Close
          </button>
        )}
      </div>
    </div>
  );
}

/* ── GuidedTour wrapper ─────────────────────────────────────── */

export default function GuidedTour() {
  const { isRunning, stepIndex, setStepIndex, stopTour } = useTour();
  const { isDark } = useTheme();

  const handleEvent = (data: EventData) => {
    const { status, type, action, index } = data;

    if (type === EVENTS.STEP_AFTER || type === EVENTS.TARGET_NOT_FOUND) {
      setStepIndex(index + (action === ACTIONS.PREV ? -1 : 1));
    }

    if (
      status === STATUS.FINISHED ||
      status === STATUS.SKIPPED ||
      action === ACTIONS.CLOSE
    ) {
      stopTour();
    }
  };

  return (
    <Joyride
      steps={TOUR_STEPS}
      run={isRunning}
      stepIndex={stepIndex}
      continuous
      scrollToFirstStep
      onEvent={handleEvent}
      tooltipComponent={TourTooltip}
      options={{
        overlayColor: isDark
          ? 'rgba(0, 0, 0, 0.75)'
          : 'rgba(0, 0, 0, 0.5)',
        primaryColor: '#1a73e8',
        zIndex: 10000,
      }}
    />
  );
}
