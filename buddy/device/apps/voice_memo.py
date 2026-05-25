"""Voice Memo for Cardputer-Adv.

Record a voice memo offline — it is saved to SD card as a WAV file.
When WiFi is available, pending recordings are uploaded to OpenAI Whisper
for transcription and the resulting text is posted to your Memos server.

### Configuration — edit the constants below before deploying

### Controls — main menu
  1          Record new voice memo
  2          Sync pending memos (transcribe + post to Memos)
  Q / ESC    Exit to launcher

### Controls — recording
  ENTER      Start recording (press again to stop)
  ESC        Discard and return to menu
"""

import gc
import json
import os
import struct
import time

import M5
import machine
from hardware import MatrixKeyboard

# ── Configuration ─────────────────────────────────────────────────────────────

MEMOS_URL   = "https://memos.mwh-b.com"
MEMOS_TOKEN = "eyJhbGciOiJIUzI1NiIsImtpZCI6InYxIiwidHlwIjoiSldUIn0.eyJuYW1lIjoibWFya2IiLCJpc3MiOiJtZW1vcyIsInN1YiI6IjEiLCJhdWQiOlsidXNlci5hY2Nlc3MtdG9rZW4iXSwiaWF0IjoxNzc5MTg4OTAyfQ.gWmJmeKh37djW43k7WWzV_PjdQuUj__zjxJl8yzMMRI"
MEMOS_PATH  = "/api/v1/memos"
# Whisper proxy — set this to http://<your-server-ip>:8765 after deploying on Dokploy
PROXY_URL   = "http://w.mwh-b.com"
SAMPLE_RATE = 8000        # Hz — lower rate fits in MicroPython heap; Whisper still handles it
MAX_SECONDS = 120         # max recording length (chunk-to-SD has no RAM limit)
MEMO_DIR    = "/sd/voice_memos"    # overridden to /flash at runtime if no SD card

# ── SD SPI pins (Cardputer) ───────────────────────────────────────────────────

_SD_SCK  = 40
_SD_MOSI = 14
_SD_MISO = 39
_SD_CS   = 12

# ── Palette ───────────────────────────────────────────────────────────────────

_BLACK    = 0x000000
_ORANGE   = 0xCC785C
_CREAM    = 0xF0EEE6
_DARK     = 0x1F1F1F
_GRAY_MID = 0x777777
_GREEN    = 0x4CAF50
_RED      = 0xE53935
_BLUE     = 0x5B9BD5
_YELLOW   = 0xF5A623

_LCD = M5.Lcd
_W   = 240
_H   = 135

# ── Layout ────────────────────────────────────────────────────────────────────

_HDR_H     = 21
_HINT_H    = 18
_CONTENT_Y = _HDR_H
_CONTENT_H = _H - _HDR_H - _HINT_H
_HINT_Y    = _H - _HINT_H

# ── Key intent ────────────────────────────────────────────────────────────────

def _key_intent(k):
    """Return ('quit'/'enter'/'char', ch) for a raw key."""
    if k is None:
        return None, None
    if isinstance(k, int):
        if k == 0x1B:
            return "quit", None
        if k in (0x0A, 0x0D):
            return "enter", None
        if 0x20 <= k <= 0x7E:
            return "char", chr(k)
        return None, None
    if not isinstance(k, str) or not k:
        return None, None
    c = k[0]
    if c in ("\r", "\n"):
        return "enter", None
    if c == "\x1b" or c.lower() == "q":
        return "quit", None
    if 0x20 <= ord(c) <= 0x7E:
        return "char", c
    return None, None

# ── Storage (SD with /flash fallback) ────────────────────────────────────────

_sd_mounted = False

