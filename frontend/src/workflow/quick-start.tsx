import { ArrowRight, FileText, LoaderCircle, Paperclip, X } from "lucide-react";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, mutationKey } from "../api";
import { ErrorBanner } from "../components";
import { FileName } from "./filename";
import { sourceFileProblem, sourceFileTypes } from "./source-files";
import { useRequestEnter } from "./use-request-enter";
import "./quick-start.css";

interface TaskReceipt {
  task_id: string;
}

type Attachment = { file: File; problem?: never } | { file?: never; problem: string };

export function QuickStart({ primary = false, onStarted }: { primary?: boolean; onStarted?: () => void }) {
  const id = useId();
  const navigate = useNavigate();
  const input = useRef<HTMLInputElement>(null);
  const active = useRef<AbortController | null>(null);
  const attempt = useRef<{ file: File | null; goal: string; key: string } | null>(null);
  const [attachment, setAttachment] = useState<Attachment | null>(null);
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const file = attachment?.file ?? null;
  const attachmentProblem = attachment?.problem;
  const banner = attachmentProblem ?? error;
  const canSubmit = !busy && !attachmentProblem && Boolean(goal.trim());
  const requestEnter = useRequestEnter(canSubmit);
  const Heading = primary ? "h1" : "h2";

  useEffect(() => () => active.current?.abort(), []);

  function choose(files: FileList) {
    if (!files.length || active.current) return;
    const problem = files.length === 1
      ? sourceFileProblem(files[0])
      : "Attach one supplier file per task.";
    setAttachment(problem ? { problem } : { file: files[0] });
    setError(null);
  }

  function clearAttachment() {
    setAttachment(null);
    setError(null);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || active.current) return;
    const requestGoal = goal.trim();
    const controller = new AbortController();
    active.current = controller;
    if (attempt.current?.file !== file || attempt.current.goal !== requestGoal) {
      attempt.current = { file, goal: requestGoal, key: mutationKey() };
    }
    setBusy(true);
    setError(null);
    let body: string | FormData;
    if (file) {
      body = new FormData();
      body.set("goal", requestGoal);
      body.set("file", file);
    } else {
      body = JSON.stringify({ kind: "catalog_edit", goal: requestGoal });
    }
    try {
      const receipt = await api<TaskReceipt>(file ? "/agent/tasks/from-file" : "/agent/tasks", {
        method: "POST", body, signal: controller.signal, idempotencyKey: attempt.current.key,
      });
      if (!controller.signal.aborted) {
        onStarted?.();
        navigate(`/ai/${receipt.task_id}`);
      }
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(failure instanceof Error ? failure.message : "The request could not be confirmed. Try again.");
      }
    } finally {
      active.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section className="quick-start" aria-labelledby={`${id}-heading`}>
    <header className="quick-start-heading">
      <Heading id={`${id}-heading`} className="page-title">Start a task</Heading>
      <p>Search the catalog or propose a product edit. Attach a supplier file to import it for review.</p>
    </header>
    <form className="quick-start-form" onSubmit={(event) => void submit(event)}
      onDragOver={(event) => event.preventDefault()}
      onDrop={(event) => { event.preventDefault(); choose(event.dataTransfer.files); }}>
      <div className="field">
        <label htmlFor={`${id}-goal`}>What would you like to do?</label>
        <textarea {...requestEnter} id={`${id}-goal`} required rows={3} maxLength={4000} value={goal} disabled={busy}
          placeholder={file ? "Extract the styles, materials and sizes for review." : "Find product A6326."}
          onChange={(event) => { setGoal(event.target.value); setError(null); }} />
      </div>
      <div className="quick-start-actions">
        <input ref={input} type="file" aria-label="Supplier file" accept={sourceFileTypes} hidden disabled={busy}
          onChange={(event) => {
            if (event.currentTarget.files) choose(event.currentTarget.files);
            event.currentTarget.value = "";
          }} />
        {file ? <div className="quick-start-file">
          <FileText size={17} aria-hidden="true" />
          <FileName name={file.name} />
          <button className="icon-button" type="button" aria-label="Remove file" disabled={busy}
            onClick={clearAttachment}><X size={15} aria-hidden="true" /></button>
        </div> : <button className="button secondary" type="button" disabled={busy} onClick={() => input.current?.click()}>
          <Paperclip size={16} aria-hidden="true" /> Add supplier file
        </button>}
        {attachmentProblem ? <button className="button secondary" type="button" onClick={clearAttachment}>
          Clear attachment error
        </button> : null}
        <button className="button primary quick-start-submit" type="submit" disabled={!canSubmit}>
          {busy ? <><LoaderCircle size={16} className="spin" aria-hidden="true" /> Starting…</>
            : <>{file ? "Start with file" : "Start catalog task"} <ArrowRight size={16} aria-hidden="true" /></>}
        </button>
      </div>
      {busy ? <p className="quick-start-note" role="status">
        {file ? "Saving your file and starting the task…" : "Starting your catalog task…"}
      </p> : null}
      {banner ? <ErrorBanner message={banner} /> : null}
    </form>
    <div className="quick-start-footer">
      <p>Review results before publishing. <span>Excel, CSV, PDF or image.</span></p>
      {primary ? <Link className="text-link" to="/ai#task-history">Task history <ArrowRight size={14} aria-hidden="true" /></Link> : null}
    </div>
  </section>;
}

