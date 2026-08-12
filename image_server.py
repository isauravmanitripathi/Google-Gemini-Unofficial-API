#!/usr/bin/env python3
"""
Gemini Image API Server
-----------------------
Start:  python image_server.py
Docs:   http://localhost:8000/docs

Endpoints
---------
GET  /status                     - server health + client state
POST /generate                   - generate image (new chat)
POST /generate/chat/{chat_id}    - generate image in existing chat
GET  /chats                      - list recent Gemini chats
GET  /chats/{chat_id}            - read full chat history
GET  /images                     - list locally saved images
GET  /images/{filename}          - serve an image file
"""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from gemini_webapi import GeminiClient, set_log_level
from gemini_webapi.exceptions import AuthError
from gemini_webapi.types.image import GeneratedImage, WebImage
from gemini_webapi.utils.load_browser_cookies import HAS_BC3, load_browser_cookies

DEFAULT_SAVE_DIR = str(ROOT.parent / "output" / "images")
PORT = int(os.getenv("GEMINI_SERVER_PORT", "8000"))
HOST = os.getenv("GEMINI_SERVER_HOST", "0.0.0.0")
VERBOSE = os.getenv("GEMINI_VERBOSE", "false").lower() == "true"

_client: GeminiClient | None = None
_generate_lock = asyncio.Lock()
_init_error: str | None = None


def _get_browser_cookies() -> tuple[str | None, str | None]:
    if not HAS_BC3:
        return None, None
    browser_cookies = load_browser_cookies(domain_name="google.com", verbose=VERBOSE)
    for browser_name, cookie_list in browser_cookies.items():
        cookie_map = {c["name"]: c["value"] for c in cookie_list}
        psid = cookie_map.get("__Secure-1PSID")
        if psid:
            psidts = cookie_map.get("__Secure-1PSIDTS", "")
            print(f"[startup] Auto-loaded cookies from {browser_name}.")
            return psid, psidts
    return None, None


def _require_client() -> GeminiClient:
    if _client is None:
        raise HTTPException(status_code=503, detail=f"Gemini client not ready. {_init_error or 'Check server logs.'}")
    return _client


def _timestamp_prefix() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _serialize_images(images) -> list[dict]:
    result = []
    for img in images:
        kind = "generated" if isinstance(img, GeneratedImage) else "web"
        result.append({"type": kind, "url": img.url, "title": img.title, "alt": img.alt, "path": None})
    return result


async def _save_images(images, save_dir: str, prefix: str) -> list[dict]:
    Path(save_dir).mkdir(parents=True, exist_ok=True)
    results = []
    for i, img in enumerate(images):
        kind = "generated" if isinstance(img, GeneratedImage) else "web"
        filename = f"{prefix}_{kind}_{i}.png"
        try:
            saved_path = await img.save(path=save_dir, filename=filename, verbose=VERBOSE)
        except Exception as e:
            saved_path = None
            print(f"[warn] Failed to save image {i}: {e}")
        results.append({"type": kind, "url": img.url, "title": img.title, "alt": img.alt, "filename": filename if saved_path else None, "path": saved_path})
    return results


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _client, _init_error

    set_log_level("DEBUG" if VERBOSE else "WARNING")

    psid = os.getenv("GEMINI_SECURE_1PSID")
    psidts = os.getenv("GEMINI_SECURE_1PSIDTS", "")

    if not psid:
        psid, psidts = _get_browser_cookies()

    if not psid:
        _init_error = "Missing __Secure-1PSID. Log into gemini.google.com in your browser or set GEMINI_SECURE_1PSID env var."
        print(f"[startup] ERROR: {_init_error}")
        yield
        return

    try:
        _client = GeminiClient(secure_1psid=psid, secure_1psidts=psidts or "")
        await _client.init(timeout=300, auto_close=False, auto_refresh=True, refresh_interval=600, verbose=VERBOSE)
        print(f"[startup] Gemini client ready. Account: {_client.account_status.name}")
        print(f"[startup] Server running  ->  http://localhost:{PORT}")
        print(f"[startup] API docs        ->  http://localhost:{PORT}/docs")
    except AuthError as e:
        _init_error = str(e)
        _client = None
        print(f"[startup] Auth failed: {e}")

    yield

    if _client:
        await _client.close()
        print("[shutdown] Gemini client closed.")


