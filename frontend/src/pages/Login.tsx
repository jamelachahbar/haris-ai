import React, { useState, useRef, useCallback, useEffect } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import env from '../config/env';
import HarisVideo from '../assets/hariswelcome.mp4';
import HarisLogo from '../assets/Harislogo.png';
import { ArrowRight20Regular, Eye20Regular, EyeOff20Regular, LockClosed20Regular, ShieldCheckmark20Regular } from '@fluentui/react-icons';
import './Login.css';

const Login: React.FC = () => {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [showVideo, setShowVideo] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const videoRef = useRef<HTMLVideoElement>(null);

  const { login, loginWithEntra, entraEnabled, isAuthenticated, signedOutForInactivity } = useAuth();
  // Entra-only deployments hide the password form; it stays if Entra is misconfigured so nobody is locked out of the page.
  const passwordEnabled = !(env.AUTH_MODE === 'entra' && entraEnabled);

  const openVideo = useCallback(() => {
    setShowVideo(true);
  }, []);

  const closeVideo = useCallback(() => {
    setShowVideo(false);
    if (videoRef.current) {
      videoRef.current.pause();
      videoRef.current.currentTime = 0;
    }
  }, []);

  const navigate = useNavigate();
  const location = useLocation();

  // Get the page user tried to visit before login
  const from = (location.state as { from?: { pathname: string } })?.from?.pathname || '/chat';

  // MSAL's redirect flow returns the user to the page that started it, which is this
  // one. Without this they land back on the sign-in form while already signed in.
  useEffect(() => {
    if (isAuthenticated) {
      navigate(from, { replace: true });
    }
  }, [isAuthenticated, from, navigate]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);

    try {
      const result = await login(username, password);

      if (result.success) {
        navigate(from, { replace: true });
      } else {
        setError(result.error || 'Invalid credentials');
      }
    } catch {
      setError('An unexpected error occurred');
    } finally {
      setLoading(false);
    }
  };

  const handleEntraSignIn = async () => {
    setError('');
    setLoading(true);
    try {
      // Navigates away to Entra; control only returns here if it fails.
      await loginWithEntra();
    } catch {
      setError('Microsoft sign-in failed');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <header className="login-brand-bar">
        <div className="login-brand"><img src={HarisLogo} alt="" /><span>Haris <small>AI</small></span></div>
        <span className="login-brand-tagline">Cloud intelligence. Clear decisions.</span>
      </header>
      <p className="login-preview-notice">Preview version, not for production use.</p>
      {/* Announcement banner */}
      {env.SHOW_INTRO_BANNER && (
        <button
          className="login-intro-banner"
          onClick={openVideo}
          type="button"
          aria-label="Watch Haris AI intro video"
        >
          <span className="login-intro-banner__badge">NEW</span>
          <span className="login-intro-banner__text">Watch Haris AI in action</span>
          <svg className="login-intro-banner__play" width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M4 2.5v11l9-5.5-9-5.5z" fill="currentColor" />
          </svg>
        </button>
      )}

      {/* Video modal */}
      {showVideo && (
        <div
          className="login-video-overlay"
          onClick={closeVideo}
          role="dialog"
          aria-modal="true"
          aria-label="Haris AI intro video"
        >
          <div className="login-video-modal" onClick={(e) => e.stopPropagation()}>
            <button
              className="login-video-close"
              onClick={closeVideo}
              aria-label="Close video"
              type="button"
            >
              <svg width="18" height="18" viewBox="0 0 16 16" fill="none">
                <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
              </svg>
            </button>
            <video
              ref={videoRef}
              className="login-video-player"
              src={HarisVideo}
              controls
              controlsList="nodownload"
              autoPlay
              playsInline
              onContextMenu={(e) => e.preventDefault()}
            />
          </div>
        </div>
      )}

      <main className="login-main">
        <div className="login-welcome">
          <h1>Welcome back.</h1>
          <p>A clearer view of your cloud starts here.</p>
        </div>
        <div className="login-card">
          <div className="login-form-heading">
            <h2>Sign in to Haris</h2>
            <LockClosed20Regular aria-hidden="true" />
          </div>
          <p className="login-form-description">Enter your details to access your workspace.</p>

        {signedOutForInactivity && !error && (
          <div className="login-notice" role="status">
            For your security, you were signed out after {env.IDLE_TIMEOUT_MINUTES} minutes of inactivity. Sign in again to continue.
          </div>
        )}

        {/* Error banner */}
        {error && (
          <div className="login-error" role="alert">
            <svg className="login-error-icon" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
              <path fillRule="evenodd" d="M10 18a8 8 0 100-16 8 8 0 000 16zM8.28 7.22a.75.75 0 00-1.06 1.06L8.94 10l-1.72 1.72a.75.75 0 101.06 1.06L10 11.06l1.72 1.72a.75.75 0 101.06-1.06L11.06 10l1.72-1.72a.75.75 0 00-1.06-1.06L10 8.94 8.28 7.22z" clipRule="evenodd" />
            </svg>
            {error}
          </div>
        )}

        {/* Form */}
        {passwordEnabled && (
        <form className="login-form" onSubmit={handleSubmit}>
          <div>
            <label className="login-field-label" htmlFor="login-username">
              Username
            </label>
            <input
              id="login-username"
              className="login-input"
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="Enter your username"
              required
              autoComplete="username"
              disabled={loading}
            />
          </div>

          <div>
            <label className="login-field-label" htmlFor="login-password">
              Password
            </label>
            <div className="login-password-field">
            <input
              id="login-password"
              className="login-input"
              type={showPassword ? 'text' : 'password'}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter your password"
              required
              autoComplete="current-password"
              disabled={loading}
            />
            <button type="button" className="login-password-toggle" aria-label={showPassword ? 'Hide password' : 'Show password'} aria-pressed={showPassword} onClick={() => setShowPassword(!showPassword)} disabled={loading}>
              {showPassword ? <EyeOff20Regular /> : <Eye20Regular />}
            </button>
            </div>
          </div>

          <button
            type="submit"
            className={`login-submit ${loading ? 'login-submit--loading' : ''}`}
            disabled={loading}
          >
            {loading ? (
              <>
                <span className="login-spinner" />
                Signing in...
              </>
            ) : (
              <>Sign in <ArrowRight20Regular aria-hidden="true" /></>
            )}
          </button>
        </form>
        )}

        {entraEnabled && (
          <>
            {passwordEnabled && <div className="login-divider"><span>or</span></div>}
            <button
              type="button"
              className="login-submit login-submit--microsoft"
              onClick={handleEntraSignIn}
              disabled={loading}
            >
              <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
                <rect x="0" y="0" width="7" height="7" fill="#F25022" />
                <rect x="9" y="0" width="7" height="7" fill="#7FBA00" />
                <rect x="0" y="9" width="7" height="7" fill="#00A4EF" />
                <rect x="9" y="9" width="7" height="7" fill="#FFB900" />
              </svg>
              Sign in with Microsoft
            </button>
          </>
        )}

        <div className="login-footer">
          <ShieldCheckmark20Regular aria-hidden="true" /> Secured by Haris AI
        </div>
      </div>
      </main>
      <footer className="login-page-footer"><span>Haris AI</span><span>Azure FinOps workspace</span></footer>
    </div>
  );
};

export default Login;
