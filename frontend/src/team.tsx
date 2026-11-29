import { Copy, ExternalLink, UserPlus } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Navigate } from 'react-router-dom';

import { StatusPill, titleCase } from './components';
import { LOCAL_PILOT } from './pilot';
import { useSession } from './session';
import { Empty, ErrorNotice, formatDate, PageHeading, Pager, route, useMutation, usePages, useRead } from './workflow/shared';
import './team.css';

type InvitationRole = 'employee' | 'manager';
type InvitationStatus = 'pending' | 'accepted' | 'revoked' | 'expired';

interface Member {
  user_id: string;
  username: string;
  display_name: string;
  role: 'owner' | InvitationRole;
  status: string;
}

interface Invitation {
  invitation_id: string;
  username: string;
  display_name: string;
  role: InvitationRole;
  status: InvitationStatus;
  expires_at: string;
}

interface CreatedInvitation extends Invitation {
  company_id: string;
  token: string;
}

interface TeamPageResult<T> {
  items: T[];
  next_cursor: string | null;
}

function InvitationLink({ invitation }: { invitation: CreatedInvitation }) {
  const [copyState, setCopyState] = useState('');
  const link = new URL('/join', window.location.origin);
  link.hash = new URLSearchParams({
    token: invitation.token,
    company: invitation.company_id,
    username: invitation.username,
  }).toString();
  const address = link.href;

  async function copyLink() {
    try {
      await navigator.clipboard.writeText(address);
      setCopyState('Invitation link copied.');
    } catch {
      setCopyState('Copy the link from the field above.');
    }
  }

  return <div className="team-link wf-stack wf-dense" role="region" aria-label="Invitation link">
    <p>Share this link privately with {invitation.display_name}. It expires {formatDate(invitation.expires_at)}.</p>
    <label className="field wf-field">
      Invitation link
      <input readOnly value={address} onFocus={(event) => event.currentTarget.select()} />
    </label>
    <div className="wf-actions">
      <button type="button" className="button secondary" onClick={() => void copyLink()}>
        <Copy size={16} aria-hidden="true" /> Copy invitation link
      </button>
      <a className="button secondary" href={address} target="_blank" rel="noopener noreferrer">
        <ExternalLink size={16} aria-hidden="true" /> Open invitation link
      </a>
    </div>
    {copyState ? <p className="wf-muted" role="status">{copyState}</p> : null}
  </div>;
}

