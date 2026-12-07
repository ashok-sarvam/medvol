"""MedVol: medical document analysis on Sarvam and on Claude, with a side-by-side cost comparison.

Pages:
  /scan.html     Sarvam pipeline: Sarvam Vision (sarvam-vision-v1) reads the document, sarvam-105b analyses it.
  /claude.html   Claude pipeline: one Claude call reads the image/PDF and analyses it (OCR + reasoning together).
  /compare.html  Runs both on the same upload and shows tokens, time and cost side by side.
  /chat.html     Medical chat assistant on sarvam-105b.

API keys stay on this server; the browser only talks to /api/*.

Run:
    pip install -r requirements.txt
    export SARVAM_API_KEY=...
    export ANTHROPIC_API_KEY=...      # or: ant auth login
    python server.py                  # http://localhost:8001
"""

from __future__ import annotations

import base64
import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Iterator, List, Literal, Optional

import anthropic
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sarvamai import SarvamAI

import prompts

SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "")
LLM_MODEL = os.environ.get("SARVAM_LLM_MODEL", "sarvam-105b")
REASONING_EFFORT = os.environ.get("SARVAM_REASONING_EFFORT", "medium")  # low | medium | high
MAX_TOKENS = int(os.environ.get("SARVAM_MAX_TOKENS", "8192"))
VISION_TIMEOUT_S = int(os.environ.get("SARVAM_VISION_TIMEOUT", "180"))

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.environ.get("CLAUDE_EFFORT", "medium")  # low | medium | high | xhigh | max
CLAUDE_MAX_TOKENS = int(os.environ.get("CLAUDE_MAX_TOKENS", "32000"))

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_TYPES = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/tiff": ".tiff",
}
CLAUDE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"

_sarvam: Optional[SarvamAI] = None
_claude: Optional[anthropic.Anthropic] = None


def sarvam() -> SarvamAI:
    global _sarvam
    if not SARVAM_API_KEY:
        raise HTTPException(500, "SARVAM_API_KEY is not set on the server.")
    if _sarvam is None:
        _sarvam = SarvamAI(api_subscription_key=SARVAM_API_KEY, timeout=120)
    return _sarvam