def _init_storage():
    """Locate writable storage and set MEMO_DIR. Prefers SD card."""
    global _sd_mounted, MEMO_DIR

    # Check if SD is already accessible (UIFlow2 may auto-mount it)
    if not _sd_mounted:
        try:
            os.listdir("/sd")
            _sd_mounted = True
        except OSError:
            pass

    # If not auto-mounted, try manual mount using SoftSPI (avoids hardware SPI conflict)
    if not _sd_mounted:
        try:
            from machine import SoftSPI, Pin, SDCard
            spi = SoftSPI(baudrate=1000000,
                          sck=Pin(_SD_SCK), mosi=Pin(_SD_MOSI), miso=Pin(_SD_MISO))
            sd  = SDCard(spi=spi, cs=Pin(_SD_CS))
            vfs = os.VfsFat(sd)
            os.mount(vfs, "/sd")
            _sd_mounted = True
        except OSError:
            _sd_mounted = True   # EBUSY = already mounted
        except Exception:
            pass

    if _sd_mounted:
        MEMO_DIR = "/sd/voice_memos"
        try:
            os.mkdir(MEMO_DIR)
        except OSError:
            pass
    else:
        MEMO_DIR = "/flash"

    return MEMO_DIR

# ── WAV writer ────────────────────────────────────────────────────────────────

def _write_wav(path, pcm, rate=16000, channels=1, bits=16):
    n      = len(pcm)
    brate  = rate * channels * bits // 8
    balign = channels * bits // 8
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", n + 36))
        f.write(b"WAVE")
        f.write(b"fmt ")
        # chunk size=16, PCM=1, channels, rate, byte_rate, block_align, bits
        f.write(struct.pack("<IHHIIHH", 16, 1, channels, rate, brate, balign, bits))
        f.write(b"data")
        f.write(struct.pack("<I", n))
        f.write(pcm)

# ── Pending queue ─────────────────────────────────────────────────────────────

def _pending():
    d = _init_storage()
    try:
        files = os.listdir(d)
        wavs  = sorted(f for f in files if f.endswith(".wav"))
        return ["{}/{}".format(d, w) for w in wavs]
    except Exception:
        return []

def _next_name():
    d    = _init_storage()
    wavs = _pending()
    if not wavs:
        return "{}/memo_001.wav".format(d)
    last = wavs[-1].rsplit("/", 1)[-1]
    try:
        n = int(last[5:8]) + 1
    except Exception:
        n = len(wavs) + 1
    return "{}/memo_{:03d}.wav".format(d, n)

# ── WiFi / HTTP ───────────────────────────────────────────────────────────────

def _is_wifi():
    try:
        import network
        return network.WLAN(network.STA_IF).isconnected()
    except Exception:
        return False

def _http():
    for name in ("urequests", "requests"):
        try:
            return __import__(name)
        except ImportError:
            pass
    return None

# ── Whisper transcription via HTTP proxy ─────────────────────────────────────

def _transcribe(http, wav_path):
    """Stream WAV to the Dokploy proxy over plain HTTP — 512 B at a time, no SSL."""
    import socket

    if not PROXY_URL:
        raise RuntimeError("Set PROXY_URL first")

    # Parse host and port from PROXY_URL (e.g. http://192.168.1.10:8765)
    url = PROXY_URL
    if url.startswith("http://"):
        url = url[7:]
    host, _, rest = url.partition("/")
    if ":" in host:
        host, port_s = host.rsplit(":", 1)
        port = int(port_s)
    else:
        port = 80
    path = "/" + rest if rest else "/transcribe"

    wav_size = os.stat(wav_path)[6]
    req = (
        "POST {p} HTTP/1.1\r\n"
        "Host: {h}\r\n"
        "Content-Type: application/octet-stream\r\n"
        "Content-Length: {l}\r\n"
        "Connection: close\r\n\r\n"
    ).format(p=path, h=host, l=wav_size).encode()

    gc.collect()
    addr = socket.getaddrinfo(host, port)[0][-1]
    sock = socket.socket()
    sock.settimeout(120)
    sock.connect(addr)

    try:
        sock.write(req)
        buf = bytearray(512)
        with open(wav_path, "rb") as f:
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                sock.write(buf[:n])

        # Read response — transcription text is small
        parts = []
        while True:
            d = sock.read(512)
            if not d:
                break
            parts.append(bytes(d))
    finally:
        sock.close()

    resp = b"".join(parts)
    # Response is: HTTP headers \r\n\r\n then plain text transcription
    sep = resp.find(b"\r\n\r\n")
    if sep < 0:
        raise RuntimeError(resp[:80].decode("utf-8", "replace"))
    status_line = resp[:resp.find(b"\r\n")].decode("utf-8", "replace")
    if " 200 " not in status_line:
        raise RuntimeError(status_line)
    return resp[sep + 4:].decode("utf-8", "replace").strip()

