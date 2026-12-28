import { useState, useEffect, useCallback } from 'react';
import {
  Dialog,
  DialogTrigger,
  DialogSurface,
  DialogTitle,
  DialogContent,
  DialogBody,
  DialogActions,
  Button,
  Dropdown,
  Option,
  Switch,
  Slider,
  Text,
} from '@fluentui/react-components';
import {
  Speaker224Regular,
  SpeakerMute24Regular,
  Dismiss24Regular,
} from '@fluentui/react-icons';
import speechService, { SpeechProvider, BackendVoice } from '../services/speechService';
import {
  trackEvent,
  trackException,
  trackTrace,
  trackMetric,
  trackPageView,
} from '../utils/applicationInsights';
import env from '../config/env';
import './SettingsModal.css';

// ── Types ──────────────────────────────────────────────────

interface VoiceSettings {
  voiceEnabled: boolean;
  provider: SpeechProvider;
  selectedVoice: string;
  speechRate: number;
  speechPitch: number;
  speechVolume: number;
  autoSpeak: boolean;
}

interface SettingsModalProps {
  trigger?: React.ReactElement;
  onSettingsChange?: (settings: VoiceSettings) => void;
  /** Open the dialog from outside (no trigger needed) */
  isOpenExternal?: boolean;
  /** Called when the dialog is dismissed (external control) */
  onDismissExternal?: () => void;
}

type SettingsTab = 'voice' | 'diagnostics';

const SHOW_DIAGNOSTICS = import.meta.env.DEV;

const DEFAULT_SETTINGS: VoiceSettings = {
  voiceEnabled: false,
  provider: 'browser',
  selectedVoice: '',
  speechRate: 1.0,
  speechPitch: 1.0,
  speechVolume: 1.0,
  autoSpeak: false,
};

// ── SVG icons (no emoji) ───────────────────────────────────

const VoiceIcon = () => (
  <svg viewBox="0 0 20 20" fill="currentColor">
    <path d="M10 2a3 3 0 0 1 3 3v5a3 3 0 1 1-6 0V5a3 3 0 0 1 3-3Zm-1 14.93A7.004 7.004 0 0 1 3 10a.75.75 0 0 1 1.5 0 5.5 5.5 0 0 0 11 0 .75.75 0 0 1 1.5 0 7.004 7.004 0 0 1-6 6.93V18.5a.75.75 0 0 1-1.5 0v-1.57Z" />
  </svg>
);

const DiagIcon = () => (
  <svg viewBox="0 0 20 20" fill="currentColor">
    <path d="M3 3.5A1.5 1.5 0 0 1 4.5 2h11A1.5 1.5 0 0 1 17 3.5v13a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 3 16.5v-13Zm2 1a.5.5 0 0 0 .5.5h9a.5.5 0 0 0 0-1h-9a.5.5 0 0 0-.5.5Zm.5 2.5a.5.5 0 0 0 0 1h6a.5.5 0 0 0 0-1h-6Zm0 3a.5.5 0 0 0 0 1h9a.5.5 0 0 0 0-1h-9Zm0 3a.5.5 0 0 0 0 1h4a.5.5 0 0 0 0-1h-4Z" />
  </svg>
);

const ChevronIcon = () => (
  <svg viewBox="0 0 16 16" fill="currentColor" style={{ width: 12, height: 12 }}>
    <path d="M5.7 13.7a1 1 0 0 1 0-1.4L9.3 8 5.7 3.7a1 1 0 1 1 1.4-1.4l4.3 4.3a1 1 0 0 1 0 1.4l-4.3 4.3a1 1 0 0 1-1.4 0Z" />
  </svg>
);

// ── Component ──────────────────────────────────────────────

