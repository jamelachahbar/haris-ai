// src/App.tsx
import { FluentProvider, webLightTheme, webDarkTheme } from "@fluentui/react-components";
import { Outlet, useLocation } from "react-router-dom";
import { useEffect } from "react";
import NavBar from "./components/NavBar";
import GuidedTour from "./components/GuidedTour";
import IdleTimeoutGuard from "./components/IdleTimeoutGuard";
import { ThemeProvider, useTheme } from "./contexts/ThemeContext";
import { TourProvider, useTour } from "./contexts/TourContext";
import { useAuth } from "./contexts/AuthContext";
import "./App.css";

/** Auto-starts the tour for first-time visitors when they reach /chat */
function TourAutoStart() {
  const { hasSeenTour, startTour } = useTour();
  const { isAuthenticated } = useAuth();
  const location = useLocation();

  useEffect(() => {
    if (!hasSeenTour && isAuthenticated && location.pathname === '/chat') {
      const id = setTimeout(() => startTour(), 800);
      return () => clearTimeout(id);
    }
  }, [hasSeenTour, isAuthenticated, location.pathname, startTour]);

  return null;
}

function AppShell() {
  const { isDark } = useTheme();

  return (
    <FluentProvider
      theme={isDark ? webDarkTheme : webLightTheme}
      style={{ height: '100%', overflow: 'hidden' }}
    >
      <div className="app-shell">
        <NavBar />
        <div className="app-content">
          <Outlet />
        </div>
      </div>
      <GuidedTour />
      <TourAutoStart />
      <IdleTimeoutGuard />
    </FluentProvider>
  );
}

function App() {
  return (
    <ThemeProvider>
      <TourProvider>
        <AppShell />
      </TourProvider>
    </ThemeProvider>
  );
}

export default App;


