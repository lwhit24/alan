const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

export function shorten(text: string, limit: number) {
  if (text.length <= limit) return text;
  let count = 0;
  let cut = 0;
  for (const { index } of graphemes.segment(text)) {
    if (count === limit - 1) cut = index;
    if (count === limit) return `${text.slice(0, cut).trimEnd()}…`;
    count++;
  }
  return text;
}

export function splitChannelText(text: string, limit = 3500) {
  const parts: string[] = [];
  let rest = text;
  const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
  while (rest.length > limit) {
    const slice = rest.slice(0, limit);
    let cut = slice.lastIndexOf('\n\n');
    if (cut < limit / 2) cut = slice.lastIndexOf('\n');
    if (cut < limit / 2) cut = limit;
    let boundary = 0;
    for (const { index, segment } of graphemes.segment(rest)) {
      if (index + segment.length > cut) break;
      boundary = index + segment.length;
    }
    cut = boundary || cut;
    const last = rest.charCodeAt(cut - 1);
    if (last >= 0xd800 && last <= 0xdbff) cut--;
    parts.push(rest.slice(0, cut).trimEnd());
    rest = rest.slice(cut).trimStart();
  }
  return rest ? [...parts, rest] : parts;
}
