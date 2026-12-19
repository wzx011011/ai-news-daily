# -*- coding: utf-8 -*-
"""《AI 快讯》杂志版封面生成(B 方向,安全区升级版)。

B 站手机端信息流卡片约 4:3,16:9 封面按高度撑满后左右各裁 ~12%。
本脚本把全部关键内容压进中央安全区 x∈[SAFE_X0, SAFE_X1],星空/辉光可出血。

改进亮点(2026-11-26):
  1. 自动按语义符号(×/·/：/换行)与可用宽度把长标题智能折为 2~3 行,绝不压进右侧缩略卡。
  2. 左侧文字栈依据行数与要点自动垂直居中分布,消除上下大片空白。
  3. 右侧 1~3 张缩略卡采用等比铺满(cover crop)+圆角边框+微投影+序号徽章,画面饱满清晰。
"""
import random
import re
import sys
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

LANCZOS = Image.Resampling.LANCZOS

W, H = 1920, 1080
# 信息流 4:3 中心裁切可见区:x 240~1680;留足 36px 呼吸边距
SAFE_X0, SAFE_X1 = 276, 1644
AMBER = (251, 191, 36)
ORANGE = (234, 88, 12)
TEAL = (52, 211, 153)
WHITE = (245, 248, 252)

if sys.platform == "darwin":
    def _pick_font_file():
        for cand in ("/System/Library/Fonts/PingFang.ttc",
                     "/System/Library/Fonts/STHeiti Medium.ttc",
                     "/System/Library/Fonts/Hiragino Sans GB.ttc"):
            try:
                ImageFont.truetype(cand, 20)
                return cand
            except Exception:
                continue
        raise SystemExit("[cover] macOS 找不到中文字体(PingFang/STHeiti/Hiragino)")

    def _ttc_face(path, keywords):
        for i in range(16):
            try:
                ft = ImageFont.truetype(path, 20, index=i)
            except Exception:
                break
            if any(k in " ".join(ft.getname()) for k in keywords):
                return i
        return 0

    _PF = _pick_font_file()
    FB = (_PF, _ttc_face(_PF, ("Semibold", "Medium")))
    FR = (_PF, _ttc_face(_PF, ("Regular",)))
else:
    FB = "C:/Windows/Fonts/msyhbd.ttc"
    FR = "C:/Windows/Fonts/msyh.ttc"


def f(path, size):
    if isinstance(path, tuple):
        path, idx = path
        return ImageFont.truetype(path, size, index=idx)
    return ImageFont.truetype(path, size)


def _visual_units(text: str) -> float:
    return sum(1.0 if ord(ch) > 127 else 0.56 for ch in text)


def _smart_wrap_title(raw_lines: list[str], max_lines: int = 3) -> list[str]:
    """将单行长标题智能拆成 2~3 行,优先在 ×/·/：/空格处断点,避免中英词被拦腰截断。"""
    expanded: list[str] = []
    for raw in raw_lines:
        for ln in str(raw).replace("\\n", "\n").splitlines():
            ln = ln.strip()
            if ln:
                expanded.append(ln)

    if len(expanded) >= 2:
        return expanded[:max_lines]
    if not expanded:
        return ["AI 快讯"]

    s = expanded[0]
    if _visual_units(s) <= 9.5:
        return [s]

    # 1) 优先按显式分隔符拆分 (× / · / ： / |)
    for sep in ("×", "·", "：", ":", "|"):
        if sep in s:
            parts = [p.strip() for p in s.split(sep) if p.strip()]
            if len(parts) >= 2:
                if len(parts) == 2 and _visual_units(parts[0]) <= 18.0 and _visual_units(parts[1]) <= 18.0:
                    return parts
                if len(parts) > 2:
                    return parts[:max_lines]

    # 2) 按中英文词边界切分为尽量均衡的 2 行
    tokens = re.findall(r"[A-Za-z0-9.+-]+|[\u4e00-\u9fff]|[^\w\s]", s)
    if len(tokens) <= 1:
        return [s]
    total_u = sum(_visual_units(t) for t in tokens)
    target = total_u * 0.5
    best_idx = 1
    best_diff = 1e9
    acc = 0.0
    for i, tok in enumerate(tokens[:-1], start=1):
        acc += _visual_units(tok)
        diff = abs(acc - target)
        if diff < best_diff:
            best_diff = diff
            best_idx = i
    line1 = "".join(tokens[:best_idx]).strip()
    line2 = "".join(tokens[best_idx:]).strip()
    out = [x for x in (line1, line2) if x]
    return out or [s]


def _truncate_to_width(draw: ImageDraw.ImageDraw, text: str, font, max_w: float) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    cur = text
    while len(cur) > 2 and draw.textlength(cur + "…", font=font) > max_w:
        cur = cur[:-1]
    return cur.rstrip("，。；：、 ") + "…"