export default function SettingsModal({ trigger, onSettingsChange, isOpenExternal, onDismissExternal }: SettingsModalProps) {
  const [isOpenInternal, setIsOpenInternal] = useState(false);
  const isOpen = isOpenExternal ?? isOpenInternal;
  const setIsOpen = (open: boolean) => {
    if (isOpenExternal !== undefined) {
      if (!open) onDismissExternal?.();
    } else {
      setIsOpenInternal(open);
    }
  };
  const [activeTab, setActiveTab] = useState<SettingsTab>('voice');
  const [settings, setSettings] = useState<VoiceSettings>(DEFAULT_SETTINGS);
  const [availableVoices, setAvailableVoices] = useState<BackendVoice[] | SpeechSynthesisVoice[]>([]);
  const [isTesting, setIsTesting] = useState(false);
  const [isLoading, setIsLoading] = useState(false);

  // Diagnostics state
  const [diagResults, setDiagResults] = useState<string[]>([]);
  const [isConnected, setIsConnected] = useState(false);

  // ── Load settings ────────────────────────────────────────

  useEffect(() => {
    const saved = localStorage.getItem('harisVoiceSettings');
    if (saved) {
      try {
        setSettings({ ...DEFAULT_SETTINGS, ...JSON.parse(saved) });
      } catch { /* ignore */ }
    }
  }, []);

  useEffect(() => {
    if (isOpen) {
      const hasConn = !!env.APPINSIGHTS_CONNECTION_STRING;
      setIsConnected(hasConn);
    }
  }, [isOpen]);

  // ── Voice loading ────────────────────────────────────────

  const updateSetting = useCallback((key: keyof VoiceSettings, value: string | number | boolean) => {
    setSettings(prev => {
      const next = { ...prev, [key]: value };
      if (key === 'provider') next.selectedVoice = '';
      return next;
    });
  }, []);

  const loadVoices = useCallback(async () => {
    setIsLoading(true);
    try {
      speechService.setProvider(settings.provider);
      const voices = await speechService.getAvailableVoices();
      setAvailableVoices(voices);

      if (!settings.selectedVoice && voices.length > 0) {
        let defaultVoice = '';
        if (settings.provider === 'backend') {
          const ariaVoice = (voices as BackendVoice[]).find(v => v.name?.includes('AriaNeural'));
          const anyEnglish = (voices as BackendVoice[]).find(v => v.name?.startsWith('en-') || v.locale?.startsWith('en'));
          defaultVoice = ariaVoice?.name || anyEnglish?.name || (voices[0] as BackendVoice).name;
        } else {
          const browserVoices = voices as SpeechSynthesisVoice[];
          const englishVoice = browserVoices.find(v => v.lang.startsWith('en'));
          defaultVoice = englishVoice?.name || browserVoices[0]?.name || '';
        }
        if (defaultVoice) updateSetting('selectedVoice', defaultVoice);
      }
    } catch (error) {
      console.error('Failed to load voices:', error);
    } finally {
      setIsLoading(false);
    }
  }, [settings.provider, settings.selectedVoice, updateSetting]);

  useEffect(() => {
    if (isOpen && activeTab === 'voice') loadVoices();
  }, [isOpen, activeTab, settings.provider, loadVoices]);

  // ── Voice actions ────────────────────────────────────────

  const saveSettings = () => {
    localStorage.setItem('harisVoiceSettings', JSON.stringify(settings));
    speechService.setProvider(settings.provider);
    onSettingsChange?.(settings);
    setIsOpen(false);
  };

  const resetSettings = () => {
    setSettings(DEFAULT_SETTINGS);
    localStorage.removeItem('harisVoiceSettings');
  };

  const testVoice = async () => {
    if (!settings.selectedVoice) return;
    try {
      setIsTesting(true);
      await speechService.synthesizeSpeech(
        "Hello! I'm Haris, your FinOps Guardian. This is how I'll sound when speaking to you.",
        {
          voice: settings.selectedVoice,
          rate: settings.speechRate,
          pitch: settings.speechPitch,
          volume: settings.speechVolume,
        }
      );
    } catch (error) {
      console.error('Voice test failed:', error);
    } finally {
      setIsTesting(false);
    }
  };

  const stopVoiceTest = () => {
    speechService.stopSpeech();
    setIsTesting(false);
  };

  // ── Diagnostics actions ──────────────────────────────────

  const addResult = (msg: string) => {
    setDiagResults(prev => [...prev, `${new Date().toLocaleTimeString()}: ${msg}`]);
  };

  const testCustomEvent = () => {
    trackEvent('Custom_Test_Event', { testType: 'manual', timestamp: new Date().toISOString() });
    addResult('Custom event sent');
  };

  const testTrace = () => {
    trackTrace('Test trace message', 1, { testType: 'manual' });
    addResult('Trace sent');
  };

  const testMetric = () => {
    const val = Math.random() * 100;
    trackMetric('Test_Metric', val, { testType: 'manual' });
    addResult(`Metric sent: ${val.toFixed(2)}`);
  };

  const testException = () => {
    trackException(new Error('Test exception for App Insights'), { testType: 'manual' });
    addResult('Exception sent');
  };

  const testPageView = () => {
    trackPageView('Settings_DiagTest', window.location.href);
    addResult('Page view sent');
  };

  const runAllTests = () => {
    addResult('Running all diagnostics...');
    setTimeout(testCustomEvent, 100);
    setTimeout(testTrace, 200);
    setTimeout(testMetric, 300);
    setTimeout(testPageView, 400);
    setTimeout(testException, 500);
    setTimeout(() => addResult('All diagnostics completed'), 600);
  };

  // ── Voice selector ───────────────────────────────────────

  const renderVoiceSelector = () => {
    if (availableVoices.length === 0) {
      return (
        <Text size={200} style={{ fontStyle: 'italic', color: 'var(--colorNeutralForeground2)' }}>
          {isLoading ? 'Loading voices...' : 'No voices available'}
        </Text>
      );
    }
    return (
      <Dropdown
        placeholder="Select voice"
        value={settings.selectedVoice}
        selectedOptions={[settings.selectedVoice]}
        onOptionSelect={(_, data) => updateSetting('selectedVoice', data.optionValue || '')}
        disabled={!settings.voiceEnabled}
        style={{ width: '100%' }}
      >
        {availableVoices.map((voice) => {
          const isBackend = settings.provider === 'backend';
          const voiceId = isBackend ? (voice as BackendVoice).name : (voice as SpeechSynthesisVoice).name;
          let voiceName: string;
          if (isBackend) {
            const bv = voice as BackendVoice;
            voiceName = `${bv.name}${bv.locale ? ` (${bv.locale})` : ''}${bv.gender ? ` - ${bv.gender}` : ''}`;
          } else {
            const sv = voice as SpeechSynthesisVoice;
            voiceName = `${sv.name} (${sv.lang})`;
          }
          return <Option key={voiceId} value={voiceId}>{voiceName}</Option>;
        })}
      </Dropdown>
    );
  };

  // ── Render ───────────────────────────────────────────────

  return (
    <Dialog open={isOpen} onOpenChange={(_, data) => setIsOpen(data.open)}>
      <>
        {trigger && (
          <DialogTrigger disableButtonEnhancement>
            {trigger}
          </DialogTrigger>
        )}
      </>
      <DialogSurface className="settings-surface">
        <DialogBody>
          <DialogTitle
            action={
              <DialogTrigger action="close">
                <Button appearance="subtle" icon={<Dismiss24Regular />} aria-label="Close" />
              </DialogTrigger>
            }
          >
            Settings
          </DialogTitle>

          <DialogContent>
            {/* Tab bar */}
            <div className="settings-tabs">
              <button
                type="button"
                className={`settings-tab ${activeTab === 'voice' ? 'settings-tab--active' : ''}`}
                onClick={() => setActiveTab('voice')}
              >
                <VoiceIcon /> Voice
              </button>
              {SHOW_DIAGNOSTICS && (
                <button
                  type="button"
                  className={`settings-tab ${activeTab === 'diagnostics' ? 'settings-tab--active' : ''}`}
                  onClick={() => setActiveTab('diagnostics')}
                >
                  <DiagIcon /> Diagnostics
                </button>
              )}
            </div>

            {/* ── Voice tab ──────────────────────────────── */}
            {activeTab === 'voice' && (
              <div className="settings-content">
                {/* Master toggle */}
                <div className="settings-section">
                  <div className="settings-row">
                    <div className="settings-row-info">
                      <span className="settings-row-label">Voice Features</span>
                      <span className="settings-row-desc">
                        {settings.voiceEnabled ? 'Haris can speak and accept voice input' : 'All voice functionality is off'}
                      </span>
                    </div>
                    <Switch
                      checked={settings.voiceEnabled}
                      onChange={(_, data) => updateSetting('voiceEnabled', data.checked)}
                    />
                  </div>
                </div>

                <hr className="settings-divider" />

                <div style={{ opacity: settings.voiceEnabled ? 1 : 0.5, pointerEvents: settings.voiceEnabled ? 'auto' : 'none' }}>
                  {/* Provider */}
                  <div className="settings-section">
                    <span className="settings-section-title">Provider</span>
                    <div className="settings-row">
                      <div className="settings-row-info">
                        <span className="settings-row-label">
                          {settings.provider === 'backend' ? 'Azure Speech Services' : 'Browser (Web Speech API)'}
                        </span>
                        <span className="settings-row-desc">
                          {settings.provider === 'backend' ? 'Higher quality, requires network' : 'Built-in voices, works offline'}
                        </span>
                      </div>
                      <Switch
                        checked={settings.provider === 'backend'}
                        onChange={(_, data) => updateSetting('provider', data.checked ? 'backend' : 'browser')}
                      />
                    </div>
                  </div>

                  <hr className="settings-divider" />

                  {/* Voice selection */}
                  <div className="settings-section">
                    <span className="settings-section-title">Voice</span>
                    <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'flex-start' }}>
                      <div style={{ flex: 1 }}>{renderVoiceSelector()}</div>
                      <Button
                        appearance="outline"
                        size="small"
                        icon={isTesting ? <SpeakerMute24Regular /> : <Speaker224Regular />}
                        onClick={isTesting ? stopVoiceTest : testVoice}
                        disabled={!settings.selectedVoice || isLoading}
                      >
                        {isTesting ? 'Stop' : 'Test'}
                      </Button>
                    </div>
                  </div>

                  <hr className="settings-divider" />

                  {/* Sliders */}
                  <div className="settings-section">
                    <span className="settings-section-title">Tuning</span>

                    <div>
                      <span className="settings-row-label">Speed</span>
                      <div className="settings-slider-row">
                        <Slider min={0.5} max={2.0} step={0.1} value={settings.speechRate} onChange={(_, d) => updateSetting('speechRate', d.value)} style={{ flex: 1 }} />
                        <span className="settings-slider-value">{settings.speechRate.toFixed(1)}x</span>
                      </div>
                    </div>

                    <div>
                      <span className="settings-row-label">Pitch</span>
                      <div className="settings-slider-row">
                        <Slider min={0.5} max={2.0} step={0.1} value={settings.speechPitch} onChange={(_, d) => updateSetting('speechPitch', d.value)} style={{ flex: 1 }} />
                        <span className="settings-slider-value">{settings.speechPitch.toFixed(1)}x</span>
                      </div>
                    </div>

                    <div>
                      <span className="settings-row-label">Volume</span>
                      <div className="settings-slider-row">
                        <Slider min={0.1} max={1.0} step={0.1} value={settings.speechVolume} onChange={(_, d) => updateSetting('speechVolume', d.value)} style={{ flex: 1 }} />
                        <span className="settings-slider-value">{Math.round(settings.speechVolume * 100)}%</span>
                      </div>
                    </div>
                  </div>

                  <hr className="settings-divider" />

                  {/* Auto-speak */}
                  <div className="settings-section">
                    <div className="settings-row">
                      <div className="settings-row-info">
                        <span className="settings-row-label">Auto-speak responses</span>
                        <span className="settings-row-desc">Haris will automatically speak new responses in chat</span>
                      </div>
                      <Switch
                        checked={settings.autoSpeak}
                        onChange={(_, data) => updateSetting('autoSpeak', data.checked)}
                      />
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* ── Diagnostics tab ────────────────────────── */}
            {SHOW_DIAGNOSTICS && activeTab === 'diagnostics' && (
              <div className="settings-content">
                {/* Connection status */}
                <div className={`diag-status ${isConnected ? 'diag-status--connected' : 'diag-status--disconnected'}`}>
                  <span className="diag-status-dot" />
                  Application Insights: {isConnected ? 'Connected' : 'Not connected'}
                </div>

                {/* Test buttons */}
                <div className="settings-section">
                  <span className="settings-section-title">Send test telemetry</span>
                  <div className="diag-grid">
                    <button type="button" className="diag-btn" onClick={testCustomEvent}><ChevronIcon /> Event</button>
                    <button type="button" className="diag-btn" onClick={testTrace}><ChevronIcon /> Trace</button>
                    <button type="button" className="diag-btn" onClick={testMetric}><ChevronIcon /> Metric</button>
                    <button type="button" className="diag-btn" onClick={testPageView}><ChevronIcon /> Page view</button>
                    <button type="button" className="diag-btn" onClick={testException}><ChevronIcon /> Exception</button>
                    <button type="button" className="diag-btn" onClick={runAllTests}><ChevronIcon /> Run all</button>
                  </div>
                </div>

                <hr className="settings-divider" />

                {/* Results log */}
                <div className="settings-section">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span className="settings-section-title">Results ({diagResults.length})</span>
                    {diagResults.length > 0 && (
                      <button type="button" className="diag-btn" onClick={() => setDiagResults([])}>Clear</button>
                    )}
                  </div>
                  <div className="diag-log">
                    {diagResults.length === 0 ? (
                      <div className="diag-log-empty">No tests run yet</div>
                    ) : (
                      diagResults.map((r, i) => <div key={i} className="diag-log-entry">{r}</div>)
                    )}
                  </div>
                </div>

                <hr className="settings-divider" />

                {/* Environment info */}
                <div className="settings-section">
                  <span className="settings-section-title">Environment</span>
                  <div className="diag-env-info">
                    <div>Connection string: {isConnected ? 'Configured' : 'Not configured'}</div>
                    <div>Backend URL: {env.BACKEND_URL || 'Not set'}</div>
                  </div>
                </div>
              </div>
            )}
          </DialogContent>

          <DialogActions>
            {activeTab === 'voice' && (
              <>
                <Button appearance="subtle" onClick={resetSettings}>
                  Reset
                </Button>
                <Button appearance="primary" onClick={saveSettings}>
                  Save
                </Button>
              </>
            )}
            {activeTab === 'diagnostics' && (
              <DialogTrigger disableButtonEnhancement>
                <Button appearance="secondary">Close</Button>
              </DialogTrigger>
            )}
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}

export type { VoiceSettings };
