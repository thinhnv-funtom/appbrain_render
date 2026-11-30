from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response

BASE_URL = os.getenv("APPBRAIN_CHART_URL", "https://www.appbrain.com/chart.svg")
PACKAGES = [x.strip() for x in os.getenv("PACKAGES", "com.hw.color.car.flow").split(",") if x.strip()]
TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "25"))
USER_AGENT = os.getenv("CRAWLER_USER_AGENT", "Mozilla/5.0 (compatible; AppBrainChartCrawler/1.0)")
CRAWL_TOKEN = os.getenv("CRAWL_TOKEN", "")
MAX_SAMPLES = max(2, int(os.getenv("MAX_SAMPLES_PER_PACKAGE", "2160")))

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
log = logging.getLogger("appbrain-chart-crawler")
latest: dict[str, dict[str, Any]] = {}
samples: dict[str, list[dict[str, Any]]] = {}
errors: dict[str, str] = {}
lock = asyncio.Lock()

app = FastAPI(
    title="AppBrain SVG Download Crawler",
    version="3.0.0",
    description="Fetches public AppBrain chart SVGs directly; no AppBrain API key required.",
)


def valid_package(package: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{3,255}", package))


def check_token(token: str | None) -> None:
    if CRAWL_TOKEN and token != CRAWL_TOKEN:
        raise HTTPException(401, "Invalid or missing X-Crawl-Token header.")


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_number(text: str) -> float | None:
    value = text.strip().replace(",", "").replace(" ", "")
    match = re.fullmatch(r"([-+]?\d+(?:\.\d+)?)([KMBkmb]?)\+?", value)
    if not match:
        return None
    number = float(match.group(1))
    suffix = match.group(2).upper()
    return number * {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]


def parse_date(text: str) -> datetime | None:
    value = text.strip()
    formats = (
        "%b %d, %Y", "%b %Y", "%B %Y", "%m/%d/%Y", "%Y-%m-%d",
        "%d %b %Y", "%d/%m/%Y", "%b %d", "%m/%d", "%Y/%m/%d",
    )
    for fmt in formats:
        try:
            parsed = datetime.strptime(value, fmt)
            if "%Y" not in fmt:
                parsed = parsed.replace(year=datetime.now(timezone.utc).year)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def extract_text_nodes(root: ET.Element) -> list[dict[str, Any]]:
    output = []
    for node in root.iter():
        if local_name(node.tag) not in {"text", "tspan"}:
            continue
        value = "".join(node.itertext()).strip()
        if not value:
            continue
        try:
            x = float(node.attrib.get("x", "nan").split()[0])
            y = float(node.attrib.get("y", "nan").split()[0])
        except (ValueError, IndexError):
            x = y = None
        output.append({"text": value, "x": x, "y": y})
    # tspan children can duplicate parent text; keep unique triples.
    seen, result = set(), []
    for item in output:
        key = (item["text"], item["x"], item["y"])
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def path_points(d: str) -> list[tuple[float, float]]:
    # Extract explicit coordinate pairs. This is reliable for M/L chart paths;
    # curve control points are retained as raw geometry, not misrepresented as samples.
    tokens = re.findall(r"[MLml]|[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", d)
    points: list[tuple[float, float]] = []
    command = None
    i = 0
    current_x = current_y = 0.0
    while i < len(tokens):
        token = tokens[i]
        if token.isalpha():
            command = token
            i += 1
            if command.upper() not in {"M", "L"}:
                # Unsupported command: skip path rather than invent point samples.
                return []
            continue
        if command is None or i + 1 >= len(tokens):
            return []
        x, y = float(tokens[i]), float(tokens[i + 1])
        if command.islower():
            x += current_x
            y += current_y
        current_x, current_y = x, y
        points.append((x, y))
        if command.upper() == "M":
            command = "l" if command.islower() else "L"
        i += 2
    return points


def calibrate(points: list[tuple[float, float]], labels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    x_ticks, y_ticks = [], []
    for item in labels:
        if item["x"] is None or item["y"] is None:
            continue
        date = parse_date(item["text"])
        number = parse_number(item["text"])
        if date:
            x_ticks.append((item["x"], date))
        if number is not None:
            y_ticks.append((item["y"], number))

    def interpolate(value: float, ticks: list[tuple[float, Any]]) -> Any:
        ticks = sorted(ticks, key=lambda item: item[0])
        if len(ticks) < 2 or value < ticks[0][0] or value > ticks[-1][0]:
            return None
        for (p1, v1), (p2, v2) in zip(ticks, ticks[1:]):
            if p1 <= value <= p2:
                ratio = (value - p1) / (p2 - p1) if p2 != p1 else 0
                if isinstance(v1, datetime):
                    seconds = (v2 - v1).total_seconds()
                    return (v1.timestamp() + ratio * seconds)
                return v1 + ratio * (v2 - v1)
        return None

    output = []
    calibrated = len(x_ticks) >= 2 and len(y_ticks) >= 2
    for x, y in points:
        timestamp = interpolate(x, x_ticks) if calibrated else None
        downloads = interpolate(y, y_ticks) if calibrated else None
        output.append({
            "x": round(x, 3), "y": round(y, 3),
            "date_utc": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp is not None else None,
            "estimated_downloads_from_chart": round(downloads) if downloads is not None else None,
        })
    return output


def parse_svg(svg: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        raise HTTPException(502, f"AppBrain did not return valid SVG: {exc}") from exc

    labels = extract_text_nodes(root)
    paths = []
    for node in root.iter():
        tag = local_name(node.tag)
        if tag == "path" and node.attrib.get("d"):
            d = node.attrib["d"]
            pts = path_points(d)
            paths.append({"d": d, "points": pts})
        elif tag == "polyline" and node.attrib.get("points"):
            nums = [float(x) for x in re.findall(r"[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?", node.attrib["points"])]
            pts = list(zip(nums[::2], nums[1::2]))
            paths.append({"d": None, "points": pts})

    candidates = [item for item in paths if len(item["points"]) >= 2]
    chart_path = max(candidates, key=lambda item: len(item["points"]), default={"d": None, "points": []})
    calibrated = calibrate(chart_path["points"], labels)
    return {
        "svg_width": root.attrib.get("width"),
        "svg_height": root.attrib.get("height"),
        "labels": labels,
        "path_count": len(paths),
        "chart_path_d": chart_path["d"],
        "chart_points": calibrated,
        "calibration_available": bool(calibrated) and all(p["date_utc"] is not None and p["estimated_downloads_from_chart"] is not None for p in calibrated),
        "raw_svg": svg,
    }


async def fetch_chart(package: str) -> dict[str, Any]:
    url = f"{BASE_URL}?type=downloads&pkg={package}"
    headers = {"User-Agent": USER_AGENT, "Accept": "image/svg+xml,image/*;q=0.9,*/*;q=0.8"}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=headers) as client:
        response = await client.get(url)
        if response.status_code == 404:
            raise HTTPException(404, f"AppBrain chart not found for package: {package}")
        if response.status_code in (403, 429):
            raise HTTPException(502, f"AppBrain rejected the request (HTTP {response.status_code}); try later or check access restrictions.")
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        body = response.text
        if "<svg" not in body.lower():
            raise HTTPException(502, f"Expected SVG but received {content_type or 'unknown content type'}. The site may have changed or blocked crawling.")
        return parse_svg(body)


async def crawl(package: str) -> dict[str, Any]:
    if not valid_package(package):
        raise HTTPException(400, "Invalid Android package name.")
    try:
        chart = await fetch_chart(package)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record = {
            "package": package,
            "source": "AppBrain public chart.svg",
            "source_url": f"{BASE_URL}?type=downloads&pkg={package}",
            "fetched_at": now,
            "calibration_available": chart["calibration_available"],
            "chart_points": chart["chart_points"],
            "labels": chart["labels"],
            "path_count": chart["path_count"],
            "chart_path_d": chart["chart_path_d"],
        }
        async with lock:
            samples.setdefault(package, []).append({"fetched_at": now, "chart_points": chart["chart_points"]})
            samples[package] = samples[package][-MAX_SAMPLES:]
            latest[package] = record
            errors.pop(package, None)
        return record
    except HTTPException as exc:
        errors[package] = str(exc.detail)
        raise
    except Exception as exc:
        errors[package] = str(exc)
        log.exception("Crawl failed for %s", package)
        raise HTTPException(502, f"Direct AppBrain SVG crawl failed: {exc}") from exc


@app.get("/")
async def root():
    return {"service": "AppBrain SVG Download Crawler", "platform": "Render", "source": "Public AppBrain chart.svg", "api_key_required": False, "storage": "memory_only", "packages": PACKAGES, "docs": "/docs"}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/status")
async def status():
    return {"configured_packages": PACKAGES, "latest": list(latest.values()), "sample_counts": {k: len(v) for k, v in samples.items()}, "last_errors": errors, "storage": "memory_only"}


@app.post("/api/crawl/{package}")
async def crawl_one(package: str, x_crawl_token: str | None = Header(default=None)):
    check_token(x_crawl_token)
    return await crawl(package)


@app.post("/api/crawl-all")
async def crawl_all(x_crawl_token: str | None = Header(default=None)):
    check_token(x_crawl_token)
    results = []
    for package in PACKAGES:
        try:
            results.append(await crawl(package))
        except HTTPException as exc:
            results.append({"package": package, "error": exc.detail})
    return {"results": results}


@app.get("/api/downloads/{package}")
async def get_downloads(package: str, refresh: bool = False):
    if refresh or package not in latest:
        return await crawl(package)
    return latest[package]


@app.get("/api/downloads/{package}/daily")
async def get_daily(package: str):
    if package not in latest:
        await crawl(package)
    record = latest[package]
    points = record["chart_points"]
    return {"package": package, "source": record["source"], "data": [p for p in points if p["date_utc"] is not None], "calibration_available": record["calibration_available"], "note": "Values are interpolated from SVG chart geometry and axis labels when calibration is possible; they are chart-derived estimates, not AppBrain's raw daily download records."}


@app.get("/api/downloads/{package}/history")
async def get_history(package: str):
    if package not in latest:
        await crawl(package)
    return {"package": package, "latest": latest[package], "samples": samples.get(package, [])}


@app.get("/api/downloads/{package}/svg")
async def get_svg(package: str):
    chart = await fetch_chart(package)
    return Response(chart["raw_svg"], media_type="image/svg+xml")


@app.get("/api/downloads/{package}/export")
async def export_json(package: str):
    if package not in latest:
        await crawl(package)
    payload = {"package": package, "latest": latest[package], "samples": samples.get(package, []), "note": "SVG-derived chart estimates only; raw SVG is available from /svg."}
    return Response(json.dumps(payload, ensure_ascii=False, indent=2), media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{package}-downloads.json"'})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")), workers=1)
