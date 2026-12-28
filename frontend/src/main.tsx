import ReactDOM from "react-dom/client";
import { lazy, Suspense } from "react";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import App from "./App";
import ChatWindow from "./components/ChatWindow";
import Login from "./pages/Login";
import MemoryPanel from "./pages/MemoryPanel";
import SessionsPanel from "./pages/SessionsPanel";
import SkillsPanel from "./pages/SkillsPanel";
import ProposedSkillsPanel from "./pages/ProposedSkillsPanel";
import McpServersPanel from "./pages/McpServersPanel";
// Lazy-loaded: the Cost panel pulls in Recharts (+ d3). Code-splitting it keeps
// that weight out of the main chat bundle — it's only fetched when /cost opens.
const CostPanel = lazy(() => import("./pages/CostPanel"));
const ActionCenterPanel = lazy(() => import("./pages/ActionCenterPanel"));
const SavingsLedgerPanel = lazy(() => import("./pages/SavingsLedgerPanel"));
const InsightsPanel = lazy(() => import("./pages/InsightsPanel"));
const PreflightPanel = lazy(() => import("./pages/PreflightPanel"));

const panelFallback = (label: string) => (
  <div style={{ padding: 32, color: 'var(--colorNeutralForeground3)' }}>Loading {label}…</div>
);
import { AuthProvider } from "./contexts/AuthContext";
import { FeatureProvider } from "./contexts/FeatureContext";
import { FeatureGate } from "./components/FeatureGate";
import { ProtectedRoute } from "./components/ProtectedRoute";
import { initializeAuth } from "./auth/msalInstance";

// Initialize Application Insights
import "./utils/applicationInsights";

const app = (
  <BrowserRouter>
    <AuthProvider>
      <FeatureProvider>
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/" element={<App />}>
          <Route index element={<Navigate to="/chat" replace />} />
          <Route path="chat" element={
            <ProtectedRoute>
              <ChatWindow />
            </ProtectedRoute>
          } />
          <Route path="memory" element={
            <ProtectedRoute>
              <MemoryPanel />
            </ProtectedRoute>
          } />
          <Route path="sessions" element={
            <ProtectedRoute>
              <SessionsPanel />
            </ProtectedRoute>
          } />
          <Route path="skills" element={
            <ProtectedRoute>
              <SkillsPanel />
            </ProtectedRoute>
          } />
          <Route path="proposed-skills" element={
            <ProtectedRoute>
              <ProposedSkillsPanel />
            </ProtectedRoute>
          } />
          <Route path="mcp-servers" element={
            <ProtectedRoute>
              <McpServersPanel />
            </ProtectedRoute>
          } />
          <Route path="cost" element={
            <ProtectedRoute>
              <Suspense fallback={<div style={{ padding: 32, color: 'var(--colorNeutralForeground3)' }}>Loading cost analysis…</div>}>
                <CostPanel />
              </Suspense>
            </ProtectedRoute>
          } />
          <Route path="actions" element={
            <ProtectedRoute>
              <FeatureGate feature="action_center">
              <Suspense fallback={panelFallback("Action Center")}>
                <ActionCenterPanel />
              </Suspense>
              </FeatureGate>
            </ProtectedRoute>
          } />
          <Route path="savings" element={
            <ProtectedRoute>
              <FeatureGate feature="savings_ledger">
              <Suspense fallback={panelFallback("savings ledger")}>
                <SavingsLedgerPanel />
              </Suspense>
              </FeatureGate>
            </ProtectedRoute>
          } />
          <Route path="preflight" element={
            <ProtectedRoute>
              <FeatureGate feature="preflight">
              <Suspense fallback={panelFallback("Preflight")}>
                <PreflightPanel />
              </Suspense>
              </FeatureGate>
            </ProtectedRoute>
          } />
          <Route path="insights" element={
            <ProtectedRoute>
              <FeatureGate feature="weekly_insights">
              <Suspense fallback={panelFallback("insights")}>
                <InsightsPanel />
              </Suspense>
              </FeatureGate>
            </ProtectedRoute>
          } />
        </Route>
      </Routes>
      </FeatureProvider>
    </AuthProvider>
  </BrowserRouter>
);

// MSAL must finish handleRedirectPromise() before the first render, otherwise the
// code fragment Entra puts in the URL is dropped and sign-in silently loops.
void initializeAuth().finally(() => {
  ReactDOM.createRoot(document.getElementById("root")!).render(app);
});