# ── Post to Memos ─────────────────────────────────────────────────────────────

def _post_memo(http, text):
    resp = http.post(
        MEMOS_URL + MEMOS_PATH,
        headers={
            "authorization": "Bearer " + MEMOS_TOKEN,
            "content-type": "application/json",
        },
        data=json.dumps({"content": text, "visibility": "PRIVATE"}),
    )
    code = resp.status_code
    resp.close()
    if code not in (200, 201):
        raise RuntimeError("HTTP {}".format(code))

# ── UI helpers ────────────────────────────────────────────────────────────────

def _set_font():
    try:
        _LCD.setFont(_LCD.FONTS.DejaVu9)
    except Exception:
        pass

def _draw_header(title, wifi_ok):
    _LCD.fillRect(0, 0, _W, 20, _DARK)
    _LCD.fillRect(0, 20, _W, 1, _ORANGE)
    _set_font()
    _LCD.setTextSize(1)
    _LCD.setTextColor(_ORANGE, _DARK)
    _LCD.drawString(title, 6, 5)
    wlabel, wcolor = ("WIFI", _GREEN) if wifi_ok else ("OFFLINE", _GRAY_MID)
    _LCD.setTextColor(wcolor, _DARK)
    _LCD.drawString(wlabel, _W - _LCD.textWidth(wlabel) - 6, 5)

def _draw_hints(text):
    _LCD.fillRect(0, _HINT_Y, _W, _HINT_H, _DARK)
    _set_font()
    _LCD.setTextSize(1)
    _LCD.setTextColor(_GRAY_MID, _DARK)
    x = (_W - _LCD.textWidth(text)) // 2
    _LCD.drawString(text, max(x, 4), _HINT_Y + 4)

def _center_text(msg, color, row=0):
    _set_font()
    _LCD.setTextSize(1)
    _LCD.setTextColor(color, _BLACK)
    x = (_W - _LCD.textWidth(msg)) // 2
    _LCD.drawString(msg, max(x, 4), _CONTENT_Y + 20 + row * 18)

# ── Recording screen ──────────────────────────────────────────────────────────

# Chunk size: 0.5 s at 8 kHz, 16-bit = 8 KB — fits easily in heap
_CHUNK_SAMPLES = SAMPLE_RATE // 2

