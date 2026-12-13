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
