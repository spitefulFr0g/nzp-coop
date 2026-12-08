// Launcher layout geometry, measured in the rendered page (after fonts load).
// Used by layout.mjs (fixture pages, no container) and s5.mjs (the real lobby after Game Over).
//
// layoutProblems(page) returns a list of problems, empty when the layout holds:
//   - the document never scrolls sideways (scrollWidth <= clientWidth);
//   - the decorative art (map picture or night art) stays inside the viewport;
//   - every line of the map caption (label, title, author) is 8px clear of the viewport edges,
//     inside the art box and its clip-path, not cut by its own box, and does not
//     touch the tagline, the page title or the top bar.
export async function measure(page) {
  return page.evaluate(async () => {
    await document.fonts.ready;
    const vw = document.documentElement.clientWidth;
    // Document coordinates, so a scrolled page (e.g. after pressing Hide) measures the same.
    const box = (r) => ({ left: +(r.left + scrollX).toFixed(1), top: +(r.top + scrollY).toFixed(1), right: +(r.right + scrollX).toFixed(1), bottom: +(r.bottom + scrollY).toFixed(1) });
    const shown = (n) => n && !n.hidden && n.getClientRects().length > 0;
    // Rectangles of the rendered text (one per line fragment), not of the element boxes.
    const textRects = (n) => {
      if (!shown(n)) return [];
      const range = document.createRange();
      range.selectNodeContents(n);
      return [...range.getClientRects()].filter((r) => r.width > 0.5 && r.height > 0.5).map(box);
    };
    const art = ['#map-art', '#night-art'].map((s) => document.querySelector(s)).find(shown) || null;
    const parts = ['#map-label', '#map-title', '#map-author'].map((s) => document.querySelector(s));
    const clip = art ? getComputedStyle(art).clipPath : 'none';
    return {
      viewport: { width: innerWidth, height: innerHeight, clientWidth: vw, scrollX, scrollY },
      scrollWidth: document.documentElement.scrollWidth, bodyScrollWidth: document.body.scrollWidth,
      fonts: { status: document.fonts.status, families: [...new Set(['h1', '#map-title', '.eyebrow'].map((s) => getComputedStyle(document.querySelector(s)).fontFamily))] },
      art: art ? { id: art.id, rect: box(art.getBoundingClientRect()), clip } : null,
      caption: art && art.id === 'map-art' ? parts.map((n) => ({
        id: n.id, text: n.textContent, rects: textRects(n),
        overflow: n.textContent ? n.scrollWidth - n.clientWidth : 0
      })) : [],
      avoid: {
        tagline: textRects(document.querySelector('.eyebrow')),
        title: textRects(document.querySelector('#page-title')),
        topbar: [box(document.querySelector('.topbar').getBoundingClientRect())]
      },
      card: (() => { const c = document.querySelector('#match-card'); return shown(c) ? { hidden: c.dataset.hidden, rows: c.querySelectorAll('tbody tr').length } : null; })()
    };
  });
}

// Is point (x, y) inside the art's clip-path polygon (percentages or px of the art box)?
function insideClip(clip, rect, x, y) {
  const m = /^polygon\((.*)\)$/.exec(clip || '');
  if (!m) return true;
  const w = rect.right - rect.left, h = rect.bottom - rect.top;
  const len = (v, size) => v.endsWith('%') ? parseFloat(v) / 100 * size : parseFloat(v);
  const pts = m[1].split(',').map((p) => p.trim().split(/\s+/)).map(([px, py]) => [rect.left + len(px, w), rect.top + len(py, h)]);
  let inside = false;   // even-odd ray cast; points on an edge count as inside
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i], [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y)) {
      const xc = xi + (y - yi) * (xj - xi) / (yj - yi);
      if (Math.abs(xc - x) < 0.5) return true;
      if (x < xc) inside = !inside;
    }
  }
  return inside;
}

// Caption text keeps this much room from the screen edges (glyphs touching the edge read as cut).
const EDGE = 8;
const meets = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;

export function problems(m) {
  const out = [];
  const vw = m.viewport.clientWidth;
  if (m.fonts.status !== 'loaded') out.push(`fonts not loaded (${m.fonts.status})`);
  if (m.scrollWidth > vw) out.push(`document scrolls sideways: scrollWidth ${m.scrollWidth} > clientWidth ${vw}`);
  if (m.art && (m.art.rect.left < -0.5 || m.art.rect.right > vw + 0.5)) out.push(`${m.art.id} outside the viewport: ${m.art.rect.left}..${m.art.rect.right} of 0..${vw}`);
  if (m.art && m.art.id === 'map-art' && !m.caption.some((p) => p.rects.length)) out.push('map caption not rendered');
  for (const part of m.caption) {
    if (part.text && !part.rects.length) out.push(`${part.id} "${part.text}" not rendered`);
    if (part.overflow > 0) out.push(`${part.id} "${part.text}" overflows its box by ${part.overflow}px`);
    for (const r of part.rects) {
      const where = `${part.id} "${part.text}" line ${r.left}..${r.right} x ${r.top}..${r.bottom}`;
      if (r.left < EDGE - 0.5 || r.right > vw - EDGE + 0.5 || r.top < -0.5) out.push(`${where} not ${EDGE}px clear of the viewport edges (0..${vw})`);
      const a = m.art.rect;
      if (r.left < a.left - 0.5 || r.right > a.right + 0.5 || r.top < a.top - 0.5 || r.bottom > a.bottom + 0.5) out.push(`${where} cut by the art box ${a.left}..${a.right} x ${a.top}..${a.bottom}`);
      else if (![[r.left, r.top], [r.right, r.top], [r.left, r.bottom], [r.right, r.bottom]].every(([x, y]) => insideClip(m.art.clip, a, x, y))) out.push(`${where} cut by the art's clip-path ${m.art.clip}`);
      for (const [name, rects] of Object.entries(m.avoid)) {
        const hit = rects.find((o) => meets(r, o));
        if (hit) out.push(`${where} overlaps the ${name} at ${hit.left}..${hit.right} x ${hit.top}..${hit.bottom}`);
      }
    }
  }
  return out;
}

export async function layoutProblems(page) {
  const m = await measure(page);
  return { problems: problems(m), measured: m };
}
