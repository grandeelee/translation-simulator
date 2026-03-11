import re
import json
import os
import anthropic
from flask import Flask, request, Response, send_from_directory, jsonify

app = Flask(__name__, static_folder=".")


# ── Persona loading ───────────────────────────────────────────────────────────

def _load_personas(path: str) -> list[dict]:
    """Parse personas.md and extract name + description per persona."""
    try:
        text = open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return []
    # Split on numbered headings (## 1. , ## 2. , etc.)
    # "## Using These Personas" has no digit prefix so it's excluded automatically.
    parts = re.split(r'\n## \d+\. ', text)
    personas = []
    for part in parts[1:]:
        lines = part.strip().splitlines()
        if not lines:
            continue
        header = lines[0].strip()
        # Name is everything before the em-dash (—)
        name = header.split('\u2014')[0].strip() if '\u2014' in header else header.split('-')[0].strip()
        # Join remaining lines, strip trailing --- separator
        description = '\n'.join(lines[1:]).strip()
        description = re.sub(r'\n---\s*$', '', description).strip()
        if name:
            personas.append({"name": name, "description": description})
    return personas


PERSONAS = _load_personas(os.path.join(os.path.dirname(__file__), "personas.md"))

PERSONA_SYSTEM_PROMPT = """\
You are a professional translator. Translate the {src} text to {tgt}.
Output only the translation — no explanations, no quotes, no extra text.

You are translating from the perspective of: {persona_name}

Background and translation philosophy:
{persona_description}

Let this perspective shape your word choices, register, and naturalness — \
but always produce a complete, faithful translation of the full source text."""


# ── Text segmentation ────────────────────────────────────────────────────────

PARA_BREAK = re.compile(r"\n{2,}")
SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+|(?<=[。！？\u2026])")
MAX_CHARS  = 280

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _is_cjk(text: str) -> bool:
    return len(CJK_RE.findall(text)) > len(text) * 0.25


def segment_text(text: str) -> list[str]:
    text = text.strip()
    segments: list[str] = []
    for para in PARA_BREAK.split(text):
        para = para.strip()
        if not para:
            continue
        sep = "" if _is_cjk(para) else " "
        sentences = [s.strip() for s in SENT_SPLIT.split(para) if s.strip()]
        bucket: list[str] = []
        bucket_len = 0
        for sent in sentences:
            if bucket and bucket_len + len(sent) > MAX_CHARS:
                segments.append(sep.join(bucket))
                bucket, bucket_len = [], 0
            bucket.append(sent)
            bucket_len += len(sent)
        if bucket:
            segments.append(sep.join(bucket))
    return [s for s in segments if s.strip()]


# ── Phrase breakdown ──────────────────────────────────────────────────────────

PHRASE_PROMPT = """\
Source ({src}): {source}
Translation ({tgt}): {translation}

Identify 3–6 key content phrases in the translation that are worth offering alternatives for \
(important nouns, verbs, adjectives, named entities — skip punctuation and common particles).
For each phrase provide exactly 3 natural alternative translations.

Rules:
- Every "text" value MUST be an exact substring of the Translation above.
- Return ONLY valid JSON, no other text.

{{"phrases":[{{"text":"exact phrase","alts":["alt1","alt2","alt3"]}}]}}"""

ADJUST_PROMPT = """\
Original {src}: {source}
Current {tgt} translation: {current}
Requested change: replace "{phrase}" with "{alternative}"

Two tasks:
1. Rewrite the {tgt} translation so it naturally incorporates "{alternative}" in place of "{phrase}", \
while remaining faithful to the original.
2. From the rewritten translation, identify 3–6 key content phrases and provide 3 alternatives each.
   Every "text" value MUST be an exact substring of the rewritten translation.

Return ONLY valid JSON, no other text:
{{"translation":"rewritten translation","phrases":[{{"text":"phrase","alts":["alt1","alt2","alt3"]}}]}}"""


def _extract_json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        return json.loads(m.group())
    raise ValueError("No JSON found")


def get_phrase_breakdown(
    client: anthropic.Anthropic,
    source: str,
    translation: str,
    source_lang: str,
    target_lang: str,
) -> list[dict]:
    prompt = PHRASE_PROMPT.format(
        src=source_lang, tgt=target_lang,
        source=source, translation=translation,
    )
    try:
        resp = client.messages.create(
            model="claude-opus-4-6",
            max_tokens=900,
            messages=[{"role": "user", "content": prompt}],
        )
        data = _extract_json(resp.content[0].text.strip())
        phrases = data.get("phrases", [])
        # Validate: text must be an exact substring of the translation
        return [p for p in phrases if p.get("text") and p["text"] in translation and p.get("alts")]
    except Exception:
        return []


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/personas", methods=["GET"])
def get_personas():
    return jsonify({"personas": [{"name": p["name"]} for p in PERSONAS]})


@app.route("/api/segment", methods=["POST"])
def segment():
    data = request.get_json(silent=True) or {}
    text = data.get("text", "").strip()
    if not text:
        return jsonify({"error": "No text provided"}), 400
    return jsonify({"segments": segment_text(text)})


