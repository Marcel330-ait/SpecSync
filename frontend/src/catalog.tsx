import {
  ArrowLeft,
  ArrowRight,
  Building2,
  Download,
  FileCheck2,
  History,
  Image as ImageIcon,
  Layers3,
  Package,
  Plus,
  ScanLine,
  Search,
  Shirt,
  Upload,
} from 'lucide-react';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { api, mutationKey, openSource } from './api';
import {
  EmptyState,
  ErrorBanner,
  formatDate,
  Loading,
  PageHeader,
  Pagination,
  StatusPill,
  titleCase,
  useResource,
} from './components';
import { FileName } from './workflow/filename';
import { OriginalPreview } from './workflow/source-preview';
import { SplitView } from './workflow/split-view';
import { WorkbookImageGallery } from './workflow/workbook-images';
import './catalog.css';

interface Supplier {
  supplier_id: string;
  display_name: string;
  notes: string | null;
}
interface Category {
  category_id: string;
  name: string;
}
interface Page<T> {
  items: T[];
  next_cursor: string | null;
}
interface ProductSummary {
  product_id: string;
  name: string;
  revision: number;
  category_id: string | null;
}
interface Sku {
  sku_id: string;
  internal_sku_code: string | null;
  size_label: string | null;
  status: string;
  packaging_spec: Record<string, unknown>;
}
interface Variant {
  variant_id: string;
  revision: number;
  color_label: string | null;
  skus: Sku[];
  material_details: Record<string, unknown>[];
  specifications: Record<string, unknown>;
}
interface Product extends ProductSummary {
  description: string | null;
  lifecycle_status: string;
  variants: Variant[];
  supplier_identifiers: { supplier_id: string; raw_code: string; variant_id: string | null }[];
}
interface Version {
  revision: number;
  snapshot: Product;
  created_at: string;
  change_set_id: string | null;
}
interface Source {
  file_id: string;
  supplier_id: string | null;
  original_filename: string;
  content_type: string;
  byte_size: number;
  created_at: string;
}
interface SupplierImport {
  job_id: string;
  supplier_id: string | null;
  original_filename: string;
  status: string;
  created_at: string;
}

const loadDimensions = (signal: AbortSignal) =>
  Promise.all([api<Supplier[]>('/suppliers', { signal }), api<Category[]>('/categories', { signal })]);
const loadSuppliers = (signal: AbortSignal) => api<Supplier[]>('/suppliers', { signal });
const XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const PDF_TYPE = 'application/pdf';
const CSV_TYPE = 'text/csv';

function isImage(source: Source) {
  return source.content_type === 'image/jpeg' || source.content_type === 'image/png';
}

