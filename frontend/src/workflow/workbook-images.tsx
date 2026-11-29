import { Download, Images } from "lucide-react";
import { useEffect, useId, useState } from "react";

import { downloadWorkbookImage, fetchWorkbookThumbnail } from "../api";
import { columnName, ErrorNotice, Pager, useRead } from "./shared";

const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const PAGE_SIZE = 8;

interface Location {
  sheet: string;
  row: number;
  column: number;
}

interface EmbeddedImage {
  image_id: string;
  position: number;
  content_type: "image/jpeg" | "image/png";
  byte_size: number;
  width: number;
  height: number;
  placements: Location[];
}

interface ImageList {
  images: EmbeddedImage[];
  total_count: number;
  next_offset: number | null;
  unsupported_count: number;
  placement_incomplete: boolean;
}

function positionText(location: Location): string {
  return location.sheet + " · " + columnName(location.column) + location.row;
}

function InlineImage({ fileId, image }: { fileId: string; image: EmbeddedImage }) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<unknown>();
  const [attempt, setAttempt] = useState(0);
  const [decoded, setDecoded] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<unknown>();
  const { image_id: imageId, content_type: contentType } = image;

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;
    fetchWorkbookThumbnail(fileId, imageId, controller.signal).then((blob) => {
      if (blob.type !== contentType) throw new Error("The image preview did not match its source type.");
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setError(failure);
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [fileId, imageId, contentType, attempt]);

  async function saveOriginal() {
    setDownloading(true);
    setDownloadError(undefined);
    try {
      await downloadWorkbookImage(fileId, imageId, image);
    } catch (failure) {
      setDownloadError(failure);
    } finally {
      setDownloading(false);
    }
  }

  return (
    <section className="wf-gallery-preview wf-stack wf-dense" aria-label="Selected embedded image">
      {url && !error ? (
        <>
          <img src={url} alt={"Embedded image " + image.position} onLoad={() => setDecoded(true)}
            onError={() => setError(new Error("The embedded image could not be displayed."))} />
          {decoded ? <button className="button secondary" type="button" disabled={downloading} onClick={() => void saveOriginal()}>
            <Download size={16} aria-hidden="true" /> {downloading ? "Downloading image…" : "Download original image"}
          </button> : null}
        </>
      ) : null}
      {!decoded && !error ? <p className="wf-muted" role="status">Loading image preview…</p> : null}
      <ErrorNotice error={downloadError} />
      {error ? <div className="wf-stack wf-dense">
        <ErrorNotice error={error} />
        <button type="button" className="button secondary" onClick={() => {
          setUrl(null); setError(undefined); setDecoded(false); setAttempt((current) => current + 1);
        }}>Retry embedded image</button>
      </div> : null}
    </section>
  );
}

function GalleryContent({ fileId, panelId }: { fileId: string; panelId: string }) {
  const [offset, setOffset] = useState(0);
  const listing = useRead<ImageList>(`/source-files/${fileId}/images?offset=${offset}&limit=${PAGE_SIZE}`);
  const [selection, setSelection] = useState<string | null>(null);
  const images = listing.data?.images ?? [];
  const picked = images.find((image) => image.image_id === selection) ?? images[0];
  const nextOffset = listing.data?.next_offset;

  function show(next: number) {
    setSelection(null);
    setOffset(next);
  }

  return (
    <div id={panelId} className="wf-stack wf-dense">
      {listing.loading ? <p className="wf-muted" role="status">Reading images from the original workbook…</p> : null}
      {listing.error ? <>
        <ErrorNotice error={listing.error} />
        <button type="button" className="button secondary" onClick={listing.refresh}>Retry image list</button>
      </> : null}
      {listing.data ? (
        <p className="wf-muted" role="status">{listing.data.total_count === 0
          ? "The workbook contains no embedded images."
          : `Images ${offset + 1}–${Math.min(offset + PAGE_SIZE, listing.data.total_count)} of ${listing.data.total_count}. ` +
            (listing.data.unsupported_count ? listing.data.unsupported_count + " cannot be previewed on this page. " : "") +
            (listing.data.placement_incomplete ? "Some sheet anchors could not be read." : "")}</p>
      ) : null}
      {picked ? (
        <div className="wf-gallery-grid">
          <ul className="wf-draft-list" aria-label="Workbook images">
            {images.map((image) => (
              <li key={image.image_id}>
                <button type="button" aria-pressed={picked.image_id === image.image_id} onClick={() => setSelection(image.image_id)}>
                  <strong>Image {image.position}</strong>
                  <span>{image.placements.length ? image.placements.map(positionText).join(" · ") : "Source cell unavailable"}</span>
                </button>
              </li>
            ))}
          </ul>
          <InlineImage key={picked.image_id} fileId={fileId} image={picked} />
        </div>
      ) : null}
      {listing.data ? <Pager page={Math.floor(offset / PAGE_SIZE) + 1}
        onBack={offset > 0 ? () => show(Math.max(0, offset - PAGE_SIZE)) : undefined}
        onNext={nextOffset != null ? () => show(nextOffset) : undefined} /> : null}
    </div>
  );
}

export function WorkbookImageGallery({ fileId, contentType, initiallyOpen = false }: {
  fileId: string;
  contentType?: string;
  initiallyOpen?: boolean;
}) {
  const [open, setOpen] = useState(initiallyOpen);
  const panelId = useId();
  const meta = useRead<{ content_type: string }>(contentType ? null : "/source-files/" + fileId + "/download");

  if ((contentType ?? meta.data?.content_type) !== XLSX) return null;
  return (
    <section className="panel wf-panel wf-stack wf-dense" aria-label="Embedded images">
      <div className="wf-section-heading wf-split">
        <div>
          <h2>Embedded images</h2>
          <p>Pictures from the original workbook. Sheet anchors identify their source positions.</p>
        </div>
        <button type="button" className="button secondary" aria-expanded={open} aria-controls={open ? panelId : undefined}
          onClick={() => setOpen((value) => !value)}><Images size={16} aria-hidden="true" />
          {open ? "Hide embedded images" : "Show embedded images"}
        </button>
      </div>
      {open ? <GalleryContent fileId={fileId} panelId={panelId} /> : null}
    </section>
  );
}
