import {
  ArrowRight,
  ArrowUpRight,
  Boxes,
  Building2,
  CheckCircle2,
  CircleAlert,
  ClipboardCheck,
  FileSpreadsheet,
  History,
  type LucideIcon,
} from 'lucide-react';
import { useCallback } from 'react';
import { Link } from 'react-router-dom';
import { api } from './api';
import {
  EmptyState,
  ErrorBanner,
  formatDate,
  Loading,
  StatusPill,
  titleCase,
  useResource,
} from './components';
import { canReview, type ImportState } from './workflow/types';
import { QuickStart } from './workflow/quick-start';
import { FileName } from './workflow/filename';
import './operations.css';

interface Overview {
  product_count: number;
  supplier_count: number;
  pending_draft_count: number;
  exception_job_count: number;
  recent_imports: {
    job_id: string;
    original_filename: string;
    created_at: string;
    status: ImportState;
    expected_items: number | null;
  }[];
  recent_activity: {
    audit_id: string;
    action: string;
    entity_type: string;
    entity_id: string | null;
    actor_name: string | null;
    occurred_at: string;
  }[];
}

type CountKey = 'product_count' | 'supplier_count' | 'pending_draft_count' | 'exception_job_count';
const metrics: { key: CountKey; label: string; to: string; icon: LucideIcon }[] = [
  { key: 'product_count', label: 'Total products', to: '/products', icon: Boxes },
  { key: 'supplier_count', label: 'Suppliers', to: '/suppliers', icon: Building2 },
  {
    key: 'pending_draft_count',
    label: 'Drafts pending review',
    to: '/imports#history',
    icon: ClipboardCheck,
  },
  {
    key: 'exception_job_count',
    label: 'Imports with exceptions',
    to: '/imports#history',
    icon: CircleAlert,
  },
];

const actions: Record<string, string> = {
  'supplier.created': 'Supplier created',
  'changeset.proposed': 'Product change submitted',
  'changeset.approved': 'Product change approved',
  'changeset.rejected': 'Product change declined',
  'changeset.published': 'Product update published',
  'product.deleted': 'Product archived',
  'product.restored': 'Product restored',
};

function activityPath(entity: string, identifier: string | null) {
  if (!identifier) return null;
  if (entity === 'changeset') return `/changes/${identifier}`;
  if (entity === 'supplier') return `/suppliers/${identifier}`;
  if (entity === 'product') return `/products/${identifier}`;
  return null;
}

export function DashboardPage() {
  const load = useCallback((signal: AbortSignal) => api<Overview>('/dashboard', { signal }), []);
  const { data, error, loading, reload } = useResource(load);
  const hasPendingReviews = Boolean(data?.pending_draft_count);

  return (
    <div className="page-stack dashboard-page ops-dashboard">
      <QuickStart primary />
      <header className="ops-overview">
        <div className="ops-overview-intro">
          <h2 className="page-title">Overview</h2>
        </div>
        {hasPendingReviews ? (
          <Link className="ops-next-step" to="/imports#history">
            <span className="ops-next-icon"><ClipboardCheck size={19} strokeWidth={1.65} aria-hidden="true" /></span>
            <span>
              <strong>Review product drafts</strong>
              <small>Open an import ready for review</small>
            </span>
            <ArrowRight className="ops-next-arrow" size={16} aria-hidden="true" />
          </Link>
        ) : data ? (
          <div className="ops-next-step">
            <span className="ops-next-icon"><CheckCircle2 size={19} strokeWidth={1.65} aria-hidden="true" /></span>
            <strong>Review queue is clear</strong>
          </div>
        ) : null}
      </header>
      {error && <ErrorBanner message={error} retry={reload} />}
      <section className="metric-grid" aria-label="Workspace metrics">
        {metrics.map(({ key, label, to, icon: Icon }) => (
          <Link to={to} className="metric-card panel" key={key}>
            <div>
              <span className="metric-icon" data-tone={key === 'exception_job_count' && data?.exception_job_count ? 'attention' : undefined}>
                <Icon size={20} strokeWidth={1.75} aria-hidden="true" />
              </span>
              <ArrowUpRight size={16} className="metric-arrow" aria-hidden="true" />
            </div>
            <strong>{data ? data[key].toLocaleString('en') : '—'}</strong>
            <span>{label}</span>
          </Link>
        ))}
      </section>
      {loading && !data ? (
        <Loading>Loading workspace data…</Loading>
      ) : (
        data && (
          <div className="dashboard-grid">
            <section className="panel">
              <header className="panel-heading">
                <h2>Recent imports</h2>
                <Link className="text-link" to="/imports#history">
                  View all <ArrowRight size={15} aria-hidden="true" />
                </Link>
              </header>
              {data.recent_imports.length ? (
                <ul className="ops-recent-imports">
                  {data.recent_imports.map((job) => (
                    <li key={job.job_id}>
                      <Link to={`/imports/${job.job_id}${canReview(job.status) ? '/review' : ''}`}>
                        <span className="row-icon"><FileSpreadsheet size={18} aria-hidden="true" /></span>
                        <span className="ops-import-name">
                          <strong><FileName name={job.original_filename} /></strong>
                          <small>{formatDate(job.created_at, true)}{job.expected_items !== null ? ` · ${job.expected_items.toLocaleString('en')} ${job.expected_items === 1 ? 'item' : 'items'}` : ''}</small>
                        </span>
                        <StatusPill status={job.status} />
                      </Link>
                    </li>
                  ))}
                </ul>
              ) : (
                <EmptyState
                  icon={FileSpreadsheet}
                  title="No imports yet"
                  detail="Uploaded files and their progress will appear here."
                />
              )}
            </section>
            <section className="panel">
              <header className="panel-heading">
                <h2>Recent changes</h2>
              </header>
              {data.recent_activity.length ? (
                <ul className="activity-list">
                  {data.recent_activity.map((event) => {
                    const action = actions[event.action] ?? titleCase(event.action.replace('.', ' '));
                    const to =
                      event.action === 'product.deleted'
                        ? null
                        : activityPath(event.entity_type, event.entity_id);
                    const Icon =
                      event.entity_type === 'supplier'
                        ? Building2
                        : event.entity_type === 'product'
                          ? Boxes
                          : ClipboardCheck;
                    return (
                      <li key={event.audit_id}>
                        <span className="row-icon">
                          <Icon size={17} aria-hidden="true" />
                        </span>
                        <span>
                          {to ? <Link to={to}>{action}</Link> : <strong>{action}</strong>}
                          <small>
                            {[event.actor_name, formatDate(event.occurred_at, true)]
                              .filter(Boolean)
                              .join(' · ')}
                          </small>
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <EmptyState
                  icon={History}
                  title="No business activity yet"
                  detail="Recent approvals, publications and supplier changes will appear here."
                />
              )}
            </section>
          </div>
        )
      )}
    </div>
  );
}
