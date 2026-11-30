import asyncio
import ipaddress
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

ACCESS_TOKEN = os.getenv("BROWSER_ACCESS_TOKEN", "").strip()
SESSION_TTL = int(os.getenv("SESSION_TTL_SECONDS", "1800"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "5"))
HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() != "false"

class Session:
    def __init__(self, browser: Browser, context: BrowserContext, page: Page):
        self.browser = browser
        self.context = context
        self.page = page
        self.lock = asyncio.Lock()
        self.last_seen = time.time()

sessions: dict[str, Session] = {}
playwright = None
browser: Optional[Browser] = None
cleanup_task = None

def require_auth(x_access_token: Optional[str]):
    if not ACCESS_TOKEN:
        raise HTTPException(503, "Server is not configured: set BROWSER_ACCESS_TOKEN.")
    if not x_access_token or x_access_token != ACCESS_TOKEN:
        raise HTTPException(401, "Invalid access token.")

async def is_public_host(host: str) -> bool:
    """Best-effort SSRF guard: reject localhost and any DNS answer that is not globally routable."""
    host = host.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            return False
    return True

async def validate_url(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise HTTPException(400, "URL is required.")
    if "://" not in value:
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(400, "Only http:// and https:// URLs are allowed.")
    if parsed.username or parsed.password:
        raise HTTPException(400, "URLs containing credentials are not allowed.")
    if not await is_public_host(parsed.hostname):
        raise HTTPException(403, "This host is not publicly routable.")
    return value

async def route_guard(route):
    try:
        parsed = urlparse(route.request.url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            await route.abort()
            return
        if not await is_public_host(parsed.hostname):
            await route.abort()
            return
        await route.continue_()
    except Exception:
        try:
            await route.abort()
        except Exception:
            pass

async def cleanup_expired():
    while True:
        await asyncio.sleep(60)
        now = time.time()
        expired = [sid for sid, s in sessions.items() if now - s.last_seen > SESSION_TTL]
        for sid in expired:
            await close_session(sid)

async def close_session(sid: str):
    session = sessions.pop(sid, None)
    if session:
        try:
            await session.context.close()
        except Exception:
            pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    global playwright, browser, cleanup_task
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        headless=HEADLESS,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    cleanup_task = asyncio.create_task(cleanup_expired())
    yield
    if cleanup_task:
        cleanup_task.cancel()
    for sid in list(sessions):
        await close_session(sid)
    if browser:
        await browser.close()
    if playwright:
        await playwright.stop()

app = FastAPI(title="Public Browser Mirror", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

class NavigateBody(BaseModel):
    url: str = Field(min_length=1, max_length=2048)

class ClickBody(BaseModel):
    x: float
    y: float

class ScrollBody(BaseModel):
    delta_x: float = 0
    delta_y: float = 500

class TypeBody(BaseModel):
    text: str = Field(max_length=4000)

class KeyBody(BaseModel):
    key: str = Field(min_length=1, max_length=30)

def get_session(sid: str) -> Session:
    session = sessions.get(sid)
    if not session:
        raise HTTPException(404, "Session not found or expired.")
    session.last_seen = time.time()
    return session

@app.get("/", response_class=HTMLResponse)
async def home():
    with open("app/static/index.html", encoding="utf-8") as f:
        return f.read()

@app.get("/health")
async def health():
    return {"status": "ok", "active_sessions": len(sessions)}

@app.post("/api/sessions")
async def create_session(x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    if len(sessions) >= MAX_SESSIONS:
        raise HTTPException(429, "Server session limit reached. Try again later.")
    context = await browser.new_context(
        viewport={"width": 1365, "height": 850},
        device_scale_factor=1,
        ignore_https_errors=False,
    )
    await context.route("**/*", route_guard)
    page = await context.new_page()
    sid = uuid.uuid4().hex
    sessions[sid] = Session(browser, context, page)
    return {"session_id": sid, "viewport": {"width": 1365, "height": 850}}

@app.post("/api/sessions/{sid}/navigate")
async def navigate(sid: str, body: NavigateBody, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    url = await validate_url(body.url)
    async with session.lock:
        try:
            await session.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            # A navigation timeout may still leave a useful page loaded.
            if session.page.is_closed():
                raise HTTPException(502, "Browser page closed.")
            return {"ok": False, "message": str(exc)[:300], "url": session.page.url}
        return {"ok": True, "url": session.page.url, "title": await session.page.title()}

@app.get("/api/sessions/{sid}/screenshot")
async def screenshot(sid: str, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        try:
            data = await session.page.screenshot(type="jpeg", quality=65, full_page=False)
        except Exception as exc:
            raise HTTPException(502, f"Screenshot failed: {str(exc)[:200]}")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

@app.post("/api/sessions/{sid}/click")
async def click(sid: str, body: ClickBody, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.mouse.click(body.x, body.y)
    return {"ok": True}

@app.post("/api/sessions/{sid}/scroll")
async def scroll(sid: str, body: ScrollBody, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.mouse.wheel(body.delta_x, body.delta_y)
    return {"ok": True}

@app.post("/api/sessions/{sid}/type")
async def type_text(sid: str, body: TypeBody, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.keyboard.type(body.text, delay=15)
    return {"ok": True}

@app.post("/api/sessions/{sid}/key")
async def press_key(sid: str, body: KeyBody, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.keyboard.press(body.key)
    return {"ok": True}

@app.post("/api/sessions/{sid}/back")
async def go_back(sid: str, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.go_back(wait_until="domcontentloaded", timeout=15000)
    return {"ok": True, "url": session.page.url}

@app.post("/api/sessions/{sid}/forward")
async def go_forward(sid: str, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.go_forward(wait_until="domcontentloaded", timeout=15000)
    return {"ok": True, "url": session.page.url}

@app.post("/api/sessions/{sid}/reload")
async def reload(sid: str, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    session = get_session(sid)
    async with session.lock:
        await session.page.reload(wait_until="domcontentloaded", timeout=30000)
    return {"ok": True, "url": session.page.url}

@app.delete("/api/sessions/{sid}")
async def delete_session(sid: str, x_access_token: Optional[str] = Header(default=None)):
    require_auth(x_access_token)
    await close_session(sid)
    return {"ok": True}
