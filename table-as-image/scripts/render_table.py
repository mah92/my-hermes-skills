# -*- coding: utf-8 -*-
"""RTL/LTR table -> crisp PNG.

Geometry is computed ONCE (row tops stored), so separators can never drift
into the text on long tables. Row separators are OFF by default (see
DRAW_ROW_LINES) because a 3px strip drawn after the glyphs can shave the
descenders; alternating row shading already separates the rows.

Usage (as a module):
    from render_table import render, send_bale
    p = render(HEADERS, ROWS, COLS, TITLE, FOOTER, "/tmp/table.png")
    send_bale(p, "<chat_id>", "caption")
"""
from PIL import Image, ImageDraw, ImageFont

FONT_DIR_FA = "/home/oem/.fonts/vazir/misc/Farsi-Digits/fonts/ttf/"
FONT_SYMBOL = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

def render(HEADERS, ROWS, COLS, TITLE, FOOTER, out="/tmp/table.png", rtl=True,
           BODY_SZ=26, HDR_SZ=28, TITLE_SZ=38, FOOT_SZ=20,
           PAD_X=18, PAD_Y=16, SCALE=2, DRAW_ROW_LINES=False,
           SHADE_TOP_ROWS=0, GRID=(120, 150, 140), GREEN=(16, 74, 63)):
    LINE = 3
    if rtl:
        f_body = ImageFont.truetype(FONT_DIR_FA + "Vazirmatn-FD-Regular.ttf", BODY_SZ)
        f_head = ImageFont.truetype(FONT_DIR_FA + "Vazirmatn-FD-Bold.ttf", HDR_SZ)
        f_title = ImageFont.truetype(FONT_DIR_FA + "Vazirmatn-FD-Bold.ttf", TITLE_SZ)
        f_foot = ImageFont.truetype(FONT_DIR_FA + "Vazirmatn-FD-Regular.ttf", FOOT_SZ)
        TXT = dict(direction="rtl", language="fa")
    else:
        D = "/usr/share/fonts/truetype/dejavu/"
        f_body = ImageFont.truetype(D + "DejaVuSans.ttf", BODY_SZ)
        f_head = ImageFont.truetype(D + "DejaVuSans-Bold.ttf", HDR_SZ)
        f_title = ImageFont.truetype(D + "DejaVuSans-Bold.ttf", TITLE_SZ)
        f_foot = ImageFont.truetype(D + "DejaVuSans.ttf", FOOT_SZ)
        TXT = {}
    # ★ (U+2605) is missing from Vazirmatn -> render symbol cells with DejaVu
    f_sym = ImageFont.truetype(FONT_SYMBOL, BODY_SZ + 4)

    def wrap(draw, text, font, max_w):
        words, lines, cur = text.split(" "), [], ""
        for w in words:
            trial = (cur + " " + w).strip()
            if draw.textlength(trial, font=font, **TXT) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur); cur = w
        return lines + ([cur] if cur else [])

    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    cells, rhs = [], []
    for r in ROWS:
        crow, h = [], 0
        for i, c in enumerate(r):
            lines = []
            for part in str(c).split("\n"):
                lines += wrap(probe, part, f_body, COLS[i] - PAD_X * 2)
            crow.append(lines)
            h = max(h, len(lines) * (BODY_SZ + 9) + PAD_Y * 2)
        cells.append(crow); rhs.append(h)

    HDR_H = HDR_SZ + PAD_Y * 2
    TITLE_H = TITLE_SZ + 36
    body_h = sum(rhs)
    probe2 = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    foot_lines = wrap(probe2, FOOTER, f_foot, sum(COLS) + LINE * (len(COLS) - 1) - 70)
    FOOT_H = 32 + len(foot_lines) * (FOOT_SZ + 7)
    W = sum(COLS) + LINE * (len(COLS) + 1)
    H = TITLE_H + HDR_H + body_h + FOOT_H + LINE * 2
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)

    d.text((W // 2, 16), TITLE, font=f_title, fill=GREEN, anchor="ma", **TXT)
    # column left edges (0-based), same order as COLS
    xs, acc = [], 0
    for cw in COLS:
        xs.append(acc); acc += cw + LINE

    y = TITLE_H
    d.rectangle([0, y, W, y + HDR_H], fill=GREEN)
    for i, hname in enumerate(HEADERS):
        x0 = xs[i] + LINE
        tx = x0 + COLS[i] - PAD_X if rtl else x0 + PAD_X
        d.text((tx, y + HDR_H // 2), hname, font=f_head, fill=(255, 255, 255),
               anchor="rm" if rtl else "lm", **TXT)
    y += HDR_H
    table_top = y

    row_tops = []
    for ri in range(len(ROWS)):
        row_tops.append(y)
        # ONE uniform alternation for every row: tinting the emphasis rows
        # made a single row look "too dark" and broke the zebra rhythm.
        fill = (255, 255, 255) if ri % 2 == 0 else (238, 246, 242)
        d.rectangle([0, y, W, y + rhs[ri]], fill=fill)
        for ci in range(len(COLS)):
            x0 = xs[ci] + LINE
            ty = y + PAD_Y
            color = GREEN if ri < SHADE_TOP_ROWS else (25, 30, 40)
            lines = cells[ri][ci] or [""]
            if set("".join(lines)) <= {"\u2605"} and "".join(lines).strip():
                tx = x0 + COLS[ci] - PAD_X if rtl else x0 + PAD_X
                d.text((tx, y + rhs[ri] // 2), "".join(lines), font=f_sym,
                       fill=(200, 145, 20), anchor="rm" if rtl else "lm")
                continue
            for ln in lines:
                tx = x0 + COLS[ci] - PAD_X if rtl else x0 + PAD_X
                d.text((tx, ty), ln, font=f_body, fill=color,
                       anchor="ra" if rtl else "la", **TXT)
                ty += BODY_SZ + 9
        y += rhs[ri]
    table_bottom = y

    # vertical column separators: exact, from header top to table bottom
    for gx in xs[1:]:
        d.rectangle([gx, TITLE_H, gx + LINE, table_bottom], fill=GRID)
    # accent edge on the leading (right, RTL) side of emphasised rows
    for ri in range(min(SHADE_TOP_ROWS, len(ROWS))):
        d.rectangle([W - LINE - 6, row_tops[ri], W - LINE, row_tops[ri] + rhs[ri]], fill=GREEN)
    # header underline (single, exact)
    d.rectangle([0, table_top - LINE, W, table_top], fill=GRID)
    # optional row separators, drawn at recorded tops (never drift)
    if DRAW_ROW_LINES:
        for rt in row_tops[1:]:
            d.rectangle([0, rt, W, rt + LINE], fill=GRID)

    d.rectangle([0, table_bottom, W, H], fill=(248, 249, 251))
    ty = table_bottom + 18
    for ln in foot_lines:
        d.text((W // 2, ty), ln, font=f_foot, fill=(110, 118, 130), anchor="ma", **TXT)
        ty += FOOT_SZ + 7

    img = img.resize((W * SCALE, H * SCALE), Image.LANCZOS)
    img.save(out, "PNG")
    return out


def send_bale(path, chat_id=None, caption="", send_document=True):
    """chat_id defaults to BALE_CHAT_ID (env or ~/.hermes/.env); never hardcode an id."""
    import subprocess, json, os
    def from_env(key):
        if os.environ.get(key):
            return os.environ[key]
        try:
            with open(os.path.expanduser("~/.hermes/.env")) as f:
                return next(l.strip().split("=", 1)[1] for l in f if l.startswith(key + "="))
        except Exception:
            return None
    token = from_env("BALE_BOT_TOKEN")
    assert token, "BALE_BOT_TOKEN not found in env or ~/.hermes/.env"
    chat_id = chat_id or from_env("BALE_CHAT_ID")
    assert chat_id, "pass chat_id or set BALE_CHAT_ID"
    plan = [("sendPhoto", "photo", caption)]
    if send_document:
        plan.append(("sendDocument", "document", "فایل کامل (وضوح اصلی)"))
    for method, field, cap in plan:
        cmd = ["curl", "-s", "-X", "POST", f"https://tapi.bale.ai/bot{token}/{method}",
               "-F", f"{field}=@{path}", "-F", f"chat_id={chat_id}", "-F", f"caption={cap}"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        resp = json.loads(r.stdout)
        assert resp.get("ok") and isinstance(resp.get("result", {}).get("message_id"), int), resp
        print(method, "ok", resp["result"]["message_id"])
