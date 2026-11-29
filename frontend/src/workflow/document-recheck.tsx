import { ScanLine } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

import { ErrorNotice, useMutation } from "./shared";

export interface RecheckSource {
  jobId: string;
  fileId: string;
}

export function DocumentRecheck({ source, page, image = false }: {
  source: RecheckSource; page: number; image?: boolean;
}) {
  const navigate = useNavigate();
  const mutation = useMutation();
  const [confirmedPage, setConfirmedPage] = useState<number | null>(null);
  const mounted = useRef(false);
  const confirming = confirmedPage === page;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function send() {
    if (!confirming) return;
    const accepted = await mutation.send<{ task_id: string }>("/agent/tasks", {
      kind: "product_ingestion",
      goal: image ? "Recheck this supplier image for review." : `Recheck supplier PDF page ${page} for review.`,
      source_file_ids: [source.fileId],
      input: { import_job_id: source.jobId, model_assist: true, model_page: page },
    });
    if (accepted && mounted.current) navigate(`/ai/${accepted.task_id}`);
  }

  return confirming
    ? <section className="wf-nested wf-stack wf-dense" aria-label="Confirm AI recheck">
      <p className="wf-muted">The configured AI provider receives {image ? "this image" : `page ${page} of this PDF`}. Any extracted fields go to a separate review batch for human confirmation.</p>
      <div className="wf-actions">
        <button type="button" className="button primary" disabled={mutation.busy} onClick={() => void send()}>
          {image ? "Send image to AI" : `Send page ${page} to AI`}
        </button>
        <button type="button" className="button secondary" disabled={mutation.busy}
          onClick={() => { setConfirmedPage(null); mutation.clearError(); }}>Cancel AI recheck</button>
      </div>
      {mutation.busy ? <p className="wf-muted" role="status">Starting AI recheck…</p> : null}
      <ErrorNotice error={mutation.error} />
    </section>
    : <div className="wf-actions"><button type="button" className="button secondary" disabled={mutation.busy}
      onClick={() => { setConfirmedPage(page); mutation.clearError(); }}>
      <ScanLine size={16} aria-hidden="true" /> {image ? "Recheck image with AI" : "Recheck page with AI"}
    </button></div>;
}