def _do_record(kb):
    """Record in small chunks written directly to file — no large RAM buffer."""
    _init_storage()
    wifi_ok = _is_wifi()

    try:
        chunk = bytearray(_CHUNK_SAMPLES * 2)
    except MemoryError:
        _LCD.fillScreen(_BLACK)
        _draw_header("Voice Memo", wifi_ok)
        _center_text("Not enough RAM", _RED)
        time.sleep_ms(2000)
        return None

    storage_label = "SD" if _sd_mounted else "FLASH"
    _LCD.fillScreen(_BLACK)
    _draw_header("Voice Memo", wifi_ok)
    _center_text("Press ENTER to record", _CREAM, 1)
    _center_text("Storage: {}  {}s max".format(storage_label, MAX_SECONDS), _GRAY_MID, 2)
    _draw_hints("ENTER start   ESC cancel")

    while True:
        kb.tick()
        intent, _ = _key_intent(kb.get_key())
        if intent == "quit":
            return None
        if intent == "enter":
            break
        time.sleep_ms(20)

    # Mute speaker before mic — they share the I2S bus on Cardputer
    for _fn in (lambda: M5.Speaker.setVolume(0),
                lambda: M5.Speaker.end()):
        try:
            _fn()
        except Exception:
            pass

    try:
        M5.Mic.begin()
    except Exception as e:
        _LCD.fillScreen(_BLACK)
        _draw_header("Voice Memo", wifi_ok)
        _center_text("Mic error", _RED)
        _center_text(str(e)[:28], _YELLOW, 1)
        time.sleep_ms(2000)
        return None

    path       = _next_name()
    start_ms   = time.ticks_ms()
    n_chunks   = 0
    discard    = False

    try:
        f = open(path, "wb")
    except Exception as e:
        M5.Mic.end()
        _LCD.fillScreen(_BLACK)
        _draw_header("Voice Memo", wifi_ok)
        _center_text("File open failed", _RED)
        _center_text(str(e)[:26], _YELLOW, 1)
        _center_text(path[-26:], _GRAY_MID, 2)
        time.sleep_ms(2000)
        return None

    # Write WAV header with placeholder sizes — fixed at the end
    brate = SAMPLE_RATE * 2
    f.write(b"RIFF")
    f.write(struct.pack("<I", 0))
    f.write(b"WAVE")
    f.write(b"fmt ")
    f.write(struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, brate, 2, 16))
    f.write(b"data")
    f.write(struct.pack("<I", 0))

    try:
        while True:
            elapsed = time.ticks_diff(time.ticks_ms(), start_ms) // 1000

            # Record one chunk
            M5.Mic.record(chunk, _CHUNK_SAMPLES, SAMPLE_RATE)
            chunk_t = time.ticks_ms()

            # Update display while chunk records
            _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
            _set_font()
            _LCD.setTextSize(1)
            if (elapsed % 2) == 0:
                _LCD.setTextColor(_RED, _BLACK)
                _LCD.drawString("* REC", 8, _CONTENT_Y + 14)
            _LCD.setTextColor(_CREAM, _BLACK)
            t_str = "{:d}s / {:d}s max".format(elapsed, MAX_SECONDS)
            _LCD.drawString(t_str, (_W - _LCD.textWidth(t_str)) // 2, _CONTENT_Y + 40)
            _draw_hints("ENTER stop   ESC discard")

            # Wait for chunk to finish, polling for key input
            stop = False
            while True:
                kb.tick()
                intent, _ = _key_intent(kb.get_key())
                if intent == "quit":
                    discard = True
                    stop    = True
                    break
                if intent == "enter":
                    stop = True
                    break
                try:
                    if not M5.Mic.isRecording():
                        break
                except Exception:
                    break
                time.sleep_ms(30)

            try:
                M5.Mic.end()
            except Exception:
                pass

            if discard:
                break

            f.write(chunk)
            n_chunks += 1

            if stop or elapsed >= MAX_SECONDS:
                break

            # Re-arm mic for next chunk
            try:
                M5.Mic.begin()
            except Exception:
                break

    finally:
        f.flush()
        # Fix WAV header sizes
        data_bytes = n_chunks * _CHUNK_SAMPLES * 2
        try:
            f.seek(4)
            f.write(struct.pack("<I", data_bytes + 36))
            f.seek(40)
            f.write(struct.pack("<I", data_bytes))
        except Exception:
            pass
        f.close()

    gc.collect()

    if discard or n_chunks == 0:
        try:
            os.remove(path)
        except Exception:
            pass
        return None

    return path

# ── Sync screen ───────────────────────────────────────────────────────────────

def _do_sync(http):
    """Transcribe all pending WAVs and post to Memos. Returns (ok, fail)."""
    pending = _pending()
    total   = len(pending)
    ok = fail = 0

    for i, wav_path in enumerate(pending):
        fname = wav_path.rsplit("/", 1)[-1]
        _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
        _set_font()
        _LCD.setTextSize(1)
        _LCD.setTextColor(_BLUE, _BLACK)
        prog = "Syncing {}/{}".format(i + 1, total)
        _LCD.drawString(prog, (_W - _LCD.textWidth(prog)) // 2, _CONTENT_Y + 14)
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        _LCD.drawString(fname, (_W - _LCD.textWidth(fname)) // 2, _CONTENT_Y + 34)

        try:
            text = _transcribe(http, wav_path)
            if text:
                _post_memo(http, "[voice] " + text)
            try:
                os.remove(wav_path)
            except Exception:
                pass
            ok += 1
        except Exception as e:
            fail += 1
            # Show error for 3 seconds so user can read it
            _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
            _set_font()
            _LCD.setTextSize(1)
            _LCD.setTextColor(_RED, _BLACK)
            _LCD.drawString("Transcribe error:", 6, _CONTENT_Y + 14)
            _LCD.setTextColor(_YELLOW, _BLACK)
            err = str(e)
            _LCD.drawString(err[:28], 6, _CONTENT_Y + 32)
            if len(err) > 28:
                _LCD.drawString(err[28:56], 6, _CONTENT_Y + 50)
            time.sleep_ms(4000)

        gc.collect()

    return ok, fail

# ── Main ──────────────────────────────────────────────────────────────────────

def run():
    _set_font()
    kb = MatrixKeyboard()
    time.sleep_ms(400)

    try:
        while True:
            wifi_ok = _is_wifi()
            _init_storage()
            n_pend  = len(_pending())

            _LCD.fillScreen(_BLACK)
            _draw_header("Voice Memo", wifi_ok)
            _set_font()
            _LCD.setTextSize(1)
            _LCD.setTextColor(_CREAM, _BLACK)
            _LCD.drawString("1  Record voice memo",                   10, _CONTENT_Y + 12)
            _LCD.drawString("2  Sync pending  ({})".format(n_pend),   10, _CONTENT_Y + 30)
            if not wifi_ok:
                _LCD.setTextColor(_GRAY_MID, _BLACK)
                _LCD.drawString("   (no WiFi -- saves to queue)",     10, _CONTENT_Y + 46)
            _draw_hints("1/2 choose   Q exit")

            action = None
            while action is None:
                kb.tick()
                intent, ch = _key_intent(kb.get_key())
                if intent == "quit":
                    action = "q"
                elif intent == "char" and ch in ("1", "2"):
                    action = ch
                else:
                    time.sleep_ms(20)

            if action == "q":
                break

            # ── Record ────────────────────────────────────────────────────────
            elif action == "1":
                try:
                    wav_path = _do_record(kb)
                except Exception as e:
                    _LCD.fillScreen(_BLACK)
                    _draw_header("Voice Memo", _is_wifi())
                    _center_text("Record error:", _RED)
                    _center_text(str(e)[:30], _YELLOW, 1)
                    time.sleep_ms(3000)
                    wav_path = None
                if wav_path is None:
                    continue

                wifi_ok = _is_wifi()
                _LCD.fillScreen(_BLACK)
                _draw_header("Voice Memo", wifi_ok)
                n_now = len(_pending())

                if wifi_ok:
                    _center_text("Saved! WiFi ready.", _GREEN)
                    _center_text("ENTER to transcribe now", _GRAY_MID, 1)
                    _draw_hints("ENTER sync now   Q skip")
                else:
                    _center_text("Saved ({} pending)".format(n_now), _CREAM)
                    _center_text("Sync when WiFi connects", _GRAY_MID, 1)
                    _draw_hints("any key to continue")

                # Offer immediate sync if WiFi is up
                t0 = time.ticks_ms()
                do_sync = False
                while time.ticks_diff(time.ticks_ms(), t0) < 5000:
                    kb.tick()
                    intent, _ = _key_intent(kb.get_key())
                    if intent is not None:
                        if intent == "enter" and wifi_ok:
                            do_sync = True
                        break
                    time.sleep_ms(40)

                if not do_sync:
                    continue
                action = "2"

            # ── Sync ──────────────────────────────────────────────────────────
            if action == "2":
                wifi_ok = _is_wifi()
                http    = _http()
                _LCD.fillScreen(_BLACK)
                _draw_header("Voice Memo", wifi_ok)

                if not wifi_ok or http is None:
                    _center_text("No WiFi", _RED)
                    time.sleep_ms(1500)
                    continue

                if not PROXY_URL:
                    _center_text("Set PROXY_URL first", _RED)
                    time.sleep_ms(2000)
                    continue

                if not _pending():
                    _center_text("No pending memos", _GRAY_MID)
                    time.sleep_ms(1500)
                    continue

                _draw_hints("syncing...")
                ok, fail = _do_sync(http)

                _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
                if fail == 0:
                    _center_text("Done! {} posted".format(ok), _GREEN)
                else:
                    _center_text("{} ok  {} failed".format(ok, fail), _YELLOW)
                _draw_hints("any key to continue")
                time.sleep_ms(2500)
                gc.collect()

    finally:
        try:
            _LCD.fillScreen(_BLACK)
        except Exception:
            pass
        time.sleep_ms(200)
        machine.reset()


run()