export function CatalogPage() {
  const [params, setParams] = useSearchParams();
  const query = params.get('q') ?? '';
  const supplier = params.get('supplier_id') ?? '';
  const category = params.get('category_id') ?? '';
  const [search, setSearch] = useState(query);
  const [cursors, setCursors] = useState<string[]>([]);
  const dimensions = useResource(loadDimensions);
  const cursor = cursors.at(-1);
  const load = useCallback(
    (signal: AbortSignal) => {
      const filters = new URLSearchParams({ limit: '20' });
      if (query) filters.set('q', query);
      if (supplier) filters.set('supplier_id', supplier);
      if (category) filters.set('category_id', category);
      if (cursor) filters.set('cursor', cursor);
      return api<Page<ProductSummary>>(`/products?${filters}`, { signal });
    },
    [query, supplier, category, cursor],
  );
  const results = useResource(load);
  const [suppliers, categories] = dimensions.data ?? [[], []];

  useEffect(() => {
    setSearch(query);
    setCursors([]);
  }, [query, supplier, category]);

  function filter(name: string, value: string) {
    setCursors([]);
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next);
  }

  return (
    <div className="page-stack catalog-page">
      <PageHeader
        title="Product catalog"
        subtitle="Find published styles and review their colorways, fabrics and supplier references."
        action={<Link className="button secondary" to="/imports"><Upload size={16} aria-hidden="true" /> Upload supplier files</Link>}
      />
      <section className="panel catalog-results" aria-labelledby="published-styles">
        <header className="panel-heading">
          <h2 id="published-styles">Published styles</h2>
          {!results.loading && !results.error && results.data?.items.length ? <span className="catalog-result-count">{results.data.items.length} on this page</span> : null}
        </header>
        <div className="catalog-toolbar">
          <form
            className="search-control"
            onSubmit={(event) => {
              event.preventDefault();
              filter('q', search.trim());
            }}
          >
            <Search size={17} aria-hidden="true" />
            <input
              type="search"
              aria-label="Search by product name or supplier code"
              placeholder="Search name or supplier code"
              maxLength={300}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
            <button className="button secondary" type="submit">
              Search
            </button>
          </form>
          <label className="inline-field">
            <span className="sr-only">Supplier</span>
            <select
              aria-label="Supplier"
              value={supplier}
              onChange={(event) => filter('supplier_id', event.target.value)}
            >
              <option value="">All suppliers</option>
              {suppliers.map((item) => (
                <option key={item.supplier_id} value={item.supplier_id}>
                  {item.display_name}
                </option>
              ))}
            </select>
          </label>
          <label className="inline-field">
            <span className="sr-only">Category</span>
            <select
              aria-label="Category"
              value={category}
              onChange={(event) => filter('category_id', event.target.value)}
            >
              <option value="">All categories</option>
              {categories.map((item) => (
                <option key={item.category_id} value={item.category_id}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
        </div>
        {dimensions.error && <ErrorBanner message={dimensions.error} retry={dimensions.reload} />}
        {results.error && <ErrorBanner message={results.error} retry={results.reload} />}
        {results.loading ? (
          <Loading>Loading products…</Loading>
        ) : (
          !results.error &&
          results.data &&
          (results.data.items.length ? (
            <>
              <ul className="catalog-style-list" aria-label="Published styles">
                {results.data.items.map((item) => (
                  <li key={item.product_id}>
                    <Link className="catalog-style-link" to={`/products/${item.product_id}`}>
                      <span className="catalog-style-icon"><Shirt size={22} strokeWidth={1.45} aria-hidden="true" /></span>
                      <span className="catalog-style-info">
                        <strong>{item.name}</strong>
                        <small>{categories.find((entry) => entry.category_id === item.category_id)?.name ?? 'Uncategorized'}</small>
                      </span>
                      <span className="catalog-style-meta">Version {item.revision}</span>
                      <ArrowRight className="catalog-entry-arrow" size={17} aria-hidden="true" />
                    </Link>
                  </li>
                ))}
              </ul>
              {(cursors.length > 0 || results.data.next_cursor) && (
                <Pagination
                  page={cursors.length + 1}
                  previous={cursors.length ? () => setCursors((previous) => previous.slice(0, -1)) : undefined}
                  next={results.data.next_cursor ? () => setCursors((previous) => [...previous, results.data!.next_cursor!]) : undefined}
                />
              )}
            </>
          ) : (
            <EmptyState
              icon={Package}
              title={query || supplier || category ? 'No matching products' : 'No published products'}
              detail={
                query || supplier || category
                  ? 'Try a different product name, supplier code or filter.'
                  : 'Products appear here after an authorized reviewer publishes them.'
              }
              to={query || supplier || category ? undefined : '/imports'}
              label="Open import workspace"
            />
          ))
        )}
      </section>
    </div>
  );
}

function Values({ values }: { values: Record<string, unknown> }) {
  return (
    <dl className="property-list">
      {Object.entries(values).map(([label, value]) => (
        <div key={label}>
          <dt>{titleCase(label)}</dt>
          <dd>{typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value ?? '—')}</dd>
        </div>
      ))}
    </dl>
  );
}

function VariantCards({ product, suppliers }: { product: Product; suppliers: Supplier[] }) {
  return (
    <section className="panel">
      <header className="panel-heading">
        <div>
          <h2>Colorways and SKUs</h2>
          <p>
            {product.variants.length} {product.variants.length === 1 ? 'variant' : 'variants'}
          </p>
        </div>
      </header>
      {product.variants.length ? (
        <div className="variant-list">
          {product.variants.map((variant, index) => {
            const refs = product.supplier_identifiers.filter(
              (reference) => reference.variant_id === variant.variant_id,
            );
            const displayName = typeof variant.specifications.display_name === 'string' ? variant.specifications.display_name.trim() : '';
            return (
              <article className="variant-card" key={variant.variant_id}>
                <header>
                  <strong>{displayName || variant.color_label || `Variant ${index + 1}`}</strong>
                  <span className="simple-chip">v{variant.revision}</span>
                </header>
                {displayName && variant.color_label ? <p className="muted">{variant.color_label}</p> : null}
                {!!refs.length && (
                  <p className="variant-codes">
                    {refs.map((reference) => (
                      <span className="simple-chip" key={`${reference.supplier_id}:${reference.raw_code}`}>
                        {suppliers.find((entry) => entry.supplier_id === reference.supplier_id)?.display_name ??
                          'Supplier'}{' '}
                        · {reference.raw_code}
                      </span>
                    ))}
                  </p>
                )}
                <h3>Fabric composition</h3>
                {variant.material_details.length ? (
                  variant.material_details.map((material, position) => (
                    typeof material.composition_text === 'string' && Object.keys(material).length === 1
                      ? <p className="fabric-composition" key={position}>{material.composition_text}</p>
                      : <Values key={position} values={material} />
                  ))
                ) : (
                  <p className="muted">Fabric composition has not been recorded.</p>
                )}
                {!!Object.keys(variant.specifications).length && (
                  <>
                    <h3>Specifications</h3>
                    <Values values={variant.specifications} />
                  </>
                )}
                {variant.skus.length ? (
                  <div className="table-scroll">
                    <table className="data-table sku-table">
                      <thead>
                        <tr>
                          <th>SKU</th>
                          <th>Size</th>
                          <th>Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {variant.skus.map((sku) => (
                          <tr key={sku.sku_id}>
                            <td>
                              {sku.internal_sku_code ?? '—'}
                              {!!Object.keys(sku.packaging_spec).length && (
                                <Values values={sku.packaging_spec} />
                              )}
                            </td>
                            <td>{sku.size_label ?? '—'}</td>
                            <td>
                              <StatusPill status={sku.status} />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : <p className="muted variant-no-skus">No SKUs recorded.</p>}
              </article>
            );
          })}
        </div>
      ) : (
        <EmptyState icon={Layers3} title="No variants" />
      )}
    </section>
  );
}

function ProductSources({ productId, revision, onPreview, onPageChange }: {
  productId: string;
  revision?: number;
  onPreview: (source: Source, opener: HTMLButtonElement) => void;
  onPageChange: () => void;
}) {
  const [cursors, setCursors] = useState<string[]>([]);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<string | null>(null);
  const cursor = cursors.at(-1);
  const load = useCallback(
    (signal: AbortSignal) => {
      const query = new URLSearchParams();
      if (cursor) query.set('cursor', cursor);
      if (revision) query.set('revision', String(revision));
      return api<Page<Source>>(`/products/${productId}/sources?${query}`, { signal });
    },
    [productId, revision, cursor],
  );
  const { data, error, loading, reload } = useResource(load);
  const sourceImages = data?.items.filter(isImage) ?? [];

  async function download(source: Source) {
    setDownloadError(null);
    setDownloading(source.file_id);
    try {
      await openSource(source.file_id, source);
    } catch (failure) {
      setDownloadError(failure instanceof Error ? failure.message : 'Download failed.');
    } finally {
      setDownloading(null);
    }
  }

  return (
    <section className="panel source-panel">
      {!revision && (
        <div className="catalog-media">
          <div className="catalog-media-heading">
            <span className="catalog-style-icon"><ImageIcon size={21} strokeWidth={1.45} aria-hidden="true" /></span>
            <div>
              <h2>Product images</h2>
              {sourceImages.length ? <p>Original images cited for this product.</p> : (
                !error && !loading && <p>{cursors.length || data?.next_cursor ? 'No standalone images on this page of source files.' : 'No standalone images on file.'}</p>
              )}
            </div>
          </div>
          {sourceImages.length > 0 && (
            <ul className="catalog-media-links" aria-label="Product image previews">
              {sourceImages.map((source) => (
                <li key={source.file_id}>
                  <button className="text-link catalog-action-label" type="button" onClick={(event) => onPreview(source, event.currentTarget)}>
                    <FileName name={source.original_filename} /> <ArrowRight size={15} aria-hidden="true" />
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      <header className="panel-heading">
        <div>
          <h2>{revision ? 'Version sources' : 'Source files'}</h2>
          <p>Original files cited in published changes</p>
        </div>
      </header>
      {error && <ErrorBanner message={error} retry={reload} />}
      {downloadError && <ErrorBanner message={downloadError} />}
      {loading ? (
        <Loading>Loading source files…</Loading>
      ) : (
        !error &&
        data &&
        (data.items.length ? (
          <>
            <ul className="source-list">
              {data.items.map((source) => {
                const image = isImage(source);
                const previewable = image || [XLSX_TYPE, CSV_TYPE, PDF_TYPE].includes(source.content_type);
                return (
                  <li key={source.file_id}>
                    <span className="row-icon">
                      {image ? <ImageIcon size={17} /> : <FileCheck2 size={17} />}
                    </span>
                    <div>
                      <strong><FileName name={source.original_filename} /></strong>
                      <small>
                        {Math.max(1, Math.ceil(source.byte_size / 1024)).toLocaleString('en')} KB ·{' '}
                        {formatDate(source.created_at)}
                      </small>
                    </div>
                    {previewable && (
                      <button
                        type="button"
                        className="icon-button"
                        title="Preview original"
                        aria-label={`Preview ${source.original_filename}`}
                        onClick={(event) => onPreview(source, event.currentTarget)}
                      >
                        <ScanLine size={17} aria-hidden="true" />
                      </button>
                    )}
                    <button
                      className="icon-button"
                      title="Download original"
                      disabled={downloading !== null}
                      aria-label={`Download ${source.original_filename}`}
                      onClick={() => void download(source)}
                    >
                      <Download size={17} />
                    </button>
                  </li>
                );
              })}
            </ul>
            {(cursors.length > 0 || data.next_cursor) && (
              <Pagination
                page={cursors.length + 1}
                previous={cursors.length ? () => {
                  onPageChange();
                  setCursors((previous) => previous.slice(0, -1));
                } : undefined}
                next={
                  data.next_cursor
                    ? () => {
                      onPageChange();
                      setCursors((previous) => [...previous, data.next_cursor!]);
                    }
                    : undefined
                }
              />
            )}
          </>
        ) : (
          <EmptyState
            icon={FileCheck2}
            title="No cited files"
            detail="This view has no original files linked to its published evidence."
          />
        ))
      )}
    </section>
  );
}

function ProductWorkbench({ productId, revision, children, afterSources }: {
  productId: string;
  revision?: number;
  children: ReactNode;
  afterSources?: ReactNode;
}) {
  const panelId = useId();
  const opener = useRef<HTMLButtonElement | null>(null);
  const requests = useRef(0);
  const [viewer, setViewer] = useState<{ source: Source; request: number } | null>(null);

  useLayoutEffect(() => {
    setViewer(null);
    opener.current = null;
  }, [revision]);

  function open(source: Source, button: HTMLButtonElement) {
    opener.current = button;
    requests.current += 1;
    setViewer({ source, request: requests.current });
  }

  function close() {
    setViewer(null);
    requestAnimationFrame(() => {
      if (opener.current?.isConnected) opener.current.focus();
    });
  }

  return (
    <SplitView storageKey="product-detail" primaryLabel="Product details" secondaryLabel="Document preview"
      revealKey={viewer?.request} className="catalog-source-split"
      primary={<div className="detail-column">
        {children}
        <ProductSources key={revision} productId={productId} revision={revision} onPreview={open} onPageChange={() => setViewer(null)} />
        {afterSources}
      </div>}
      secondary={!viewer ? (
        <section className="panel catalog-document-preview">
          <EmptyState icon={ScanLine} title="No file selected" detail="Use a preview button beside a source file to open it here." />
        </section>
      ) : (
        <div className="workflow">
          <OriginalPreview key={viewer.source.file_id} fileId={viewer.source.file_id} anchor={null} panelId={panelId}
            focusKey={viewer.request} onClose={close}>
            {viewer.source.content_type === XLSX_TYPE ? (
              <div className="catalog-workbook-gallery">
                <WorkbookImageGallery fileId={viewer.source.file_id} contentType={viewer.source.content_type} initiallyOpen />
              </div>
            ) : null}
          </OriginalPreview>
        </div>
      )}
    />
  );
}

function ProductHistory({ productId, versions, currentRevision }: { productId: string; versions: Version[]; currentRevision: number }) {
  const [selectedRevision, selectRevision] = useState<number | null>(null);
  const selected = versions.find((version) => version.revision === selectedRevision) ?? versions[0];

  if (!selected) return <section className="panel"><EmptyState icon={History} title="No versions recorded" /></section>;

  return (
    <ProductWorkbench productId={productId} revision={selected.revision}>
      <section className="panel">
        <header className="panel-heading"><h2>Version history</h2></header>
        <ul className="version-list">
          {versions.map((version) => (
            <li key={version.revision}>
              <button
                type="button"
                className={`version-button ${selected.revision === version.revision ? 'active' : ''}`}
                aria-pressed={selected.revision === version.revision}
                onClick={() => selectRevision(version.revision)}
              >
                <History size={17} aria-hidden="true" />
                <span>
                  <strong>Revision {version.revision}</strong>
                  <small>{formatDate(version.created_at, true)}</small>
                </span>
                {version.revision === currentRevision && <span className="simple-chip">Current</span>}
              </button>
            </li>
          ))}
        </ul>
      </section>
      <section className="panel">
        <header className="panel-heading">
          <h2>Revision {selected.revision}</h2>
          {selected.change_set_id && (
            <Link className="text-link" to={`/changes/${selected.change_set_id}`}>
              View change <ArrowRight size={15} aria-hidden="true" />
            </Link>
          )}
        </header>
        <div className="panel-body">
          <strong>{selected.snapshot.name}</strong>
          <p>{selected.snapshot.description || 'No description recorded.'}</p>
          <p className="muted">
            {selected.snapshot.variants.length} variants · {selected.snapshot.variants.reduce((count, variant) => count + variant.skus.length, 0)} SKUs
          </p>
        </div>
      </section>
    </ProductWorkbench>
  );
}

function ProductDetail({ productId }: { productId: string }) {
  const load = useCallback(
    (signal: AbortSignal) => api<Product>(`/products/${productId}`, { signal }),
    [productId],
  );
  const loadHistory = useCallback(
    (signal: AbortSignal) => api<Version[]>(`/products/${productId}/versions`, { signal }),
    [productId],
  );
  const product = useResource(load);
  const history = useResource(loadHistory);
  const dimensions = useResource(loadDimensions);
  const [params, setParams] = useSearchParams();
  const section = params.get('tab') === 'versions' ? 'versions' : 'details';
  const [suppliers, categories] = dimensions.data ?? [[], []];
  const current = product.data;

  return (
    <div className="page-stack catalog-page catalog-product-page">
      <Link to="/products" className="text-link back-link">
        <ArrowLeft size={16} /> Product catalog
      </Link>
      {product.error && <ErrorBanner message={product.error} retry={product.reload} />}
      {product.loading && !current && <Loading>Loading product…</Loading>}
      {current && (
        <>
          <PageHeader
            title={current.name}
            subtitle={
              categories.find((entry) => entry.category_id === current.category_id)?.name ?? 'Uncategorized'
            }
            action={<StatusPill status={current.lifecycle_status} />}
          />
          {dimensions.error && <ErrorBanner message={dimensions.error} retry={dimensions.reload} />}
          <nav className="tabs" aria-label="Product details">
            <button
              className={section === 'details' ? 'active' : ''}
              aria-pressed={section === 'details'}
              onClick={() => setParams({})}
            >
              Product details
            </button>
            <button
              className={section === 'versions' ? 'active' : ''}
              aria-pressed={section === 'versions'}
              onClick={() => setParams({ tab: 'versions' })}
            >
              Version history
            </button>
          </nav>
          {section === 'details' ? (
            <ProductWorkbench productId={productId} afterSources={<VariantCards product={current} suppliers={suppliers} />}>
              <section className="panel">
                <header className="panel-heading">
                  <h2>Product information</h2>
                  <span className="simple-chip">Version {current.revision}</span>
                </header>
                <div className="panel-body description-block">
                  <p>{current.description || 'No description provided.'}</p>
                  <h3>Supplier codes</h3>
                  {current.supplier_identifiers.length ? (
                    <ul className="identifier-list">
                      {current.supplier_identifiers.map((entry) => (
                        <li key={`${entry.supplier_id}:${entry.raw_code}:${entry.variant_id}`}>
                          <strong>{entry.raw_code}</strong>
                          <Link className="text-link" to={`/suppliers/${entry.supplier_id}`}>
                            {suppliers.find((supplier) => supplier.supplier_id === entry.supplier_id)?.display_name ?? 'Supplier'}
                          </Link>
                          <span>
                            {entry.variant_id
                              ? (current.variants.find((variant) => variant.variant_id === entry.variant_id)
                                  ?.color_label ?? 'Variant-specific')
                              : 'Product'}
                          </span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="muted">No verified supplier codes.</p>
                  )}
                </div>
              </section>
            </ProductWorkbench>
          ) : (
            <>
              {history.error && <ErrorBanner message={history.error} retry={history.reload} />}
              {history.loading && !history.data ? (
                <Loading>Loading version history…</Loading>
              ) : history.data && <ProductHistory productId={productId} versions={history.data} currentRevision={current.revision} />}
            </>
          )}
        </>
      )}
    </div>
  );
}

export function ProductPage() {
  const { productId } = useParams();
  return productId ? <ProductDetail key={productId} productId={productId} /> : null;
}

function NewSupplier({ saved, close }: { saved: (result: Supplier) => void; close: () => void }) {
  const [name, setName] = useState('');
  const [notes, setNotes] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const request = useRef<{ body: string; key: string } | null>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    const body = JSON.stringify({ display_name: name.trim(), notes: notes.trim() || null });
    if (request.current?.body !== body) request.current = { body, key: mutationKey() };
    setBusy(true);
    setError(null);
    try {
      saved(await api<Supplier>('/suppliers', { method: 'POST', body, idempotencyKey: request.current.key }));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not create supplier.');
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="panel">
      <header className="panel-heading">
        <div>
          <h2>New supplier</h2>
          <p>Save a partner for future product imports.</p>
        </div>
      </header>
      <form className="panel-body supplier-form" onSubmit={submit}>
        {error && <ErrorBanner message={error} />}
        <label className="field">
          Supplier name{' '}
          <input
            name="display_name"
            required
            maxLength={300}
            placeholder="Business name"
            autoFocus
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
        </label>
        <label className="field">
          Notes (optional){' '}
          <textarea
            name="notes"
            rows={3}
            maxLength={4000}
            value={notes}
            onChange={(event) => setNotes(event.target.value)}
          />
        </label>
        <div className="form-actions">
          <button className="button secondary" type="button" disabled={busy} onClick={close}>
            Cancel
          </button>
          <button className="button primary" type="submit" disabled={busy || !name.trim()}>
            {busy ? 'Saving…' : 'Create supplier'}
          </button>
        </div>
      </form>
    </section>
  );
}

function SupplierImports({ supplierId }: { supplierId: string }) {
  const [cursors, setCursors] = useState<string[]>([]);
  const cursor = cursors.at(-1);
  const load = useCallback((signal: AbortSignal) => {
    const params = new URLSearchParams({ limit: '50' });
    if (cursor) params.set('cursor', cursor);
    return api<Page<SupplierImport>>(`/imports?${params}`, { signal });
  }, [cursor]);
  const { data, error, loading, reload } = useResource(load);
  const imports = data?.items.filter((job) => job.supplier_id === supplierId) ?? [];
  const older = data?.next_cursor;

  return (
    <section className="panel supplier-related" aria-label="Related imports">
      <header className="panel-heading"><h2>Related imports</h2></header>
      {error && <ErrorBanner message={error} retry={reload} />}
      {loading && <Loading>Loading related imports…</Loading>}
      {!loading && !error && (imports.length ? (
        <ul className="supplier-related-list">
          {imports.map((job) => (
            <li key={job.job_id}>
              <Link to={`/imports/${job.job_id}`}>
                <span className="row-icon"><FileCheck2 size={17} aria-hidden="true" /></span>
                <span className="catalog-style-info"><strong><FileName name={job.original_filename} /></strong><small>{formatDate(job.created_at)}</small></span>
                <StatusPill status={job.status} />
                <ArrowRight size={16} className="catalog-entry-arrow" aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      ) : (
        <EmptyState icon={FileCheck2} title={cursors.length || older ? 'No matching files on this page' : 'No related imports'}
          detail={older ? 'Check older imports for files from this supplier.' : 'Files linked to this supplier appear here.'} />
      ))}
      {(cursors.length > 0 || older) && (
        <nav className="supplier-import-pages" aria-label="Related imports pagination">
          {cursors.length > 0 && <button className="button secondary" type="button" disabled={loading}
            onClick={() => setCursors((previous) => previous.slice(0, -1))}><ArrowLeft size={15} aria-hidden="true" /> Newer imports</button>}
          {older && <button className="button secondary" type="button" disabled={loading || Boolean(error)}
            onClick={() => setCursors((previous) => [...previous, older])}>Older imports <ArrowRight size={15} aria-hidden="true" /></button>}
        </nav>
      )}
    </section>
  );
}

function SupplierProducts({ supplierId }: { supplierId: string }) {
  const load = useCallback((signal: AbortSignal) => {
    const params = new URLSearchParams({ supplier_id: supplierId, limit: '5' });
    return api<Page<ProductSummary>>(`/products?${params}`, { signal });
  }, [supplierId]);
  const { data, error, loading, reload } = useResource(load);

  return (
    <section className="panel supplier-related" aria-label="Related products">
      <header className="panel-heading">
        <h2>Related products</h2>
        {data?.items.length ? <Link className="text-link" to={`/products?supplier_id=${supplierId}`}>View catalog <ArrowRight size={15} aria-hidden="true" /></Link> : null}
      </header>
      {error && <ErrorBanner message={error} retry={reload} />}
      {loading && <Loading>Loading related products…</Loading>}
      {!loading && !error && (data?.items.length ? (
        <ul className="supplier-related-list">
          {data.items.map((product) => (
            <li key={product.product_id}>
              <Link to={`/products/${product.product_id}`}>
                <span className="row-icon"><Shirt size={17} aria-hidden="true" /></span>
                <span className="catalog-style-info"><strong>{product.name}</strong><small>Version {product.revision}</small></span>
                <ArrowRight size={16} className="catalog-entry-arrow" aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      ) : <EmptyState icon={Shirt} title="No linked products" detail="Published styles with a verified reference to this supplier appear here." />)}
    </section>
  );
}

function SupplierDetail({ supplierId }: { supplierId: string }) {
  const load = useCallback(
    (signal: AbortSignal) => api<Supplier>(`/suppliers/${supplierId}`, { signal }),
    [supplierId],
  );
  const { data, error, loading, reload } = useResource(load);
  return (
    <div className="page-stack catalog-page supplier-record">
      <Link className="text-link back-link" to="/suppliers"><ArrowLeft size={16} aria-hidden="true" /> Suppliers</Link>
      {error && <ErrorBanner message={error} retry={reload} />}
      {loading && <Loading>Loading supplier details…</Loading>}
      {!loading && data && <>
        <PageHeader title={data.display_name} action={<Link className="button secondary" to={`/imports?supplier_id=${supplierId}#new-import`}><Upload size={16} aria-hidden="true" /> Upload supplier files</Link>} />
        <section className="panel supplier-profile">
          <span className="catalog-style-icon"><Building2 size={22} strokeWidth={1.5} aria-hidden="true" /></span>
          <div><h2>Supplier notes</h2><p className="supplier-notes">{data.notes || 'No notes added.'}</p></div>
        </section>
        <div className="detail-grid supplier-activity-grid">
          <SupplierImports supplierId={supplierId} />
          <SupplierProducts supplierId={supplierId} />
        </div>
      </>}
    </div>
  );
}

export function SuppliersPage() {
  const { supplierId } = useParams();
  return supplierId ? <SupplierDetail key={supplierId} supplierId={supplierId} /> : <SupplierDirectory />;
}

function SupplierDirectory() {
  const navigate = useNavigate();
  const [create, setCreate] = useState(false);
  const [search, setSearch] = useState('');
  const { data, loading, error, reload } = useResource(loadSuppliers);
  const suppliers = data?.filter((entry) =>
    entry.display_name.toLowerCase().includes(search.trim().toLowerCase()),
  );
  return (
    <div className="page-stack catalog-page">
      <PageHeader
        title="Suppliers"
        subtitle="Find supplier partners and see the files and published styles they support."
        action={
          <button className="button primary" onClick={() => setCreate(true)}>
            <Plus size={17} /> New supplier
          </button>
        }
      />
      <div className={create ? 'detail-grid supplier-directory-grid' : ''}>
        <section className="panel catalog-results" aria-labelledby="supplier-directory">
          <header className="panel-heading">
            <h2 id="supplier-directory">Supplier directory</h2>
            {!loading && !error && suppliers?.length ? <span className="catalog-result-count">{suppliers.length} {suppliers.length === 1 ? 'supplier' : 'suppliers'}</span> : null}
          </header>
          <div className="catalog-toolbar">
            <label className="search-control">
              <Search size={17} aria-hidden="true" />
              <input
                type="search"
                aria-label="Search suppliers"
                placeholder="Search suppliers"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
          </div>
          {error && <ErrorBanner message={error} retry={reload} />}
          {loading ? (
            <Loading>Loading suppliers…</Loading>
          ) : !error && suppliers?.length ? (
            <ul className="catalog-style-list" aria-label="Supplier directory">
              {suppliers.map((supplier) => (
                <li key={supplier.supplier_id}>
                  <Link className="catalog-style-link supplier-entry" to={`/suppliers/${supplier.supplier_id}`}>
                    <span className="catalog-style-icon"><Building2 size={21} strokeWidth={1.5} aria-hidden="true" /></span>
                    <span className="catalog-style-info">
                      <strong>{supplier.display_name}</strong>
                      {supplier.notes ? <small className="supplier-note-summary">{supplier.notes}</small> : null}
                    </span>
                    <ArrowRight size={17} className="catalog-entry-arrow" aria-hidden="true" />
                  </Link>
                </li>
              ))}
            </ul>
          ) : (
            !error && (
              <EmptyState
                icon={Building2}
                title={search ? 'No matching suppliers' : 'No suppliers yet'}
                detail={search ? 'Try a different name.' : 'Create a supplier before starting an import.'}
              />
            )
          )}
        </section>
        {create && (
          <NewSupplier
            saved={(supplier) => {
              setCreate(false);
              setSearch('');
              reload();
              navigate(`/suppliers/${supplier.supplier_id}`);
            }}
            close={() => setCreate(false)}
          />
        )}
      </div>
    </div>
  );
}
