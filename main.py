"""
FastAPI backend for the image scraper.

Endpoints:
  POST /api/scrape        -> start a crawl job, returns {job_id}
  GET  /api/jobs/{id}     -> live status + found assets (poll this)
  POST /api/download      -> zip the selected images and stream them back
  GET  /cache/{id}/{file} -> serve a cached image (used by the gallery)
  GET  /                  -> the single-page UI
"""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from scraper import Crawler

BASE_DIR = Path(__file__).parent
CACHE_ROOT = BASE_DIR / "cache"
CACHE_ROOT.mkdir(exist_ok=True)
STATIC = BASE_DIR / "static"

app = FastAPI(title="Image Scraper")

# job_id -> Crawler
JOBS: dict[str, Crawler] = {}


class ScrapeRequest(BaseModel):
    url: str
    max_pages: int = 25
    max_depth: int = 2
    min_dimension: int = 400
    min_kb: int = 15
    include_svg: bool = True
    same_domain_only: bool = True


class DownloadRequest(BaseModel):
    job_id: str
    hashes: list[str]


@app.post("/api/scrape")
async def scrape(req: ScrapeRequest):
    job_id = uuid.uuid4().hex[:12]
    cache_dir = CACHE_ROOT / job_id
    cache_dir.mkdir(parents=True, exist_ok=True)
    crawler = Crawler(
        req.url,
        cache_dir,
        max_pages=max(1, min(req.max_pages, 200)),
        max_depth=max(0, min(req.max_depth, 5)),
        min_dimension=req.min_dimension,
        min_bytes=req.min_kb * 1024,
        include_svg=req.include_svg,
        same_domain_only=req.same_domain_only,
    )
    JOBS[job_id] = crawler
    asyncio.create_task(crawler.run())
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str):
    crawler = JOBS.get(job_id)
    if not crawler:
        raise HTTPException(404, "Unknown job")
    return {"job_id": job_id, **crawler.snapshot()}


@app.post("/api/download")
async def download(req: DownloadRequest):
    crawler = JOBS.get(req.job_id)
    if not crawler:
        raise HTTPException(404, "Unknown job")
    wanted = set(req.hashes)
    cache_dir = CACHE_ROOT / req.job_id

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for h, asset in crawler.assets.items():
            if wanted and h not in wanted:
                continue
            path = cache_dir / asset.filename
            if path.exists():
                # Friendly name: <dimensions>-<original-basename>
                orig = asset.url.split("/")[-1].split("?")[0] or asset.filename
                name = f"{asset.width}x{asset.height}-{orig}"
                if not name.lower().endswith(asset.format):
                    name = f"{name}.{asset.format}"
                zf.write(path, arcname=name)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="assets-{req.job_id}.zip"'},
    )


@app.get("/cache/{job_id}/{filename}")
async def serve_cache(job_id: str, filename: str):
    path = CACHE_ROOT / job_id / filename
    if not path.exists() or ".." in filename:
        raise HTTPException(404, "Not found")
    return FileResponse(path)


@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
