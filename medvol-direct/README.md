# MedVol (Sarvam API direct)

The same medical assistant as the managed-agents version in the repo root, built straight on the Sarvam
API with the `sarvamai` SDK, with no managed agents involved.

| Page | What it does | Sarvam APIs |
|---|---|---|
| `/scan.html` | Upload a hospital/pharmacy bill, lab report or prescription (PDF or photo) and get an analysis | Sarvam Vision (`doc_ai.parse`, `sarvam-vision-v1`) reads it, then `sarvam-105b` analyses it |
| `/chat.html` | Medical chat assistant | `sarvam-105b` chat completions, streamed |

The bill analysis gives a summary, an itemised table, an arithmetic check of the totals, items worth
questioning (duplicates, high rates, IRDAI non-payable consumables), insurance notes and questions to ask
the hospital. Reports and prescriptions get their own prompts (see `prompts.py`).

## Run

```bash
pip install -r requirements.txt
export SARVAM_API_KEY=...          # Sarvam API subscription key
python server.py
```

Open http://localhost:8001 (port 8001, so it can run next to the managed-agents app on 8000).

Optional environment variables: `SARVAM_LLM_MODEL` (default `sarvam-105b`), `SARVAM_REASONING_EFFORT`
(`low` / `medium` / `high`, default `medium`), `SARVAM_MAX_TOKENS` (default 8192),
`SARVAM_VISION_TIMEOUT` (seconds, default 180), `HOST`, `PORT`.

## How it works

- `POST /api/scan` (multipart: `file`, `doc_type`, `language`, `reply_language`, `notes`) starts a Sarvam
  Vision parse job, polls until it finishes, joins the text blocks in reading order, then streams
  sarvam-105b's analysis back as server-sent events (`stage`, `ocr`, `thinking`, `text`, `error`, `done`).
- `POST /api/chat` takes the conversation (`messages`), adds the system prompt and streams the reply.
  The browser keeps the history for the tab.
- The API key stays on the server.
