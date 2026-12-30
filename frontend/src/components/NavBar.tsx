// src/components/NavBar.tsx
import { useState, useRef, useEffect } from "react";
import { Link, useNavigate, useLocation } from "react-router-dom";
import { ChatAdd24Regular, Settings24Regular, SignOut24Regular, WeatherMoon24Regular, WeatherSunny24Regular, CompassNorthwest24Regular, BookmarkMultiple24Regular, History24Regular, Trophy24Regular, Sparkle24Regular, PlugConnected24Regular, Apps24Regular, ChevronDown16Regular, DataBarVertical24Regular, TaskListSquareLtr24Regular, Savings24Regular, Lightbulb24Regular, ShieldTask24Regular } from "@fluentui/react-icons";
import { fetchDemoMode } from '../api/harnessApi';
import { NavLink } from "react-router-dom";
import { useTour } from '../contexts/TourContext';
import HarisLogo from '../assets/Harislogo.png';
import SettingsModal from './SettingsModal';
import { useAuth } from '../contexts/AuthContext';
import { useTheme } from '../contexts/ThemeContext';
import { featureForPath, useFeatures } from '../contexts/FeatureContext';
import { useSkillDraftCount } from '../hooks/useSkillDraftCount';
import './NavBar.css';

// Secondary management surfaces, grouped under a single "Workspace" menu so
// the top bar stays uncluttered as more panels are added.
const PANEL_GROUPS: {
  label: string;
  items: { to: string; label: string; icon: JSX.Element }[];
}[] = [
  {
    label: 'Workspace',
    items: [
      { to: '/sessions', label: 'Sessions', icon: <History24Regular /> },
      { to: '/memory', label: 'Memory', icon: <BookmarkMultiple24Regular /> },
    ],
  },
  {
    label: 'Skills',
    items: [
      { to: '/skills', label: 'Skills', icon: <Trophy24Regular /> },
      { to: '/proposed-skills', label: 'Proposed skills', icon: <Sparkle24Regular /> },
    ],
  },
  {
    label: 'Tools',
    items: [
      { to: '/mcp-servers', label: 'MCP Servers', icon: <PlugConnected24Regular /> },
    ],
  },
  {
    label: 'Cost',
    items: [
      { to: '/cost', label: 'Cost Analysis (FOCUS)', icon: <DataBarVertical24Regular /> },
    ],
  },
  {
    label: 'FinOps actions',
    items: [
      { to: '/insights', label: 'Insights', icon: <Lightbulb24Regular /> },
      { to: '/actions', label: 'Action Center', icon: <TaskListSquareLtr24Regular /> },
      { to: '/savings', label: 'Savings Ledger', icon: <Savings24Regular /> },
      { to: '/preflight', label: 'Preflight', icon: <ShieldTask24Regular /> },
    ],
  },
];

const PANEL_PATHS = PANEL_GROUPS.flatMap((g) => g.items.map((i) => i.to));