def claude() -> anthropic.Anthropic:
    # Resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
    global _claude
    if _claude is None:
        _claude = anthropic.Anthropic()
    return _claude


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def streaming(events: Iterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# ------------------------------------------------------------------ Sarvam building blocks
def stream_sarvam_llm(messages: list, temperature: float, usage_out: Optional[dict] = None) -> Iterator[dict]:
    """Stream sarvam-105b's answer as {"type": "text"|"thinking"|"notice"} events; fill usage_out at the end."""
    chunks = sarvam().chat.completions_v2(
        model=LLM_MODEL,
        messages=messages,
        stream=True,
        stream_options={"include_usage": True},
        temperature=temperature,
        max_tokens=MAX_TOKENS,
        reasoning_effort=REASONING_EFFORT,
    )
    thinking_sent = False
    for chunk in chunks:
        if chunk.usage is not None and usage_out is not None:
            details = chunk.usage.completion_tokens_details
            usage_out.update(
                input_tokens=chunk.usage.prompt_tokens,
                output_tokens=chunk.usage.completion_tokens,
                reasoning_tokens=(details.reasoning_tokens if details else None),
            )
        for choice in chunk.choices or []:  # the final usage chunk has no choices
            delta = choice.delta
            if delta is None:
                continue
            if delta.reasoning_content and not thinking_sent:
                thinking_sent = True  # tell the UI the model is reasoning; the trace itself is not shown
                yield {"type": "thinking"}
            if delta.content:
                yield {"type": "text", "delta": delta.content}
            if choice.finish_reason == "length":
                yield {"type": "notice", "message": "The answer was cut off at the token limit."}


def run_sarvam_vision(filename: str, data: bytes, content_type: str, language: str) -> tuple[str, Optional[int]]:
    """OCR the document with Sarvam Vision (Document Intelligence parse). Returns (text, pages billed)."""
    api = sarvam().doc_ai
    job = api.parse(file=[(filename, data, content_type)], language=language, output_format="md")
    deadline = time.monotonic() + VISION_TIMEOUT_S
    status = job.status
    status_resp = None
    while status not in ("completed", "partially_completed", "failed", "rejected"):
        if time.monotonic() > deadline:
            raise RuntimeError(f"Sarvam Vision did not finish within {VISION_TIMEOUT_S}s (job {job.job_id}).")
        time.sleep(1.5)
        status_resp = api.get_status(job.job_id)
        status = status_resp.status
    if status in ("failed", "rejected"):
        raise RuntimeError(f"Sarvam Vision could not read the document (job {job.job_id} {status}).")

    results = api.get_results(job.job_id)
    pages_text = []
    page_count = 0
    for doc in getattr(results, "documents", None) or []:
        for page in doc.pages or []:
            page_count += 1
            blocks = sorted(page.blocks or [], key=lambda b: (b.reading_order is None, b.reading_order or 0))
            text = "\n".join(b.text.strip() for b in blocks if b.text and b.text.strip())
            if text:
                pages_text.append(f"--- Page {page.page_num or page_count} ---\n{text}")
    usage = getattr(results, "usage", None) or (status_resp.usage if status_resp else None)
    pages = (getattr(usage, "pages_processed", None) or getattr(usage, "pages_total", None)) if usage else None
    return "\n\n".join(pages_text), pages or page_count or None


# ------------------------------------------------------------------ the two pipelines
class Upload(BaseModel):
    filename: str
    data: bytes
    content_type: str
    doc_type: str
    language: str
    reply_language: str
    notes: str


def sarvam_pipeline(up: Upload) -> Iterator[dict]:
    """Sarvam Vision OCR, then sarvam-105b analysis. Ends with a `usage` event."""
    t0 = time.monotonic()
    yield {"type": "stage", "stage": "vision"}
    text, pages = run_sarvam_vision(up.filename, up.data, up.content_type, up.language)
    vision_s = time.monotonic() - t0
    if not text.strip():
        raise RuntimeError("Sarvam Vision found no readable text. Try a sharper, well-lit photo.")
    yield {"type": "ocr", "text": text}

    yield {"type": "stage", "stage": "analysis"}
    messages = [
        {"role": "system", "content": prompts.SCAN_PROMPTS[up.doc_type]},
        {"role": "user", "content": prompts.scan_user_message(text, up.reply_language, up.notes)},
    ]
    usage: dict = {}
    yield from stream_sarvam_llm(messages, temperature=0.2, usage_out=usage)
    yield {
        "type": "usage",
        "provider": "sarvam",
        "models": f"sarvam-vision-v1 + {LLM_MODEL}",
        "pages": pages,
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": usage.get("reasoning_tokens"),
        "vision_seconds": round(vision_s, 2),
        "total_seconds": round(time.monotonic() - t0, 2),
    }


def claude_pipeline(up: Upload) -> Iterator[dict]:
    """One Claude call that reads the document and writes the analysis. Ends with a `usage` event."""
    if up.content_type == "application/pdf":
        doc_block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                     "data": base64.standard_b64encode(up.data).decode()}}
    elif up.content_type in CLAUDE_IMAGE_TYPES or up.content_type == "image/jpg":
        media = "image/jpeg" if up.content_type == "image/jpg" else up.content_type
        doc_block = {"type": "image", "source": {"type": "base64", "media_type": media,
                                                  "data": base64.standard_b64encode(up.data).decode()}}
    else:
        raise RuntimeError("Claude reads PDF, PNG, JPEG, GIF and WebP. Convert TIFF to PNG or PDF first.")

    t0 = time.monotonic()
    yield {"type": "stage", "stage": "analysis"}
    thinking_sent = False
    # Opus 5.5 always runs adaptive thinking; effort sets its depth. `fallbacks="default"` lets the API
    # re-run a request on another model if Claude's safety classifiers decline it.
    with claude().beta.messages.stream(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": CLAUDE_EFFORT},
        system=prompts.IMAGE_PROMPTS[up.doc_type],
        messages=[{"role": "user", "content": [
            doc_block,
            {"type": "text", "text": prompts.image_user_text(up.reply_language, up.notes)},
        ]}],
    ) as stream:
        for event in stream:
            if event.type == "content_block_start" and event.content_block.type == "thinking" and not thinking_sent:
                thinking_sent = True
                yield {"type": "thinking"}
            elif event.type == "text":
                yield {"type": "text", "delta": event.text}
        final = stream.get_final_message()

    if final.stop_reason == "refusal":
        yield {"type": "error", "message": "Claude declined to analyse this document."}
    elif final.stop_reason == "max_tokens":
        yield {"type": "notice", "message": "The answer was cut off at the token limit."}
    u = final.usage
    details = u.output_tokens_details
    yield {
        "type": "usage",
        "provider": "claude",
        "models": final.model,  # the model that served it (differs from CLAUDE_MODEL if a fallback ran)
        "pages": None,
        "input_tokens": (u.input_tokens or 0) + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0),
        "output_tokens": u.output_tokens,
        "reasoning_tokens": details.thinking_tokens if details else None,
        "vision_seconds": None,
        "total_seconds": round(time.monotonic() - t0, 2),
    }


PIPELINES = {"sarvam": sarvam_pipeline, "claude": claude_pipeline}


