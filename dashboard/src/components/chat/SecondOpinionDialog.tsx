import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  Play,
  Scale,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  X,
  Zap
} from "lucide-react";
import type {
  ExternalReviewerConfig,
  ReviewCandidateModel,
  ReviewCandidatesResponse,
  ReviewMode,
  ReviewVerdict,
  SecondOpinionResult
} from "../../types";

export interface SecondOpinionDialogProps {
  open: boolean;
  onClose: () => void;
  initialPrompt?: string;
  execNode?: string;
  workspaceSubpath?: string;
}

function verdictPillClass(v: ReviewVerdict): string {
  if (v === "approve") return "pill pill--ok";
  if (v === "caution") return "pill pill--warn";
  if (v === "block") return "pill pill--err";
  return "pill";
}

export function SecondOpinionDialog({
  open,
  onClose,
  initialPrompt = "",
  execNode = "",
  workspaceSubpath = ""
}: SecondOpinionDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const [candidates, setCandidates] = useState<ReviewCandidateModel[]>([]);
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [mode, setMode] = useState<ReviewMode>("compare");
  const [prompt, setPrompt] = useState(initialPrompt);
  const [verifyCommand, setVerifyCommand] = useState("");
  const [useExternal, setUseExternal] = useState(false);
  const [extLabel, setExtLabel] = useState("External");
  const [extUrl, setExtUrl] = useState("");
  const [extModel, setExtModel] = useState("");
  const [extVaultKey, setExtVaultKey] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SecondOpinionResult | null>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    if (initialPrompt && !prompt) setPrompt(initialPrompt);
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch("/api/review/candidates");
        if (!res.ok) return;
        const data = (await res.json()) as ReviewCandidatesResponse;
        if (cancelled) return;
        setCandidates(data.candidates || []);
        setSelectedModels((prev) => (prev.length > 0 ? prev : (data.recommended || []).slice(0, 3)));
      } catch {
        // Ignore candidate fetch error; user can still type models or retry
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, initialPrompt, prompt]);

  const selectedFamilies = useMemo(() => {
    const famSet = new Set<string>();
    for (const m of selectedModels) {
      const found = candidates.find((c) => c.model === m);
      if (found) famSet.add(found.family);
    }
    return Array.from(famSet);
  }, [selectedModels, candidates]);

  const sameFamilySelected = selectedModels.length >= 2 && selectedFamilies.length === 1 && !useExternal;

  const toggleModel = (modelId: string) => {
    setSelectedModels((prev) =>
      prev.includes(modelId)
        ? prev.filter((x) => x !== modelId)
        : prev.length < 6
          ? [...prev, modelId]
          : prev
    );
  };

  const handleRun = async () => {
    const trimmed = prompt.trim();
    if (!trimmed) {
      setError("Enter a prompt, claim, or diff to review.");
      return;
    }
    setRunning(true);
    setError(null);
    try {
      const external_upstreams: ExternalReviewerConfig[] =
        useExternal && extUrl.trim() && extModel.trim()
          ? [
              {
                label: extLabel.trim() || "External",
                base_url: extUrl.trim(),
                model: extModel.trim(),
                vault_secret_name: extVaultKey.trim()
              }
            ]
          : [];
      const res = await fetch("/api/review/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          prompt: trimmed,
          models: selectedModels,
          mode,
          external_upstreams,
          verify_command: verifyCommand.trim(),
          exec_node: execNode,
          workspace_subpath: workspaceSubpath,
          synthesize: true
        })
      });
      if (!res.ok) {
        const txt = await res.text();
        throw new Error(txt || `HTTP ${res.status}`);
      }
      const data = (await res.json()) as SecondOpinionResult;
      setResult(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Second opinion review failed");
    } finally {
      setRunning(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="second-opinion-dialog"
      data-testid="second-opinion-dialog"
      aria-label="Cross-Model Second Opinion"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="second-opinion__wrap">
        <header className="second-opinion__head">
          <div className="row-actions">
            <Scale size={16} aria-hidden="true" />
            <strong>Cross-Model Second Opinion</strong>
            <span className="pill">N-Family Cold Review</span>
          </div>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onClose}
            aria-label="Close Second Opinion"
          >
            <X size={14} aria-hidden="true" />
          </button>
        </header>

        <div className="second-opinion__body">
          <div className="row-actions" style={{ flexWrap: "wrap" }}>
            <button
              type="button"
              className={`btn btn--sm ${mode === "compare" ? "btn--accent" : ""}`}
              onClick={() => setMode("compare")}
            >
              <Scale size={12} aria-hidden="true" /> Compare (N-Family)
            </button>
            <button
              type="button"
              className={`btn btn--sm ${mode === "security_review" ? "btn--accent" : ""}`}
              onClick={() => setMode("security_review")}
            >
              <ShieldAlert size={12} aria-hidden="true" /> Security Diff Review
            </button>
            {sameFamilySelected && (
              <span className="pill pill--warn" data-testid="same-family-warning">
                <AlertTriangle size={11} aria-hidden="true" /> Same-family reviewers ({selectedFamilies[0]}) — add a second family
              </span>
            )}
          </div>

          <label className="media-field">
            <span>Prompt, Claim, or Diff to Review</span>
            <textarea
              rows={4}
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder="Paste a question, architecture claim, or security-sensitive diff..."
            />
          </label>

          {candidates.length > 0 && (
            <div className="second-opinion__models">
              <span className="second-opinion__label">
                Local Reviewers ({selectedModels.length} selected · {selectedFamilies.length} famil
                {selectedFamilies.length === 1 ? "y" : "ies"})
              </span>
              <div className="second-opinion__chips">
                {candidates.map((c) => {
                  const active = selectedModels.includes(c.model);
                  return (
                    <button
                      key={`${c.node_id}/${c.model}`}
                      type="button"
                      className={`btn btn--sm ${active ? "btn--accent" : ""}`}
                      onClick={() => toggleModel(c.model)}
                      title={`${c.node_id} · family: ${c.family}${c.loaded ? " · loaded" : ""}`}
                    >
                      <span className="code-truncate">{c.model}</span>
                      <span className="pill">{c.family}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <div className="second-opinion__grid-2">
            <label className="media-field">
              <span>
                <Terminal size={11} aria-hidden="true" /> Optional Sandboxed Verification Probe (Outranks Consensus)
              </span>
              <input
                type="text"
                value={verifyCommand}
                onChange={(e) => setVerifyCommand(e.target.value)}
                placeholder="e.g. pytest tests/test_auth_matrix.py -q"
              />
            </label>
            <div className="second-opinion__ext-toggle">
              <label className="gaming-toggle">
                <input
                  type="checkbox"
                  checked={useExternal}
                  onChange={(e) => setUseExternal(e.target.checked)}
                />
                <span>Opt-in External Reviewer</span>
              </label>
              {useExternal && (
                <span className="pill pill--warn" data-testid="external-leaves-machine-badge">
                  <ExternalLink size={11} aria-hidden="true" /> LEAVES MACHINE
                </span>
              )}
            </div>
          </div>

          {useExternal && (
            <div className="second-opinion__ext-grid">
              <label className="media-field">
                <span>Label</span>
                <input type="text" value={extLabel} onChange={(e) => setExtLabel(e.target.value)} />
              </label>
              <label className="media-field">
                <span>OpenAI-Compatible Base URL</span>
                <input
                  type="text"
                  value={extUrl}
                  onChange={(e) => setExtUrl(e.target.value)}
                  placeholder="https://api.openai.com/v1"
                />
              </label>
              <label className="media-field">
                <span>Model</span>
                <input
                  type="text"
                  value={extModel}
                  onChange={(e) => setExtModel(e.target.value)}
                  placeholder="gpt-4o / claude-sonnet-4"
                />
              </label>
              <label className="media-field">
                <span>Vault Secret Name</span>
                <input
                  type="text"
                  value={extVaultKey}
                  onChange={(e) => setExtVaultKey(e.target.value)}
                  placeholder="OPENAI_API_KEY"
                  title="Must be bound to the target host via: splitch secret set <NAME> --allowed-host <host>"
                />
              </label>
            </div>
          )}

          {error && <div className="pill pill--err">{error}</div>}

          <div className="row-actions">
            <button
              type="button"
              className="btn btn--sm btn--accent"
              data-action="run-second-opinion"
              disabled={running}
              onClick={() => void handleRun()}
            >
              <Play size={12} aria-hidden="true" />
              {running ? "Running Reviewers…" : "Run Second Opinion"}
            </button>
          </div>

          {result && (
            <div className="second-opinion__results" data-testid="second-opinion-results">
              <div className="row-actions" style={{ flexWrap: "wrap" }}>
                <span className={verdictPillClass(result.overall_verdict)}>
                  Overall: {result.overall_verdict.toUpperCase()}
                </span>
                <span className="pill">
                  Families: {result.distinct_families.join(", ") || "none"} (weight{" "}
                  {result.diversity_weight})
                </span>
                {result.outranked_by_verification && (
                  <span className="pill pill--accent">
                    <ShieldCheck size={11} aria-hidden="true" /> Outranked by Execution
                  </span>
                )}
                {result.security_sensitive_detected && (
                  <span className="pill pill--warn">
                    <ShieldAlert size={11} aria-hidden="true" /> Security-Sensitive (
                    {result.security_triggers.join(", ")})
                  </span>
                )}
                {result.has_external_reviewers && (
                  <span className="pill pill--warn">
                    <ExternalLink size={11} aria-hidden="true" /> Includes External (Leaves Machine)
                  </span>
                )}
              </div>

              {result.verification && (
                <div className="second-opinion__card">
                  <div className="row-actions">
                    {result.verification.ok ? (
                      <CheckCircle2 size={13} aria-hidden="true" />
                    ) : (
                      <AlertTriangle size={13} aria-hidden="true" />
                    )}
                    <strong>Verification Probe:</strong>
                    <code>{result.verification.command}</code>
                    <span className={result.verification.ok ? "pill pill--ok" : "pill pill--err"}>
                      {result.verification.ran
                        ? `exit ${result.verification.exit_code} (${result.verification.sandbox})`
                        : result.verification.detail}
                    </span>
                  </div>
                  {result.verification.stdout_excerpt && (
                    <pre className="second-opinion__pre">{result.verification.stdout_excerpt}</pre>
                  )}
                  {result.verification.stderr_excerpt && (
                    <pre className="second-opinion__pre">{result.verification.stderr_excerpt}</pre>
                  )}
                </div>
              )}

              {result.synthesis_summary && (
                <div className="second-opinion__card">
                  <strong>Disagreement &amp; Synthesis</strong>
                  <pre className="second-opinion__pre">{result.synthesis_summary}</pre>
                </div>
              )}

              <div className="second-opinion__cards">
                {result.reviewers.map((rev) => (
                  <article key={rev.reviewer_id} className="second-opinion__card">
                    <div className="row-actions" style={{ flexWrap: "wrap" }}>
                      <strong className="code-truncate">{rev.resolved_model}</strong>
                      <span className="pill">{rev.family}</span>
                      <span className={verdictPillClass(rev.verdict)}>{rev.verdict}</span>
                      {rev.leaves_machine && (
                        <span className="pill pill--warn">LEAVES MACHINE</span>
                      )}
                      {rev.kv_prefix_hit && (
                        <span className="pill pill--ok">
                          <Zap size={10} aria-hidden="true" /> KV Prefix
                        </span>
                      )}
                      <span className="pill">{Math.round(rev.duration_ms)} ms</span>
                    </div>
                    {rev.error ? (
                      <div className="pill pill--err">{rev.error}</div>
                    ) : (
                      <pre className="second-opinion__pre">{rev.content}</pre>
                    )}
                  </article>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </dialog>
  );
}
