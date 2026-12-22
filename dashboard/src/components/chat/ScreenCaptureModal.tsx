import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowUpRight,
  Camera,
  Check,
  EyeOff,
  Square,
  Undo2,
  X
} from "lucide-react";

type AnnotTool = "box" | "arrow" | "redact";

interface AnnotShape {
  tool: AnnotTool;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface ScreenCaptureModalProps {
  open: boolean;
  onClose: () => void;
  onAttachImage: (dataUrl: string) => void;
}

export function ScreenCaptureModal({
  open,
  onClose,
  onAttachImage
}: ScreenCaptureModalProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const baseImgRef = useRef<HTMLImageElement | null>(null);

  const [capturedUrl, setCapturedUrl] = useState<string | null>(null);
  const [capturing, setCapturing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tool, setTool] = useState<AnnotTool>("box");
  const [shapes, setShapes] = useState<AnnotShape[]>([]);
  const [draft, setDraft] = useState<AnnotShape | null>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  const redraw = useCallback(
    (list: AnnotShape[], activeDraft: AnnotShape | null) => {
      const canvas = canvasRef.current;
      const img = baseImgRef.current;
      if (!canvas || !img) return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);

      const rootStyle = getComputedStyle(document.documentElement);
      const redactColor = rootStyle.getPropertyValue("--bg").trim() || "black";
      const accentColor = rootStyle.getPropertyValue("--accent").trim() || "orange";

      const drawShape = (s: AnnotShape) => {
        ctx.save();
        if (s.tool === "redact") {
          ctx.fillStyle = redactColor;
          ctx.fillRect(
            Math.min(s.x1, s.x2),
            Math.min(s.y1, s.y2),
            Math.abs(s.x2 - s.x1),
            Math.abs(s.y2 - s.y1)
          );
        } else if (s.tool === "box") {
          ctx.strokeStyle = accentColor;
          ctx.lineWidth = Math.max(3, Math.round(canvas.width / 320));
          ctx.strokeRect(
            Math.min(s.x1, s.x2),
            Math.min(s.y1, s.y2),
            Math.abs(s.x2 - s.x1),
            Math.abs(s.y2 - s.y1)
          );
        } else if (s.tool === "arrow") {
          const lw = Math.max(3, Math.round(canvas.width / 320));
          ctx.strokeStyle = accentColor;
          ctx.fillStyle = accentColor;
          ctx.lineWidth = lw;
          ctx.beginPath();
          ctx.moveTo(s.x1, s.y1);
          ctx.lineTo(s.x2, s.y2);
          ctx.stroke();
          const angle = Math.atan2(s.y2 - s.y1, s.x2 - s.x1);
          const head = lw * 4;
          ctx.beginPath();
          ctx.moveTo(s.x2, s.y2);
          ctx.lineTo(
            s.x2 - head * Math.cos(angle - Math.PI / 6),
            s.y2 - head * Math.sin(angle - Math.PI / 6)
          );
          ctx.lineTo(
            s.x2 - head * Math.cos(angle + Math.PI / 6),
            s.y2 - head * Math.sin(angle + Math.PI / 6)
          );
          ctx.closePath();
          ctx.fill();
        }
        ctx.restore();
      };

      for (const s of list) drawShape(s);
      if (activeDraft) drawShape(activeDraft);
    },
    []
  );

  useEffect(() => {
    if (!capturedUrl) return;
    const img = new Image();
    img.onload = () => {
      baseImgRef.current = img;
      const canvas = canvasRef.current;
      if (canvas) {
        const maxW = 1440;
        const scale = img.width > maxW ? maxW / img.width : 1;
        canvas.width = Math.max(1, Math.round(img.width * scale));
        canvas.height = Math.max(1, Math.round(img.height * scale));
        redraw(shapes, draft);
      }
    };
    img.src = capturedUrl;
  }, [capturedUrl, redraw, shapes, draft]);

