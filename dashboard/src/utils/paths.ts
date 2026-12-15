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
