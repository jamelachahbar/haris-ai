// src/contexts/TourContext.tsx
import { createContext, useContext, useState, useCallback, type ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';

interface TourContextValue {
  isRunning: boolean;
  stepIndex: number;
  startTour: () => void;
  stopTour: () => void;
  setStepIndex: (index: number) => void;
  hasSeenTour: boolean;
}

const TourContext = createContext<TourContextValue | null>(null);

export function TourProvider({ children }: { children: ReactNode }) {
  const [isRunning, setIsRunning] = useState(false);
  const [stepIndex, setStepIndex] = useState(0);
  const [hasSeenTour, setHasSeenTour] = useState(
    () => localStorage.getItem('haris_tour_seen') === 'true'
  );
  const navigate = useNavigate();

  const startTour = useCallback(() => {
    // Navigate to chat page so all tour targets are in the DOM
    navigate('/chat');
    // Small delay to allow navigation + render before joyride attaches
    setTimeout(() => {
      setStepIndex(0);
      setIsRunning(true);
    }, 400);
  }, [navigate]);

  const stopTour = useCallback(() => {
    setIsRunning(false);
    setStepIndex(0);
    setHasSeenTour(true);
    localStorage.setItem('haris_tour_seen', 'true');
  }, []);

  return (
    <TourContext.Provider value={{ isRunning, stepIndex, startTour, stopTour, setStepIndex, hasSeenTour }}>
      {children}
    </TourContext.Provider>
  );
}

export function useTour() {
  const ctx = useContext(TourContext);
  if (!ctx) throw new Error('useTour must be used within TourProvider');
  return ctx;
}