def make_cover(out_path, badge_line, title_lines, pill_text, bullets, thumbs, seed=8):
    """thumbs: [(path, crop 或 None), ...] 最多 3 张,竖排右侧。"""
    im = Image.new("RGBA", (W, H), (11, 22, 36, 255))

    # 氛围双辉光：左上暖橙 + 右下冷青，拉开层次感
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([-220, -320, 1120, 720], fill=(234, 88, 12, 72))
    gd.ellipse([980, 420, 2140, 1340], fill=(20, 148, 130, 56))
    glow = glow.filter(ImageFilter.GaussianBlur(170))
    im = Image.alpha_composite(im, glow)

    # 极淡报刊网格纹理（单独透明层 alpha_composite，避免直接覆盖画布 alpha）
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for gx in range(0, W, 64):
        od.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 11), width=1)
    for gy in range(0, H, 64):
        od.line([(0, gy), (W, gy)], fill=(255, 255, 255, 11), width=1)

    random.seed(seed)
    for _ in range(95):
        x, y = random.randint(0, W - 1), random.randint(0, H - 1)
        r = random.choice([1, 1, 1, 2])
        od.ellipse([x, y, x + r, y + r], fill=(205, 220, 240, random.randint(55, 145)))
    im = Image.alpha_composite(im, overlay)
    d = ImageDraw.Draw(im)

    # ---- 右侧缩略卡列：收进安全区，按数量垂直居中铺满 ----
    thumbs = list(thumbs)[:3]
    tw = 472
    tx1 = SAFE_X1
    tx0 = tx1 - tw
    n_thumbs = len(thumbs)
    if n_thumbs > 0:
        gap = 24
        max_col_h = H - 2 * 88
        th = min(500 if n_thumbs == 1 else (380 if n_thumbs == 2 else 284),
                 int((max_col_h - gap * (n_thumbs - 1)) / n_thumbs))
        total_col_h = n_thumbs * th + (n_thumbs - 1) * gap
        ty = int((H - total_col_h) / 2)

        for idx, (path, crop) in enumerate(thumbs, start=1):
            pic = Image.open(path).convert("RGBA")
            if crop:
                pic = pic.crop(crop)
            # 等比铺满卡片框，画面饱满不留大黑边
            fitted = ImageOps.fit(pic, (tw, th), method=LANCZOS, centering=(0.5, 0.35))

            shadow = Image.new("RGBA", (tw + 32, th + 32), (0, 0, 0, 0))
            ImageDraw.Draw(shadow).rounded_rectangle([16, 16, tw + 16, th + 16], radius=16, fill=(0, 0, 0, 125))
            shadow = shadow.filter(ImageFilter.GaussianBlur(10))
            im.alpha_composite(shadow, (tx0 - 16, ty - 12))

            card = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
            mask = Image.new("L", (tw, th), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, tw, th], radius=14, fill=255)
            card.paste(fitted, (0, 0), mask)

            cd = ImageDraw.Draw(card)
            cd.rounded_rectangle([0, 0, tw - 1, th - 1], radius=14, outline=(255, 255, 255, 72), width=2)
            # 编号小徽章置于右下角，避免遮挡网页左上方标题
            bx0, by0, bx1, by1 = tw - 58, th - 40, tw - 10, th - 10
            cd.rounded_rectangle([bx0, by0, bx1, by1], radius=8, fill=(13, 22, 36, 225),
                                 outline=(251, 191, 36, 200), width=1)
            cd.text((bx0 + 11, by0 + 4), f"{idx:02d}", font=f(FB, 19), fill=AMBER)

            im.alpha_composite(card, (tx0, ty))
            ty += th + gap

    d = ImageDraw.Draw(im)
    # ---- 左侧内容栈：严格约束在 SAFE_X0 ~ (tx0 - 48) ----
    bx = SAFE_X0
    left_max_w = (tx0 - 52 - bx) if n_thumbs > 0 else (SAFE_X1 - bx)

    wrapped_titles = _smart_wrap_title(title_lines)
    tsize = 114 if len(wrapped_titles) <= 2 else 96
    while any(d.textlength(t, font=f(FB, tsize)) > left_max_w for t in wrapped_titles) and tsize > 58:
        tsize -= 4

    line_step = tsize + 18
    title_block_h = len(wrapped_titles) * line_step
    badge_h = 88
    pill_h = 60
    bullets_clean = [b for b in (bullets or []) if str(b).strip()][:3]
    bullets_h = len(bullets_clean) * 52

    gap_badge_title = 54
    gap_title_pill = 26
    gap_pill_bullets = 42 if bullets_clean else 0
    total_left_h = badge_h + gap_badge_title + title_block_h + gap_title_pill + pill_h + gap_pill_bullets + bullets_h

    # 垂直居中于安全带 [96, 984]
    y_cursor = max(92, int((H - total_left_h) / 2) - 10)

    # 1) 顶部报刊角标
    d.rectangle([bx, y_cursor + 4, bx + 11, y_cursor + 78], fill=ORANGE)
    bf = f(FB, 44)
    d.text((bx + 30, y_cursor + 2), badge_line[0], font=bf, fill=WHITE)
    bw = d.textlength(badge_line[0], font=bf)
    d.text((bx + 30 + bw + 20, y_cursor + 8), badge_line[1], font=f(FB, 38), fill=AMBER)
    hr_overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(hr_overlay).line(
        [(bx, y_cursor + badge_h + 12), (bx + min(left_max_w, 560), y_cursor + badge_h + 12)],
        fill=(255, 255, 255, 48), width=2,
    )
    im = Image.alpha_composite(im, hr_overlay)
    d = ImageDraw.Draw(im)
    y_cursor += badge_h + gap_badge_title

    # 2) 多行大标题（首行白，其余琥珀）
    for i, line in enumerate(wrapped_titles):
        d.text(
            (bx - 4, y_cursor + i * line_step),
            line,
            font=f(FB, tsize),
            fill=WHITE if i == 0 else AMBER,
            stroke_width=4,
            stroke_fill=(10, 15, 26) if i == 0 else (28, 18, 4),
        )
    y_cursor += title_block_h + gap_title_pill

    # 3) 日期与条数胶囊（半透明底用透明层合成，确保深底浅字清晰）
    pill_f = f(FB, 31)
    pw = min(left_max_w, d.textlength(pill_text, font=pill_f) + 84)
    pill_ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(pill_ov).rounded_rectangle(
        [bx, y_cursor, bx + pw, y_cursor + pill_h],
        radius=30,
        fill=(255, 255, 255, 22),
        outline=(148, 163, 184, 180),
        width=2,
    )
    im = Image.alpha_composite(im, pill_ov)
    d = ImageDraw.Draw(im)
    d.ellipse([bx + 22, y_cursor + 23, bx + 36, y_cursor + 37], fill=TEAL)
    d.text((bx + 50, y_cursor + 12), pill_text, font=pill_f, fill=(232, 240, 250))
    y_cursor += pill_h + gap_pill_bullets

    # 4) 要点提炼行
    bullet_f = f(FR, 31)
    for b in bullets_clean:
        d.ellipse([bx + 2, y_cursor + 11, bx + 16, y_cursor + 25], fill=TEAL)
        safe_b = _truncate_to_width(d, str(b).strip(), bullet_f, left_max_w - 38)
        d.text((bx + 34, y_cursor), safe_b, font=bullet_f, fill=(224, 232, 242))
        y_cursor += 52

    tag = "AI 快讯 · 每天 8 点 · 只讲昨天的事"
    tw2 = d.textlength(tag, font=f(FR, 25))
    d.text((SAFE_X1 - tw2, 1022), tag, font=f(FR, 25), fill=(195, 208, 224),
           stroke_width=2, stroke_fill=(10, 12, 20))
    im.convert("RGB").save(out_path, quality=94)
    print("saved", out_path)


