"""MedVol MCP server: the medical document analyser and medical chat as MCP tools.

Tools
  analyze_medical_document  Analyse a bill, lab report or prescription with Sarvam (Vision OCR + sarvam-105b),
                            Claude (one call that reads and reasons), or both, and report tokens, time and cost.
  medical_chat              Ask the MedVol medical assistant (sarvam-105b) a question.
  get_pricing               The prices used for the cost figures.

It reuses the pipelines in server.py, so the web app and the MCP tools give the same answers.

Run
  python mcp_server.py                 # stdio, for Claude Desktop / Claude Code / any MCP client
  python mcp_server.py --http          # streamable HTTP on http://127.0.0.1:8002/mcp

Environment
  SARVAM_API_KEY, ANTHROPIC_API_KEY (or `ant auth login`), and the optional settings in README.md.
  MEDVOL_DOCS_DIR  The only folder file_path may read from (default: the folder the server starts in).
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
from pathlib import Path
from typing import Any, Literal, Optional

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

import prompts
import server as medvol

DOCS_DIR = Path(os.environ.get("MEDVOL_DOCS_DIR", os.getcwd())).resolve()
EXT_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".tif": "image/tiff", ".tiff": "image/tiff"}

mcp = MCPServer(
    name="medvol",
    title="MedVol medical document analyser",
    instructions=(
        "MedVol reads Indian medical bills, lab reports and prescriptions and explains them. "
        "Use analyze_medical_document for a document (engine 'sarvam', 'claude' or 'compare'); "
        "use medical_chat for general health questions. Answers are general information, not a diagnosis."
    ),
)


# ---------------------------------------------------------------- helpers
def load_document(file_path: Optional[str], file_base64: Optional[str], mime_type: Optional[str]) -> tuple[str, bytes, str]:
    """Return (filename, bytes, content_type) from a path inside DOCS_DIR or from base64."""
    if bool(file_path) == bool(file_base64):
        raise ToolError("Give exactly one of file_path or file_base64.")
    if file_path:
        path = Path(file_path)
        path = (path if path.is_absolute() else DOCS_DIR / path).resolve()
        if not path.is_relative_to(DOCS_DIR):
            raise ToolError(f"file_path must be inside {DOCS_DIR} (set MEDVOL_DOCS_DIR to change it).")
        if not path.is_file():
            raise ToolError(f"No such file: {path}")
        content_type = mime_type or EXT_TYPES.get(path.suffix.lower())
        name = path.name
        if path.stat().st_size > medvol.MAX_UPLOAD_BYTES:
            raise ToolError("The file is larger than 20 MB.")
        data = path.read_bytes()
    else:
        try:
            data = base64.b64decode(file_base64, validate=True)
        except ValueError:
            raise ToolError("file_base64 is not valid base64.")
        content_type = mime_type
        name = "document" + (mimetypes.guess_extension(mime_type or "") or "")
    if content_type == "image/jpg":
        content_type = "image/jpeg"
    if content_type not in medvol.ALLOWED_TYPES:
        raise ToolError("Use a PDF, PNG, JPEG or TIFF document (give mime_type for base64 input).")
    if not data:
        raise ToolError("The document is empty.")
    if len(data) > medvol.MAX_UPLOAD_BYTES:
        raise ToolError("The file is larger than 20 MB.")
    return name, data, content_type


def collect(side: str, up: medvol.Upload) -> dict[str, Any]:
    """Run one pipeline to the end and gather its events into one result."""
    result: dict[str, Any] = {"analysis": "", "errors": [], "notices": [], "usage": None}
    for ev in medvol.run_safely(medvol.PIPELINES[side], up):
        kind = ev["type"]
        if kind == "text":
            result["analysis"] += ev["delta"]
        elif kind == "ocr":
            result["ocr_text"] = ev["text"]
        elif kind == "usage":
            result["usage"] = {k: v for k, v in ev.items() if k not in ("type", "side", "provider")}
        elif kind == "error":
            result["errors"].append(ev["message"])
        elif kind == "notice":
            result["notices"].append(ev["message"])
    return result


def pricing() -> dict[str, Any]:
    return json.loads((medvol.HERE / "pricing.json").read_text())


def estimate_cost(side: str, usage: Optional[dict], prices: dict) -> dict[str, Any]:
    """Cost of one run from its usage and pricing.json; None where a price is not set."""
    if not usage:
        return {"inr": None, "usd": None}
    fx = prices.get("usd_to_inr")
    tin, tout = usage.get("input_tokens"), usage.get("output_tokens") or 0
    if side == "sarvam":
        p = prices.get("sarvam", {})
        page, pin, pout = p.get("vision_per_page"), p.get("llm_input_per_million"), p.get("llm_output_per_million")
        if None in (page, pin, pout, tin) or usage.get("pages") is None:
            return {"inr": None, "usd": None, "note": "Set the Sarvam prices in pricing.json to get a cost."}
        inr = page * usage["pages"] + (tin * pin + tout * pout) / 1e6
        return {"inr": round(inr, 4), "usd": round(inr / fx, 5) if fx else None}
    p = prices.get("claude", {})
    pin, pout = p.get("input_per_million"), p.get("output_per_million")
    if None in (pin, pout, tin):
        return {"inr": None, "usd": None}
    usd = (tin * pin + tout * pout) / 1e6
    return {"usd": round(usd, 5), "inr": round(usd * fx, 4) if fx else None}


# ---------------------------------------------------------------- tools
@mcp.tool(title="Analyse a medical bill, report or prescription")
async def analyze_medical_document(
    ctx: Context,
    file_path: Optional[str] = None,
    file_base64: Optional[str] = None,
    mime_type: Optional[str] = None,
    doc_type: Literal["bill", "report", "prescription"] = "bill",
    engine: Literal["sarvam", "claude", "compare"] = "sarvam",
    language: str = "en-IN",
    reply_language: str = "English",
    notes: str = "",
) -> dict[str, Any]:
    """Analyse a medical document and return the analysis with tokens, time and cost.

    Give the document as file_path (a PDF, PNG, JPEG or TIFF inside the server's documents folder) or as
    file_base64 with mime_type. doc_type picks the analysis: "bill" checks the charges, totals, IRDAI
    non-payable items and insurance points; "report" explains test results; "prescription" lists the medicines.
    engine: "sarvam" (Sarvam Vision OCR, then sarvam-105b), "claude" (Claude reads the document and reasons in
    one call; no TIFF), or "compare" (both, side by side). language is the document's BCP-47 code for Sarvam
    OCR (e.g. en-IN, hi-IN). reply_language is the language for the explanation. notes is optional context,
    such as the insurance room-rent cap.
    """
    name, data, content_type = load_document(file_path, file_base64, mime_type)
    up = medvol.Upload(filename=name, data=data, content_type=content_type, doc_type=doc_type,
                       language=language, reply_language=reply_language, notes=notes[:2000])
    sides = ["sarvam", "claude"] if engine == "compare" else [engine]
    prices = pricing()
    results: dict[str, Any] = {}

    async def run(side: str) -> None:
        await ctx.info(f"Running the {side} pipeline on {name}")
        res = await anyio.to_thread.run_sync(collect, side, up)
        res["cost"] = estimate_cost(side, res["usage"], prices)
        results[side] = res

    async with anyio.create_task_group() as tg:  # both engines at once for "compare"
        for side in sides:
            tg.start_soon(run, side)

    if all(results[s]["errors"] and not results[s]["analysis"] for s in sides):
        raise ToolError("; ".join(f"{s}: {' '.join(results[s]['errors'])}" for s in sides))
    out: dict[str, Any] = {"document": name, "doc_type": doc_type, "engine": engine, "results": results}
    if engine == "compare":
        a, b = results["sarvam"]["cost"].get("inr"), results["claude"]["cost"].get("inr")
        if a and b:
            out["cheaper"] = {"engine": "sarvam" if a < b else "claude", "times": round(max(a, b) / min(a, b), 2)}
    return out


@mcp.tool(title="Ask the MedVol medical assistant")
async def medical_chat(question: str, history: Optional[list[dict[str, str]]] = None) -> str:
    """Answer a health question (symptoms, medicines, lab values, hospital bills) with sarvam-105b.

    history is optional earlier turns as [{"role": "user"|"assistant", "content": "..."}], oldest first.
    Replies in the language of the question. General information, not a diagnosis.
    """
    if not question.strip():
        raise ToolError("question is empty.")
    messages = [{"role": "system", "content": prompts.CHAT_SYSTEM}]
    for turn in (history or [])[-40:]:
        if turn.get("role") in ("user", "assistant") and turn.get("content"):
            messages.append({"role": turn["role"], "content": str(turn["content"])})
    messages.append({"role": "user", "content": question.strip()})

    def ask() -> str:
        try:
            return "".join(ev["delta"] for ev in medvol.stream_sarvam_llm(messages, temperature=0.4) if ev["type"] == "text")
        except medvol.HTTPException as exc:
            raise ToolError(str(exc.detail))
        except Exception as exc:
            raise ToolError(f"Sarvam LLM request failed: {exc}")

    answer = await anyio.to_thread.run_sync(ask)
    if not answer:
        raise ToolError("The model returned no answer.")
    return answer


@mcp.tool(title="Prices used for MedVol cost figures")
def get_pricing() -> dict[str, Any]:
    """Return the prices (pricing.json) used to turn token and page counts into cost."""
    return pricing()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    if args.http:
        mcp.run("streamable-http", host=args.host, port=args.port)
    else:
        mcp.run()  # stdio: nothing else may print to stdout
