import { useEffect, useState } from "react";
import { ArrowUp } from "lucide-react";

export interface ScrollToTopButtonProps {
  hidden?: boolean;
  threshold?: number;
}

export function ScrollToTopButton({ hidden = false, threshold = 360 }: ScrollToTopButtonProps) {
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (hidden) {
      setVisible(false);
      return;
    }
    const onScroll = () => {
      setVisible(window.scrollY > threshold);
    };
    onScroll();
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, [hidden, threshold]);

  if (hidden || !visible) return null;

  const scrollToTop = () => {
    const reduce =
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    window.scrollTo({ top: 0, behavior: reduce ? "auto" : "smooth" });
  };

  return (
    <button
      type="button"
      className="scroll-to-top"
      onClick={scrollToTop}
      aria-label="Return to top"
      title="Return to top"
    >
      <ArrowUp size={15} aria-hidden="true" />
      <span>Top</span>
    </button>
  );
}
