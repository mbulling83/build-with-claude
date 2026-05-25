"""WiFi Connector for Cardputer-Adv.

Scans nearby networks, lets you pick one with the arrow keys, type the
password on the QWERTY keyboard, and connects. Shows the assigned IP on
success.

### Controls — network list
  ; , W     scroll up
  . / S     scroll down
  ENTER     select highlighted network
  Q / ESC   exit

### Controls — password entry
  (type)    append character to password
  BKSP      delete last character  (0x08 or 0x7F)
  ENTER     attempt connection
  ESC       back to network list

### Controls — result screen
  ENTER     back to network list (try again or pick another)
  Q / ESC   exit to launcher

### Layout (240×135)
  Header   y=0..19   "WIFI CONNECT" title
  Hairline y=20      orange
  Content  y=21..116 state-dependent
  Hints    y=117..134 context key legend
"""

import time

import M5
import machine
from hardware import MatrixKeyboard

# ── Palette ────────────────────────────────────────────────────────────────────
_BLACK    = 0x000000
_ORANGE   = 0xCC785C
_CREAM    = 0xF0EEE6
_DARK     = 0x1F1F1F
_GRAY_MID = 0x777777
_GREEN    = 0x4CAF50
_RED      = 0xE53935
_YELLOW   = 0xF5A623

_LCD = M5.Lcd
_W   = 240
_H   = 135

# ── Layout constants ───────────────────────────────────────────────────────────
_HEADER_H   = 21          # header band + 1 px hairline
_HINT_H     = 18
_CONTENT_Y  = _HEADER_H
_CONTENT_H  = _H - _HEADER_H - _HINT_H   # 96 px
_HINT_Y     = _H - _HINT_H

_MAX_VISIBLE = 4                          # network rows on screen at once
_ROW_H       = _CONTENT_H // _MAX_VISIBLE # 24 px

# ── App states ─────────────────────────────────────────────────────────────────
_SCANNING   = 0
_SELECT     = 1
_PASSWORD   = 2
_CONNECTING = 3
_RESULT     = 4

# ── Connect timeout ────────────────────────────────────────────────────────────
_CONNECT_TIMEOUT_MS = 12000


# ── Helpers ────────────────────────────────────────────────────────────────────

def _set_font():
    try:
        _LCD.setFont(_LCD.FONTS.DejaVu9)
    except Exception as e:
        print("wifi: setFont:", e)


def _draw_header():
    _LCD.fillRect(0, 0, _W, 20, _DARK)
    _LCD.fillRect(0, 20, _W, 1, _ORANGE)
    _LCD.setTextSize(1)
    _LCD.setTextColor(_ORANGE, _DARK)
    _LCD.drawString("WIFI CONNECT", 6, 5)


def _draw_hints(hint):
    _LCD.fillRect(0, _HINT_Y, _W, _HINT_H, _DARK)
    _LCD.setTextSize(1)
    _LCD.setTextColor(_GRAY_MID, _DARK)
    x = (_W - _LCD.textWidth(hint)) // 2
    if x < 4:
        x = 4
    _LCD.drawString(hint, x, _HINT_Y + 4)


def _draw_signal_bars(x, y, rssi, bg):
    """Draw three vertical bars at (x, y) coloured by signal strength.

    Each bar is 4 px wide, 2 px apart, max height 12 px. Bars fill from
    the bottom up so bar-0 is the shortest (always drawn) and bar-2 the
    tallest (only when signal is excellent).
    """
    bar_w  = 4
    bar_gap = 2
    max_h  = 12

    if rssi is None or rssi >= 0:
        # Unknown / bogus — draw three grey bars
        for i in range(3):
            bx = x + i * (bar_w + bar_gap)
            _LCD.fillRect(bx, y, bar_w, max_h, _GRAY_MID)
        return

    if rssi >= -55:
        heights = (4, 8, 12)
        color   = _GREEN
    elif rssi >= -67:
        heights = (4, 8, 0)
        color   = _GREEN
    elif rssi >= -75:
        heights = (4, 0, 0)
        color   = _YELLOW
    else:
        heights = (0, 0, 0)
        color   = _RED

    for i, h in enumerate(heights):
        bx = x + i * (bar_w + bar_gap)
        # empty bar background
        _LCD.fillRect(bx, y, bar_w, max_h, _GRAY_MID)
        if h:
            _LCD.fillRect(bx, y + max_h - h, bar_w, h, color)


def _clip(s, max_chars):
    return s if len(s) <= max_chars else s[:max_chars - 1] + "~"


# ── Screen renderers ───────────────────────────────────────────────────────────

