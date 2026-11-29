import { ArrowRight } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';

import { api } from './api';
import { ErrorBanner } from './components';
import { useSession } from './session';

export interface InviteLogin {
  company: string;
  username: string;
}

function invitationFromHash(hash: string) {
  const fields = new URLSearchParams(hash.slice(1));
  const token = fields.get('token') ?? '';
  const company = fields.get('company') ?? '';
  const username = fields.get('username') ?? '';
  const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
  return {
    token: /^[A-Za-z0-9_-]{24,128}$/.test(token) ? token : '',
    login: {
      company: uuid.test(company) ? company : '',
      username: /^[A-Za-z0-9_.@-]{1,120}$/.test(username) ? username : '',
    },
  };
}

export function AcceptInvitationForm() {
  const location = useLocation();
  const navigate = useNavigate();
  const { user, signOut } = useSession();
  const [invitation] = useState(() => invitationFromHash(location.hash));
  const [password, setPassword] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [error, setError] = useState('');
  const [activated, setActivated] = useState(false);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);

  useEffect(() => {
    if (window.location.hash) window.history.replaceState(window.history.state, '', window.location.pathname);
  }, []);

  function openLogin() {
    if (user) signOut();
    navigate('/', { replace: true, state: { inviteLogin: invitation.login } });
  }

  async function activate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!invitation.token || inFlight.current) return;
    const length = Array.from(password).length;
    if (length < 12 || length > 1024) {
      setError('Use a password with 12 to 1,024 characters.');
      return;
    }
    if (password !== confirmation) {
      setError('The passwords do not match.');
      return;
    }
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      await api<void>('/auth/accept-invitation', {
        method: 'POST',
        body: JSON.stringify({ token: invitation.token, password }),
      });
      setPassword('');
      setConfirmation('');
      if (user) setActivated(true);
      else openLogin();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Account activation failed. Try again.');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  if (activated || !invitation.token) return <section className="login-form">
    <header><h1>Accept invitation</h1><p>{activated
      ? 'Your account is active. Continue to sign in with your new password.'
      : 'Open the complete invitation link from your workspace owner.'}</p></header>
    {activated ? <button type="button" className="button primary" onClick={openLogin}>Continue to sign in</button>
      : <Link className="button secondary" to="/">Back to sign in</Link>}
  </section>;

  return <form className="login-form" onSubmit={(event) => void activate(event)}>
    <header><h1>Accept invitation</h1><p>Choose a password to activate your account.</p></header>
    {error ? <ErrorBanner message={error} /> : null}
    <label className="field">
      New password
      <input name="password" type="password" autoComplete="new-password" aria-describedby="invite-password-help"
        value={password} onChange={(event) => setPassword(event.target.value)} required />
    </label>
    <p id="invite-password-help" className="muted">Use 12 or more characters.</p>
    <label className="field">
      Confirm password
      <input name="confirmation" type="password" autoComplete="new-password"
        value={confirmation} onChange={(event) => setConfirmation(event.target.value)} required />
    </label>
    <button type="submit" className="button primary" disabled={busy}>
      {busy ? 'Activating…' : 'Activate account'} <ArrowRight size={17} aria-hidden="true" />
    </button>
  </form>;
}

