# Medical Agent

A web chat for a Sarvam managed agent. `server.py` keeps the API key on the server and talks to the
agent with `sarvam-agents-client`; `medical-agent.html` is the chat page it serves.

## Run

```bash
pip install -r requirements.txt
export SARVAM_AGENTS_API_KEY=sk_...        # from "Generate API key"
python server.py
```

Open http://localhost:8000/medical-agent.html

Optional settings (environment variables): `SARVAM_AGENT_ID` (default `01M90CPCWZFD7NPJ9GKV5QT1AP`),
`SARVAM_AGENTS_BASE_URL` (default `https://chat.sarvamclaw.sarvam.ai`), `HOST`, `PORT`.

## How it works

- `POST /api/conversations` creates one agent conversation per browser tab; later turns continue it.
- `POST /api/chat` sends the message and relays the agent's stream (`text-delta`, `data-file-shared`,
  `error`) to the browser as server-sent events.
- `GET /api/conversations/{id}/files/{artifact_id}` redirects to a short-lived download link for files
  the agent shares.
