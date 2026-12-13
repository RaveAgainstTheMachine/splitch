export function pathBasename(pathStr: string): string {
  const parts = pathStr.split(/[/\\]/);
  return parts[parts.length - 1] || pathStr;
}

export function trimPathSlashes(pathStr: string): string {
  return pathStr.replace(/^[/\\]+|[/\\]+$/g, "");
}