export default function NavBar() {
  const { features } = useFeatures();
  const panelGroups = PANEL_GROUPS.map(group => ({ ...group, items: group.items.filter(item => {
    const feature = featureForPath(item.to);
    return !feature || features[feature];
  }) })).filter(group => group.items.length > 0);
  const { isDark, setMode } = useTheme();
  const { user, logout, isAuthenticated, sessionExpired } = useAuth();
  const drafts = useSkillDraftCount(isAuthenticated && user && !sessionExpired
    ? JSON.stringify([user.user_id, user.username, user.tenant_id]) : '');
  const draftsLabel = `${drafts} skill draft${drafts === 1 ? '' : 's'} to review`;
  const draftsBadge = drafts > 0 && (
    <span className="navbar-count" aria-hidden="true" title={draftsLabel}>{drafts > 99 ? '99+' : drafts}</span>
  );
  const { startTour } = useTour();
  const navigate = useNavigate();
  const location = useLocation();
  const [menuOpen, setMenuOpen] = useState(false);
  const [panelsOpen, setPanelsOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [demoMode, setDemoMode] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const panelsRef = useRef<HTMLDivElement>(null);

  const isPanelRoute = PANEL_PATHS.some((p) => location.pathname.startsWith(p));

  const handleLogout = async () => {
    setMenuOpen(false);
    await logout();
    navigate('/login');
  };

  useEffect(() => {
    let cancelled = false;
    fetchDemoMode()
      .then((demo) => { if (!cancelled) setDemoMode(demo); })
      .catch(() => { /* demo flag is optional */ });
    return () => { cancelled = true; };
  }, []);

  // Close menus on outside click
  useEffect(() => {
    if (!menuOpen && !panelsOpen) return;
    const handleClick = (e: MouseEvent) => {
      if (menuOpen && menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
      }
      if (panelsOpen && panelsRef.current && !panelsRef.current.contains(e.target as Node)) {
        setPanelsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClick);
    return () => document.removeEventListener('mousedown', handleClick);
  }, [menuOpen, panelsOpen]);

  // Close menus on Escape
  useEffect(() => {
    if (!menuOpen && !panelsOpen) return;
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setMenuOpen(false);
        setPanelsOpen(false);
      }
    };
    document.addEventListener('keydown', handleKey);
    return () => document.removeEventListener('keydown', handleKey);
  }, [menuOpen, panelsOpen]);

  const avatarInitial = isAuthenticated && user ? user.username.charAt(0).toUpperCase() : '?';

  return (
    <header className="navbar">
      <div className="navbar-brand-group">
        <Link to="/" className="navbar-logo" data-tour="haris-logo">
          <img src={HarisLogo} alt="" />
          <span>Haris <small>AI</small></span>
        </Link>
        <span className="navbar-preview-badge" role="status">Preview {__APP_VERSION__}</span>
      </div>
      {demoMode && (
        <span
          className="navbar-demo-badge"
          role="status"
          title="The backend is serving synthetic demo data, not live Azure data."
        >
          DEMO DATA
        </span>
      )}

      <nav className="navbar-links">
        <button className="navbar-btn" type="button" data-tour="new-chat-btn" onClick={() => {
          localStorage.removeItem('sessionId');
          navigate('/chat?new=' + Date.now());
        }}>
          <ChatAdd24Regular />
          <span className="navbar-btn-label">New Chat</span>
        </button>

        {/* Workspace menu — groups the management panels (Memory, Sessions,
            Skills, Proposed, MCP Servers) so the top bar stays uncluttered. */}
        <div className="navbar-menu" ref={panelsRef}>
          <button
            className={`navbar-btn${isPanelRoute ? ' navbar-btn--active' : ''}`}
            type="button"
            onClick={() => setPanelsOpen((v) => !v)}
            aria-expanded={panelsOpen}
            aria-haspopup="menu"
            aria-label={drafts > 0 ? `Workspace, ${draftsLabel}` : 'Workspace'}
          >
            <Apps24Regular />
            <span className="navbar-btn-label">Workspace</span>
            {draftsBadge}
            <ChevronDown16Regular className="navbar-btn-chevron" />
          </button>

          {panelsOpen && (
            <div className="navbar-dropdown" role="menu">
              {panelGroups.map((group, gi) => (
                <div key={group.label}>
                  {gi > 0 && <div className="navbar-dropdown-divider" />}
                  <div className="navbar-dropdown-section">{group.label}</div>
                  {group.items.map((item) => (
                    <NavLink
                      key={item.to}
                      to={item.to}
                      role="menuitem"
                      className={({ isActive }) =>
                        `navbar-dropdown-item${isActive ? ' navbar-dropdown-item--active' : ''}`
                      }
                      onClick={() => setPanelsOpen(false)}
                      aria-label={item.to === '/proposed-skills' && drafts > 0
                        ? `${item.label}, ${draftsLabel}` : undefined}
                    >
                      {item.icon}
                      {item.label}
                      {item.to === '/proposed-skills' && draftsBadge}
                    </NavLink>
                  ))}
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Avatar dropdown menu */}
        <div className="navbar-avatar-menu" ref={menuRef}>
          <button
            className="navbar-avatar-btn"
            type="button"
            data-tour="user-menu"
            onClick={() => setMenuOpen(prev => !prev)}
            aria-label="User menu"
            aria-expanded={menuOpen}
            aria-haspopup="menu"
          >
            <span className="navbar-avatar">
              {avatarInitial}
            </span>
          </button>

          {menuOpen && (
            <div className="navbar-dropdown" role="menu">
              {isAuthenticated && user && (
                <div className="navbar-dropdown-user">
                  <span className="navbar-dropdown-avatar">
                    {avatarInitial}
                  </span>
                  <span className="navbar-dropdown-username">{user.username}</span>
                </div>
              )}

              <div className="navbar-dropdown-divider" />

              <button
                className="navbar-dropdown-item"
                type="button"
                role="menuitem"
                onClick={() => {
                  setMode(isDark ? 'light' : 'dark');
                }}
              >
                {isDark ? <WeatherSunny24Regular /> : <WeatherMoon24Regular />}
                {isDark ? 'Light mode' : 'Dark mode'}
              </button>

              <button
                className="navbar-dropdown-item"
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  startTour();
                }}
              >
                <CompassNorthwest24Regular />
                Take a tour
              </button>

              <button
                className="navbar-dropdown-item"
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  setSettingsOpen(true);
                }}
              >
                <Settings24Regular />
                Settings
              </button>

              {isAuthenticated && (
                <>
                  <div className="navbar-dropdown-divider" />
                  <button
                    className="navbar-dropdown-item navbar-dropdown-item--danger"
                    type="button"
                    role="menuitem"
                    onClick={handleLogout}
                  >
                    <SignOut24Regular />
                    Sign out
                  </button>
                </>
              )}
            </div>
          )}
        </div>
      </nav>

      {/* Settings modal — opened programmatically from dropdown */}
      <SettingsModal
        isOpenExternal={settingsOpen}
        onDismissExternal={() => setSettingsOpen(false)}
      />
    </header>
  );
}
