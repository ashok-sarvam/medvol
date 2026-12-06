"""Medical agent web app backed by a Sarvam managed agent.

Serves medical-agent.html at http://localhost:8000/medical-agent.html and proxies chat turns to the
managed agent with the sarvam-agents-client SDK. The API key stays on this server; the browser only
talks to /api/*.

Run:
    pip install -r requirements.txt
    export SARVAM_AGENTS_API_KEY=sk_...
    python server.py
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Iterator, Optional

import sarvam_agents as sa
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sarvam_agents.exceptions import ApiException
from sarvam_agents.streaming import stream_response

BASE_URL = os.environ.get("SARVAM_AGENTS_BASE_URL", "https://chat.sarvamclaw.sarvam.ai")
API_KEY = os.environ.get("SARVAM_AGENTS_API_KEY", "")
AGENT_ID = os.environ.get("SARVAM_AGENT_ID", "01M90CPCWZFD7NPJ9GKV5QT1AP")
HERE = Path(__file__).resolve().parent

_client: Optional[sa.ApiClient] = None
_client_lock = threading.Lock()


def client() -> sa.ApiClient:
    global _client
    if not API_KEY:
        raise HTTPException(500, "SARVAM_AGENTS_API_KEY is not set on the server.")
    with _client_lock:
        if _client is None:
            config = sa.Configuration(host=BASE_URL, access_token=API_KEY)
            _client = sa.ApiClient(config, header_name="X-Panja-Origin", header_value="managed_agents")
        return _client


def api_error(exc: ApiException) -> HTTPException:
    return HTTPException(exc.status or 502, f"Agent service error: {exc.reason or exc}")


app = FastAPI(title="Medical Agent")


@app.get("/")
def index() -> RedirectResponse:
    return RedirectResponse("/medical-agent.html")


@app.get("/medical-agent.html")
def page() -> FileResponse:
    return FileResponse(HERE / "medical-agent.html", media_type="text/html")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "agent_id": AGENT_ID, "api_key_set": bool(API_KEY)}


class NewConversation(BaseModel):
    title: str = Field(default="medical-agent", max_length=200)


@app.post("/api/conversations")
def create_conversation(body: NewConversation) -> dict:
    """One conversation per chat session; every turn continues it so the agent keeps context."""
    try:
        conv = sa.ConversationsApi(client()).create_conversation(
            sa.CreateConversationBody(agent_id=AGENT_ID, title=body.title)
        )
    except ApiException as exc:
        raise api_error(exc)
    return {"id": conv.id}


class ChatTurn(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20000)


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


@app.post("/api/chat")
def chat(turn: ChatTurn) -> StreamingResponse:
    """Send one user message and relay the agent's reply to the browser as server-sent events."""
    api = client()
    body = sa.ResponseInput(
        id=turn.conversation_id,
        agent_id=AGENT_ID,
        message=sa.InputMessage(
            id=str(uuid.uuid4()),
            role="user",
            parts=[sa.MessagePart(type="text", text=turn.text.strip())],
        ),
    )

    def events() -> Iterator[str]:
        # A sync generator: Starlette runs it in a worker thread, so the blocking SDK stream is fine here.
        try:
            with stream_response(api, body) as stream:
                for event in stream:
                    kind = event.get("type")
                    if kind == "text-delta":
                        yield _sse({"type": "text", "delta": event.get("delta", "")})
                    elif kind == "data-file-shared":
                        data = event.get("data") or {}
                        yield _sse({
                            "type": "file",
                            "filename": data.get("filename") or data.get("originalName") or "file",
                            "artifact_id": data.get("artifactId") or data.get("artifact_id") or data.get("id"),
                        })
                    elif kind == "error":
                        yield _sse({"type": "error", "message": event.get("errorText") or "Agent error"})
                    elif kind == "finish":
                        break
        except ApiException as exc:
            yield _sse({"type": "error", "message": f"Agent service error ({exc.status}): {exc.reason}"})
        except Exception as exc:  # network drop etc.; surface it instead of a silent cut-off
            yield _sse({"type": "error", "message": f"Connection to agent failed: {exc}"})
        yield _sse({"type": "done"})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/conversations/{conversation_id}/files/{artifact_id}")
def download_file(conversation_id: str, artifact_id: str) -> RedirectResponse:
    """Redirect to a short-lived download URL for a file the agent shared."""
    try:
        res = sa.ArtifactsApi(client()).download_url(conversation_id, artifact_id, expires=600)
    except ApiException as exc:
        raise api_error(exc)
    return RedirectResponse(res.url)


if __name__ == "__main__":
    if not API_KEY:
        print("warning: SARVAM_AGENTS_API_KEY is not set; chat requests will fail until it is.")
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
