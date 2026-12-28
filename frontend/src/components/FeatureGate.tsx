import { Spinner } from '@fluentui/react-components';
import { Link, type LinkProps } from 'react-router-dom';
import type { ReactNode } from 'react';
import { featureForPath, useFeatures, type Feature } from '../contexts/FeatureContext';

export function FeatureGate({ feature, children }: { feature: Feature; children: ReactNode }) {
  const { features, loading, failed } = useFeatures();
  if (loading) return <Spinner label="Checking access..." />;
  if (!features[feature]) return <div className="panel-page" role="status">{failed ? 'Feature access could not be checked. Reload to retry.' : 'This page is unavailable.'}</div>;
  return <>{children}</>;
}

export function FeatureLink({ children, ...props }: LinkProps) {
  const { features } = useFeatures();
  const path = typeof props.to === 'string' ? props.to : props.to.pathname ?? '';
  const feature = featureForPath(path);
  return feature && !features[feature] ? <span>{children}</span> : <Link {...props}>{children}</Link>;
}