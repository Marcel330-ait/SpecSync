import '@fontsource-variable/inter';
import './styles.css';
import { lazy, StrictMode, Suspense, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter, Link, NavLink, Navigate, Outlet, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import {
  ArrowRight,
  Boxes,
  Building2,
  ChevronRight,
  ClipboardCheck,
  Factory,
  FileUp,
  LayoutDashboard,
  LockKeyhole,
  LogOut,
  Menu,
  MessagesSquare,
  Moon,
  Sparkles,
  Sun,
  UserRound,
  Users,
  X,
} from 'lucide-react';
import { EmptyState, ErrorBanner, Loading, titleCase } from './components';
import { DashboardPage } from './dashboard';
import { CatalogPage, ProductPage, SuppliersPage } from './catalog';
import { BatchReviewPage, ChangeReviewPage, ImportsPage } from './workflow';
import { AgentsPage } from './workflow/agent-tasks';
import { SessionProvider, useSession } from './session';
import { LOCAL_PILOT } from './pilot';
import { AcceptInvitationForm, type InviteLogin } from './accept-invitation';
import { TeamPage } from './team';

const PLATFORM_NAME = 'SpecSync';
const REVIEW_DEMO = import.meta.env.DEV && import.meta.env.VITE_SPECSYNC_REVIEW_DEMO === '1';
const WorkshopPage = lazy(() => import('./workshop/workshop-page'));
const CommunicationsPage = lazy(() => import('./communications'));

const sections = [
  { url: '/', title: 'Overview', icon: LayoutDashboard },
  { url: '/products', title: 'Product catalog', icon: Boxes },
  { url: '/imports', title: 'Import workspace', icon: FileUp },
  { url: '/ai', title: 'AI workspace', icon: Sparkles },
  { url: '/workshop', title: 'Agent workshop', icon: Factory },
  { url: '/communications', title: 'Communications', icon: MessagesSquare },
  { url: '/changes', title: 'Change review', icon: ClipboardCheck },
  { url: '/suppliers', title: 'Suppliers', icon: Building2 },
  { url: '/team', title: 'Team', icon: Users },
];

function ThemeToggle() {
  const [light, setLight] = useState(() => localStorage.getItem('specsync.theme') !== 'dark');
  useEffect(() => {
    document.documentElement.dataset.theme = light ? 'light' : 'dark';
    localStorage.setItem('specsync.theme', light ? 'light' : 'dark');
  }, [light]);
  return (
    <button
      type="button"
      className="icon-button"
      aria-label={light ? 'Switch to dark theme' : 'Switch to light theme'}
      title={light ? 'Dark theme' : 'Light theme'}
      onClick={() => setLight((value) => !value)}
    >
      {light ? <Moon size={17} /> : <Sun size={18} />}
    </button>
  );
}

function SpecSyncLogo() {
  return (
    <span className="specsync-logo">
      <img src="/specsync-lockup.svg" alt="SpecSync" width="982" height="234" />
    </span>
  );
}

function LoginFrame({ children }: { children: ReactNode }) {
  return (
    <main className="login-layout">
      <div className="login-scene">
        <header className="login-top">
          <SpecSyncLogo />
          {REVIEW_DEMO && <span className="demo-indicator">Demo workspace</span>}
          <ThemeToggle />
        </header>
        {children}
      </div>
    </main>
  );
}

function LoginPage() {
  const { signIn, expired } = useSession();
  const location = useLocation();
  const navigate = useNavigate();
  const inviteLogin = (location.state as { inviteLogin?: InviteLogin } | null)?.inviteLogin;
  const [company, setCompany] = useState(inviteLogin?.company ?? '');
  const [username, setUsername] = useState(inviteLogin?.username ?? '');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      await signIn(company.trim(), username.trim(), password);
      if (inviteLogin) navigate(location.pathname, { replace: true });
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Sign-in failed. Try again.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <LoginFrame>
      <form className="login-form" onSubmit={submit}>
        <header>
          <h1>{PLATFORM_NAME}</h1>
          <p>{inviteLogin ? 'Account activated. Sign in with your new password.' : 'Sign in with your company account.'}</p>
        </header>
        {(error || expired) && (
          <ErrorBanner message={error ?? 'Your session expired. Sign in to continue.'} />
        )}
        <label className="field">
          Company ID
          <span className="login-input">
            <Building2 size={16} strokeWidth={1.6} aria-hidden="true" />
            <input
              name="company"
              required
              maxLength={36}
              placeholder="Enter company ID"
              autoCapitalize="off"
              value={company}
              onChange={(event) => setCompany(event.target.value)}
            />
          </span>
        </label>
        <label className="field">
          Username
          <span className="login-input">
            <UserRound size={16} strokeWidth={1.6} aria-hidden="true" />
            <input
              name="username"
              autoComplete="username"
              required
              value={username}
              onChange={(event) => setUsername(event.target.value)}
            />
          </span>
        </label>
        <label className="field">
          Password
          <span className="login-input">
            <LockKeyhole size={16} strokeWidth={1.6} aria-hidden="true" />
            <input
              name="password"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
          </span>
        </label>
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? 'Signing in…' : 'Sign in'} <ArrowRight size={17} />
        </button>
      </form>
    </LoginFrame>
  );
}

