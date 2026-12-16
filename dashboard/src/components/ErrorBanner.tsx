import { AlertTriangle, X } from "lucide-react";

export interface HumanizedError {
  summary: string;
  hint?: string;
  raw?: string;
}

function extractNestedMessage(raw: string): string {
  const trimmed = raw.trim();
  const jsonStart = trimmed.indexOf("{");
  if (jsonStart !== -1) {
    try {
      const parsed = JSON.parse(trimmed.slice(jsonStart)) as {
        error?: { message?: string } | string;
        detail?: string;
        message?: string;
      };
      if (typeof parsed.error === "string" && parsed.error) return parsed.error;
      if (parsed.error && typeof parsed.error === "object" && parsed.error.message) {
        return parsed.error.message;
      }
      if (typeof parsed.detail === "string" && parsed.detail) return parsed.detail;
      if (typeof parsed.message === "string" && parsed.message) return parsed.message;
    } catch {
      // Fall through to raw text matching
    }
  }
  return trimmed;
}

export function humanizeErrorMessage(raw: string): HumanizedError {
  const text = raw.trim();
  const extracted = extractNestedMessage(text);
  const lower = `${text} ${extracted}`.toLowerCase();

  if (
    lower.includes("mmproj") ||
    lower.includes("image input is not supported") ||
    lower.includes("does not support vision") ||
    lower.includes("not a multimodal")
  ) {
    return {
      summary: "This model cannot process images.",
      hint: "Switch to a vision-capable model or install its companion mmproj projector in Models & Aliases.",
      raw: text
    };
  }

  if (
    lower.includes("out of memory") ||
    lower.includes("cuda_error_out_of_memory") ||
    lower.includes("vram_low") ||
    lower.includes("insufficient vram") ||
    lower.includes("not enough memory")
  ) {
    return {
      summary: "Not enough GPU memory available for this model.",
      hint: "Unload an idle model in Models & Aliases or select a smaller quantization.",
      raw: text
    };
  }

  if (
    lower.includes("connection refused") ||
    lower.includes("failed to fetch") ||
    lower.includes("networkerror") ||
    lower.includes("econnrefused") ||
    lower.includes("timed out") ||
    lower.includes("connecttimeout")
  ) {
    return {
      summary: "Could not reach the target node or inference engine.",
      hint: "Check node health and engine status in Overview.",
      raw: text
    };
  }

  if (
    lower.includes("http 401") ||
    lower.includes("http 403") ||
    lower.includes("unauthorized") ||
    lower.includes("invalid api key")
  ) {
    return {
      summary: "Authentication required or session expired.",
      hint: "Unlock your session or check the API key in Settings.",
      raw: text
    };
  }

  if (extracted !== text && extracted.length > 0) {
    return {
      summary: extracted,
      raw: text
    };
  }

  return { summary: text };
}

export interface ErrorBannerProps {
  message: string;
  onDismiss: () => void;
}

export function ErrorBanner({ message, onDismiss }: ErrorBannerProps) {
  const { summary, hint, raw } = humanizeErrorMessage(message);

  return (
    <div role="alert" className="banner banner--error">
      <AlertTriangle size={15} aria-hidden="true" className="banner__icon" />
      <div className="banner__body">
        <div className="banner__summary">{summary}</div>
        {hint && <div className="banner__hint">{hint}</div>}
        {raw && raw !== summary && (
          <details className="banner__details">
            <summary>Details</summary>
            <code>{raw}</code>
          </details>
        )}
      </div>
      <button
        type="button"
        className="banner__dismiss"
        onClick={onDismiss}
        aria-label="Dismiss error"
        title="Dismiss"
      >
        <X size={14} aria-hidden="true" />
      </button>
    </div>
  );
}
