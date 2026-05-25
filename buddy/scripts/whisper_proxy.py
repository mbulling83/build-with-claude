#!/usr/bin/env python3
"""
Whisper proxy for Claude Buddy voice memos.

Deploy on Dokploy at w.mwh-b.com (HTTP) and set in voice_memo.py:
    PROXY_URL = "http://w.mwh-b.com"

The Cardputer POSTs raw WAV bytes to POST /transcribe; this script
relays them to OpenAI Whisper over HTTPS and returns plain-text transcription.

Environment variables:
  OPENAI_KEY    OpenAI API key (required)
  API_KEY       Shared secret; Cardputer must send X-API-Key (required)
  PORT          Port to listen on (default 8765)
  MEMOS_URL     Base URL of Memos server (optional; e.g. https://memos.mwh-b.com)
  MEMOS_TOKEN   Memos bearer token (optional; required if MEMOS_URL is set)
  MEMOS_PREFIX  String prepended to each memo content (default "[voice] ")
  WHISPER_LANG  ISO language hint for Whisper, e.g. en (optional)
  WHISPER_PROMPT  Short prompt to bias transcription (optional)
  OPENROUTER_API_KEY  OpenRouter key for post-transcription tidy (optional)
  OPENROUTER_MODEL    OpenRouter model id, e.g. google/gemini-2.5-flash-lite (optional)

If MEMOS_URL and MEMOS_TOKEN are set, the proxy posts the transcription to
Memos after Whisper returns, so the device only does one HTTP round trip.

If OPENROUTER_API_KEY and OPENROUTER_MODEL are set, the raw Whisper text is
passed through OpenRouter (e.g. google/gemini-2.5-flash-lite) to remove
fillers and light punctuation fixes before Memos / the device response.
"""

import http.server
import json
import os
import socket
import sys
import urllib.error
import urllib.request

OPENAI_KEY   = os.environ.get("OPENAI_KEY", "")
API_KEY      = os.environ.get("API_KEY", "")
PORT         = int(os.environ.get("PORT", "8765"))
MEMOS_URL    = os.environ.get("MEMOS_URL", "").rstrip("/")
MEMOS_TOKEN  = os.environ.get("MEMOS_TOKEN", "")
MEMOS_PREFIX = os.environ.get("MEMOS_PREFIX", "[voice] ")
WHISPER_LANG = os.environ.get("WHISPER_LANG", "").strip()
WHISPER_PROMPT = os.environ.get("WHISPER_PROMPT", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "").strip()
BOUNDARY     = "----CardputerProxy"

_TIDY_SYSTEM = (
    "You clean up voice-memo transcripts. Remove filler words (um, uh, er, "
    "hm, like when used as filler), false starts, and repeated stutters. "
    "Fix light punctuation and capitalization. Do not summarize, add facts, "
    "translate, or change meaning. Output only the cleaned transcript with no "
    "preamble or quotes."
)


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def transcribe(wav_bytes: bytes) -> str:
    parts = [
        (
            "--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n"
        ).format(b=BOUNDARY).encode(),
        wav_bytes,
        (
            "\r\n--{b}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n"
            "whisper-1\r\n"
        ).format(b=BOUNDARY).encode(),
    ]
    if WHISPER_LANG:
        parts.append(
            (
                "--{b}\r\nContent-Disposition: form-data; name=\"language\"\r\n\r\n"
                "{lang}\r\n"
            ).format(b=BOUNDARY, lang=WHISPER_LANG).encode()
        )
    if WHISPER_PROMPT:
        parts.append(
            (
                "--{b}\r\nContent-Disposition: form-data; name=\"prompt\"\r\n\r\n"
                "{prompt}\r\n"
            ).format(b=BOUNDARY, prompt=WHISPER_PROMPT).encode()
        )
    parts.append("--{b}--\r\n".format(b=BOUNDARY).encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": "Bearer " + OPENAI_KEY,
            "Content-Type": "multipart/form-data; boundary=" + BOUNDARY,
        },
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        result = json.loads(resp.read())
    return result.get("text", "").strip()


