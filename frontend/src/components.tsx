import { AlertCircle, ArrowRight, LoaderCircle, type LucideIcon } from 'lucide-react';
import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';

export function titleCase(value: string) {
  return value.replace(/[_-]/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase());
}

export function formatDate(value: string, time = false) {
  return Intl.DateTimeFormat('en', {
    month: 'short',
    day: 'numeric',
    ...(time ? { hour: 'numeric', minute: '2-digit' } : { year: 'numeric' }),
  }).format(new Date(value));
}

export function useResource<T>(load: (signal: AbortSignal) => Promise<T>) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [version, setVersion] = useState(0);
  const reload = useCallback(() => setVersion((previous) => previous + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    setLoading(true);
    load(controller.signal)
      .then((next) => {
        if (!controller.signal.aborted) setData(next);
      })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted)
          setError(reason instanceof Error ? reason.message : 'Request failed. Try again.');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [load, version]);
  return { data, error, loading, reload };
}

export function PageHeader({
  title,
  subtitle,
  action,
}: {
  title: string;
  subtitle?: string;
  action?: ReactNode;
}) {
  return (
    <header className="page-heading">
      <div>
        <h1 className="page-title">{title}</h1>
        {subtitle && <p className="page-subtitle">{subtitle}</p>}
      </div>
      {action}
    </header>
  );
}

export function ErrorBanner({ message, retry }: { message: string; retry?: () => void }) {
  return (
    <div role="alert" className="error-banner">
      <AlertCircle size={17} />
      <span>{message}</span>
      {retry && (
        <button type="button" className="button secondary" onClick={retry}>
          Try again
        </button>
      )}
    </div>
  );
}

export function Loading({ children = 'Loading…' }: { children?: ReactNode }) {
  return (
    <div className="loading-state" role="status">
      <LoaderCircle size={19} className="spin" />
      {children}
    </div>
  );
}

export function EmptyState({
  icon: Icon,
  title,
  detail,
  to,
  label,
}: {
  icon: LucideIcon;
  title: string;
  detail?: string;
  to?: string;
  label?: string;
}) {
  return (
    <div className="empty-state">
      <span className="empty-icon">
        <Icon size={22} strokeWidth={1.65} />
      </span>
      <strong>{title}</strong>
      {detail && <p>{detail}</p>}
      {to && label && (
        <Link to={to} className="text-link">
          {label} <ArrowRight size={14} />
        </Link>
      )}
    </div>
  );
}

const statusTone: Record<string, string> = {
  active: 'positive',
  approved: 'positive',
  completed: 'positive',
  published: 'positive',
  pending: 'neutral',
  running: 'progress',
  reviewing: 'progress',
  ready_for_review: 'warning',
  pending_review: 'warning',
  proposed: 'warning',
  failed: 'danger',
  failed_final: 'danger',
  conflicted: 'danger',
  rejected: 'danger',
};

export function StatusPill({ status }: { status: string }) {
  return (
    <span className={`status-pill ${statusTone[status] ?? 'neutral'}`}>
      <i aria-hidden="true" />
      {titleCase(status)}
    </span>
  );
}

export function Pagination({
  page,
  previous,
  next,
  disabled,
}: {
  page: number;
  previous?: () => void;
  next?: () => void;
  disabled?: boolean;
}) {
  return (
    <nav className="pagination" aria-label="Pagination">
      <span>Page {page}</span>
      <button className="button secondary" type="button" onClick={previous} disabled={disabled || !previous}>
        Previous
      </button>
      <button className="button secondary" type="button" onClick={next} disabled={disabled || !next}>
        Next
      </button>
    </nav>
  );
}