function ManageTeam() {
  const memberPages = usePages();
  const invitationPages = usePages();
  const members = useRead<TeamPageResult<Member>>(route('/members', { limit: '25', after: memberPages.cursor }));
  const invitations = useRead<TeamPageResult<Invitation>>(
    route('/member-invitations', { limit: '25', after: invitationPages.cursor }),
  );
  const create = useMutation();
  const revoke = useMutation();
  const [displayName, setDisplayName] = useState('');
  const [username, setUsername] = useState('');
  const [role, setRole] = useState<InvitationRole>('employee');
  const [fresh, setFresh] = useState<CreatedInvitation | null>(null);
  const [notice, setNotice] = useState('');

  async function createInvitation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = displayName.trim();
    const subject = username.trim();
    if (!name || !subject) return;
    setNotice('');
    const created = await create.send<CreatedInvitation>('/member-invitations', {
      display_name: name, username: subject, role,
    });
    if (created) {
      setFresh(created);
      setDisplayName('');
      setUsername('');
      invitationPages.reset();
      invitations.refresh();
    }
  }

  async function revokeInvitation(invitation: Invitation) {
    const revoked = await revoke.send<Invitation>('/member-invitations/' + invitation.invitation_id + '/revoke');
    if (revoked) {
      if (fresh?.invitation_id === invitation.invitation_id) setFresh(null);
      setNotice('Invitation revoked for ' + invitation.username + '.');
      invitations.refresh();
    }
  }

  return <div className="workflow wf-stack team">
    <PageHeading title="Team" description="Invite employees and managers to this workspace." />
    <section className="panel wf-panel" aria-labelledby="team-invite-heading">
      <div className="wf-section-heading">
        <UserPlus size={20} aria-hidden="true" />
        <div><h2 id="team-invite-heading">Invite a team member</h2>
          <p>The recipient sets their own password using a one-time link.</p></div>
      </div>
      <form className="team-invite-form" onSubmit={(event) => void createInvitation(event)}>
        <label className="field wf-field">
          Display name
          <input value={displayName} onChange={(event) => setDisplayName(event.target.value)}
            autoComplete="off" maxLength={160} required />
        </label>
        <label className="field wf-field">
          Username
          <input value={username} onChange={(event) => setUsername(event.target.value)}
            autoComplete="off" autoCapitalize="off" spellCheck={false} maxLength={120} required />
        </label>
        <div className="field wf-field">
          <label htmlFor="team-invite-role">Role</label>
          <select id="team-invite-role" value={role} onChange={(event) => setRole(event.target.value as InvitationRole)}>
            <option value="employee">Employee</option>
            <option value="manager">Manager</option>
          </select>
        </div>
        <button type="submit" className="button primary" disabled={create.busy || !displayName.trim() || !username.trim()}>
          {create.busy ? 'Creating…' : 'Create invitation'}
        </button>
      </form>
      <ErrorNotice error={create.error} />
      {fresh ? <InvitationLink key={fresh.invitation_id} invitation={fresh} /> : null}
    </section>
    <section className="panel wf-panel" aria-labelledby="team-members-heading">
      <div className="wf-section-heading wf-split">
        <h2 id="team-members-heading">Members</h2>
        <button type="button" className="button secondary" onClick={members.refresh}>Refresh members</button>
      </div>
      {members.loading ? <p className="wf-muted" role="status">Loading members…</p> : null}
      <ErrorNotice error={members.error} />
      {members.data?.items.length ? <div className="wf-scroll" role="region" aria-label="Members table" tabIndex={0}>
        <table className="data-table wf-table">
          <thead><tr><th scope="col">Name</th><th scope="col">Username</th><th scope="col">Role</th><th scope="col">Status</th></tr></thead>
          <tbody>{members.data.items.map((member) => <tr key={member.user_id}>
            <th scope="row">{member.display_name}</th><td>{member.username}</td><td>{titleCase(member.role)}</td>
            <td><StatusPill status={member.status} /></td>
          </tr>)}</tbody>
        </table>
      </div> : members.data ? <Empty>No members to show.</Empty> : null}
      <Pager page={memberPages.page} onBack={memberPages.page > 1 ? memberPages.back : undefined}
        onNext={members.data?.next_cursor ? () => memberPages.next(members.data!.next_cursor!) : undefined} />
    </section>
    <section className="panel wf-panel" aria-labelledby="team-invitations-heading">
      <div className="wf-section-heading wf-split">
        <h2 id="team-invitations-heading">Invitations</h2>
        <button type="button" className="button secondary" onClick={invitations.refresh}>Refresh invitations</button>
      </div>
      {invitations.loading ? <p className="wf-muted" role="status">Loading invitations…</p> : null}
      {notice ? <p className="wf-muted" role="status">{notice}</p> : null}
      <ErrorNotice error={invitations.error ?? revoke.error} />
      {invitations.data?.items.length ? <div className="wf-scroll" role="region" aria-label="Invitations table" tabIndex={0}>
        <table className="data-table wf-table">
          <thead><tr><th scope="col">Username</th><th scope="col">Role</th><th scope="col">Expires</th>
            <th scope="col">Status</th><th scope="col">Actions</th></tr></thead>
          <tbody>{invitations.data.items.map((invitation) => <tr key={invitation.invitation_id}>
            <th scope="row">{invitation.username}</th><td>{titleCase(invitation.role)}</td>
            <td>{formatDate(invitation.expires_at)}</td><td><StatusPill status={invitation.status} /></td>
            <td>{invitation.status === 'pending' ? <button type="button" className="button secondary"
              aria-label={'Revoke invitation for ' + invitation.username} disabled={revoke.busy}
              onClick={() => void revokeInvitation(invitation)}>Revoke invitation</button> : '—'}</td>
          </tr>)}</tbody>
        </table>
      </div> : invitations.data ? <Empty>No invitations yet.</Empty> : null}
      <Pager page={invitationPages.page} onBack={invitationPages.page > 1 ? invitationPages.back : undefined}
        onNext={invitations.data?.next_cursor ? () => invitationPages.next(invitations.data!.next_cursor!) : undefined} />
    </section>
  </div>;
}

export function TeamPage() {
  const { user } = useSession();
  return !LOCAL_PILOT && user?.role === 'owner' ? <ManageTeam /> : <Navigate to="/" replace />;
}

