"""Voice Memo for Cardputer-Adv — record, then upload to the proxy.

The proxy at PROXY_URL transcribes via Whisper and posts to Memos itself,
so the device only ever does one HTTP round trip per recording.

### Controls
  ENTER      Start recording (press again to stop)
  ESC / Q    Exit to launcher
"""

import gc
import os
import struct
import time

import M5
import machine
from hardware import MatrixKeyboard

# ── Configuration ─────────────────────────────────────────────────────────────

PROXY_URL   = "http://w.mwh-b.com"   # proxy holds Whisper + Memos credentials
SAMPLE_RATE = 8000
MAX_SECONDS = 120
MEMO_DIR    = "/sd/voice_memos"      # overridden to /flash if no SD card

# ── SD SPI pins (Cardputer) ───────────────────────────────────────────────────

_SD_SCK, _SD_MOSI, _SD_MISO, _SD_CS = 40, 14, 39, 12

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
_W, _H = 240, 135
_HDR_H, _HINT_H = 21, 18
_CONTENT_Y = _HDR_H
_CONTENT_H = _H - _HDR_H - _HINT_H
_HINT_Y    = _H - _HINT_H

# ── Key intent ────────────────────────────────────────────────────────────────

def _key_intent(k):
    if k is None:
        return None
    if isinstance(k, int):
        if k == 0x1B:                  return "quit"
        if k in (0x0A, 0x0D):          return "enter"
        if 0x20 <= k <= 0x7E and chr(k).lower() == "q": return "quit"
        return None
    if isinstance(k, str) and k:
        c = k[0]
        if c in ("\r", "\n"):          return "enter"
        if c == "\x1b" or c.lower() == "q": return "quit"
    return None

# ── Storage (SD with /flash fallback) ────────────────────────────────────────

_sd_mounted = False

def _init_storage():
    global _sd_mounted, MEMO_DIR

    if not _sd_mounted:
        try:
            os.listdir("/sd")
            _sd_mounted = True
        except OSError:
            pass

    if not _sd_mounted:
        try:
            from machine import SoftSPI, Pin, SDCard
            spi = SoftSPI(baudrate=1000000,
                          sck=Pin(_SD_SCK), mosi=Pin(_SD_MOSI), miso=Pin(_SD_MISO))
            sd  = SDCard(spi=spi, cs=Pin(_SD_CS))
            os.mount(os.VfsFat(sd), "/sd")
            _sd_mounted = True
        except OSError:
            _sd_mounted = True     # EBUSY = already mounted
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

# ── Pending queue ─────────────────────────────────────────────────────────────

def _pending():
    d = _init_storage()
    try:
        return ["{}/{}".format(d, w) for w in sorted(os.listdir(d)) if w.endswith(".wav")]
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

# ── WiFi ──────────────────────────────────────────────────────────────────────

def _is_wifi():
    try:
        import network
        return network.WLAN(network.STA_IF).isconnected()
    except Exception:
        return False

# ── Upload ────────────────────────────────────────────────────────────────────

def _upload(wav_path):
    """Stream a WAV to the proxy. The proxy transcribes and posts to Memos."""
    import socket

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
    try:
        sock.connect(addr)
        sock.write(req)
        buf = bytearray(1024)
        with open(wav_path, "rb") as f:
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                sock.write(memoryview(buf)[:n])
        # Read just enough to get the status line — body is short text we don't need.
        head = b""
        while b"\r\n" not in head:
            d = sock.read(128)
            if not d:
                break
            head += d
            if len(head) > 256:
                break
    finally:
        try:
            sock.close()
        except Exception:
            pass

    status_line = head.split(b"\r\n", 1)[0].decode("utf-8", "replace")
    if " 200 " not in status_line:
        raise RuntimeError(status_line[:60])

# ── UI ────────────────────────────────────────────────────────────────────────

def _set_font():
    try:
        _LCD.setFont(_LCD.FONTS.DejaVu9)
    except Exception:
        pass

def _draw_header(wifi_ok):
    _LCD.fillRect(0, 0, _W, 20, _DARK)
    _LCD.fillRect(0, 20, _W, 1, _ORANGE)
    _set_font()
    _LCD.setTextSize(1)
    _LCD.setTextColor(_ORANGE, _DARK)
    _LCD.drawString("Voice Memo", 6, 5)
    label, color = ("WIFI", _GREEN) if wifi_ok else ("OFFLINE", _GRAY_MID)
    _LCD.setTextColor(color, _DARK)
    _LCD.drawString(label, _W - _LCD.textWidth(label) - 6, 5)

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

# ── Record ────────────────────────────────────────────────────────────────────

_CHUNK_SAMPLES = SAMPLE_RATE // 2   # 0.5 s per chunk = 8 KB at 8 kHz 16-bit

