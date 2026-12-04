import { useState, useRef, useEffect, useMemo } from "react";
import type { KeyboardEvent } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { AnalysisResult } from "../types";

type Message = {
  id: number;
  role: "user" | "bot";
  text: string;
  error?: boolean;
};

interface Props {
  result: AnalysisResult;
}

const CHAT_URL = "/chat";

const GREETING =
  "Hi! I've read the analysed code. Ask me how something works, where a function is used, " +
  "whether dead code is safe to remove, or anything else about this project.";

const GENERIC_NAMES = new Set([
  "append", "values", "length", "format", "printf", "println", "string", "equals",
  "hashCode", "toString", "initialize", "default", "unwrap", "insert", "remove",
]);

function shortName(path: string) {
  return path.split(/[\\/]/).slice(-2).join("/");
}

/** Suggested questions built from the analysis, so they always point at real code. */
function buildSuggestions(result: AnalysisResult): string[] {
  const out = ["Give me an overview of this project"];

  const names = new Map<string, string>();
  for (const n of result.ir.nodes) {
    if ("Function" in n.node_type) names.set(n.id, n.node_type.Function.name);
  }
  const callCounts = new Map<string, number>();
  for (const e of result.ir.edges) {
    if (typeof e.edge_type === "object" && e.edge_type !== null && "Calls" in e.edge_type) {
      const name = names.get(e.to);
      // Skip tiny generic helpers (size, get, new, …) so the suggestion points at real logic
      if (name && name.length >= 6 && !name.startsWith("__") && !GENERIC_NAMES.has(name)) {
        callCounts.set(name, (callCounts.get(name) ?? 0) + 1);
      }
    }
  }
  const mostCalled = [...callCounts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0];
  if (mostCalled) out.push(`How does ${mostCalled} work and who calls it?`);

  const biggest = [...(result.sources ?? [])].sort((a, b) => b.content.length - a.content.length)[0];
  if (biggest) out.push(`Explain ${shortName(biggest.path)}`);

  out.push("Which unused functions are safe to delete?");
  return out;
}

export default function ChatBox({ result }: Props) {
  const [messages, setMessages] = useState<Message[]>([{ id: 0, role: "bot", text: GREETING }]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  const suggestions = useMemo(() => buildSuggestions(result), [result]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, loading]);

  // New analysis → new conversation
  useEffect(() => {
    setConversationId(null);
    setMessages([{ id: 0, role: "bot", text: GREETING }]);
  }, [result]);

  const reset = () => {
    if (conversationId) {
      fetch(`${CHAT_URL.replace("/chat", "")}/conversation/${conversationId}`, { method: "DELETE" })
        .catch(() => {});
    }
    setConversationId(null);
    setMessages([{ id: Date.now(), role: "bot", text: GREETING }]);
    inputRef.current?.focus();
  };

  const send = async (text: string) => {
    if (!text.trim() || loading) return;

    setMessages(prev => [...prev, { id: Date.now(), role: "user", text }]);
    setInput("");
    setLoading(true);

    try {
      const body: Record<string, unknown> = { message: text, conversation_id: conversationId };
      // The full analysis (with source code) is sent once; the server keeps it per conversation.
      if (conversationId === null) body.context = result;

      const resp = await fetch(CHAT_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });

      if (!resp.ok) {
        // The server forgot the conversation (e.g. restarted): start a new one next time.
        if (resp.status === 404) setConversationId(null);
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw new Error(
          resp.status === 404 ? "The chat session expired. Please ask again."
          : resp.status >= 502 && resp.status <= 504 && !err.detail ? "Chatbot service is not running (port 8080)."
          : err.detail ?? `Server error ${resp.status}`
        );
      }

      const data = await resp.json();
      setConversationId(data.conversation_id);
      setMessages(prev => [...prev, { id: Date.now() + 1, role: "bot", text: data.reply }]);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setMessages(prev => [...prev, {
        id: Date.now() + 1,
        role: "bot",
        error: true,
        text: msg === "Failed to fetch" ? "Chatbot service is not running (port 8080)." : msg,
      }]);
    } finally {
      setLoading(false);
      inputRef.current?.focus();
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send(input);
    }
  };

  const fileCount = result.sources?.length ?? result.stats.files_parsed;

  return (
    <div className="chat">
      <div className="chat-header">
        <div>
          <div className="chat-title">✦ Ask about this code</div>
          <div className="chat-sub">
            {shortName(result.stats.source)} · {fileCount} file{fileCount === 1 ? "" : "s"} loaded · Groq
          </div>
        </div>
        <button className="chat-reset" onClick={reset} disabled={loading} title="Start a new conversation">
          ⟳ New chat
        </button>
      </div>

      <div className="chat-scroll">
        <div className="chat-thread">
          {messages.map(m => (
            <div key={m.id} className={`chat-row chat-row--${m.role}`}>
              {m.role === "bot" && <div className="chat-avatar">✦</div>}
              <div className={`chat-msg chat-msg--${m.role} ${m.error ? "chat-msg--error" : ""}`}>
                {m.role === "bot" && !m.error
                  ? <div className="chat-md"><ReactMarkdown remarkPlugins={[remarkGfm]}>{m.text}</ReactMarkdown></div>
                  : m.text}
              </div>
            </div>
          ))}
          {loading && (
            <div className="chat-row chat-row--bot">
              <div className="chat-avatar">✦</div>
              <div className="chat-msg chat-msg--bot chat-typing"><span /><span /><span /></div>
            </div>
          )}
          {messages.length === 1 && !loading && (
            <div className="chat-suggestions">
              {suggestions.map(s => (
                <button key={s} className="chat-suggestion" onClick={() => send(s)}>{s}</button>
              ))}
            </div>
          )}
          <div ref={bottomRef} />
        </div>
      </div>

      <div className="chat-composer">
        <textarea
          ref={inputRef}
          className="chat-input"
          rows={1}
          placeholder="Ask about a function, file, or the whole project…  (Enter to send, Shift+Enter for a new line)"
          value={input}
          onChange={e => setInput(e.target.value)}
          onKeyDown={onKeyDown}
          disabled={loading}
        />
        <button className="chat-send" onClick={() => send(input)} disabled={loading || !input.trim()} title="Send">
          ↑
        </button>
      </div>
    </div>
  );
}
