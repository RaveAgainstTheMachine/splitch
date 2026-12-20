import { useCallback, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Cpu, Radio, Send, Square, X } from "lucide-react";
import type {
  ChatMentionRef,
  ChatMessageRecord,
  ConversationSummary,
  DashboardSnapshot
} from "../../types";
import { ROLE_PRESETS, inferRolePresetId, parseSseChunk } from "./chatHelpers";

export interface SecondaryChatPaneProps {
  convId: string;
  conversations: ConversationSummary[];
  snapshot: DashboardSnapshot | null;
  focused: boolean;
  onFocus: () => void;
  onChangeConv: (nextConvId: string) => void;
  onConvUpdated?: (updated: ConversationSummary) => void;
  onClose: () => void;
  onError: (msg: string | null) => void;
}

export function SecondaryChatPane({
  convId,
  conversations,
  snapshot,
  focused,
  onFocus,
  onChangeConv,
  onConvUpdated,
  onClose,
  onError
}: SecondaryChatPaneProps) {
  const [conv, setConv] = useState<ConversationSummary | null>(null);
  const [messages, setMessages] = useState<ChatMessageRecord[]>([]);
  const [composerText, setComposerText] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [statusPhase, setStatusPhase] = useState<string>("");
  const abortRef = useRef<AbortController | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const found = conversations.find((c) => c.id === convId) ?? null;
    setConv(found);
  }, [convId, conversations]);

  const loadMessages = useCallback(async () => {
    if (!convId) return;
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}/messages`);
      if (res.ok) {
        setMessages((await res.json()) as ChatMessageRecord[]);
      }
    } catch {
      // ignore transient errors
    }
  }, [convId]);

  useEffect(() => {
    void loadMessages();
  }, [loadMessages]);

  useEffect(() => {
    if (listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [messages.length, streaming]);

  const patchConv = async (
    patch: Partial<Pick<ConversationSummary, "model" | "exec_node" | "system_prompt">>
  ) => {
    if (!convId) return;
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch)
      });
      if (res.ok) {
        const updated = (await res.json()) as ConversationSummary;
        setConv(updated);
        onConvUpdated?.(updated);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to update pane settings");
    }
  };

  const sendPanePrompt = useCallback(
    async (
      promptText: string,
      promptImages: string[] = [],
      promptMentions: ChatMentionRef[] = []
    ) => {
      const trimmed = promptText.trim();
      if (!trimmed && promptImages.length === 0 && promptMentions.length === 0) return;
      if (streaming || !convId) return;

      setStreaming(true);
      setStatusPhase("Routing…");
      const tempUser: ChatMessageRecord = {
        id: `pane-user-${Date.now()}`,
        conversation_id: convId,
        role: "user",
        content: trimmed,
        reasoning: "",
        images: promptImages,
        tool_calls: [],
        tool_call_id: null,
        tool_name: null,
        meta: {},
        created_at: Date.now() / 1000
      };
      const draftId = `pane-asst-${Date.now()}`;
      const draftAsst: ChatMessageRecord = {
        id: draftId,
        conversation_id: convId,
        role: "assistant",
        content: "",
        reasoning: "",
        images: [],
        tool_calls: [],
        tool_call_id: null,
        tool_name: null,
        meta: {},
        created_at: Date.now() / 1000
      };
      setMessages((prev) => [...prev, tempUser, draftAsst]);

      const controller = new AbortController();
      abortRef.current = controller;

      try {
        const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}/send`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            content: trimmed,
            images: promptImages,
            mentions: promptMentions
          }),
          signal: controller.signal
        });
        if (!res.ok || !res.body) {
          throw new Error(`HTTP ${res.status}`);
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let idx = buffer.indexOf("\n\n");
          while (idx !== -1) {
            const raw = buffer.slice(0, idx);
            buffer = buffer.slice(idx + 2);
            idx = buffer.indexOf("\n\n");
            const parsed = parseSseChunk(raw);
            if (!parsed) continue;
            const { event, data } = parsed;
            if (event === "meta") {
              const node = typeof data.node === "string" ? data.node : "";
              const model = typeof data.model === "string" ? data.model : "";
              setStatusPhase([node, model].filter(Boolean).join(" · ") || "Generating…");
            } else if (event === "token" && typeof data.text === "string") {
              setMessages((prev) =>
                prev.map((m) => (m.id === draftId ? { ...m, content: m.content + data.text } : m))
              );
            } else if (event === "reasoning" && typeof data.text === "string") {
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === draftId ? { ...m, reasoning: m.reasoning + data.text } : m
                )
              );
            } else if (event === "done" && data.message) {
              const finalMsg = data.message as ChatMessageRecord;
              setMessages((prev) => prev.map((m) => (m.id === draftId ? finalMsg : m)));
            } else if (event === "error" && typeof data.message === "string") {
              onError(data.message);
            }
          }
        }
      } catch (err) {
        if ((err as Error)?.name !== "AbortError") {
          onError(err instanceof Error ? err.message : "Pane stream failed");
        }
      } finally {
        abortRef.current = null;
        setStreaming(false);
        setStatusPhase("");
      }
    },
    [convId, streaming, onError]
  );

  useEffect(() => {
    const handler = (ev: Event) => {
      const detail = (ev as CustomEvent<{
        text: string;
        images?: string[];
        mentions?: ChatMentionRef[];
      }>).detail;
      if (detail?.text) {
        void sendPanePrompt(detail.text, detail.images ?? [], detail.mentions ?? []);
      }
    };
    window.addEventListener("splitch:broadcast-prompt", handler);
    return () => window.removeEventListener("splitch:broadcast-prompt", handler);
  }, [sendPanePrompt]);

  const modelChoices = Array.from(
    new Set([
      "auto",
      ...(snapshot?.aliases ?? []).map((a) => a.alias),
      ...(snapshot?.nodes ?? []).flatMap((n) => [
        ...(n.telemetry?.models ?? []).map((m) => `${n.node_id}/${m.id}`),
        ...(n.telemetry?.strata_models ?? []).map((m) => `${n.node_id}/${m.id}`),
        ...(n.telemetry?.mlx_models ?? []).map((m) => `${n.node_id}/${m.id}`)
      ])
    ])
  );

  return (
    <section
      className={`chat-pane-card ${focused ? "chat-pane-card--focused" : ""}`}
      onMouseDown={onFocus}
      aria-label={`Chat pane ${conv?.title || convId}`}
    >
      <header className="chat-pane-card__head">
        <div className="chat-pane-card__title-row">
          <select
            className="chat-pane-card__conv-select"
            value={convId}
            aria-label="Pane conversation"
            onChange={(e) => onChangeConv(e.target.value)}
            disabled={streaming}
          >
            {conversations.map((c) => (
              <option key={c.id} value={c.id}>
                {c.title}
              </option>
            ))}
          </select>

          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onClose}
            title="Close pane"
            aria-label="Close chat pane"
          >
            <X size={13} aria-hidden="true" />
          </button>
        </div>

        <div className="chat-pane-card__meta-row">
          <select
            className="chat-pane-card__select"
            value={inferRolePresetId(conv?.system_prompt)}
            aria-label="Pane role"
            onChange={(e) => {
              const preset = ROLE_PRESETS.find((r) => r.id === e.target.value);
              if (preset) {
                void patchConv({ system_prompt: preset.systemPrompt });
              }
            }}
            disabled={streaming}
            title="Assign role preset to this pane"
          >
            {ROLE_PRESETS.map((r) => (
              <option key={r.id} value={r.id}>
                {r.label}
              </option>
            ))}
            {inferRolePresetId(conv?.system_prompt) === "custom" && (
              <option value="custom">Role: Custom</option>
            )}
          </select>

          <select
            className="chat-pane-card__select"
            value={conv?.model ?? "auto"}
            aria-label="Pane model"
            onChange={(e) => void patchConv({ model: e.target.value })}
            disabled={streaming}
            title="Model for this pane (can match other panes on the same GPU)"
          >
            {modelChoices.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>

          <select
            className="chat-pane-card__select"
            value={conv?.exec_node ?? ""}
            aria-label="Pane node"
            onChange={(e) => void patchConv({ exec_node: e.target.value })}
            disabled={streaming}
            title="Execution node for this pane"
          >
            <option value="">Auto Node</option>
            {(snapshot?.nodes ?? []).map((n) => (
              <option key={n.node_id} value={n.node_id}>
                {n.display_name}
              </option>
            ))}
          </select>
        </div>
      </header>

      <div ref={listRef} className="chat-pane-card__messages">
        {messages.length === 0 ? (
          <p className="muted chat-pane-card__empty">
            Independent chat pane — select any model/node or use Broadcast.
          </p>
        ) : (
          messages
            .filter((m) => m.role !== "tool")
            .map((m) => (
              <div
                key={m.id}
                className={`chat-pane-msg chat-pane-msg--${m.role}`}
              >
                <div className="chat-pane-msg__role">
                  {m.role === "user" ? "You" : m.meta?.model ? String(m.meta.model) : "Assistant"}
                </div>
                <div className="chat-pane-msg__body markdown-body">
                  {m.role === "assistant" ? (
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>
                      {m.content || (streaming ? "…" : "")}
                    </ReactMarkdown>
                  ) : (
                    m.content || ""
                  )}
                </div>
              </div>
            ))
        )}
      </div>

      {streaming && statusPhase && (
        <div className="chat-pane-card__status muted">
          <Cpu size={11} aria-hidden="true" />
          <span>{statusPhase}</span>
        </div>
      )}

      <form
        className="chat-pane-card__composer"
        onSubmit={(e) => {
          e.preventDefault();
          if (streaming) return;
          const txt = composerText;
          setComposerText("");
          void sendPanePrompt(txt);
        }}
      >
        <input
          type="text"
          value={composerText}
          onChange={(e) => setComposerText(e.target.value)}
          placeholder="Message this pane…"
          aria-label="Message secondary pane"
          disabled={streaming}
        />
        {streaming ? (
          <button
            type="button"
            className="btn btn--sm btn--danger"
            onClick={() => abortRef.current?.abort()}
            aria-label="Stop pane generation"
          >
            <Square size={12} aria-hidden="true" />
          </button>
        ) : (
          <button
            type="submit"
            className="btn btn--sm btn--accent"
            disabled={!composerText.trim()}
            aria-label="Send to pane"
          >
            <Send size={12} aria-hidden="true" />
          </button>
        )}
      </form>
    </section>
  );
}

export { Radio };