def run_safely(pipeline, up: Upload) -> Iterator[dict]:
    try:
        yield from pipeline(up)
    except anthropic.AuthenticationError:
        yield {"type": "error", "message": "Claude authentication failed: set ANTHROPIC_API_KEY or run `ant auth login`."}
    except anthropic.RateLimitError:
        yield {"type": "error", "message": "Claude rate limit reached; try again shortly."}
    except anthropic.APIStatusError as exc:
        yield {"type": "error", "message": f"Claude API error ({exc.status_code}): {exc.message}"}
    except anthropic.APIConnectionError:
        yield {"type": "error", "message": "Could not connect to the Claude API."}
    except HTTPException as exc:
        yield {"type": "error", "message": str(exc.detail)}
    except TypeError as exc:
        if "authentication" in str(exc):  # the SDK found no Claude credentials
            yield {"type": "error", "message": "No Claude credentials on the server: set ANTHROPIC_API_KEY or run `ant auth login`, then restart."}
        else:
            yield {"type": "error", "message": str(exc)}
    except Exception as exc:
        yield {"type": "error", "message": str(exc)}


# ------------------------------------------------------------------ app & pages
app = FastAPI(title="MedVol")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/compare.html")


@app.get("/chat.html")
def chat_page() -> FileResponse:
    return FileResponse(STATIC / "chat.html", media_type="text/html")


@app.get("/scan.html")
@app.get("/claude.html")
@app.get("/compare.html")
def scan_pages() -> FileResponse:
    # One page, three modes; static/scan.html picks its mode from the URL.
    return FileResponse(STATIC / "scan.html", media_type="text/html")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "sarvam_model": LLM_MODEL, "claude_model": CLAUDE_MODEL, "sarvam_key_set": bool(SARVAM_API_KEY)}


@app.get("/api/pricing")
def pricing() -> JSONResponse:
    return JSONResponse(json.loads((HERE / "pricing.json").read_text()))


# ------------------------------------------------------------------ chat (sarvam-105b)
class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=20000)


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(min_length=1, max_length=60)


@app.post("/api/chat")
def chat(req: ChatRequest) -> StreamingResponse:
    """The browser keeps the history and sends it each turn, so the model keeps context."""
    if req.messages[-1].role != "user":
        raise HTTPException(400, "The last message must be from the user.")
    sarvam()  # fail fast with a clear error if the key is missing
    messages = [{"role": "system", "content": prompts.CHAT_SYSTEM}]
    messages += [m.model_dump() for m in req.messages]

    def events() -> Iterator[str]:
        try:
            for ev in stream_sarvam_llm(messages, temperature=0.4):
                yield sse(ev)
        except Exception as exc:
            yield sse({"type": "error", "message": f"Sarvam LLM request failed: {exc}"})
        yield sse({"type": "done"})

    return streaming(events())


# ------------------------------------------------------------------ scan / compare
async def read_upload(file: UploadFile, doc_type: str, language: str, reply_language: str, notes: str) -> Upload:
    if doc_type not in prompts.SCAN_PROMPTS:
        raise HTTPException(400, f"doc_type must be one of {sorted(prompts.SCAN_PROMPTS)}")
    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(415, "Upload a PDF, PNG, JPEG or TIFF file.")
    data = await file.read()
    if not data:
        raise HTTPException(400, "The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "The file is larger than 20 MB.")
    return Upload(
        filename=Path(file.filename or "document").stem[:80] + ALLOWED_TYPES[content_type],
        data=data, content_type=content_type, doc_type=doc_type,
        language=language, reply_language=reply_language, notes=notes,
    )


@app.post("/api/scan/{provider}")
async def scan(
    provider: Literal["sarvam", "claude", "compare"],
    file: UploadFile = File(...),
    doc_type: str = Form("bill"),
    language: str = Form("en-IN"),
    reply_language: str = Form("English"),
    notes: str = Form("", max_length=2000),
) -> StreamingResponse:
    """Stream one pipeline's events, or both pipelines' events tagged with `side` for /compare."""
    up = await read_upload(file, doc_type, language, reply_language, notes)

    if provider != "compare":
        def single() -> Iterator[str]:
            for ev in run_safely(PIPELINES[provider], up):
                yield sse({**ev, "side": provider})
            yield sse({"type": "done"})
        return streaming(single())

    def both() -> Iterator[str]:
        # Run the two pipelines at the same time and interleave their events as they arrive.
        q: "queue.Queue[Optional[dict]]" = queue.Queue()

        def worker(side: str) -> None:
            for ev in run_safely(PIPELINES[side], up):
                q.put({**ev, "side": side})
            q.put(None)

        for side in PIPELINES:
            threading.Thread(target=worker, args=(side,), daemon=True).start()
        remaining = len(PIPELINES)
        while remaining:
            ev = q.get()
            if ev is None:
                remaining -= 1
            else:
                yield sse(ev)
        yield sse({"type": "done"})

    return streaming(both())


@app.post("/api/scan")
async def scan_legacy(
    file: UploadFile = File(...),
    doc_type: str = Form("bill"),
    language: str = Form("en-IN"),
    reply_language: str = Form("English"),
    notes: str = Form("", max_length=2000),
) -> StreamingResponse:
    return await scan("sarvam", file, doc_type, language, reply_language, notes)


if __name__ == "__main__":
    if not SARVAM_API_KEY:
        print("warning: SARVAM_API_KEY is not set; Sarvam requests will fail until it is.")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8001")))