def _draw_scanning():
    _LCD.fillScreen(_BLACK)
    _draw_header()
    _LCD.setTextSize(1)
    _LCD.setTextColor(_CREAM, _BLACK)
    msg = "Scanning for networks..."
    _LCD.drawString(msg, (_W - _LCD.textWidth(msg)) // 2, 62)
    _draw_hints("please wait")


def _draw_net_list(nets, cursor, scroll_top):
    """Repaint the content area and update the hints bar."""
    _LCD.fillRect(0, _CONTENT_Y, _W, _CONTENT_H, _BLACK)
    _LCD.setTextSize(1)

    visible = nets[scroll_top: scroll_top + _MAX_VISIBLE]
    for i, (ssid, rssi, secured) in enumerate(visible):
        abs_i = scroll_top + i
        row_y = _CONTENT_Y + i * _ROW_H

        is_sel = abs_i == cursor
        bg     = _DARK if is_sel else _BLACK
        _LCD.fillRect(0, row_y, _W, _ROW_H, bg)

        _draw_signal_bars(6, row_y + 6, rssi, bg)

        lock_color = _ORANGE if secured else _GRAY_MID
        _LCD.setTextColor(lock_color, bg)
        _LCD.drawString("*" if secured else " ", 28, row_y + 7)

        ssid_color = _ORANGE if is_sel else _CREAM
        _LCD.setTextColor(ssid_color, bg)
        _LCD.drawString(_clip(ssid, 22), 38, row_y + 7)

    # Build a dynamic hint that shows scroll availability
    above = scroll_top > 0
    below = scroll_top + _MAX_VISIBLE < len(nets)
    total = len(nets)
    pos   = "{}/{}".format(cursor + 1, total)

    if above and below:
        scroll_hint = "^ v scroll({})".format(pos)
    elif above:
        scroll_hint = "^ scroll({})".format(pos)
    elif below:
        scroll_hint = "v more({})".format(pos)
    else:
        scroll_hint = pos

    _draw_hints("{} ; . ENTER pick  R scan  Q exit".format(scroll_hint))


def _draw_select_screen(nets, cursor, scroll_top):
    _LCD.fillScreen(_BLACK)
    _draw_header()
    if not nets:
        _LCD.setTextSize(1)
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        msg = "No networks found"
        _LCD.drawString(msg, (_W - _LCD.textWidth(msg)) // 2, 62)
        _draw_hints("ENTER rescan   R scan   Q exit")
    else:
        _draw_net_list(nets, cursor, scroll_top)


def _draw_password_screen(ssid, pw, err=None):
    _LCD.fillScreen(_BLACK)
    _draw_header()
    _LCD.setTextSize(1)

    y = _CONTENT_Y + 8
    _LCD.setTextColor(_GRAY_MID, _BLACK)
    _LCD.drawString("Network:", 8, y)
    _LCD.setTextColor(_CREAM, _BLACK)
    _LCD.drawString(_clip(ssid, 20), 8 + _LCD.textWidth("Network: "), y)

    y += 20
    _LCD.setTextColor(_GRAY_MID, _BLACK)
    _LCD.drawString("Password:", 8, y)

    y += 18
    # Input box
    box_h = 20
    _LCD.fillRect(8, y, _W - 16, box_h, _DARK)
    _LCD.setTextColor(_CREAM, _DARK)
    disp = pw if len(pw) <= 25 else "..." + pw[-22:]
    _LCD.drawString(disp + "_", 12, y + 5)

    if err:
        y += box_h + 6
        _LCD.setTextColor(_RED, _BLACK)
        _LCD.drawString(_clip(err, 32), 8, y)

    _draw_hints("ENTER connect   ESC back   BKSP del")


def _draw_connecting(ssid):
    _LCD.fillScreen(_BLACK)
    _draw_header()
    _LCD.setTextSize(1)
    _LCD.setTextColor(_GRAY_MID, _BLACK)
    msg = "Connecting to:"
    _LCD.drawString(msg, (_W - _LCD.textWidth(msg)) // 2, 52)
    _LCD.setTextColor(_ORANGE, _BLACK)
    s = _clip(ssid, 26)
    _LCD.drawString(s, (_W - _LCD.textWidth(s)) // 2, 68)
    _draw_hints("please wait...")


def _draw_result(ok, ssid, detail):
    _LCD.fillScreen(_BLACK)
    _draw_header()
    _LCD.setTextSize(1)

    y = _CONTENT_Y + 12

    if ok:
        _LCD.setTextColor(_GREEN, _BLACK)
        msg = "Connected!"
        _LCD.drawString(msg, (_W - _LCD.textWidth(msg)) // 2, y)
        y += 22
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        _LCD.drawString("SSID:", 8, y)
        _LCD.setTextColor(_CREAM, _BLACK)
        _LCD.drawString(_clip(ssid, 20), 8 + _LCD.textWidth("SSID: "), y)
        y += 18
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        _LCD.drawString("IP:", 8, y)
        _LCD.setTextColor(_CREAM, _BLACK)
        _LCD.drawString(str(detail), 8 + _LCD.textWidth("IP: "), y)
    else:
        _LCD.setTextColor(_RED, _BLACK)
        msg = "Connection failed"
        _LCD.drawString(msg, (_W - _LCD.textWidth(msg)) // 2, y)
        y += 22
        _LCD.setTextColor(_GRAY_MID, _BLACK)
        _LCD.drawString("SSID:", 8, y)
        _LCD.setTextColor(_CREAM, _BLACK)
        _LCD.drawString(_clip(ssid, 20), 8 + _LCD.textWidth("SSID: "), y)
        y += 18
        _LCD.setTextColor(_RED, _BLACK)
        _LCD.drawString(_clip(str(detail), 30), 8, y)

    _draw_hints("ENTER try again   Q exit")


# ── WiFi operations ────────────────────────────────────────────────────────────

def _do_scan():
    """Scan and return list of (ssid, rssi, secured), strongest first.

    De-duplicates by SSID, keeping the strongest RSSI seen. Skips
    hidden (empty SSID) networks.

    Cycles the STA interface off then on before scanning. The boot
    wifi_event auto-connect leaves the radio in an associated state;
    on this firmware, scan() returns [] while associated without a
    full interface reset.
    """
    import network as _net
    sta = _net.WLAN(_net.STA_IF)

    # Full cycle: deactivate → reactivate so the radio is in a clean
    # idle state rather than associated/connecting from the boot connect.
    sta.active(False)
    time.sleep_ms(300)
    sta.active(True)
    time.sleep_ms(1000)  # let the chip fully wake before scan

    # Two passes with a gap gives better channel coverage than one long scan.
    # The ESP32 scans all channels sequentially; a second pass catches networks
    # whose beacon happened to land between channel slots on the first pass.
    all_raw = []
    for _ in range(2):
        all_raw += sta.scan()  # (ssid_bytes, bssid, channel, rssi, authmode, hidden)
        time.sleep_ms(600)

    seen = {}
    for entry in all_raw:
        ssid_bytes = entry[0]
        rssi       = entry[3]
        authmode   = entry[4]
        try:
            ssid = ssid_bytes.decode("utf-8")
        except Exception:
            try:
                ssid = ssid_bytes.decode("latin-1")
            except Exception:
                ssid = repr(ssid_bytes)
        if not ssid:
            continue  # skip hidden (no-broadcast) networks
        secured = authmode != 0
        # Keep the best RSSI seen for each SSID across both passes
        if ssid not in seen or rssi > seen[ssid][0]:
            seen[ssid] = (rssi, secured)

    result = [(s, v[0], v[1]) for s, v in seen.items()]
    result.sort(key=lambda x: -x[1])
    return result


_CREDS_PATH = "/flash/wifi_creds.json"


def _save_creds(ssid, password):
    """Persist credentials so the launcher reconnects on next boot."""
    import json
    try:
        with open(_CREDS_PATH, "w") as f:
            json.dump({"ssid": ssid, "password": password}, f)
    except Exception as e:
        print("wifi: save creds:", e)


def _do_connect(ssid, password):
    """Connect to ssid with password. Returns (ok, ip_or_error_str)."""
    import network as _net

    sta = _net.WLAN(_net.STA_IF)
    if not sta.active():
        sta.active(True)

    if sta.isconnected():
        sta.disconnect()
        time.sleep_ms(500)

    try:
        sta.connect(ssid, password)
    except Exception as e:
        return False, "connect: {}".format(e)

    t0 = time.ticks_ms()
    while not sta.isconnected():
        if time.ticks_diff(time.ticks_ms(), t0) > _CONNECT_TIMEOUT_MS:
            return False, "timed out"
        time.sleep_ms(200)

    ip = sta.ifconfig()[0]
    _save_creds(ssid, password)
    return True, ip


# ── Key normalizers ────────────────────────────────────────────────────────────

def _nav_intent(k):
    """Normalise key for SELECT state → 'up'/'down'/'enter'/'scan'/'exit'/None."""
    if k is None:
        return None
    if isinstance(k, int):
        if k == 0x1B:
            return "exit"
        if k in (0x0A, 0x0D):
            return "enter"
        if 0x20 <= k <= 0x7E:
            k = chr(k)
        else:
            return None
    if not isinstance(k, str) or not k:
        return None
    ch = k.lower()
    if ch in (";", ",", "w"):
        return "up"
    if ch in (".", "/", "s"):
        return "down"
    if ch == "q":
        return "exit"
    if ch == "r":
        return "scan"
    if ch in ("\r", "\n"):
        return "enter"
    return None


def _pw_intent(k):
    """Normalise key for PASSWORD state → ('esc'/'enter'/'back'/'char', ch)."""
    if k is None:
        return None, None
    if isinstance(k, int):
        if k == 0x1B:
            return "esc", None
        if k in (0x0A, 0x0D):
            return "enter", None
        if k in (0x08, 0x7F):
            return "back", None
        if 0x20 <= k <= 0x7E:
            return "char", chr(k)
        return None, None
    if not isinstance(k, str) or not k:
        return None, None
    c = k[0]
    if c in ("\r", "\n"):
        return "enter", None
    if 0x20 <= ord(c) <= 0x7E:
        return "char", c
    return None, None


def _result_intent(k):
    """Normalise key for RESULT state → 'exit'/'retry'/None."""
    if k is None:
        return None
    if isinstance(k, int):
        if k == 0x1B:
            return "exit"
        if k in (0x0A, 0x0D):
            return "retry"
        if 0x20 <= k <= 0x7E:
            k = chr(k)
        else:
            return None
    if not isinstance(k, str) or not k:
        return None
    ch = k.lower()
    if ch == "q":
        return "exit"
    if ch in ("\r", "\n"):
        return "retry"
    return None


# ── Main loop ──────────────────────────────────────────────────────────────────

def run():
    _set_font()

    state      = _SCANNING
    nets       = []
    cursor     = 0
    scroll_top = 0
    sel_ssid   = ""
    password   = ""
    pw_err     = None

    kb = MatrixKeyboard()
    time.sleep_ms(400)  # absorb the launcher's Enter press

    try:
        while True:

            # ── Scanning ───────────────────────────────────────────────────
            if state == _SCANNING:
                _draw_scanning()
                try:
                    nets = _do_scan()
                except Exception as e:
                    print("wifi: scan error:", e)
                    nets = []
                cursor     = 0
                scroll_top = 0
                state      = _SELECT
                _draw_select_screen(nets, cursor, scroll_top)

            # ── Network list ───────────────────────────────────────────────
            elif state == _SELECT:
                kb.tick()
                k      = kb.get_key()
                intent = _nav_intent(k)

                if intent == "exit":
                    return

                elif intent == "scan":
                    state = _SCANNING

                elif intent == "enter":
                    if not nets:
                        state = _SCANNING  # no networks — re-scan
                    else:
                        sel_ssid = nets[cursor][0]
                        password = ""
                        pw_err   = None
                        state    = _PASSWORD
                        _draw_password_screen(sel_ssid, password)

                elif intent == "up" and nets:
                    if cursor > 0:
                        cursor -= 1
                        if cursor < scroll_top:
                            scroll_top = cursor
                        _draw_net_list(nets, cursor, scroll_top)

                elif intent == "down" and nets:
                    if cursor < len(nets) - 1:
                        cursor += 1
                        if cursor >= scroll_top + _MAX_VISIBLE:
                            scroll_top = cursor - _MAX_VISIBLE + 1
                        _draw_net_list(nets, cursor, scroll_top)

                time.sleep_ms(40)

            # ── Password entry ─────────────────────────────────────────────
            elif state == _PASSWORD:
                kb.tick()
                k              = kb.get_key()
                intent, pw_ch  = _pw_intent(k)
                redraw         = False

                if intent == "esc":
                    state = _SELECT
                    _draw_select_screen(nets, cursor, scroll_top)

                elif intent == "enter":
                    _draw_connecting(sel_ssid)
                    ok, detail = _do_connect(sel_ssid, password)
                    state      = _RESULT
                    _draw_result(ok, sel_ssid, detail)

                elif intent == "back":
                    if password:
                        password = password[:-1]
                        redraw   = True

                elif intent == "char" and pw_ch:
                    password += pw_ch
                    redraw    = True

                if redraw:
                    _draw_password_screen(sel_ssid, password, pw_err)

                time.sleep_ms(40)

            # ── Result ─────────────────────────────────────────────────────
            elif state == _RESULT:
                kb.tick()
                k      = kb.get_key()
                intent = _result_intent(k)

                if intent == "exit":
                    return

                elif intent == "retry":
                    pw_err = None
                    state  = _SELECT
                    _draw_select_screen(nets, cursor, scroll_top)

                time.sleep_ms(40)

    finally:
        try:
            _LCD.fillScreen(_BLACK)
        except Exception as e:
            print("wifi: clear:", e)
        time.sleep_ms(200)
        machine.reset()


run()