app = FastAPI(
    title="Gemini Image API",
    description="Local API server for Gemini image generation. Auto-fetches browser cookies on startup.",
    version="1.0.0",
    lifespan=lifespan,
)


class GenerateRequest(BaseModel):
    prompt: str
    save_dir: str = DEFAULT_SAVE_DIR
    model_config = {"json_schema_extra": {"example": {"prompt": "A manga-style image of a productive student", "save_dir": DEFAULT_SAVE_DIR}}}


class ChatGenerateRequest(BaseModel):
    prompt: str
    save_dir: str = DEFAULT_SAVE_DIR
    model_config = {"json_schema_extra": {"example": {"prompt": "Now make it darker and more dramatic", "save_dir": DEFAULT_SAVE_DIR}}}


@app.get("/status", summary="Server health and client state")
async def status() -> dict:
    """Check if the server is live and the Gemini session is ready."""
    if _client is None:
        return {"status": "degraded", "client_ready": False, "error": _init_error}
    return {
        "status": "ok",
        "client_ready": True,
        "account_status": _client.account_status.name,
        "account_description": _client.account_status.description,
        "models_available": len(_client._model_registry),
    }


@app.post("/generate", summary="Generate image(s) from a prompt (new chat)")
async def generate(req: GenerateRequest) -> dict:
    """
    Send a prompt to Gemini in image mode. Starts a new chat.
    Automatically downloads all generated images and returns local file paths.
    """
    client = _require_client()
    async with _generate_lock:
        try:
            output = await client.generate_content(prompt=req.prompt, image=True)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Generation failed: {e}")
    chat_id = output.metadata[0] if output.metadata else None
    saved = await _save_images(output.images, req.save_dir, _timestamp_prefix())
    return {"chat_id": chat_id, "text": output.text, "images": saved, "total_images": len(saved)}


@app.post("/generate/chat/{chat_id}", summary="Generate image(s) inside an existing chat")
async def generate_in_chat(chat_id: str, req: ChatGenerateRequest) -> dict:
    """
    Continue an existing Gemini conversation and generate images in that context.
    The chat_id comes from a previous /generate response or GET /chats.
    """
    client = _require_client()
    async with _generate_lock:
        try:
            latest = await client.fetch_latest_chat_response(chat_id)
            if latest:
                chat = client.start_chat(metadata=list(latest.metadata), cid=chat_id, rcid=latest.rcid)
            else:
                chat = client.start_chat(cid=chat_id)
            output = await chat.send_message(req.prompt, image=True)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Generation failed: {e}")
    saved = await _save_images(output.images, req.save_dir, _timestamp_prefix())
    return {"chat_id": chat_id, "text": output.text, "images": saved, "total_images": len(saved)}


@app.get("/chats", summary="List recent Gemini chats")
async def list_chats() -> dict:
    """Return all recent chats from the active Gemini session."""
    client = _require_client()
    chats = client.list_chats()
    if chats is None:
        raise HTTPException(status_code=503, detail="Chat list not available yet.")
    return {
        "total": len(chats),
        "chats": [{"cid": c.cid, "title": c.title, "is_pinned": c.is_pinned, "timestamp": c.timestamp} for c in chats],
    }


@app.get("/chats/{chat_id}", summary="Read full history of a specific chat")
async def read_chat(chat_id: str, limit: int = 20) -> dict:
    """
    Fetch conversation history for a chat ID, newest turn first.
    Includes image URLs for any model responses that had images.
    """
    client = _require_client()
    try:
        history = await client.read_chat(chat_id, limit=limit)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read chat: {e}")
    if history is None:
        raise HTTPException(status_code=404, detail=f"Chat '{chat_id}' not found or still generating.")
    turns = []
    for turn in history.turns:
        t: dict[str, Any] = {"role": turn.role, "text": turn.text}
        if turn.model_output and turn.model_output.images:
            t["images"] = _serialize_images(turn.model_output.images)
        turns.append(t)
    return {"cid": chat_id, "total_turns": len(turns), "turns": turns}


