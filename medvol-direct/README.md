# MedVol: Sarvam vs Claude for medical documents

Analyses medical bills, lab reports and prescriptions two ways and compares them:

| Page | Approach | Calls |
|---|---|---|
| `/scan.html` | **Sarvam, two steps**: OCR, then reasoning | Sarvam Vision (`doc_ai.parse`, `sarvam-vision-v1`), then `sarvam-105b` |
| `/claude.html` | **Claude, one step**: reads the image/PDF and reasons in the same call | `claude-opus-5-5` (Messages API, streamed) |
| `/compare.html` | Runs both on the same upload at the same time | Both of the above, plus a tokens / time / cost table |
| `/chat.html` | Medical chat assistant | `sarvam-105b` |

Both approaches get the same instructions (`prompts.py`); only the sentence saying where the document text
comes from differs. For a bill the analysis has: summary, itemised charges, arithmetic check, items worth
questioning (duplicates, high rates, IRDAI non-payable consumables), insurance notes, questions for the hospital.

## Run

```bash
pip install -r requirements.txt
export SARVAM_API_KEY=...
ant auth login        # or: export ANTHROPIC_API_KEY=...
python server.py
```

Open http://localhost:8001 (it opens the compare page).

## Cost table

The table uses each API's own usage report for the run:

- Sarvam: pages billed by Sarvam Vision, and `prompt_tokens` / `completion_tokens` (with `reasoning_tokens`) from sarvam-105b.
- Claude: `input_tokens` (including any cache reads/writes) and `output_tokens`, which include Claude's thinking (`thinking_tokens`).

Prices come from `pricing.json` and can be edited on the page (saved in the browser). Claude defaults are the
Claude Opus 5.5 list prices ($4 input / $20 output per million tokens). **The Sarvam prices and the ₹/$ rate are
left empty**: fill them in from your Sarvam plan, in `pricing.json` or on the page.

## Settings (environment variables)

| Variable | Default | |
|---|---|---|
| `SARVAM_LLM_MODEL` | `sarvam-105b` | |
| `SARVAM_REASONING_EFFORT` | `medium` | `low` / `medium` / `high` |
| `SARVAM_MAX_TOKENS` | `8192` | |
| `SARVAM_VISION_TIMEOUT` | `180` | seconds |
| `CLAUDE_MODEL` | `claude-opus-5-5` | |
| `CLAUDE_EFFORT` | `medium` | `low` / `medium` / `high` / `xhigh` / `max`; higher is more thorough and uses more tokens |
| `CLAUDE_MAX_TOKENS` | `32000` | |
| `HOST`, `PORT` | `127.0.0.1`, `8001` | |

Notes:
- Claude accepts PDF, PNG, JPEG, GIF and WebP; TIFF works on the Sarvam side only.
- The Claude call turns on server-side refusal fallbacks (`fallbacks: "default"`): if Claude's safety
  classifiers decline a document, the API retries it on another Claude model, and the table shows the model
  that actually answered.

## API

`POST /api/scan/{sarvam|claude|compare}` (multipart: `file`, `doc_type`, `language`, `reply_language`, `notes`)
streams server-sent events: `stage`, `ocr` (Sarvam only), `thinking`, `text`, `notice`, `error`, `usage`, and
finally `done`. Every event carries `side` (`sarvam` or `claude`). `GET /api/pricing` returns `pricing.json`.

## MCP server

`mcp_server.py` exposes MedVol to any MCP client (Claude Desktop, Claude Code, ...). It uses the same pipelines
as the web app.

| Tool | What it does |
|---|---|
| `analyze_medical_document` | Analyse a bill / report / prescription. Input: `file_path` (inside `MEDVOL_DOCS_DIR`) **or** `file_base64` + `mime_type`; `doc_type` (`bill`, `report`, `prescription`); `engine` (`sarvam`, `claude`, `compare`); `language`, `reply_language`, `notes`. Returns the analysis, the Sarvam OCR text, tokens, time and cost for each engine. |
| `medical_chat` | Ask the medical assistant (sarvam-105b). Optional `history` of earlier turns. |
| `get_pricing` | The prices used for the cost figures. |

`file_path` can only read files inside `MEDVOL_DOCS_DIR` (default: the folder the server starts in), so a client
can't make it read anything else on your machine.

**Claude Code:**

```bash
claude mcp add medvol \
  -e SARVAM_API_KEY=... -e ANTHROPIC_API_KEY=... -e MEDVOL_DOCS_DIR=$HOME/medical-docs \
  -- python3 /full/path/to/medvol-direct/mcp_server.py
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "medvol": {
      "command": "python3",
      "args": ["/full/path/to/medvol-direct/mcp_server.py"],
      "env": {
        "SARVAM_API_KEY": "...",
        "ANTHROPIC_API_KEY": "...",
        "MEDVOL_DOCS_DIR": "/Users/you/medical-docs"
      }
    }
  }
}
```

Use the `python3` that has the requirements installed (a virtualenv's full path works).

**Over HTTP** (streamable HTTP at `http://127.0.0.1:8002/mcp`):

```bash
python3 mcp_server.py --http
```
