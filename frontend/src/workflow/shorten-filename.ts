const ellipsis = "…";
const graphemes = new Intl.Segmenter(undefined, { granularity: "grapheme" });

export function shortenFileName(name: string, width: number, measure: (value: string) => number) {
  if (measure(name) <= width) return name;

  const dot = name.lastIndexOf(".");
  const hasExtension = dot > 0 && dot < name.length - 1;
  const extension = hasExtension ? name.slice(dot) : "";
  const stem = hasExtension ? name.slice(0, dot) : name;
  const segments = Array.from(graphemes.segment(stem), ({ segment }) => segment);
  let best = ellipsis + extension;
  if (measure(best) > width) return extension || ellipsis;

  // Preserve a balanced prefix and suffix and find how much fits at this width.
  let lower = 1;
  let upper = segments.length - 1;
  while (lower <= upper) {
    const count = Math.floor((lower + upper) / 2);
    const prefixLength = Math.ceil(count / 2);
    const suffixLength = count - prefixLength;
    const prefix = segments.slice(0, prefixLength).join("");
    const suffix = suffixLength ? segments.slice(-suffixLength).join("") : "";
    const candidate = prefix + ellipsis + suffix + extension;

    if (measure(candidate) <= width) {
      best = candidate;
      lower = count + 1;
    } else {
      upper = count - 1;
    }
  }

  return best;
}