@app.get("/images", summary="List locally saved images")
async def list_images(directory: str = DEFAULT_SAVE_DIR) -> dict:
    """Scan the output directory and return all saved image files with paths and sizes."""
    dir_path = Path(directory)
    if not dir_path.exists():
        return {"directory": str(dir_path), "total": 0, "images": []}
    images = []
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif"):
        for f in sorted(dir_path.glob(ext), key=lambda p: p.stat().st_mtime, reverse=True):
            images.append({"filename": f.name, "path": str(f.resolve()), "size_bytes": f.stat().st_size, "url": f"/images/{f.name}"})
    return {"directory": str(dir_path.resolve()), "total": len(images), "images": images}


@app.get("/images/{filename}", summary="Serve a saved image file directly")
async def serve_image(filename: str, directory: str = DEFAULT_SAVE_DIR):
    """Serve a specific image file. Open the URL in a browser to view it."""
    file_path = Path(directory) / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"Image '{filename}' not found.")
    return FileResponse(str(file_path))


@app.get("/guide", summary="Interactive HTML documentation", include_in_schema=False)
async def guide():
    """Serve a beautiful HTML documentation page explaining every endpoint."""
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Gemini Image API — Docs</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');
  *{{box-sizing:border-box;margin:0;padding:0}}
  :root{{--bg:#0f0f13;--surface:#1a1a24;--surface2:#22222f;--border:#2e2e42;--accent:#7c6af7;--accent2:#a78bfa;--green:#34d399;--red:#f87171;--yellow:#fbbf24;--blue:#60a5fa;--text:#e2e2f0;--muted:#8b8ba8}}
  body{{background:var(--bg);color:var(--text);font-family:'Inter',sans-serif;line-height:1.6;min-height:100vh}}
  .hero{{background:linear-gradient(135deg,#1a1a2e 0%,#16213e 50%,#0f0f13 100%);border-bottom:1px solid var(--border);padding:56px 40px 48px}}
  .hero-inner{{max-width:900px;margin:0 auto}}
  .badge{{display:inline-block;background:rgba(124,106,247,.15);border:1px solid rgba(124,106,247,.3);color:var(--accent2);font-size:12px;font-weight:600;letter-spacing:.08em;padding:4px 12px;border-radius:20px;margin-bottom:20px;text-transform:uppercase}}
  h1{{font-size:42px;font-weight:700;background:linear-gradient(135deg,#fff 0%,var(--accent2) 100%);-webkit-background-clip:text;-webkit-text-fill-color:transparent;margin-bottom:12px}}
  .subtitle{{color:var(--muted);font-size:17px;margin-bottom:32px}}
  .hero-links{{display:flex;gap:12px;flex-wrap:wrap}}
  .btn{{display:inline-flex;align-items:center;gap:8px;padding:10px 20px;border-radius:8px;font-size:14px;font-weight:500;text-decoration:none;cursor:pointer;border:none;transition:all .2s}}
  .btn-primary{{background:var(--accent);color:#fff}}.btn-primary:hover{{background:var(--accent2)}}
  .btn-outline{{background:transparent;border:1px solid var(--border);color:var(--text)}}.btn-outline:hover{{border-color:var(--accent);color:var(--accent2)}}
  .container{{max-width:900px;margin:0 auto;padding:40px 40px 80px}}
  h2{{font-size:22px;font-weight:600;margin:48px 0 20px;color:#fff;display:flex;align-items:center;gap:10px}}
  h2::before{{content:'';display:block;width:4px;height:22px;background:var(--accent);border-radius:2px}}
  h3{{font-size:15px;font-weight:600;color:var(--accent2);margin-bottom:8px}}
  .card{{background:var(--surface);border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-bottom:16px}}
  .endpoint-header{{display:flex;align-items:center;gap:12px;padding:16px 20px;border-bottom:1px solid var(--border);background:var(--surface2)}}
  .method{{font-family:'JetBrains Mono',monospace;font-size:12px;font-weight:700;padding:4px 10px;border-radius:6px;letter-spacing:.05em}}
  .get{{background:rgba(96,165,250,.15);color:var(--blue)}}.post{{background:rgba(52,211,153,.15);color:var(--green)}}
  .path{{font-family:'JetBrains Mono',monospace;font-size:14px;color:#fff;font-weight:500}}
  .desc{{color:var(--muted);font-size:14px}}
  .endpoint-body{{padding:20px}}
  .param-table{{width:100%;border-collapse:collapse;font-size:13px;margin-bottom:16px}}
  .param-table th{{text-align:left;color:var(--muted);font-weight:500;padding:6px 12px;border-bottom:1px solid var(--border)}}
  .param-table td{{padding:8px 12px;border-bottom:1px solid rgba(46,46,66,.5);vertical-align:top}}
  .param-table td:first-child{{font-family:'JetBrains Mono',monospace;font-size:12px;color:var(--accent2)}}
  .tag{{display:inline-block;font-size:11px;padding:2px 8px;border-radius:4px;font-family:'JetBrains Mono',monospace}}
  .tag-string{{background:rgba(251,191,36,.1);color:var(--yellow)}}.tag-bool{{background:rgba(96,165,250,.1);color:var(--blue)}}.tag-int{{background:rgba(52,211,153,.1);color:var(--green)}}
  .required{{color:var(--red);font-size:11px;font-weight:600}}
  pre{{background:#0a0a12;border:1px solid var(--border);border-radius:8px;padding:16px;overflow-x:auto;font-family:'JetBrains Mono',monospace;font-size:13px;line-height:1.7;margin:8px 0}}
  .kw{{color:#c792ea}}.str{{color:var(--green)}}.num{{color:var(--yellow)}}.key{{color:var(--blue)}}.comment{{color:var(--muted)}}
  .label{{font-size:12px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.08em;margin:16px 0 6px}}
  .flow{{display:flex;flex-direction:column;gap:0}}
  .flow-step{{display:flex;gap:16px;padding:12px 0}}
  .flow-num{{width:28px;height:28px;border-radius:50%;background:rgba(124,106,247,.2);border:1px solid var(--accent);color:var(--accent2);font-size:12px;font-weight:700;display:flex;align-items:center;justify-content:center;flex-shrink:0;margin-top:2px}}
  .flow-text{{color:var(--text);font-size:14px}}
  .flow-text strong{{color:#fff}}
  .env-grid{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
  .env-card{{background:var(--surface2);border:1px solid var(--border);border-radius:8px;padding:16px}}
  .env-name{{font-family:'JetBrains Mono',monospace;font-size:13px;color:var(--accent2);margin-bottom:4px}}
  .env-desc{{font-size:13px;color:var(--muted)}}
  .env-default{{font-family:'JetBrains Mono',monospace;font-size:11px;color:var(--green);margin-top:4px}}
  .tip{{background:rgba(124,106,247,.07);border:1px solid rgba(124,106,247,.2);border-radius:8px;padding:14px 16px;font-size:13px;color:var(--muted);margin-top:12px}}
  .tip strong{{color:var(--accent2)}}
  @media(max-width:600px){{.hero{{padding:32px 20px}}.container{{padding:20px 20px 60px}}.env-grid{{grid-template-columns:1fr}}h1{{font-size:28px}}}}
</style>
</head>
<body>
<div class="hero">
  <div class="hero-inner">
    <div class="badge">🖼 Image Generation API</div>
    <h1>Gemini Image API</h1>
    <p class="subtitle">A local HTTP server that wraps Gemini's image generation features — auto-fetches browser cookies, generates &amp; downloads images, and manages chat sessions.</p>
    <div class="hero-links">
      <a class="btn btn-primary" href="/docs">⚡ Swagger UI (Interactive)</a>
      <a class="btn btn-outline" href="/redoc">📋 ReDoc</a>
      <a class="btn btn-outline" href="/status">🟢 Server Status</a>
    </div>
  </div>
</div>

<div class="container">

  <h2>How It Works</h2>
  <div class="card">
    <div class="endpoint-body">
      <div class="flow">
        <div class="flow-step"><div class="flow-num">1</div><div class="flow-text"><strong>Start the server</strong> — runs <code>python image_server.py</code>, auto-fetches <code>__Secure-1PSID</code> from your local browser (Brave/Chrome).</div></div>
        <div class="flow-step"><div class="flow-num">2</div><div class="flow-text"><strong>GeminiClient initializes once</strong> — hits <code>gemini.google.com/app</code>, scrapes access token, session ID, and build label. Stays alive for all requests.</div></div>
        <div class="flow-step"><div class="flow-num">3</div><div class="flow-text"><strong>Image request arrives</strong> — switches to the <code>/images</code> surface, sets the image mode via RPC, then sends <code>StreamGenerate</code> with image-specific flags.</div></div>
        <div class="flow-step"><div class="flow-num">4</div><div class="flow-text"><strong>Image is downloaded</strong> — fetches full-resolution via a secondary RPC, saves to disk with a timestamped filename, and returns the local path.</div></div>
        <div class="flow-step"><div class="flow-num">5</div><div class="flow-text"><strong>Chat ID is returned</strong> — every generation creates or continues a Gemini chat. Use the <code>chat_id</code> to keep generating in the same context.</div></div>
      </div>
    </div>
  </div>

  <h2>Start the Server</h2>
  <div class="card"><div class="endpoint-body">
    <div class="label">Command</div>
    <pre><span class="comment"># From the Gemini-API directory</span>
/Volumes/hard-drive/gemini-cli-test/.venv/bin/python image_server.py</pre>
    <div class="label">With options</div>
    <pre><span class="comment"># Custom port, verbose logging</span>
GEMINI_SERVER_PORT=9000 GEMINI_VERBOSE=true python image_server.py</pre>
    <div class="tip"><strong>Tip:</strong> As long as you are logged into <code>gemini.google.com</code> in Brave or Chrome, no manual cookie setup is needed.</div>
  </div></div>

  <h2>Endpoints</h2>

  <div class="card">
    <div class="endpoint-header">
      <span class="method get">GET</span>
      <span class="path">/status</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">Server health check. Returns whether the Gemini client is ready and your account status.</p>
      <div class="label">Example</div>
      <pre>curl http://localhost:{PORT}/status</pre>
      <div class="label">Response</div>
      <pre>{{
  <span class="key">"status"</span>: <span class="str">"ok"</span>,
  <span class="key">"client_ready"</span>: <span class="kw">true</span>,
  <span class="key">"account_status"</span>: <span class="str">"AVAILABLE"</span>,
  <span class="key">"account_description"</span>: <span class="str">"Account is authorized and has normal access."</span>,
  <span class="key">"models_available"</span>: <span class="num">3</span>
}}</pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method post">POST</span>
      <span class="path">/generate</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">Send a prompt to Gemini in image mode. Starts a new chat, generates image(s), downloads them, and returns local file paths.</p>
      <div class="label">Request Body</div>
      <table class="param-table">
        <tr><th>Field</th><th>Type</th><th>Required</th><th>Description</th></tr>
        <tr><td>prompt</td><td><span class="tag tag-string">string</span></td><td><span class="required">required</span></td><td>The image generation prompt</td></tr>
        <tr><td>save_dir</td><td><span class="tag tag-string">string</span></td><td>optional</td><td>Directory to save images. Defaults to <code>output/images/</code></td></tr>
      </table>
      <div class="label">Example</div>
      <pre>curl -X POST http://localhost:{PORT}/generate \\
  -H <span class="str">"Content-Type: application/json"</span> \\
  -d <span class="str">'{{"prompt": "A pencil sketch of a Ferrari"}}'</span></pre>
      <div class="label">Response</div>
      <pre>{{
  <span class="key">"chat_id"</span>: <span class="str">"c_d7067c36f9488215"</span>,
  <span class="key">"text"</span>: <span class="str">""</span>,
  <span class="key">"images"</span>: [
    {{
      <span class="key">"type"</span>: <span class="str">"generated"</span>,
      <span class="key">"url"</span>: <span class="str">"https://lh3.googleusercontent.com/..."</span>,
      <span class="key">"filename"</span>: <span class="str">"20260812_133816_generated_0.png"</span>,
      <span class="key">"path"</span>: <span class="str">"/Volumes/hard-drive/gemini-cli-test/output/images/20260812_133816_generated_0.png"</span>
    }}
  ],
  <span class="key">"total_images"</span>: <span class="num">1</span>
}}</pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method post">POST</span>
      <span class="path">/generate/chat/{{chat_id}}</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">Continue an <strong>existing Gemini chat</strong> and generate images in that context. Use the <code>chat_id</code> from a previous <code>/generate</code> response.</p>
      <div class="label">URL Parameter</div>
      <table class="param-table">
        <tr><th>Param</th><th>Type</th><th>Description</th></tr>
        <tr><td>chat_id</td><td><span class="tag tag-string">string</span></td><td>Gemini chat ID, e.g. <code>c_d7067c36f9488215</code></td></tr>
      </table>
      <div class="label">Example</div>
      <pre>curl -X POST http://localhost:{PORT}/generate/chat/c_d7067c36f9488215 \\
  -H <span class="str">"Content-Type: application/json"</span> \\
  -d <span class="str">'{{"prompt": "Now add colour to it"}}'</span></pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method get">GET</span>
      <span class="path">/chats</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">List all recent Gemini chats from the active session.</p>
      <div class="label">Example</div>
      <pre>curl http://localhost:{PORT}/chats</pre>
      <div class="label">Response</div>
      <pre>{{
  <span class="key">"total"</span>: <span class="num">3</span>,
  <span class="key">"chats"</span>: [
    {{ <span class="key">"cid"</span>: <span class="str">"c_abc123"</span>, <span class="key">"title"</span>: <span class="str">"Ferrari pencil sketch"</span>, <span class="key">"is_pinned"</span>: <span class="kw">false</span>, <span class="key">"timestamp"</span>: <span class="num">1754978400.0</span> }}
  ]
}}</pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method get">GET</span>
      <span class="path">/chats/{{chat_id}}</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">Read full conversation history of a chat — user and model turns, newest first. Model turns include image URLs if images were generated.</p>
      <div class="label">Query Params</div>
      <table class="param-table">
        <tr><th>Param</th><th>Type</th><th>Default</th><th>Description</th></tr>
        <tr><td>limit</td><td><span class="tag tag-int">int</span></td><td>20</td><td>Max turns to fetch</td></tr>
      </table>
      <div class="label">Example</div>
      <pre>curl http://localhost:{PORT}/chats/c_d7067c36f9488215?limit=10</pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method get">GET</span>
      <span class="path">/images</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">List all locally saved images in the output directory, newest first.</p>
      <div class="label">Query Params</div>
      <table class="param-table">
        <tr><th>Param</th><th>Type</th><th>Default</th><th>Description</th></tr>
        <tr><td>directory</td><td><span class="tag tag-string">string</span></td><td>output/images</td><td>Directory to scan</td></tr>
      </table>
      <div class="label">Example</div>
      <pre>curl http://localhost:{PORT}/images</pre>
      <div class="label">Response</div>
      <pre>{{
  <span class="key">"total"</span>: <span class="num">1</span>,
  <span class="key">"images"</span>: [
    {{
      <span class="key">"filename"</span>: <span class="str">"20260812_133816_generated_0.png"</span>,
      <span class="key">"path"</span>: <span class="str">"/Volumes/.../output/images/20260812_133816_generated_0.png"</span>,
      <span class="key">"size_bytes"</span>: <span class="num">11534336</span>,
      <span class="key">"url"</span>: <span class="str">"/images/20260812_133816_generated_0.png"</span>
    }}
  ]
}}</pre>
    </div>
  </div>

  <div class="card">
    <div class="endpoint-header">
      <span class="method get">GET</span>
      <span class="path">/images/{{filename}}</span>
    </div>
    <div class="endpoint-body">
      <p class="desc">Serve a saved image file directly. Open in browser or use as an <code>&lt;img src&gt;</code> URL.</p>
      <div class="label">Example</div>
      <pre>curl http://localhost:{PORT}/images/20260812_133816_generated_0.png --output photo.png
<span class="comment"># Or open directly in browser:</span>
open http://localhost:{PORT}/images/20260812_133816_generated_0.png</pre>
    </div>
  </div>

  <h2>Environment Variables</h2>
  <div class="env-grid">
    <div class="env-card"><div class="env-name">GEMINI_SERVER_PORT</div><div class="env-desc">Port the server listens on</div><div class="env-default">default: 8000</div></div>
    <div class="env-card"><div class="env-name">GEMINI_SERVER_HOST</div><div class="env-desc">Host/IP to bind to</div><div class="env-default">default: 0.0.0.0</div></div>
    <div class="env-card"><div class="env-name">GEMINI_VERBOSE</div><div class="env-desc">Enable debug logging (<code>true</code>/<code>false</code>)</div><div class="env-default">default: false</div></div>
    <div class="env-card"><div class="env-name">GEMINI_SECURE_1PSID</div><div class="env-desc">Manual cookie override (skips browser auto-fetch)</div><div class="env-default">optional</div></div>
  </div>

</div>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/help", include_in_schema=False)
async def help_redirect():
    """Redirect /help → /guide."""
    return RedirectResponse(url="/guide")


if __name__ == "__main__":
    uvicorn.run("image_server:app", host=HOST, port=PORT, reload=False, log_level="warning")