def feed_preview(src_path, out_path):
    """模拟 B 站信息流 4:3 中心裁切,自检安全区。"""
    im = Image.open(src_path)
    cw = int(H * 4 / 3)
    x0 = (W - cw) // 2
    im.crop((x0, 0, x0 + cw, H)).save(out_path, quality=92)
    print("preview", out_path)


if __name__ == "__main__":
    import argparse
    import datetime

    ap = argparse.ArgumentParser(description="AI 快讯杂志版封面(安全区版)")
    ap.add_argument("--out-dir", required=True, help="输出目录(通常 broll/ai-news-MMDD/)")
    ap.add_argument("--badge", nargs=2, metavar=("主", "副"),
                    default=None, help="左上角标,默认 AI 快讯 + M月D日早报")
    ap.add_argument("--title", action="append", required=True,
                    help="大标题行,首行白色其余琥珀色;可重复 1~3 次")
    ap.add_argument("--pill", default=None, help="标题下胶囊文案,默认 M.D 新闻")
    ap.add_argument("--bullet", action="append", default=[],
                    help="要点行,可重复(建议 ≤3 行,每行 ≤18 字)")
    ap.add_argument("--thumb", action="append", default=[],
                    help="右侧缩略图路径,最多 3 张;可重复")
    ap.add_argument("--seed", type=int, default=222, help="星空种子")
    a = ap.parse_args()

    today = datetime.date.today()
    B = a.out_dir.rstrip("/") + "/"
    thumbs = [(t, None) for t in a.thumb][:3]
    if len(a.thumb) > 3:
        print(f"[cover] thumbs 裁到 3 张(传了 {len(a.thumb)})")
    make_cover(
        B + "cover.jpg",
        badge_line=tuple(a.badge) if a.badge else ("AI 快讯", f"{today.month}月{today.day}日早报"),
        title_lines=a.title,
        pill_text=a.pill or f"{today.month}.{today.day} 新闻",
        bullets=a.bullet,
        thumbs=thumbs,
        seed=a.seed,
    )
    feed_preview(B + "cover.jpg", B + "cover_feed_preview.jpg")
