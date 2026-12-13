import { describe, expect, it } from "vitest";
import { pathBasename, trimPathSlashes } from "./paths";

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
});
