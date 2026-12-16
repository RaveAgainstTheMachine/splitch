import { describe, expect, it } from "vitest";
import {
  formatModelDisplayName,
  isNonFirstShardModel,
  parseModelDisplayMeta,
  pathBasename,
  trimPathSlashes,
  truncateMiddle
} from "./paths";

describe("paths utilities", () => {
  it("extracts basename across POSIX and Windows separators", () => {
    expect(pathBasename("/home/user/models/qwen3-8b.gguf")).toBe("qwen3-8b.gguf");
    expect(pathBasename("C:\\Users\\demo\\models\\qwen3-8b.gguf")).toBe("qwen3-8b.gguf");
    expect(pathBasename("org/repo/model.gguf")).toBe("model.gguf");
    expect(pathBasename("plain.gguf")).toBe("plain.gguf");
  });

  it("trims leading and trailing slashes of both kinds", () => {
    expect(trimPathSlashes("/sub/dir/")).toBe("sub/dir");
    expect(trimPathSlashes("\\sub\\dir\\")).toBe("sub\\dir");
  });

  it("middle-truncates long model IDs while preserving prefix and quant suffix", () => {
    const longId = "Qwen3.8-27B-TurboFCFusion-735-882-Here-Uncen-NEO-CODER-MAX-Q4_K_M.gguf";
    const shortened = truncateMiddle(longId, 44);
    expect(shortened.length).toBeLessThanOrEqual(44);
    expect(shortened.startsWith("Qwen3.8-27B")).toBe(true);
    expect(shortened.endsWith("Q4_K_M.gguf")).toBe(true);
    expect(shortened).toContain("…");
    expect(truncateMiddle("short-model", 44)).toBe("short-model");
  });

  it("formats shard suffixes and detects non-first GGUF shards", () => {
    expect(formatModelDisplayName("Qwen3.8-Flash-Next-IQ2_XS-00001-of-00002")).toBe(
      "Qwen3.8-Flash-Next-IQ2_XS"
    );
    expect(formatModelDisplayName("Qwen3.8-Flash-Next-IQ2_XS-00001-of-00002.gguf")).toBe(
      "Qwen3.8-Flash-Next-IQ2_XS.gguf"
    );
    expect(isNonFirstShardModel("Qwen3.8-Flash-Next-IQ2_XS-00001-of-00002")).toBe(false);
    expect(isNonFirstShardModel("Qwen3.8-Flash-Next-IQ2_XS-00002-of-00002")).toBe(true);
  });

  it("parses clean model titles and quantization labels from filenames", () => {
    expect(parseModelDisplayMeta("Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL.gguf")).toEqual({
      title: "Qwen3-Coder-30B-A3B-Instruct-UD",
      quant: "Q4_K_XL",
      raw: "Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL.gguf"
    });
    expect(parseModelDisplayMeta("Qwen3.8-Flash-Next-IQ2_XS-00001-of-00002.gguf")).toEqual({
      title: "Qwen3.8-Flash-Next",
      quant: "IQ2_XS",
      raw: "Qwen3.8-Flash-Next-IQ2_XS-00001-of-00002.gguf"
    });
    expect(parseModelDisplayMeta("Qwen2.5-Coder-14B-Instruct-4bit")).toEqual({
      title: "Qwen2.5-Coder-14B-Instruct",
      quant: "4bit",
      raw: "Qwen2.5-Coder-14B-Instruct-4bit"
    });
    expect(parseModelDisplayMeta("custom-model")).toEqual({
      title: "custom-model",
      quant: null,
      raw: "custom-model"
    });
  });
});
