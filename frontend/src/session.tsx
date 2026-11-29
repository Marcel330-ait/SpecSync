import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { api, ApiError, getToken, SESSION_EXPIRED, setToken } from './api';
import { LOCAL_PILOT } from './pilot';

export interface UserProfile {
  user_id: string;
  company_id: string;
  role: 'owner' | 'manager' | 'employee';
  display_name: string;
  company_name: string;
}

interface Session {
  user: UserProfile | null;
  loading: boolean;
  error: string | null;
  expired: boolean;
  reload: () => void;
  signIn: (company: string, username: string, password: string) => Promise<void>;
  signOut: () => void;
}

const SessionContext = createContext<Session | null>(null);

function pilotSessionError(failure: unknown) {
  if (failure instanceof ApiError) {
    switch (failure.status) {
      case 403:
        return 'Open the local workspace at the address your administrator provided, then try again.';
      case 404:
        return 'This workspace is configured for sign-in. Open the standard sign-in page or restart the local preview.';
      case 429:
        return 'Too many sign-in attempts. Wait a moment and try again.';
      case 503:
        return 'The local workspace account is unavailable. Ask your administrator to check the workspace setup.';
    }
  }
  return 'The local workspace could not open. Check that it is running, then try again.';
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<UserProfile | null>(null);
  const [loading, setLoading] = useState(() => LOCAL_PILOT || !!getToken());
  const [error, setError] = useState<string | null>(null);
  const [expired, setExpired] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const pilotReady = useRef(false);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  const signOut = useCallback(() => {
    pilotReady.current = false;
    setToken(null);
    setUser(null);
    setError(null);
    setLoading(false);
  }, []);

  useEffect(() => {
    const onExpired = () => {
      if (LOCAL_PILOT && !pilotReady.current) return;
      signOut();
      if (LOCAL_PILOT) {
        setLoading(true);
        reload();
      } else {
        setExpired(true);
      }
    };
    window.addEventListener(SESSION_EXPIRED, onExpired);
    return () => window.removeEventListener(SESSION_EXPIRED, onExpired);
  }, [reload, signOut]);

  useEffect(() => {
    if (!LOCAL_PILOT && !getToken()) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError(null);

    async function openWorkspace() {
      let token = getToken();
      try {
        if (LOCAL_PILOT) {
          const result = await api<{ access_token: string }>('/auth/local-session', {
            method: 'POST',
            headers: { 'X-SpecSync-Local-Pilot': '1' },
            signal,
          });
          if (signal.aborted) return;
          if (typeof result.access_token !== 'string' || !result.access_token) {
            throw new Error('The local workspace session could not be opened.');
          }
          token = result.access_token;
          setToken(token);
        }
        const profile = await api<UserProfile>('/me', { signal });
        if (!signal.aborted && token === getToken()) {
          pilotReady.current = LOCAL_PILOT;
          setUser(profile);
        }
      } catch (failure) {
        if (!signal.aborted && token === getToken()) {
          if (LOCAL_PILOT) setToken(null);
          setError(LOCAL_PILOT ? pilotSessionError(failure) : (
            failure instanceof Error ? failure.message : 'Could not open the workspace.'
          ));
        }
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    }

    queueMicrotask(() => {
      if (!signal.aborted) void openWorkspace();
    });
    return () => controller.abort();
  }, [refresh]);

  async function signIn(company: string, username: string, password: string) {
    const result = await api<{ access_token: string }>('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ company_id: company, username, password }),
    });
    setToken(result.access_token);
    try {
      setUser(await api<UserProfile>('/me'));
      setExpired(false);
    } catch (failure) {
      signOut();
      if (failure instanceof ApiError && failure.status === 403) {
        throw new Error('This account does not have access to the workspace.', { cause: failure });
      }
      throw failure;
    }
  }

  return (
    <SessionContext.Provider value={{ user, loading, error, expired, reload, signIn, signOut }}>
      {children}
    </SessionContext.Provider>
  );
}

export function useSession() {
  const context = useContext(SessionContext);
  if (!context) throw new Error('SessionProvider is required');
  return context;
}
