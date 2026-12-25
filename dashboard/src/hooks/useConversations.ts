import { useEffect, useMemo, useRef, useState } from "react";
import type { ConfirmState } from "../components/ConfirmDialog";
import type { DraftChatConfig } from "../components/chat/chatHelpers";
import type { ChatMessageRecord, ConversationSummary } from "../types";

export interface UseConversationsOptions {
  draftConfig: DraftChatConfig;
  streamingRef: React.RefObject<boolean>;
  onError: (msg: string | null) => void;
  onConfirm: (state: ConfirmState) => void;
  setMessages: React.Dispatch<React.SetStateAction<ChatMessageRecord[]>>;
  clearStreamingRef: React.RefObject<() => void>;
}

export function useConversations({
  draftConfig,
  streamingRef,
  onError,
  onConfirm,
  setMessages,
  clearStreamingRef
}: UseConversationsOptions) {
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [trash, setTrash] = useState<ConversationSummary[]>([]);
  const [sidebarView, setSidebarView] = useState<"chats" | "trash">("chats");
  const [selectMode, setSelectMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [activeId, setActiveId] = useState<string | null>(null);
  const [sidebarQuery, setSidebarQuery] = useState("");
  const [compacting, setCompacting] = useState(false);
  const [compactNotice, setCompactNotice] = useState<string | null>(null);

  const selectAllRef = useRef<HTMLInputElement | null>(null);
  const lastClickedIdxRef = useRef<number | null>(null);
  const shiftHeldRef = useRef(false);

  const activeConv = useMemo(
    () => conversations.find((c) => c.id === activeId) ?? null,
    [conversations, activeId]
  );

  const effectiveConfig: DraftChatConfig = activeConv ?? draftConfig;

  const filteredConversations = useMemo(() => {
    const base = sidebarView === "chats" ? conversations : trash;
    const q = sidebarQuery.trim().toLowerCase();
    if (!q) return base;
    return base.filter(
      (c) =>
        c.title.toLowerCase().includes(q) ||
        c.workspace_subpath.toLowerCase().includes(q) ||
        c.model.toLowerCase().includes(q)
    );
  }, [sidebarView, conversations, trash, sidebarQuery]);

  const visibleSelectedCount = useMemo(
    () => filteredConversations.filter((c) => selectedIds.has(c.id)).length,
    [filteredConversations, selectedIds]
  );
  const allVisibleSelected =
    filteredConversations.length > 0 && visibleSelectedCount === filteredConversations.length;
  const someVisibleSelected =
    visibleSelectedCount > 0 && visibleSelectedCount < filteredConversations.length;

  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = someVisibleSelected;
    }
  }, [someVisibleSelected, selectMode]);

  useEffect(() => {
    if (!selectMode) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !document.querySelector("dialog[open]")) {
        setSelectMode(false);
        setSelectedIds(new Set());
        lastClickedIdxRef.current = null;
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [selectMode]);

  const loadConversations = async (selectFirst = false) => {
    try {
      const [cRes, tRes] = await Promise.all([
        fetch("/api/chat/conversations"),
        fetch("/api/chat/trash")
      ]);
      if (!cRes.ok) throw new Error(`HTTP ${cRes.status}`);
      const list = (await cRes.json()) as ConversationSummary[];
      setConversations(list);
      if (tRes.ok) {
        setTrash((await tRes.json()) as ConversationSummary[]);
      }
      if (selectFirst && list.length > 0) {
        setActiveId((prev) => prev ?? list[0].id);
      }
      return list;
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load conversations");
      return [];
    }
  };

  const createConversation = async (): Promise<ConversationSummary | null> => {
    try {
      const res = await fetch("/api/chat/conversations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: "New Chat",
          model: effectiveConfig.model,
          exec_node: effectiveConfig.exec_node,
          workspace_subpath: effectiveConfig.workspace_subpath,
          tools_enabled: effectiveConfig.tools_enabled,
          web_search_enabled: effectiveConfig.web_search_enabled,
          vault_enabled: Boolean(effectiveConfig.vault_enabled),
          auto_approve: effectiveConfig.auto_approve,
          auto_compact: effectiveConfig.auto_compact,
          enabled_skills: effectiveConfig.enabled_skills,
          enabled_mcps: effectiveConfig.enabled_mcps,
          system_prompt: effectiveConfig.system_prompt
        })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const created = (await res.json()) as ConversationSummary;
      setConversations((prev) =>
        [created, ...prev].sort(
          (a, b) => Number(b.pinned) - Number(a.pinned) || b.updated_at - a.updated_at
        )
      );
      setSidebarView("chats");
      setActiveId(created.id);
      setMessages([]);
      clearStreamingRef.current();
      return created;
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to create conversation");
      return null;
    }
  };

  const patchConversation = async (
    convId: string,
    patch: Partial<
      Pick<
        ConversationSummary,
        | "title"
        | "model"
        | "exec_node"
        | "workspace_subpath"
        | "tools_enabled"
        | "web_search_enabled"
        | "vault_enabled"
        | "auto_approve"
        | "auto_compact"
        | "pinned"
        | "enabled_skills"
        | "enabled_mcps"
        | "system_prompt"
      >
    >
  ) => {
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch)
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const updated = (await res.json()) as ConversationSummary;
      setConversations((prev) =>
        prev
          .map((c) => (c.id === updated.id ? updated : c))
          .sort((a, b) => Number(b.pinned) - Number(a.pinned) || b.updated_at - a.updated_at)
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to update conversation");
    }
  };

  const exitSelectMode = () => {
    setSelectMode(false);
    setSelectedIds(new Set());
    lastClickedIdxRef.current = null;
  };

  const switchSidebarView = (view: "chats" | "trash") => {
    if (view !== sidebarView) {
      exitSelectMode();
      setSidebarView(view);
    }
  };

  const requestTrashConversation = (conv: ConversationSummary) => {
    onConfirm({
      title: `Move "${conv.title}" to Trash?`,
      message: "You can recover this chat anytime from the Trash bin, or delete it permanently there.",
      confirmLabel: "Move to Trash",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch(`/api/chat/conversations/${encodeURIComponent(conv.id)}`, {
            method: "DELETE"
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          if (activeId === conv.id) {
            setActiveId(null);
            setMessages([]);
          }
          await loadConversations(true);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Failed to move conversation to trash");
        }
      }
    });
  };

  const restoreConversation = async (conv: ConversationSummary) => {
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(conv.id)}/restore`, {
        method: "POST"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadConversations(false);
      setSidebarView("chats");
      setActiveId(conv.id);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to restore conversation");
    }
  };

  const requestPermanentDelete = (conv: ConversationSummary) => {
    onConfirm({
      title: `Permanently delete "${conv.title}"?`,
      message: "This chat and all their messages will be erased permanently and cannot be recovered.",
      confirmLabel: "Delete Forever",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch(
            `/api/chat/conversations/${encodeURIComponent(conv.id)}/permanent`,
            { method: "DELETE" }
          );
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await loadConversations(false);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Permanent delete failed");
        }
      }
    });
  };

  const requestEmptyTrash = () => {
    if (trash.length === 0) return;
    onConfirm({
      title: `Empty Trash (${trash.length} ${trash.length === 1 ? "chat" : "chats"})?`,
      message: "All conversations in Trash will be permanently erased and cannot be recovered.",
      confirmLabel: "Empty Trash",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch("/api/chat/trash", { method: "DELETE" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          setSelectedIds(new Set());
          setSelectMode(false);
          await loadConversations(false);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Empty trash failed");
        }
      }
    });
  };

  const handleSelectChange = (idx: number, convId: string, checked: boolean) => {
    const useRange = shiftHeldRef.current && lastClickedIdxRef.current !== null;
    shiftHeldRef.current = false;
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (useRange && lastClickedIdxRef.current !== null) {
        const start = Math.min(lastClickedIdxRef.current, idx);
        const end = Math.max(lastClickedIdxRef.current, idx);
        for (let i = start; i <= end; i += 1) {
          const item = filteredConversations[i];
          if (!item) continue;
          if (checked) next.add(item.id);
          else next.delete(item.id);
        }
      } else if (checked) {
        next.add(convId);
      } else {
        next.delete(convId);
      }
      return next;
    });
    lastClickedIdxRef.current = idx;
  };

  const toggleSelectAllVisible = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (allVisibleSelected) {
        for (const c of filteredConversations) next.delete(c.id);
      } else {
        for (const c of filteredConversations) next.add(c.id);
      }
      return next;
    });
  };

  const requestBulkTrash = () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;
    const noun = ids.length === 1 ? "chat" : "chats";
    onConfirm({
      title: `Move ${ids.length} ${noun} to Trash?`,
      message: "You can recover them anytime from the Trash bin, or delete them permanently there.",
      confirmLabel: `Move ${ids.length} to Trash`,
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch("/api/chat/conversations/bulk-delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ids })
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          if (activeId && selectedIds.has(activeId)) {
            setActiveId(null);
            setMessages([]);
          }
          exitSelectMode();
          await loadConversations(true);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Bulk delete failed");
        }
      }
    });
  };

  const bulkRestoreSelected = async () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;
    try {
      const res = await fetch("/api/chat/conversations/bulk-restore", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      exitSelectMode();
      await loadConversations(false);
      setSidebarView("chats");
    } catch (err) {
      onError(err instanceof Error ? err.message : "Bulk restore failed");
    }
  };

  const requestBulkPermanentDelete = () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;
    const noun = ids.length === 1 ? "chat" : "chats";
    onConfirm({
      title: `Permanently delete ${ids.length} ${noun}?`,
      message: "These chats and all their messages will be erased permanently and cannot be recovered.",
      confirmLabel: `Delete ${ids.length} Forever`,
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch("/api/chat/conversations/bulk-permanent-delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ids })
          });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          exitSelectMode();
          await loadConversations(false);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Bulk permanent delete failed");
        }
      }
    });
  };

  const compactNow = async () => {
    if (!activeConv || streamingRef.current || compacting) return;
    setCompacting(true);
    setCompactNotice(null);
    onError(null);
    try {
      const res = await fetch(
        `/api/chat/conversations/${encodeURIComponent(activeConv.id)}/compact`,
        { method: "POST" }
      );
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.compacted) {
        setCompactNotice(
          `Compacted ${data.compacted_messages} messages (~${data.estimated_tokens_before} → ~${data.estimated_tokens_after} tok)`
        );
        await loadConversations(false);
      } else {
        setCompactNotice(data.detail || "Nothing older to compact yet.");
      }
      window.setTimeout(() => setCompactNotice(null), 5000);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Compaction failed");
    } finally {
      setCompacting(false);
    }
  };

  const clearCompaction = async () => {
    if (!activeConv || streamingRef.current) return;
    try {
      const res = await fetch(
        `/api/chat/conversations/${encodeURIComponent(activeConv.id)}/compact`,
        { method: "DELETE" }
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadConversations(false);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to clear compaction");
    }
  };

  return {
    conversations,
    setConversations,
    trash,
    sidebarView,
    selectMode,
    setSelectMode,
    selectedIds,
    activeId,
    setActiveId,
    sidebarQuery,
    setSidebarQuery,
    compacting,
    setCompacting,
    compactNotice,
    setCompactNotice,
    selectAllRef,
    shiftHeldRef,
    activeConv,
    filteredConversations,
    visibleSelectedCount,
    allVisibleSelected,
    someVisibleSelected,
    loadConversations,
    createConversation,
    patchConversation,
    requestTrashConversation,
    restoreConversation,
    requestPermanentDelete,
    requestEmptyTrash,
    exitSelectMode,
    switchSidebarView,
    handleSelectChange,
    toggleSelectAllVisible,
    requestBulkTrash,
    bulkRestoreSelected,
    requestBulkPermanentDelete,
    compactNow,
    clearCompaction
  };
}
