"""
Core crawl + image-extraction logic for the image scraper.

Uses Playwright (headless Chromium) to render each page so that JS-rendered and
lazy-loaded images are captured, then extracts candidate image URLs from every
meaningful source:
  - <img> (using the browser's own currentSrc, i.e. the chosen srcset candidate)
  - lazy-load data-* attributes (data-src, data-original, data-lazy, data-bg, ...)
  - <source srcset> inside <picture>
  - og:image / twitter:image meta tags
  - computed CSS background-image on every element (catches external stylesheets)

Each unique image is downloaded, its real pixel dimensions are measured with
Pillow, small/icon-sized assets are filtered out, and results are deduped by
content hash so the same logo isn't returned dozens of times.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
from dataclasses import dataclass, field, asdict
from urllib.parse import urljoin, urlparse, urldefrag

import httpx
from PIL import Image
from playwright.async_api import async_playwright

# Attributes commonly used by lazy-loading libraries to hold the real image URL.
LAZY_ATTRS = [
    "data-src", "data-original", "data-lazy", "data-lazy-src", "data-srcset",
    "data-bg", "data-background", "data-background-image", "data-image",
    "data-echo", "data-large", "data-full", "data-hi-res", "data-src-large",
]

RASTER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
VECTOR_EXTS = {".svg"}

# JS run inside each rendered page to harvest every image reference.
_EXTRACT_JS = r"""
() => {
  const abs = (u) => { try { return new URL(u, document.baseURI).href; } catch { return null; } };
  const images = [];
  for (const img of document.querySelectorAll('img')) {
    const rec = {
      src: img.currentSrc || img.src || null,
      srcset: img.getAttribute('srcset') || null,
      width: img.naturalWidth || 0,
      height: img.naturalHeight || 0,
      alt: img.getAttribute('alt') || '',
      data: {},
    };
    for (const a of img.attributes) {
      if (a.name.startsWith('data-')) rec.data[a.name] = a.value;
    }
    images.push(rec);
  }
  // <source srcset> inside <picture>
  const sources = [];
  for (const s of document.querySelectorAll('picture source, source')) {
    if (s.getAttribute('srcset')) sources.push(s.getAttribute('srcset'));
  }
  // og:image / twitter:image
  const meta = [];
  for (const m of document.querySelectorAll('meta[property="og:image"], meta[name="twitter:image"], meta[property="og:image:secure_url"], link[rel="image_src"]')) {
    const v = m.getAttribute('content') || m.getAttribute('href');
    if (v) meta.push(abs(v));
  }
  // Computed CSS background images (covers external stylesheets + inline).
  const bg = new Set();
  const grab = (el, pseudo) => {
    const cs = getComputedStyle(el, pseudo || null);
    const bi = cs && cs.backgroundImage;
    if (bi && bi !== 'none') {
      const re = /url\((['"]?)(.*?)\1\)/g; let mm;
      while ((mm = re.exec(bi)) !== null) { if (mm[2]) bg.add(abs(mm[2])); }
    }
  };
  for (const el of document.querySelectorAll('*')) { grab(el); grab(el, '::before'); grab(el, '::after'); }
  // Same-page links to keep crawling.
  const links = [];
  for (const a of document.querySelectorAll('a[href]')) { const h = a.getAttribute('href'); if (h) links.push(abs(h)); }
  return { images, sources, meta, backgrounds: [...bg], links };
}
"""

_AUTOSCROLL_JS = r"""
async () => {
  await new Promise((resolve) => {
    let total = 0; const step = 600; const max = 25000;
    const timer = setInterval(() => {
      window.scrollBy(0, step); total += step;
      if (total >= document.body.scrollHeight || total > max) { clearInterval(timer); window.scrollTo(0, 0); resolve(); }
    }, 120);
  });
}
"""


@dataclass
class ImageAsset:
    url: str
    source_page: str
    width: int
    height: int
    bytes: int
    format: str          # jpg / png / svg / webp / gif ...
    kind: str            # "raster" | "vector"
    hash: str
    filename: str        # cached filename (served by the API)
    alt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _largest_from_srcset(srcset: str, base: str) -> str | None:
    """Pick the highest-resolution URL from a srcset string."""
    best, best_score = None, -1.0
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0]
        score = 1.0
        if len(tokens) > 1:
            d = tokens[1]
            try:
                score = float(d[:-1]) if d.endswith(("w", "x")) else 1.0
            except ValueError:
                score = 1.0
        if score > best_score:
            best, best_score = url, score
    return urljoin(base, best) if best else None


def _guess_format(url: str, content_type: str, data: bytes) -> tuple[str, str]:
    """Return (format, kind) from URL/content-type/magic bytes."""
    path = urlparse(url).path.lower()
    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    if ext in VECTOR_EXTS or "svg" in content_type:
        return "svg", "vector"
    if data[:5] == b"<?xml" or data[:4] == b"<svg" or b"<svg" in data[:200]:
        return "svg", "vector"
    ct = content_type.split(";")[0].strip()
    if "/" in ct and ct.startswith("image/"):
        fmt = ct.split("/")[1].replace("jpeg", "jpg").replace("+xml", "")
        return fmt, ("vector" if fmt == "svg" else "raster")
    if ext:
        fmt = ext[1:].replace("jpeg", "jpg")
        return fmt, ("vector" if ext in VECTOR_EXTS else "raster")
    return "unknown", "raster"


def _svg_dimensions(data: bytes) -> tuple[int, int]:
    """Best-effort width/height for an SVG (from width/height or viewBox)."""
    try:
        text = data[:2000].decode("utf-8", "ignore")
    except Exception:
        return 0, 0
    m = re.search(r'width=["\']([\d.]+)', text)
    n = re.search(r'height=["\']([\d.]+)', text)
    if m and n:
        return int(float(m.group(1))), int(float(n.group(1)))
    vb = re.search(r'viewBox=["\']\s*[\d.]+\s+[\d.]+\s+([\d.]+)\s+([\d.]+)', text)
    if vb:
        return int(float(vb.group(1))), int(float(vb.group(2)))
    return 0, 0


class Crawler:
    """Crawls a site and collects usable image assets. State is read by the API."""

    def __init__(
        self,
        start_url: str,
        cache_dir,
        *,
        max_pages: int = 25,
        max_depth: int = 2,
        min_dimension: int = 400,
        min_bytes: int = 15_000,
        include_svg: bool = True,
        same_domain_only: bool = True,
        concurrency: int = 6,
    ):
        if not urlparse(start_url).scheme:
            start_url = "https://" + start_url
        self.start_url = start_url
        self.root_domain = urlparse(start_url).netloc
        self.cache_dir = cache_dir
        self.max_pages = max_pages
        self.max_depth = max_depth
        self.min_dimension = min_dimension
        self.min_bytes = min_bytes
        self.include_svg = include_svg
        self.same_domain_only = same_domain_only
        self._sem = asyncio.Semaphore(concurrency)

        # Live state polled by the API.
        self.status = "pending"        # pending | running | done | error
        self.error: str | None = None
        self.pages_crawled = 0
        self.pages_queued = 1
        self.logs: list[str] = []
        self.assets: dict[str, ImageAsset] = {}   # hash -> asset
        self._seen_image_urls: set[str] = set()

    def log(self, msg: str) -> None:
        self.logs.append(msg)
        if len(self.logs) > 200:
            self.logs = self.logs[-200:]

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "error": self.error,
            "pages_crawled": self.pages_crawled,
            "pages_queued": self.pages_queued,
            "count": len(self.assets),
            "logs": self.logs[-40:],
            "assets": [a.to_dict() for a in self.assets.values()],
        }

    def _same_site(self, url: str) -> bool:
        return urlparse(url).netloc == self.root_domain

    async def run(self) -> None:
        self.status = "running"
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    viewport={"width": 1440, "height": 900},
                )
                async with httpx.AsyncClient(
                    follow_redirects=True, timeout=30.0, verify=False
                ) as client:
                    await self._crawl(context, client)
                await browser.close()
            self.status = "done"
            self.log(f"Done — {len(self.assets)} usable images from {self.pages_crawled} pages.")
        except Exception as e:  # noqa: BLE001
            self.status = "error"
            self.error = str(e)
            self.log(f"Error: {e}")

    async def _crawl(self, context, client: httpx.AsyncClient) -> None:
        queue: list[tuple[str, int]] = [(urldefrag(self.start_url)[0], 0)]
        visited: set[str] = set()

        while queue and self.pages_crawled < self.max_pages:
            url, depth = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)

            page = await context.new_page()
            try:
                self.log(f"Crawling: {url}")
                await page.goto(url, wait_until="networkidle", timeout=45000)
                try:
                    await page.evaluate(_AUTOSCROLL_JS)
                except Exception:
                    pass
                await page.wait_for_timeout(500)
                data = await page.evaluate(_EXTRACT_JS)
            except Exception as e:  # noqa: BLE001
                self.log(f"  skipped ({str(e)[:60]})")
                await page.close()
                continue
            finally:
                self.pages_crawled += 1

            await page.close()

            # Collect candidate image URLs from this page.
            candidates: set[str] = set()
            for img in data.get("images", []):
                if img.get("srcset"):
                    u = _largest_from_srcset(img["srcset"], url)
                    if u:
                        candidates.add(u)
                if img.get("src"):
                    candidates.add(urljoin(url, img["src"]))
                for k, v in (img.get("data") or {}).items():
                    if k in LAZY_ATTRS and v:
                        if " " in v and ("w" in v or "x" in v):
                            u = _largest_from_srcset(v, url)
                            if u:
                                candidates.add(u)
                        else:
                            candidates.add(urljoin(url, v))
            for ss in data.get("sources", []):
                u = _largest_from_srcset(ss, url)
                if u:
                    candidates.add(u)
            for m in data.get("meta", []):
                if m:
                    candidates.add(m)
            for b in data.get("backgrounds", []):
                if b:
                    candidates.add(b)

            # Download + filter candidates for this page concurrently.
            fresh = [c for c in candidates if c and c not in self._seen_image_urls
                     and not c.startswith("data:")]
            for c in fresh:
                self._seen_image_urls.add(c)
            await asyncio.gather(*(self._process_image(client, c, url) for c in fresh))

            # Enqueue same-site links.
            if depth < self.max_depth:
                for link in data.get("links", []):
                    link = urldefrag(link)[0]
                    if not link.startswith(("http://", "https://")):
                        continue
                    if self.same_domain_only and not self._same_site(link):
                        continue
                    if link not in visited and all(link != q[0] for q in queue):
                        queue.append((link, depth + 1))
            self.pages_queued = self.pages_crawled + len(queue)

    async def _process_image(self, client: httpx.AsyncClient, url: str, referer: str) -> None:
        async with self._sem:
            try:
                r = await client.get(url, headers={"Referer": referer})
                if r.status_code != 200:
                    return
                data = r.content
            except Exception:
                return

        if len(data) < self.min_bytes:
            return

        content_type = r.headers.get("content-type", "")
        fmt, kind = _guess_format(url, content_type, data)

        if kind == "vector":
            if not self.include_svg:
                return
            w, h = _svg_dimensions(data)
        else:
            try:
                im = Image.open(io.BytesIO(data))
                w, h = im.size
            except Exception:
                return
            if max(w, h) < self.min_dimension:
                return

        h_hash = hashlib.sha256(data).hexdigest()[:16]
        if h_hash in self.assets:
            return

        ext = fmt if fmt != "unknown" else "img"
        filename = f"{h_hash}.{ext}"
        try:
            (self.cache_dir / filename).write_bytes(data)
        except Exception:
            return

        self.assets[h_hash] = ImageAsset(
            url=url,
            source_page=referer,
            width=w,
            height=h,
            bytes=len(data),
            format=fmt,
            kind=kind,
            hash=h_hash,
            filename=filename,
        )
        self.log(f"  + {fmt} {w}x{h} ({len(data)//1024}KB)")