def tidy_transcription(raw: str) -> str:
    """Polish Whisper output via OpenRouter chat (optional)."""
    if not OPENROUTER_API_KEY or not OPENROUTER_MODEL:
        return raw
    text = raw.strip()
    if not text:
        return raw

    max_tokens = min(4096, max(256, len(text) * 2))
    body = json.dumps(
        {
            "model": OPENROUTER_MODEL,
            "messages": [
                {"role": "system", "content": _TIDY_SYSTEM},
                {"role": "user", "content": text},
            ],
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
    ).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": "Bearer " + OPENROUTER_API_KEY,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read())
    choices = result.get("choices") or []
    if not choices:
        return raw
    content = (choices[0].get("message") or {}).get("content", "").strip()
    return content if content else raw


def _client_api_key(handler) -> str:
    key = handler.headers.get("X-API-Key", "").strip()
    if key:
        return key
    auth = handler.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _authorize(handler) -> bool:
    if not API_KEY:
        return True
    return _client_api_key(handler) == API_KEY


def post_memo(text: str) -> None:
    body = json.dumps({"content": MEMOS_PREFIX + text, "visibility": "PRIVATE"}).encode()
    req = urllib.request.Request(
        MEMOS_URL + "/api/v1/memos",
        data=body,
        headers={
            "Authorization": "Bearer " + MEMOS_TOKEN,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(" ", fmt % args)
        sys.stdout.flush()

    def do_POST(self):
        if self.path != "/transcribe":
            self.send_response(404)
            self.end_headers()
            return

        if not _authorize(self):
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized")
            return

        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Missing Content-Length")
            return

        print(f"  receiving {length} bytes...")
        sys.stdout.flush()
        wav_bytes = self.rfile.read(length)
        print(f"  sending to Whisper...")
        sys.stdout.flush()
        try:
            raw_text = transcribe(wav_bytes)
            print(f"  transcribed: {raw_text[:80]}")
            sys.stdout.flush()

            text = raw_text
            tidy_status = "skipped"
            if raw_text and OPENROUTER_API_KEY and OPENROUTER_MODEL:
                print(f"  tidying via {OPENROUTER_MODEL}...")
                sys.stdout.flush()
                try:
                    text = tidy_transcription(raw_text)
                    tidy_status = "ok"
                    print(f"  tidied: {text[:80]}")
                except Exception as e:
                    tidy_status = f"failed: {e}"
                    text = raw_text
                    print(f"  tidy {tidy_status}; using raw transcript")
                sys.stdout.flush()

            memo_status = "skipped"
            if text and MEMOS_URL and MEMOS_TOKEN:
                try:
                    post_memo(text)
                    memo_status = "posted"
                except Exception as e:
                    memo_status = f"failed: {e}"
                print(f"  memo: {memo_status}")
                sys.stdout.flush()

            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("X-Memo-Status", memo_status)
            self.send_header("X-Tidy-Status", tidy_status)
            self.end_headers()
            self.wfile.write(text.encode())
        except urllib.error.HTTPError as e:
            body = e.read()
            print(f"  Whisper error {e.code}: {body[:200]}")
            self.send_response(502)
            self.end_headers()
            self.wfile.write(f"Whisper {e.code}: {body[:100]}".encode())
        except Exception as e:
            print(f"  error: {e}")
            self.send_response(500)
            self.end_headers()
            self.wfile.write(str(e).encode())


if __name__ == "__main__":
    if not OPENAI_KEY:
        print("Set OPENAI_KEY environment variable first:")
        print("  export OPENAI_KEY=sk-...")
        sys.exit(1)
    if not API_KEY:
        print("Set API_KEY environment variable (Cardputer shared secret):")
        print("  export API_KEY=...")
        sys.exit(1)

    ip = local_ip()
    print(f"Whisper proxy listening on 0.0.0.0:{PORT}")
    print(f"Set PROXY_URL = \"http://w.mwh-b.com\" in voice_memo.py")
    if OPENROUTER_API_KEY and OPENROUTER_MODEL:
        print(f"Transcript tidy: OpenRouter {OPENROUTER_MODEL}")
    elif OPENROUTER_API_KEY or OPENROUTER_MODEL:
        print("Transcript tidy: disabled (set both OPENROUTER_API_KEY and OPENROUTER_MODEL)")
    sys.stdout.flush()
    http.server.HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