  const startCapture = async () => {
    setError(null);
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getDisplayMedia !== "function") {
      setError("Screen capture (getDisplayMedia) is not supported in this browser context.");
      return;
    }
    setCapturing(true);
    try {
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: { cursor: "always" } as MediaTrackConstraints,
        audio: false
      });
      try {
        const video = document.createElement("video");
        video.srcObject = stream;
        video.muted = true;
        await video.play();
        const tmp = document.createElement("canvas");
        tmp.width = video.videoWidth || 1280;
        tmp.height = video.videoHeight || 720;
        const ctx = tmp.getContext("2d");
        if (ctx) ctx.drawImage(video, 0, 0, tmp.width, tmp.height);
        setShapes([]);
        setDraft(null);
        setCapturedUrl(tmp.toDataURL("image/png"));
      } finally {
        for (const track of stream.getTracks()) track.stop();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Screen capture cancelled");
    } finally {
      setCapturing(false);
    }
  };

  const toCanvasCoords = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return { x: 0, y: 0 };
    const rect = canvas.getBoundingClientRect();
    return {
      x: ((e.clientX - rect.left) / Math.max(1, rect.width)) * canvas.width,
      y: ((e.clientY - rect.top) / Math.max(1, rect.height)) * canvas.height
    };
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const { x, y } = toCanvasCoords(e);
    setDraft({ tool, x1: x, y1: y, x2: x, y2: y });
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!draft) return;
    const { x, y } = toCanvasCoords(e);
    const next = { ...draft, x2: x, y2: y };
    setDraft(next);
    redraw(shapes, next);
  };

  const handlePointerUp = () => {
    if (!draft) return;
    const next = [...shapes, draft];
    setShapes(next);
    setDraft(null);
    redraw(next, null);
  };

  const handleAttach = () => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dataUrl = canvas.toDataURL("image/png");
    onAttachImage(dataUrl);
    setCapturedUrl(null);
    setShapes([]);
    setDraft(null);
    onClose();
  };

  return (
    <dialog
      ref={dialogRef}
      className="screen-capture-dialog"
      data-testid="screen-capture-dialog"
      aria-label="Capture and Annotate Visual Context"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="second-opinion__wrap">
        <header className="second-opinion__head">
          <div className="row-actions">
            <Camera size={16} aria-hidden="true" />
            <strong>Capture &amp; Annotate Screen</strong>
            <span className="pill">Explicit Opt-In</span>
          </div>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onClose}
            aria-label="Close Screen Capture"
          >
            <X size={14} aria-hidden="true" />
          </button>
        </header>

        <div className="second-opinion__body">
          <div className="row-actions" style={{ flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={capturing}
              onClick={() => void startCapture()}
            >
              <Camera size={12} aria-hidden="true" />
              {capturing ? "Waiting for picker…" : capturedUrl ? "Retake Capture" : "Capture Window / Screen"}
            </button>

            {capturedUrl && (
              <>
                <button
                  type="button"
                  className={`btn btn--sm ${tool === "box" ? "btn--accent" : ""}`}
                  onClick={() => setTool("box")}
                  title="Draw highlight box"
                >
                  <Square size={12} aria-hidden="true" /> Box
                </button>
                <button
                  type="button"
                  className={`btn btn--sm ${tool === "arrow" ? "btn--accent" : ""}`}
                  onClick={() => setTool("arrow")}
                  title="Draw pointer arrow"
                >
                  <ArrowUpRight size={12} aria-hidden="true" /> Arrow
                </button>
                <button
                  type="button"
                  className={`btn btn--sm ${tool === "redact" ? "btn--accent" : ""}`}
                  onClick={() => setTool("redact")}
                  title="Black-out sensitive text before sending"
                >
                  <EyeOff size={12} aria-hidden="true" /> Redact
                </button>
                <button
                  type="button"
                  className="btn btn--sm btn--ghost"
                  disabled={shapes.length === 0}
                  onClick={() => {
                    const next = shapes.slice(0, -1);
                    setShapes(next);
                    redraw(next, null);
                  }}
                >
                  <Undo2 size={12} aria-hidden="true" /> Undo
                </button>
                <button
                  type="button"
                  className="btn btn--sm btn--accent"
                  style={{ marginInlineStart: "auto" }}
                  onClick={handleAttach}
                >
                  <Check size={12} aria-hidden="true" /> Attach to Chat
                </button>
              </>
            )}
          </div>

          {error && <div className="pill pill--err">{error}</div>}

          {capturedUrl ? (
            <div className="screen-capture__stage">
              <canvas
                ref={canvasRef}
                className="screen-capture__canvas"
                onPointerDown={handlePointerDown}
                onPointerMove={handlePointerMove}
                onPointerUp={handlePointerUp}
              />
            </div>
          ) : (
            <div className="second-opinion__card">
              <span className="muted">
                Click <strong>Capture Window / Screen</strong> to pick a window or tab via your
                browser&apos;s native picker. Draw boxes, arrows, or redact sensitive areas before
                attaching to chat.
              </span>
            </div>
          )}
        </div>
      </div>
    </dialog>
  );
}
