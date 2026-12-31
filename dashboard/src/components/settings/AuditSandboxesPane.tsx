import { useCallback, useEffect, useState } from "react";
import { ExternalLink, RefreshCw, ShieldAlert, ShieldCheck } from "lucide-react";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import { truncateMiddle } from "../../utils/paths";
import type { ClusterPostureResponse, SandboxPosture, SecurityAuditReport } from "../../types";

export function AuditSandboxesPane({
  onLocalError
}: {
  onLocalError?: (msg: string | null) => void;
}) {
  const [auditReport, setAuditReport] = useState<SecurityAuditReport | null>(null);
  const [auditing, setAuditing] = useState(false);
  const [includeCve, setIncludeCve] = useState(true);
  const [posture, setPosture] = useState<SandboxPosture[]>([]);
  const [postureLoading, setPostureLoading] = useState(false);

  const loadPosture = useCallback(async () => {
    setPostureLoading(true);
    try {
      const res = await fetch("/api/system/posture");
      if (res.ok) {
        const body = (await res.json()) as ClusterPostureResponse;
        setPosture(Array.isArray(body.nodes) ? body.nodes : []);
      }
    } catch {
      onLocalError?.("Failed to load cluster sandbox posture");
    } finally {
      setPostureLoading(false);
    }
  }, [onLocalError]);

  useEffect(() => {
    void loadPosture();
  }, [loadPosture]);

  const runSupplyChainAudit = async () => {
    setAuditing(true);
    try {
      const res = await fetch("/api/security/audit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_cve: includeCve })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setAuditReport((await res.json()) as SecurityAuditReport);
      onLocalError?.(null);
    } catch (err) {
      onLocalError?.(err instanceof Error ? err.message : "Security audit failed");
    } finally {
      setAuditing(false);
    }
  };

  return (
    <div className="settings-stack">
      <SettingsSectionHeader
        title="Audit & Sandboxes"
        description="Supply-chain & CVE audit alongside per-node OS sandbox and workspace ACL posture."
        scope="cluster"
        scopeLabel="CLUSTER-WIDE"
      />

      <div className="settings-subcard settings-stack">
        <div className="panel-head panel-head--wrap">
          <strong>Node Sandbox &amp; Workspace ACL Posture</strong>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={postureLoading}
            onClick={() => void loadPosture()}
          >
            <RefreshCw size={12} aria-hidden="true" />
            {postureLoading ? "Checking…" : "Refresh"}
          </button>
        </div>

        {posture.length === 0 ? (
          <p className="muted sysops-empty">
            {postureLoading ? "Probing node sandboxes…" : "No node posture data reported yet."}
          </p>
        ) : (
          <div className="table-wrapper table-wrapper--fit">
            <table className="data-table posture-table">
              <colgroup>
                <col className="posture-col-node" />
                <col className="posture-col-tools" />
                <col className="posture-col-sandbox" />
                <col className="posture-col-acl" />
                <col className="posture-col-root" />
              </colgroup>
              <thead>
                <tr>
                  <th>Node</th>
                  <th>Tools</th>
                  <th>Sandbox</th>
                  <th>Workspace ACL</th>
                  <th>Root</th>
                </tr>
              </thead>
              <tbody>
                {posture.map((p) => (
                  <tr key={p.node_id}>
                    <td>
                      <strong title={p.host_label || p.node_id}>{p.host_label || p.node_id}</strong>
                      <div className="muted sec-tls-notice">
                        {p.node_id} · {p.online ? p.platform || "online" : "offline"}
                      </div>
                    </td>
                    <td>
                      <span className={`pill ${p.tools_enabled ? "pill--warn" : "pill--ok"}`}>
                        {p.tools_enabled ? "Enabled" : "Off"}
                      </span>
                    </td>
                    <td>
                      {p.online ? (
                        <span
                          className={`pill ${p.sandbox_available ? "pill--ok" : p.tools_enabled ? "pill--err" : ""}`}
                        >
                          {p.sandbox_backend}
                        </span>
                      ) : (
                        <span className="pill">{p.error || "offline"}</span>
                      )}
                    </td>
                    <td>
                      {p.online ? (
                        <span>
                          <code>{p.acl_default}</code>
                          <span className="muted">
                            {" "}
                            · {p.acl_configured ? `${p.acl_rule_count} rule(s)` : "default"}
                          </span>
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      {p.workspace_root ? (
                        <code className="code-truncate" title={p.workspace_root}>
                          {truncateMiddle(p.workspace_root, 28)}
                        </code>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="settings-subcard settings-stack">
        <div className="panel-head panel-head--wrap">
          <strong>Supply-Chain &amp; CVE Audit</strong>
          <div className="row-actions row-actions--wrap">
            <label className="fit-switch">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                checked={includeCve}
                onChange={(e) => setIncludeCve(e.target.checked)}
              />
              <span>Check OSV.dev CVEs</span>
            </label>
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={auditing}
              onClick={() => void runSupplyChainAudit()}
            >
              <ShieldCheck size={12} aria-hidden="true" />
              {auditing ? "Auditing…" : "Run Security Audit"}
            </button>
          </div>
        </div>
        <p className="muted sec-tls-notice">
          Cross-checks installed Python, dashboard, and MCP packages against OSV.dev advisories
          (on-demand only), verifies engine binary SHA-256 digests, and flags unpinned MCPs or risky
          SKILL.md patterns.
        </p>

        {auditReport && (
          <>
            <div className="audit-summary">
              <span className={auditReport.critical_count > 0 ? "cap-tag cap-tag--warn" : "muted"}>
                Critical: <strong>{auditReport.critical_count}</strong>
              </span>
              <span className={auditReport.high_count > 0 ? "cap-tag cap-tag--warn" : "muted"}>
                High: <strong>{auditReport.high_count}</strong>
              </span>
              <span className="muted">
                Medium: <strong>{auditReport.medium_count}</strong>
              </span>
              <span className="muted">
                Packages: <strong>{auditReport.packages_checked}</strong>
              </span>
              <span className="muted">
                MCP: <strong>{auditReport.mcp_checked}</strong> · Skills:{" "}
                <strong>{auditReport.skills_checked}</strong> · Binaries:{" "}
                <strong>{auditReport.binaries_checked}</strong>
              </span>
              <span className="muted">
                OSV: <strong>{auditReport.osv_status}</strong>
              </span>
            </div>

            {auditReport.findings.length === 0 ? (
              <p className="muted sec-audit-empty">
                <ShieldCheck size={13} aria-hidden="true" /> No supply-chain, CVE, or binary
                integrity findings.
              </p>
            ) : (
              <ul className="audit-list">
                {auditReport.findings.map((f, idx) => (
                  <li key={`${f.category}:${f.target}:${idx}`} className="audit-row">
                    <div className="audit-row__head">
                      <span
                        className={`cap-tag ${
                          f.severity === "critical" || f.severity === "high"
                            ? "cap-tag--warn"
                            : ""
                        }`}
                      >
                        <ShieldAlert size={11} aria-hidden="true" /> {f.severity}
                      </span>
                      <span className="cap-tag">{f.category.toUpperCase()}</span>
                      <strong>{f.target}</strong>
                      <span>{f.title}</span>
                      {f.advisory_url && (
                        <a
                          href={f.advisory_url}
                          target="_blank"
                          rel="noreferrer"
                          className="audit-row__link"
                        >
                          {f.advisory_id || "Advisory"} <ExternalLink size={11} aria-hidden="true" />
                        </a>
                      )}
                    </div>
                    {f.detail && <div className="muted audit-row__detail">{f.detail}</div>}
                    {f.remediation && <div className="audit-row__remediation">{f.remediation}</div>}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </div>
  );
}