function ApplicationFrame() {
  const { user, error, loading, reload, signOut } = useSession();
  const location = useLocation();
  const [mobileMenu, setMobileMenu] = useState(false);
  const menuToggle = useRef<HTMLButtonElement>(null);
  const menuClose = useRef<HTMLButtonElement>(null);
  useEffect(() => setMobileMenu(false), [location.pathname]);
  useEffect(() => {
    if (mobileMenu) menuClose.current?.focus();
  }, [mobileMenu]);

  function closeMenu() {
    setMobileMenu(false);
    menuToggle.current?.focus();
  }

  if (loading)
    return (
      <main className="boot-state">
        <Loading>{LOCAL_PILOT ? 'Opening the local workspace…' : 'Opening your workspace…'}</Loading>
      </main>
    );
  if (LOCAL_PILOT && !user)
    return (
      <main className="boot-state">
        <h1 className="page-title">Local workspace unavailable</h1>
        <ErrorBanner message={error ?? 'Restart the local workspace, then try again.'} retry={reload} />
      </main>
    );
  if (error && !user)
    return (
      <main className="boot-state">
        <ErrorBanner message={error} retry={reload} />
        <button className="button secondary" onClick={signOut}>
          Back to sign in
        </button>
      </main>
    );
  if (!user) return <LoginPage />;
  const visibleSections = sections.filter(({ url }) => url !== '/team' || (!LOCAL_PILOT && user.role === 'owner'));
  const section =
    visibleSections.find(({ url }) => url !== '/' && location.pathname.startsWith(`${url}/`)) ??
    visibleSections.find(({ url }) => url === location.pathname);
  const initials = user.display_name
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((word) => word[0]?.toUpperCase())
    .join('');

  return (
    <div className="app-frame">
      <a href="#main-content" className="skip-link">
        Skip to content
      </a>
      {mobileMenu && (
        <button
          className="mobile-overlay"
          type="button"
          onClick={closeMenu}
          aria-label="Close navigation"
          tabIndex={-1}
        />
      )}
      <aside id="workspace-navigation" className={`sidebar${mobileMenu ? ' mobile-open' : ''}`}
        onKeyDown={(event) => { if (mobileMenu && event.key === 'Escape') closeMenu(); }}>
        <Link to="/" className="app-brand" aria-label="SpecSync overview">
          <SpecSyncLogo />
        </Link>
        <button
          type="button"
          className="icon-button sidebar-close"
          ref={menuClose}
          onClick={closeMenu}
          aria-label="Close navigation"
        >
          <X size={20} />
        </button>
        <div className="workspace-card">
          <span className="workspace-icon">
            <Building2 size={17} />
          </span>
          <span>
            <strong>{LOCAL_PILOT ? 'SpecSync workspace' : user.company_name}</strong>
            <small>{LOCAL_PILOT ? 'Local preview' : 'Company workspace'}</small>
          </span>
        </div>
        <nav className="side-nav" aria-label="Main navigation">
          {visibleSections.map(({ url, title, icon: Icon }) => (
            <NavLink to={url} key={url} end={url === '/'}>
              <Icon size={19} strokeWidth={1.75} />
              <span>{title}</span>
            </NavLink>
          ))}
        </nav>
        <div className="sidebar-profile">
          <span className="avatar" aria-hidden="true">
            {initials || '•'}
          </span>
          <span>
            <strong>{user.display_name}</strong>
            <small>{titleCase(user.role)}</small>
          </span>
          {!LOCAL_PILOT && (
            <button
              type="button"
              className="icon-button"
              title="Sign out"
              aria-label="Sign out"
              onClick={signOut}
            >
              <LogOut size={18} />
            </button>
          )}
        </div>
      </aside>
      <div className="app-body">
        <header className="top-bar">
          <button
            type="button"
            className="icon-button menu-toggle"
            aria-label="Open navigation"
            aria-expanded={mobileMenu}
            aria-controls="workspace-navigation"
            ref={menuToggle}
            onClick={() => setMobileMenu(true)}
          >
            <Menu size={21} />
          </button>
          <div className="breadcrumbs">
            <span>Workspace</span>
            <ChevronRight size={15} />
            {section ? <Link to={section.url}>{section.title}</Link> : <span>SpecSync</span>}
          </div>
          {REVIEW_DEMO && <span className="demo-indicator">Demo workspace</span>}
          <ThemeToggle />
        </header>
        <main id="main-content" className="app-content">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

function App() {
  return (
    <Routes>
      {!LOCAL_PILOT && <Route path="join" element={<LoginFrame><AcceptInvitationForm /></LoginFrame>} />}
      <Route element={<ApplicationFrame />}>
        <Route index element={<DashboardPage />} />
        <Route path="products" element={<CatalogPage />} />
        <Route path="products/:productId" element={<ProductPage />} />
        <Route path="imports" element={<ImportsPage />} />
        <Route path="imports/:jobId" element={<ImportsPage />} />
        <Route path="imports/:jobId/review" element={<BatchReviewPage />} />
        <Route path="ai" element={<AgentsPage />} />
        <Route path="ai/:taskId" element={<AgentsPage />} />
        <Route path="workshop" element={<Suspense fallback={<Loading>Opening the workshop…</Loading>}><WorkshopPage /></Suspense>} />
        <Route path="communications" element={<Suspense fallback={<Loading>Opening communications…</Loading>}><CommunicationsPage /></Suspense>} />
        <Route path="changes" element={<ChangeReviewPage />} />
        <Route path="changes/:changeId" element={<ChangeReviewPage />} />
        <Route path="suppliers" element={<SuppliersPage />} />
        <Route path="suppliers/:supplierId" element={<SuppliersPage />} />
        {!LOCAL_PILOT && <Route path="team" element={<TeamPage />} />}
        <Route
          path="404"
          element={<EmptyState icon={Boxes} title="Page not found" to="/" label="Back to overview" />}
        />
        <Route path="*" element={<Navigate to="/404" replace />} />
      </Route>
    </Routes>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <BrowserRouter>
      <SessionProvider>
        <App />
      </SessionProvider>
    </BrowserRouter>
  </StrictMode>,
);
