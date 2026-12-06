"""MedVol on the Sarvam API directly (no managed agents).

Two pages:
  /chat.html  Medical chat assistant, answered by the sarvam-105b LLM.
  /scan.html  Upload a medical bill, report or prescription. Sarvam Vision (Document Intelligence,
              sarvam-vision-v1) reads it, then sarvam-105b writes the analysis.

The API key stays on this server; the browser only talks to /api/*.

Run:
    pip install -r requirements.txt
    export SARVAM_API_KEY=...
    python server.py          # http://localhost:8001
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Iterator, List, Literal, Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sarvamai import SarvamAI

import prompts

API_KEY = os.environ.get("SARVAM_API_KEY", "")
LLM_MODEL = os.environ.get("SARVAM_LLM_MODEL", "sarvam-105b")
REASONING_EFFORT = os.environ.get("SARVAM_REASONING_EFFORT", "medium")  # low | medium | high
MAX_TOKENS = int(os.environ.get("SARVAM_MAX_TOKENS", "8192"))
VISION_TIMEOUT_S = int(os.environ.get("SARVAM_VISION_TIMEOUT", "180"))
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_TYPES = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/tiff": ".tiff",
}
HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"

_client: Optional[SarvamAI] = None


def client() -> SarvamAI:
    global _client
    if not API_KEY:
        raise HTTPException(500, "SARVAM_API_KEY is not set on the server.")
    if _client is None:
        _client = SarvamAI(api_subscription_key=API_KEY, timeout=120)
    return _client


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def stream_llm(messages: list, temperature: float = 0.3) -> Iterator[dict]:
    """Stream sarvam-105b's answer as {"type": "text"|"thinking", ...} events."""
    chunks = client().chat.completions_v2(
        model=LLM_MODEL,
        messages=messages,
        stream=True,
        temperature=temperature,
        max_tokens=MAX_TOKENS,
        reasoning_effort=REASONING_EFFORT,
    )
    thinking_sent = False
    for chunk in chunks:
        for choice in chunk.choices or []:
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


def streaming(events: Iterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


app = FastAPI(title="MedVol (Sarvam API)")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/scan.html")


@app.get("/chat.html")
def chat_page() -> FileResponse:
    return FileResponse(STATIC / "chat.html", media_type="text/html")


@app.get("/scan.html")
def scan_page() -> FileResponse:
    return FileResponse(STATIC / "scan.html", media_type="text/html")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "llm_model": LLM_MODEL, "api_key_set": bool(API_KEY)}


# ---------------------------------------------------------------- page 1: chat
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
    client()  # fail fast with a clear error if the key is missing
    messages = [{"role": "system", "content": prompts.CHAT_SYSTEM}]
    messages += [m.model_dump() for m in req.messages]

    def events() -> Iterator[str]:
        try:
            for ev in stream_llm(messages, temperature=0.4):
                yield sse(ev)
        except Exception as exc:
            yield sse({"type": "error", "message": f"Sarvam LLM request failed: {exc}"})
        yield sse({"type": "done"})

    return streaming(events())


# ---------------------------------------------------------------- page 2: scan
def run_vision(filename: str, data: bytes, content_type: str, language: str) -> str:
    """OCR the document with Sarvam Vision (Document Intelligence parse) and return its text as Markdown."""
    api = client().doc_ai
    job = api.parse(file=[(filename, data, content_type)], language=language, output_format="md")
    deadline = time.monotonic() + VISION_TIMEOUT_S
    status = job.status
    while status not in ("completed", "partially_completed", "failed", "rejected"):
        if time.monotonic() > deadline:
            raise RuntimeError(f"Sarvam Vision did not finish within {VISION_TIMEOUT_S}s (job {job.job_id}).")
        time.sleep(1.5)
        status = api.get_status(job.job_id).status
    if status in ("failed", "rejected"):
        raise RuntimeError(f"Sarvam Vision could not read the document (job {job.job_id} {status}).")

    results = api.get_results(job.job_id)
    pages_text = []
    for doc in getattr(results, "documents", None) or []:
        for page in doc.pages or []:
            blocks = sorted(page.blocks or [], key=lambda b: (b.reading_order is None, b.reading_order or 0))
            text = "\n".join(b.text.strip() for b in blocks if b.text and b.text.strip())
            if text:
                pages_text.append(f"--- Page {page.page_num or len(pages_text) + 1} ---\n{text}")
    return "\n\n".join(pages_text)


@app.post("/api/scan")
async def scan(
    file: UploadFile = File(...),
    doc_type: str = Form("bill"),
    language: str = Form("en-IN"),
    reply_language: str = Form("English"),
    notes: str = Form("", max_length=2000),
) -> StreamingResponse:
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
    client()
    filename = Path(file.filename or "document").stem[:80] + ALLOWED_TYPES[content_type]

    def events() -> Iterator[str]:
        try:
            yield sse({"type": "stage", "stage": "vision"})
            text = run_vision(filename, data, content_type, language)
            if not text.strip():
                yield sse({"type": "error", "message": "Sarvam Vision found no readable text. Try a sharper, well-lit photo."})
                return
            yield sse({"type": "ocr", "text": text})

            yield sse({"type": "stage", "stage": "analysis"})
            messages = [
                {"role": "system", "content": prompts.SCAN_PROMPTS[doc_type]},
                {"role": "user", "content": prompts.scan_user_message(text, reply_language, notes)},
            ]
            for ev in stream_llm(messages, temperature=0.2):
                yield sse(ev)
        except Exception as exc:
            yield sse({"type": "error", "message": str(exc)})
        finally:
            yield sse({"type": "done"})

    return streaming(events())


if __name__ == "__main__":
    if not API_KEY:
        print("warning: SARVAM_API_KEY is not set; requests will fail until it is.")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8001")))
