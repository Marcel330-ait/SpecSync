import { Download } from "lucide-react";
import { useState } from "react";

import { openSource, type SourceMetadata } from "../api";
import { ErrorNotice, useRead } from "./shared";

export function OriginalButton({ fileId, metadata, label = "Download original" }: {
  fileId: string; metadata?: SourceMetadata; label?: string;
}) {
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);
  const source = useRead<SourceMetadata>(metadata ? null : `/source-files/${fileId}/download`);
  const details = metadata ?? source.data;
  async function open() {
    if (!details) {
      source.refresh();
      return;
    }
    setBusy(true);
    setError(undefined);
    try { await openSource(fileId, details); }
    catch (failure) { setError(failure); }
    finally { setBusy(false); }
  }
  return (
    <div className="wf-open-original">
      <button type="button" className="button secondary" disabled={busy || source.loading} onClick={() => void open()}><Download size={16} aria-hidden="true" /> {busy ? "Downloading…" : label}</button>
      <ErrorNotice error={error ?? source.error} />
    </div>
  );
}