def _record(kb):
    """Record straight to a WAV on disk. Returns path on success, else None."""
    _init_storage()
    wifi_ok = _is_wifi()

    try:
        chunk = bytearray(_CHUNK_SAMPLES * 2)
    except MemoryError:
        _LCD.fillScreen(_BLACK)
        _draw_header(wifi_ok)
        _center_text("Not enough RAM", _RED)
        time.sleep_ms(2000)
        return None

    # Mute speaker — it shares the I2S bus with the mic.
    for fn in (lambda: M5.Speaker.setVolume(0), lambda: M5.Speaker.end()):
        try:
            fn()
        except Exception:
            pass

    try:
        M5.Mic.begin()
    except Exception as e:
        _center_text("Mic error", _RED)
        _center_text(str(e)[:28], _YELLOW, 1)
        time.sleep_ms(2000)
        return None

    path     = _next_name()
    start_ms = time.ticks_ms()
    n_chunks = 0
    discard  = False

    try:
        f = open(path, "wb")
    except Exception as e:
        M5.Mic.end()
        _center_text("File open failed", _RED)
        _center_text(str(e)[:26], _YELLOW, 1)
        time.sleep_ms(2000)
        return None

    # WAV header (sizes patched on close)
    brate = SAMPLE_RATE * 2
    f.write(b"RIFF"); f.write(struct.pack("<I", 0))
    f.write(b"WAVE"); f.write(b"fmt ")
    f.write(struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, brate, 2, 16))
    f.write(b"data"); f.write(struct.pack("<I", 0))

    try:
        while True:
            elapsed = time.ticks_diff(time.ticks_ms(), start_ms) // 1000

            # M5.Mic.record() is a one-shot async DMA capture; the I2S driver
            # must be re-armed via end()/begin() between calls or subsequent
            # buffers come back silent (and Whisper hallucinates "you").
            M5.Mic.record(chunk, _CHUNK_SAMPLES, SAMPLE_RATE)

            _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
            _set_font(); _LCD.setTextSize(1)
            if (elapsed % 2) == 0:
                _LCD.setTextColor(_RED, _BLACK)
                _LCD.drawString("* REC", 8, _CONTENT_Y + 14)
            _LCD.setTextColor(_CREAM, _BLACK)
            t_str = "{}s / {}s".format(elapsed, MAX_SECONDS)
            _LCD.drawString(t_str, (_W - _LCD.textWidth(t_str)) // 2, _CONTENT_Y + 40)
            _draw_hints("ENTER stop   ESC discard")

            stop = False
            while True:
                kb.tick()
                intent = _key_intent(kb.get_key())
                if intent == "quit":
                    discard = True; stop = True; break
                if intent == "enter":
                    stop = True; break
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

            try:
                M5.Mic.begin()
            except Exception:
                break

    finally:
        try:
            M5.Mic.end()
        except Exception:
            pass
        f.flush()
        data_bytes = n_chunks * _CHUNK_SAMPLES * 2
        try:
            f.seek(4);  f.write(struct.pack("<I", data_bytes + 36))
            f.seek(40); f.write(struct.pack("<I", data_bytes))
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

# ── Sync ──────────────────────────────────────────────────────────────────────

def _sync():
    """Upload every pending WAV. Returns (ok, fail)."""
    pending = _pending()
    total   = len(pending)
    ok = fail = 0

    for i, wav_path in enumerate(pending):
        fname = wav_path.rsplit("/", 1)[-1]
        _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
        _set_font(); _LCD.setTextSize(1)
        _LCD.setTextColor(_BLUE, _BLACK)
        prog = "Uploading {}/{}".format(i + 1, total)
        _LCD.drawString(prog, (_W - _LCD.textWidth(prog)) // 2, _CONTENT_Y + 14)
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        _LCD.drawString(fname, (_W - _LCD.textWidth(fname)) // 2, _CONTENT_Y + 34)

        try:
            gc.collect()
            _upload(wav_path)
            try:
                os.remove(wav_path)
            except Exception:
                pass
            ok += 1
        except Exception as e:
            fail += 1
            _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
            _set_font(); _LCD.setTextSize(1)
            _LCD.setTextColor(_RED, _BLACK)
            _LCD.drawString("Upload error:", 6, _CONTENT_Y + 14)
            _LCD.setTextColor(_YELLOW, _BLACK)
            err = str(e)
            _LCD.drawString(err[:28], 6, _CONTENT_Y + 32)
            if len(err) > 28:
                _LCD.drawString(err[28:56], 6, _CONTENT_Y + 50)
            time.sleep_ms(3000)

        gc.collect()

    return ok, fail

# ── Main ──────────────────────────────────────────────────────────────────────

def run():
    _set_font()
    kb = MatrixKeyboard()
    time.sleep_ms(400)

    try:
        # Auto-sync any leftover memos at launch.
        if _is_wifi() and _pending():
            _LCD.fillScreen(_BLACK)
            _draw_header(True)
            _sync()

        while True:
            wifi_ok = _is_wifi()
            n_pend  = len(_pending())

            _LCD.fillScreen(_BLACK)
            _draw_header(wifi_ok)
            _center_text("ENTER to record", _CREAM)
            if n_pend:
                _center_text("{} pending in queue".format(n_pend), _YELLOW, 1)
            elif not wifi_ok:
                _center_text("Offline — will queue", _GRAY_MID, 1)
            _draw_hints("ENTER record   Q exit")

            intent = None
            while intent is None:
                kb.tick()
                intent = _key_intent(kb.get_key())
                if intent is None:
                    time.sleep_ms(20)

            if intent == "quit":
                break
            if intent != "enter":
                continue

            wav_path = _record(kb)
            if wav_path is None:
                continue

            wifi_ok = _is_wifi()
            _LCD.fillScreen(_BLACK)
            _draw_header(wifi_ok)
            if not wifi_ok:
                _center_text("Saved to queue", _CREAM)
                _center_text("({} pending)".format(len(_pending())), _GRAY_MID, 1)
                _draw_hints("any key to continue")
                time.sleep_ms(1500)
                continue

            _center_text("Uploading...", _BLUE)
            _draw_hints("syncing...")
            ok, fail = _sync()
            _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
            if fail == 0:
                _center_text("Done! {} uploaded".format(ok), _GREEN)
            else:
                _center_text("{} ok  {} failed".format(ok, fail), _YELLOW)
            _draw_hints("any key to continue")
            time.sleep_ms(1500)
            gc.collect()

    finally:
        try:
            _LCD.fillScreen(_BLACK)
        except Exception:
            pass
        time.sleep_ms(200)
        machine.reset()


run()
