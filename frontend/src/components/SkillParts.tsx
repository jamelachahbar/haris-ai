import {
  CheckmarkCircle16Regular, DataTrending20Regular, ErrorCircle16Regular, Grid20Regular, Info16Regular,
  SubtractCircle16Regular, ThumbDislike16Regular, ThumbLike16Regular, Wrench20Regular,
} from '@fluentui/react-icons';
import type { SkillCheck, SkillScore } from '../api/platformApi';
import { positivePct, RATINGS_NEEDED, skillStatus, type SkillStatus } from '../utils/skillDisplay';

const statusLooks: Record<SkillStatus, [tone: string, Icon: typeof Info16Regular]> = {
  'Needs attention': ['problem', ErrorCircle16Regular],
  'Too broad': ['warning', ErrorCircle16Regular],
  'Unused': ['neutral', SubtractCircle16Regular],
  'Not used yet': ['neutral', SubtractCircle16Regular],
  'Not enough data': ['neutral', Info16Regular],
  'Working well': ['good', CheckmarkCircle16Regular],
  'Mixed': ['info', Info16Regular],
};

const checkLooks: Record<SkillCheck['result'], [label: string, tone: string, Icon: typeof Info16Regular]> = {
  followed: ['Followed', 'good', CheckmarkCircle16Regular],
  problem: ['Problem', 'problem', ErrorCircle16Regular],
  not_needed: ['Not needed', 'neutral', SubtractCircle16Regular],
};
const checkResults = Object.keys(checkLooks) as SkillCheck['result'][];

export function SkillStatusBadge({ score }: { score: SkillScore }) {
  const status = skillStatus(score);
  const [tone, Icon] = statusLooks[status];
  return <span className={`skill-status skill-tone-${tone}`}><Icon aria-hidden />{status}</span>;
}

export function SkillIcon({ name }: { name: string }) {
  const Icon = name.includes('widget') ? Grid20Regular
    : /optimization|rightsizing|waste/.test(name) ? Wrench20Regular : DataTrending20Regular;
  return <span className="skill-icon" aria-hidden><Icon /></span>;
}

export function SkillRatings({ score }: { score: SkillScore }) {
  const { up, down } = score;
  const total = up + down;
  const positive = positivePct(score);
  return (
    <div className="skill-ratings">
      <div className="skill-votes">
        <span><ThumbLike16Regular aria-hidden /><span className="skill-sr">Thumbs up: </span>{up}</span>{' '}
        <span><ThumbDislike16Regular aria-hidden /><span className="skill-sr">Thumbs down: </span>{down}</span>
      </div>
      <div className="skill-bar" aria-hidden>
        {total > 0 && <><i style={{ width: `${up / total * 100}%` }} /><b style={{ width: `${down / total * 100}%` }} /></>}
      </div>
      <small>{positive === null ? `${total} of ${RATINGS_NEEDED} ratings` : `${positive}% positive`}</small>
    </div>
  );
}

export function SkillCheckCounts({ checks }: { checks: SkillScore['ai_checks'] }) {
  return (
    <div className="skill-check-counts">
      {checkResults.map(result => {
        const [label, tone, Icon] = checkLooks[result];
        return (
          <span key={result} title={label} className={checks[result] ? `skill-text-${tone}` : undefined}>
            <Icon aria-hidden /><span className="skill-sr">{label}: </span>{checks[result]}{' '}
          </span>
        );
      })}
    </div>
  );
}

export function SkillCheckTotals({ checks }: { checks: SkillScore['ai_checks'] }) {
  return (
    <dl className="skill-check-totals">
      {checkResults.map(result => (
        <div key={result}><dt>{checkLooks[result][0]}</dt><dd>{checks[result]}</dd></div>
      ))}
    </dl>
  );
}

export function SkillCheckResult({ result }: { result: SkillCheck['result'] }) {
  const [label, tone, Icon] = checkLooks[result];
  return <span className={`skill-check-result skill-text-${tone}`}><Icon aria-hidden />{label}</span>;
}