@app.route("/api/translate", methods=["POST"])
def translate():
    data       = request.get_json(silent=True) or {}
    text       = data.get("text", "").strip()
    src_lang   = data.get("source_lang", "English")
    tgt_lang   = data.get("target_lang", "Chinese")
    api_key    = data.get("api_key", "").strip()

    if not api_key:
        return jsonify({"error": "API key required"}), 400
    if not text:
        return jsonify({"error": "No text provided"}), 400

    segments = segment_text(text)
    if not segments:
        return jsonify({"error": "Nothing to translate"}), 400

    client = anthropic.Anthropic(api_key=api_key)
    system_prompt = (
        f"You are a professional translator. Translate the {src_lang} text to {tgt_lang}. "
        f"Output only the translation — no explanations, no quotes, no extra text."
    )

    def generate():
        yield f"data: {json.dumps({'type': 'segments', 'segments': segments})}\n\n"

        for i, seg in enumerate(segments):
            yield f"data: {json.dumps({'type': 'segment_start', 'index': i})}\n\n"

            full_translation = ""
            try:
                with client.messages.stream(
                    model="claude-opus-4-6",
                    max_tokens=2048,
                    system=system_prompt,
                    messages=[{"role": "user", "content": seg}],
                ) as stream:
                    for chunk in stream.text_stream:
                        full_translation += chunk
                        yield f"data: {json.dumps({'type': 'token', 'index': i, 'text': chunk})}\n\n"

                yield f"data: {json.dumps({'type': 'segment_done', 'index': i})}\n\n"

                # Phrase breakdown (second Claude call per segment)
                phrases = get_phrase_breakdown(client, seg, full_translation, src_lang, tgt_lang)
                yield f"data: {json.dumps({'type': 'segment_phrases', 'index': i, 'phrases': phrases})}\n\n"

            except anthropic.AuthenticationError:
                yield f"data: {json.dumps({'type': 'fatal', 'message': 'Invalid API key.'})}\n\n"
                return
            except Exception as exc:
                yield f"data: {json.dumps({'type': 'error', 'index': i, 'message': str(exc)})}\n\n"
                return

        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.route("/api/translate-personas", methods=["POST"])
def translate_personas():
    data     = request.get_json(silent=True) or {}
    text     = data.get("text", "").strip()
    src_lang = data.get("source_lang", "English")
    tgt_lang = data.get("target_lang", "Chinese")
    api_key  = data.get("api_key", "").strip()

    if not api_key:
        return jsonify({"error": "API key required"}), 400
    if not text:
        return jsonify({"error": "No text provided"}), 400
    if not PERSONAS:
        return jsonify({"error": "No personas defined in personas.md"}), 500

    segments = segment_text(text)
    if not segments:
        return jsonify({"error": "Nothing to translate"}), 400

    client      = anthropic.Anthropic(api_key=api_key)
    total_cells = len(segments) * len(PERSONAS)

    def generate():
        yield f"data: {json.dumps({'type': 'personas', 'personas': [p['name'] for p in PERSONAS]})}\n\n"
        yield f"data: {json.dumps({'type': 'segments', 'segments': segments})}\n\n"

        done_count = 0

        for si, seg in enumerate(segments):
            for pi, persona in enumerate(PERSONAS):
                sys_prompt = PERSONA_SYSTEM_PROMPT.format(
                    src=src_lang, tgt=tgt_lang,
                    persona_name=persona["name"],
                    persona_description=persona["description"],
                )
                yield f"data: {json.dumps({'type': 'persona_segment_start', 'persona': pi, 'segment': si})}\n\n"

                try:
                    with client.messages.stream(
                        model="claude-opus-4-6",
                        max_tokens=2048,
                        system=sys_prompt,
                        messages=[{"role": "user", "content": seg}],
                    ) as stream:
                        for chunk in stream.text_stream:
                            yield f"data: {json.dumps({'type': 'persona_token', 'persona': pi, 'segment': si, 'text': chunk})}\n\n"

                    done_count += 1
                    yield f"data: {json.dumps({'type': 'persona_segment_done', 'persona': pi, 'segment': si, 'progress': [done_count, total_cells]})}\n\n"

                except anthropic.AuthenticationError:
                    yield f"data: {json.dumps({'type': 'fatal', 'message': 'Invalid API key.'})}\n\n"
                    return
                except Exception as exc:
                    done_count += 1
                    yield f"data: {json.dumps({'type': 'persona_error', 'persona': pi, 'segment': si, 'message': str(exc)})}\n\n"

        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.route("/api/adjust", methods=["POST"])
def adjust():
    data        = request.get_json(silent=True) or {}
    source      = data.get("source", "")
    current     = data.get("translation", "")
    phrase      = data.get("phrase", "")
    alternative = data.get("alternative", "")
    src_lang    = data.get("source_lang", "English")
    tgt_lang    = data.get("target_lang", "Chinese")
    api_key     = data.get("api_key", "").strip()

    if not api_key:
        return jsonify({"error": "API key required"}), 400

    client = anthropic.Anthropic(api_key=api_key)
    prompt = ADJUST_PROMPT.format(
        src=src_lang, tgt=tgt_lang,
        source=source, current=current,
        phrase=phrase, alternative=alternative,
    )

    try:
        resp = client.messages.create(
            model="claude-opus-4-6",
            max_tokens=1200,
            messages=[{"role": "user", "content": prompt}],
        )
        result = _extract_json(resp.content[0].text.strip())
        adjusted = result.get("translation", current).strip()
        phrases  = [
            p for p in result.get("phrases", [])
            if p.get("text") and p["text"] in adjusted and p.get("alts")
        ]
        return jsonify({"translation": adjusted, "phrases": phrases})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    print(f"\n  Translation app →  http://localhost:{port}\n")
    app.run(debug=False, port=port, threaded=True)
