export function pathBasename(pathStr: string): string {
  const parts = pathStr.split(/[/\\]/);
  return parts[parts.length - 1] || pathStr;
}

export function trimPathSlashes(pathStr: string): string {
  return pathStr.replace(/^[/\\]+|[/\\]+$/g, "");
}

export function truncateMiddle(text: string, maxChars = 46): string {
  if (!text || text.length <= maxChars || maxChars < 12) return text;
  const keepEnd = Math.min(18, Math.floor((maxChars - 1) * 0.4));
  const keepStart = maxChars - 1 - keepEnd;
  return `${text.slice(0, keepStart)}…${text.slice(-keepEnd)}`;
}

const NON_FIRST_SHARD_RE = /-(\d{5})-of-(\d{5})(?:\.gguf)?$/i;
const SHARD_SUFFIX_RE = /-\d{5}-of-\d{5}(\.gguf)?$/i;

export function isNonFirstShardModel(id: string): boolean {
  const m = NON_FIRST_SHARD_RE.exec(id.trim());
  if (!m) return false;
  return Number(m[1]) > 1 && Number(m[2]) > 1;
}

export function formatModelDisplayName(id: string): string {
  return id.replace(SHARD_SUFFIX_RE, "$1");
}

export interface ParsedModelLabel {
  title: string;
  quant: string | null;
  raw: string;
}

const QUANT_RE =
  /(?:^|[-_.])((?:I?Q[1-8]_[A-Z0-9_]+|F16|F32|BF16|FP16|FP8|MXFP4|TQ[12]_[0-9]|[23468]bit))$/i;

export function parseModelDisplayMeta(filename: string): ParsedModelLabel {
  const raw = filename;
  const cleaned = formatModelDisplayName(filename).replace(/\.(gguf|strata|safetensors)$/i, "");
  const m = QUANT_RE.exec(cleaned);
  if (m) {
    const quant = m[1];
    const title = cleaned.slice(0, cleaned.length - m[0].length) || cleaned;
    return { title, quant, raw };
  }
  return { title: cleaned, quant: null, raw };
}
