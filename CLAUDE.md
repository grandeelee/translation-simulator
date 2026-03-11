# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the App

```bash
# Install dependencies (first time)
venv/bin/pip install -r requirements.txt

# Start the server
venv/bin/python server.py

# Optional: specify port
venv/bin/python server.py 8080
```

App runs at http://localhost:5000. No build step — `index.html` is served directly as a static file.

## Architecture

Two files make up the entire application:

**`server.py`** — Flask backend with three routes:
- `GET /` — serves `index.html`
- `POST /api/segment` — returns segmentation of text (used for preview/testing)
- `POST /api/translate` — SSE stream that translates text segment-by-segment using Claude
- `POST /api/adjust` — single Claude call to rewrite a segment using a chosen phrase alternative

**`index.html`** — Full SPA (vanilla JS, no framework). Contains all CSS + JS inline. Manages segment state machine and renders the output panel.

## SSE Protocol (`/api/translate`)

The server streams newline-delimited JSON events in this order per segment:

1. `segments` — list of all source segments (sent once at the start)
2. `segment_start` — signals streaming begins for segment `index`
3. `token` (many) — incremental translation text
4. `segment_done` — streaming finished for segment
5. `segment_phrases` — phrase breakdown result (second Claude call)
6. `done` — all segments complete

Error events: `error` (segment-level, stops stream), `fatal` (auth failure).

## Segment State Machine

Each segment in the frontend tracks: `pending → active → phraseLoading → interactive` (or `done` if no phrases) `→ adjusting → interactive`

## Key Design Details

- **Segmentation**: splits on paragraph breaks first, then sentence boundaries (`[.!?…]` and CJK equivalents), groups sentences up to 280 chars. CJK segments join with no space; Latin with space.
- **Phrase validation**: both `get_phrase_breakdown` and `/api/adjust` filter out any phrase whose `text` is not an exact substring of the translation string.
- **Phrase dropdown**: singleton `#phrase-dropdown` div, `position:fixed`, repositioned on each phrase click. Closes on outside click or scroll.
- **API key**: stored in `localStorage` under key `verbatim_api_key`, sent to local server only (never to Anthropic directly from the browser).
- **Model**: `claude-opus-4-6` for all three Claude calls (translation stream, phrase breakdown, adjustment).
