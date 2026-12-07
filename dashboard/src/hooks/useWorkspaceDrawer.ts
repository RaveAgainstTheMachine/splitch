import { useEffect, useState } from "react";
import type { WorkspaceInspectTarget } from "../components/chat/WorkspaceViewerPane";
import type { GitDiffResponse, GitStatusResponse, WorkspaceFileContent } from "../types";

export interface UseWorkspaceDrawerOptions {
  wsNodeId: string;
  wsToolsEnabled: boolean;
  workspaceSubpath: string;
  streaming: boolean;
  onError: (msg: string | null) => void;
  onBeforeOpen?: () => void;
  onAutoCollapseSidebar?: () => void;
}

export function useWorkspaceDrawer({
  wsNodeId,
  wsToolsEnabled,
  workspaceSubpath,
  streaming,
  onError,
  onBeforeOpen,
  onAutoCollapseSidebar
}: UseWorkspaceDrawerOptions) {
  const [workspaceInspect, setWorkspaceInspect] = useState<WorkspaceInspectTarget | null>(null);
  const [gitStatus, setGitStatus] = useState<GitStatusResponse | null>(null);
  const [gitLoading, setGitLoading] = useState(false);

  const refreshGitStatus = async () => {
    if (!wsNodeId || !wsToolsEnabled) {
      setGitStatus(null);
      return;
    }
    setGitLoading(true);
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(wsNodeId)}/git/status?subpath=${encodeURIComponent(
          workspaceSubpath
        )}`
      );
      if (res.ok) {
        setGitStatus((await res.json()) as GitStatusResponse);
      }
    } catch {
      // ignore transient poll errors
    } finally {
      setGitLoading(false);
    }
  };

  useEffect(() => {
    void refreshGitStatus();
  }, [wsNodeId, wsToolsEnabled, workspaceSubpath]);

  useEffect(() => {
    if (!streaming && wsNodeId && wsToolsEnabled) {
      void refreshGitStatus();
    }
  }, [streaming]);

  const openWorkspaceFile = async (relPath: string) => {
    if (!wsNodeId) return;
    onBeforeOpen?.();
    setWorkspaceInspect({ kind: "file", path: relPath, data: null, loading: true });
    if (typeof window !== "undefined" && window.innerWidth < 1380) {
      onAutoCollapseSidebar?.();
    }
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(wsNodeId)}/workspace/file?subpath=${encodeURIComponent(
          workspaceSubpath
        )}&path=${encodeURIComponent(relPath)}`
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const data = (await res.json()) as WorkspaceFileContent;
      setWorkspaceInspect({ kind: "file", path: relPath, data, loading: false });
    } catch (err) {
      setWorkspaceInspect({ kind: "file", path: relPath, data: null, loading: false });
      onError(err instanceof Error ? err.message : "Failed to read workspace file");
    }
  };

  const openWorkspaceDiff = async (relPath: string, staged: boolean) => {
    if (!wsNodeId) return;
    onBeforeOpen?.();
    setWorkspaceInspect({ kind: "diff", path: relPath, staged, data: null, loading: true });
    if (typeof window !== "undefined" && window.innerWidth < 1380) {
      onAutoCollapseSidebar?.();
    }
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(wsNodeId)}/git/diff?subpath=${encodeURIComponent(
          workspaceSubpath
        )}&path=${encodeURIComponent(relPath)}&staged=${staged ? "true" : "false"}`
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const data = (await res.json()) as GitDiffResponse;
      setWorkspaceInspect({ kind: "diff", path: relPath, staged, data, loading: false });
    } catch (err) {
      setWorkspaceInspect({ kind: "diff", path: relPath, staged, data: null, loading: false });
      onError(err instanceof Error ? err.message : "Failed to load git diff");
    }
  };

  return {
    workspaceInspect,
    setWorkspaceInspect,
    gitStatus,
    gitLoading,
    refreshGitStatus,
    openWorkspaceFile,
    openWorkspaceDiff
  };
}
