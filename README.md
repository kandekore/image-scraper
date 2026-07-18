# Image Scraper

A local tool for pulling **usable image assets** (full-size photos, logos, hero
backgrounds) off a website — for the case where you're rebuilding a client's
site and don't yet have access to their original assets.

It renders each page with a real headless browser (Playwright/Chromium), so it
captures JS-rendered and lazy-loaded images that a plain HTML scraper misses.
It grabs images from every meaningful source, filters out icons/thumbnails by
real pixel size, dedupes by content hash, and gives you a gallery to pick from.

> ⚠️ Only scrape sites you're authorised to (e.g. your own client's existing
> site). This is for asset migration, not copyright infringement.

## What it captures
- `<img>` — using the browser's chosen `srcset` candidate (the full-size one)
- Lazy-load attributes (`data-src`, `data-original`, `data-lazy`, `data-bg`, …)
- `<source srcset>` inside `<picture>`
- `og:image` / `twitter:image` meta tags
- **CSS `background-image`** computed on every element (catches external
  stylesheets — this is where hero/section backgrounds live)

## What it filters out
- Anything under the min dimension (default: 400px on the long edge)
- Anything under the min file size (default: 15 KB) — kills tracking pixels/icons
- Duplicate images (same content hash) across pages

## Setup

```bash
cd "image scraper"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium      # one-time: downloads the headless browser
```

## Run

```bash
python main.py
# open http://127.0.0.1:8000
```

Paste a URL, hit **Scrape**, watch results stream into the gallery, tick the
ones you want, and **Download selected** as a zip. Filenames are prefixed with
their dimensions (e.g. `1920x1080-hero.jpg`).

## Options
| Option | Default | Notes |
|---|---|---|
| Max pages | 25 | Cap on pages crawled |
| Max depth | 2 | Link depth from the start URL |
| Min dimension | 400 | Long-edge pixels to keep a raster image |
| Min size (KB) | 15 | Drops icons/pixels |
| Include SVG | on | Keep vector logos |
| Same domain only | on | Don't wander onto third-party domains |

## Notes
- Downloaded images are cached under `cache/<job_id>/` while the server runs.
- `data:` URIs are skipped in v1.
- Jobs are in-memory; restarting the server clears them.
