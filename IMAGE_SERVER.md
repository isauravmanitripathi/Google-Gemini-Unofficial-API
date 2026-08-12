# Gemini Image API Server

A local HTTP API server that wraps all of Gemini image generation features. Start it once — then generate images, browse chats, download files and get local paths via simple HTTP requests.

---

## How It Works

```
1. python image_server.py
      |
      v
2. Auto-fetches __Secure-1PSID from Brave / Chrome browser
      |
      v
3. GeminiClient initializes once
   -> hits gemini.google.com/app
   -> scrapes access token, session ID, build label
   -> stays alive for all requests (auto-refreshes every 10 min)
      |
      v
4. POST /generate  <- your request arrives
      |
      +- switches to /images surface (re-scrapes tokens)
      +- sets image mode via RPC ("56fdd199312815e2")
      +- sends StreamGenerate with image flags
      +- fetches full-resolution via secondary RPC
      +- saves to disk -> returns local path
```

---

## Quick Start

```bash
/Volumes/hard-drive/gemini-cli-test/.venv/bin/python   /Volumes/hard-drive/gemini-cli-test/Gemini-API/image_server.py
```

On startup:
```
[startup] Auto-loaded cookies from brave.
[startup] Gemini client ready. Account: AVAILABLE
[startup] Server running  ->  http://localhost:8000
[startup] API docs        ->  http://localhost:8000/docs
```

Stop: Ctrl+C

---

## Documentation URLs

| URL | What it is |
|---|---|
| http://localhost:8000/guide | Beautiful HTML docs page |
| http://localhost:8000/docs  | Swagger UI - interactive, try endpoints live |
| http://localhost:8000/redoc | ReDoc - clean reference docs |
| http://localhost:8000/help  | Redirects to /guide |

---

## Endpoints

### GET /status
Server health check.
```bash
curl http://localhost:8000/status
```
```json
{
  "status": "ok",
  "client_ready": true,
  "account_status": "AVAILABLE",
  "models_available": 3
}
```

---

### POST /generate
Generate image(s) from a prompt. Starts a new chat. Downloads and saves all images, returns local paths.

```bash
curl -X POST http://localhost:8000/generate   -H "Content-Type: application/json"   -d '{"prompt": "A pencil sketch of a Ferrari"}'
```

| Field | Type | Required | Description |
|---|---|---|---|
| prompt | string | yes | The image generation prompt |
| save_dir | string | no | Save directory. Default: output/images/ |

```json
{
  "chat_id": "c_d7067c36f9488215",
  "text": "",
  "images": [{
    "type": "generated",
    "url": "https://lh3.googleusercontent.com/...",
    "filename": "20260812_133816_generated_0.png",
    "path": "/Volumes/hard-drive/gemini-cli-test/output/images/20260812_133816_generated_0.png"
  }],
  "total_images": 1
}
```

Save the chat_id to continue the conversation!

---

### POST /generate/chat/{chat_id}
Continue an existing chat and generate images in that context.

```bash
curl -X POST http://localhost:8000/generate/chat/c_d7067c36f9488215   -H "Content-Type: application/json"   -d '{"prompt": "Now add colour to it, make it red"}'
```

---

### GET /chats
List all recent Gemini chats.
```bash
curl http://localhost:8000/chats
```
```json
{
  "total": 5,
  "chats": [
    {"cid": "c_d7067c36f9488215", "title": "Ferrari pencil sketch", "is_pinned": false}
  ]
}
```

---

### GET /chats/{chat_id}
Read full conversation history, newest turn first.
```bash
curl http://localhost:8000/chats/c_d7067c36f9488215?limit=10
```

---

### GET /images
List all locally saved images.
```bash
curl http://localhost:8000/images
```
```json
{
  "total": 1,
  "images": [{
    "filename": "20260812_133816_generated_0.png",
    "path": "/Volumes/hard-drive/gemini-cli-test/output/images/20260812_133816_generated_0.png",
    "size_bytes": 11534336,
    "url": "/images/20260812_133816_generated_0.png"
  }]
}
```

---

### GET /images/{filename}
Serve a saved image file directly.
```bash
# Download
curl http://localhost:8000/images/20260812_133816_generated_0.png -o photo.png

# Open in browser (macOS)
open http://localhost:8000/images/20260812_133816_generated_0.png
```

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| GEMINI_SERVER_PORT | 8000 | Port to listen on |
| GEMINI_SERVER_HOST | 0.0.0.0 | Host to bind to |
| GEMINI_VERBOSE | false | Enable debug logging |
| GEMINI_SECURE_1PSID | (auto) | Manual cookie override |

```bash
GEMINI_SERVER_PORT=9000 GEMINI_VERBOSE=true python image_server.py
```

---

## Image Filenames

```
20260812_133816_generated_0.png
|         |       |         +-- index (if multiple images)
|         |       +-- type: generated or web
|         +-- time: HHMMSS
+-- date: YYYYMMDD
```

Images are always saved at **full resolution** via a secondary Gemini RPC.

---

## Files

| File | Description |
|---|---|
| image_server.py | The server - run this |
| IMAGE_SERVER.md | This documentation |
| cli.py | The original terminal CLI |
| output/images/ | Default image save directory |
