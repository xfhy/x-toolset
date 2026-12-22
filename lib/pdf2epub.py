"""
pdf2epub.py —— 把扫描版 PDF（杂志/故事集）OCR 重排成适合 Kindle 阅读的 EPUB。

特点：
  * 扫描版 PDF 没有文字层，直接转图片版 EPUB 在 Kindle 上依然不清晰；
    本脚本逐页 OCR 后重新排版，文字按设备分辨率渲染，可调字号、搜索、查词典
  * 自动识别封面、目录、广告/漫画页、文章起始页（含竖排大标题）、笑话栏目页，自动分章
  * 自动检测文章插图/题图/四格漫画，从原图高清裁切后按阅读顺序插回正文
  * 每章末尾附原刊影印链接（可选关闭）
  * OCR 结果按 PDF 缓存在 ~/.pdf2epub_cache/<PDF文件名>/，支持断点续跑
  * 支持文件夹批量转换

用法（在命令行里）：
    python pdf2epub.py "故事会 2006第02期.pdf"
    python pdf2epub.py "D:/杂志/故事会"                 # 批量：转换文件夹里所有 PDF
    python pdf2epub.py "D:/杂志" --recursive --skip-existing
    python pdf2epub.py 某书.pdf -o 输出.epub --end 50          # 只处理前 50 页（先试跑）
    python pdf2epub.py 某书.pdf --config 某书.json             # 手工指定章节/裁剪（可选）
    python pdf2epub.py 某书.pdf --no-scans --no-figures       # 不要影印附录 / 不要插图

可选配置文件（JSON，UTF-8；也可命名为 <PDF文件名>.config.json 放在 PDF 旁边自动加载）：
{
  "title": "书名", "author": "作者",
  "skip_pages": [2, 3, 12],                  # 这些页不进入正文（只保留影印）
  "no_figures": false,                        # true 则整本不提取插图
  "page_cfg": {
      "15": {"crop_top": 950},                # 只保留 y>=950 的内容（像素坐标按 OCR 渲染图 1475x1930）
      "40": {"right_crop_bottom": 1280},      # 去掉右栏 y>=1280 的广告框
      "27": {"crop_bottom": 1345},            # 去掉 y>=1345 的内容
      "20": {"drop_text": ["百姓话题"]},      # 丢弃指定文字的行
      "90": {"drop_rect": [[780, 1580, 1460, 1810]]},  # 丢弃矩形区域内的文字（页内小广告/启事）
      "13": {"no_figures": true}              # 这一页不提取插图
  },
  "chapters": [                               # 手工指定章节（不给则自动识别）
      {"title": "笑话16则", "section": "笑话", "author": "杨思路 等", "pages": [6,7,8,9], "mode": "jokes"}
  ],
  "fixes": {"识别错的词": "正确的词"}          # 全文替换（OCR 常见错字）
}
mode 取值：story（故事正文，默认）、jokes（笑话栏目，左栏读完读右栏）、jokes_center（跨栏居中标题的栏目，如快乐辞典）。
"""
import os
import re
import sys
import json
import time
import shutil
import html
import statistics
import subprocess
import importlib
import zipfile

# ----------------------------------------------------------------------------
# 依赖检查（缺什么装什么）
# ----------------------------------------------------------------------------
def ensure_deps():
    need = [("pymupdf", "pymupdf"), ("PIL", "pillow"), ("rapidocr", "rapidocr"), ("onnxruntime", "onnxruntime"),
            ("numpy", "numpy"), ("cv2", "opencv-python-headless")]
    missing = []
    for mod, pkg in need:
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(pkg)
    if missing:
        print("检测到缺少依赖，正在安装：%s ..." % " ".join(missing), flush=True)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *missing])
    import pymupdf  # noqa
    return pymupdf


# ----------------------------------------------------------------------------
# 常量与文本工具
# ----------------------------------------------------------------------------
CJK = r"\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"
SENT_END = "。！？…”」』）!?"
LABEL_RE = re.compile(r"^[·\.．]{1,2}\s*([^·\.．]{1,22}?)\s*[·\.．]{0,2}$")
JOKES_LABEL_RE = re.compile(r"笑话|幽默|快乐|哈哈|漫画|辞典|典藏|3分钟|3 分钟")
AD_LABEL_RE = re.compile(r"短信|广告|信息|彩铃|启事|投稿")
CREDIT_RE = re.compile(r"插图|题图|责编|责校|美编|本栏|短信代码|月月评")


def norm_text(s):
    """OCR 文本清理：半角标点转全角、省略号统一、中英括号匹配。"""
    s = s.replace("···", "……").replace("...", "……").replace("…·", "……").replace("·…", "……")
    s = s.replace("—必要", "——必要")
    if s.count("（") > s.count("）") and ")" in s:
        s = s.replace(")", "）")
    out = []
    for i, ch in enumerate(s):
        prev = s[i - 1] if i > 0 else ""
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if ch in ",;:?!":
            if re.match(f"[{CJK}]", prev) or re.match(f"[{CJK}]", nxt):
                ch = {",": "，", ";": "；", ":": "：", "?": "？", "!": "！"}[ch]
        elif ch == "(" and (re.match(f"[{CJK}]", prev) or re.match(f"[{CJK}]", nxt)):
            ch = "（"
        elif ch == ")" and (re.match(f"[{CJK}]", prev) or re.match(f"[{CJK}]", nxt)):
            ch = "）"
        out.append(ch)
    return "".join(out)


def body_median(items):
    hs = [i["h"] for i in items if 25 < i["h"] < 75 and 150 < i["w"] < 760 and i["score"] > 0.8]
    return statistics.median(hs) if hs else 42.0


def is_vertical_title(i):
    return 60 <= i["w"] < 230 and i["h"] > 2.0 * i["w"] and len(i["text"].strip()) >= 2 and i["h"] > 140


AD_KW_RE = re.compile(r"定价|邮购|汇款|订购|邮发代号|客服|热线|传真|地址：|邮编|有限公司|集团|免费咨询|详情请|报名|加盟|招商|咨询电话|资费")
TOC_KW_RE = re.compile(r"目录|上半月|下半月|总第|月刊|年第|期")


# ----------------------------------------------------------------------------
# 插图检测与插入
# ----------------------------------------------------------------------------
def detect_figures(gray, items, W, H):
    """版面分析找插图：把 OCR 文字框从墨迹图中涂掉，剩余墨迹的连通块即插图/漫画区域。
    gray: numpy uint8 灰度图；items: 该页 OCR 行框（坐标与 gray 同尺度）。返回 [(x0,y0,x1,y1), ...]"""
    try:
        import numpy as np
        import cv2
    except Exception:
        return []
    ink = (gray < 190).astype(np.uint8)
    mask = ink.copy()
    mask[int(H * 0.935):, :] = 0
    mask[:10, :] = 0; mask[-10:, :] = 0; mask[:, :10] = 0; mask[:, -10:] = 0
    for it in items:
        x0, y0, x1, y1 = int(it["x0"]) - 5, int(it["y0"]) - 5, int(it["x1"]) + 5, int(it["y1"]) + 5
        mask[max(0, y0):max(0, y1), max(0, x0):max(0, x1)] = 0
    # 去掉孤立噪点（扫描灰尘、漏出的标点碎片），避免把插图框撑大
    n0, lab0, st0, _ = cv2.connectedComponentsWithStats(mask, 8)
    if n0 > 1:
        keep = np.zeros(n0, dtype=bool)
        majors = []
        for i in range(1, n0):
            x, y, w, h, a = [int(v) for v in st0[i]]
            if a >= 5000 or w >= 100 or h >= 100:
                keep[i] = True
                majors.append((x, y, x + w, y + h))
        for i in range(1, n0):
            if keep[i]:
                continue
            x, y, w, h, a = [int(v) for v in st0[i]]
            if a < 150:
                continue
            # 字号大小、孤立的小墨块多为正文漏字/噪点；紧贴大图块的保留（可能是插图/美术字的一部分）
            if w <= 110 and h <= 110 and a < 4500:
                near = False
                for (mx0, my0, mx1, my1) in majors:
                    dx = max(mx0 - (x + w), x - mx1, 0)
                    dy = max(my0 - (y + h), y - my1, 0)
                    if max(dx, dy) <= 25:
                        near = True
                        break
                if not near:
                    continue
            keep[i] = True
        km = np.zeros(n0, dtype=np.uint8)
        km[1:] = keep[1:].astype(np.uint8)
        mask = km[lab0]
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (61, 61))
    dil = cv2.dilate(mask, k)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(dil, 8)
    figs = []
    for i in range(1, n):
        x, y, w, h, area = [int(v) for v in stats[i]]
        sub = mask[y:y + h, x:x + w]
        cnt = int(sub.sum())
        if cnt < 6000:
            continue
        ys, xs = np.where(sub > 0)
        bx0, by0, bx1, by1 = x + int(xs.min()), y + int(ys.min()), x + int(xs.max()), y + int(ys.max())
        # 边缘修剪：去掉边缘墨迹极少的行/列（多为相邻正文漏出的墨点）
        rows = sub.sum(axis=1); cols = sub.sum(axis=0)
        thr_r = max(2, 0.004 * (bx1 - bx0 + 1)); thr_c = max(2, 0.004 * (by1 - by0 + 1))
        t = 0
        while t < len(rows) - 1 and rows[t] < thr_r:
            t += 1
        b = len(rows) - 1
        while b > t and rows[b] < thr_r:
            b -= 1
        l = 0
        while l < len(cols) - 1 and cols[l] < thr_c:
            l += 1
        r = len(cols) - 1
        while r > l and cols[r] < thr_c:
            r -= 1
        bx0, by0, bx1, by1 = x + l, y + t, x + r, y + b
        # 与正文行框相交时让位给文字（只处理压在插图边界上的正文行，避免把正文切进插图）
        for it in items:
            ix0, iy0, ix1, iy1 = it["x0"], it["y0"], it["x1"], it["y1"]
            ox = min(bx1, ix1) - max(bx0, ix0)
            if ox > 0.5 * (ix1 - ix0):
                oy = min(by1, iy1) - max(by0, iy0)
                if oy < 0.6 * (iy1 - iy0):
                    if iy0 >= by0 and iy0 < by1 < iy1:
                        by1 = int(iy0) - 2
                    elif iy0 < by0 < iy1 <= by1:
                        by0 = int(iy1) + 2
            oy = min(by1, iy1) - max(by0, iy0)
            if oy > 0.5 * (iy1 - iy0):
                ox2 = min(bx1, ix1) - max(bx0, ix0)
                if ox2 < 0.6 * (ix1 - ix0):
                    if ix0 >= bx0 and ix0 < bx1 < ix1:
                        bx1 = int(ix0) - 2
                    elif ix0 < bx0 < ix1 <= bx1:
                        bx0 = int(ix1) + 2
        bw, bh = bx1 - bx0, by1 - by0
        if bw < 0.13 * W or bh < 0.095 * H or bw * bh < 0.02 * W * H:
            continue
        # 页眉两角的栏目小印章/装饰，不算插图
        if by1 < 0.19 * H and (bx1 < 0.27 * W or bx0 > 0.73 * W) and bw < 0.24 * W:
            continue
        figs.append((bx0, by0, bx1, by1))
    # 与特大号文字（栏目标志 logo、装饰美术字）大面积重叠的块不算插图（如“笑话”卡通标志）
    med_h = body_median(items)
    out = []
    for f in figs:
        fx0, fy0, fx1, fy1 = f
        fa = max(1, (fx1 - fx0) * (fy1 - fy0))
        # 插图框内含有广告文字，或是小面积的大字标题横幅（如“3分钟典藏故事”题图框），不算插图
        inside = [it for it in items if fx0 - 4 <= it["cx"] <= fx1 + 4 and fy0 - 4 <= it["cy"] <= fy1 + 4]
        if inside:
            itxt = "".join(it["text"] for it in inside).strip()
            if len(itxt) >= 3 and (AD_KW_RE.search(itxt) or
                                   (fa < 0.085 * W * H and max(it["h"] for it in inside) >= 1.45 * med_h)):
                continue
        skip = False
        for it in items:
            if it["h"] >= 2.2 * med_h:
                ox = min(fx1, it["x1"]) - max(fx0, it["x0"])
                oy = min(fy1, it["y1"]) - max(fy0, it["y0"])
                if ox > 0 and oy > 0 and ox * oy > (0.25 if fa < 0.09 * W * H else 0.5) * fa:
                    skip = True
                    break
        if not skip:
            out.append(f)
    out.sort(key=lambda f: ((f[0] + f[2]) / 2, f[1]))
    return out


def insert_figures(blocks, figs, W, H, page, cut_y=None):
    """把插图块按阅读顺序（跨栏图→左栏→右栏，按纵坐标）插入页面文本块列表。"""
    if not figs or not blocks:
        return blocks
    ordered = []
    for k, (x0, y0, x1, y1) in enumerate(figs):
        if cut_y is not None and y0 >= cut_y - 8:
            continue
        cx = (x0 + x1) / 2
        wide = (x0 < W / 2 - 60 and x1 > W / 2 + 60) or (x1 - x0) > 0.62 * W
        col = None if wide else (0 if cx < W / 2 else 1)
        ordered.append(((-0.5 if wide else col), y0, k))
    ordered.sort()
    out = list(blocks)
    last_idx = 0
    for colkey, y0, k in ordered:
        x0, y0, x1, y1 = figs[k]
        cx = (x0 + x1) / 2
        wide = colkey == -0.5
        col = None if wide else colkey
        idxs = [i for i, b in enumerate(out) if b.get("col") is not None and (col is None or b.get("col") == col)]
        if not idxs:
            idxs = list(range(len(out)))
        ins = None
        for i in idxs:
            if i >= last_idx and out[i].get("y", 0) >= y0 - 10:
                ins = i
                break
        if ins is None:
            ins = (idxs[-1] + 1) if idxs else len(out)
        ins = max(ins, last_idx)
        out.insert(ins, dict(kind="figure", text="", y=y0, y_end=y1, col=col,
                             img=f"fig_p{page:03d}_{k + 1}.jpg"))
        last_idx = ins + 1
    return out


# ----------------------------------------------------------------------------
# OCR 缓存
# ----------------------------------------------------------------------------
def cache_dir_for(pdf_path):
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    safe = re.sub(r'[\\/:*?"<>|]+', "_", stem)
    d = os.path.join(os.path.expanduser("~"), ".pdf2epub_cache", safe)
    os.makedirs(d, exist_ok=True)
    return d


def ocr_page(pymupdf, engine, page, img_path, dpi, use_text_layer):
    """返回 (items, w, h)。items: {x0,y0,x1,y1,w,h,cx,cy,text,score}"""
    # 1) 有文字层就直接用
    if use_text_layer:
        d = page.get_text("dict")
        items = []
        for blk in d.get("blocks", []):
            if blk.get("type") != 0:
                continue
            for line in blk.get("lines", []):
                txt = "".join(sp.get("text", "") for sp in line.get("spans", [])).strip()
                if not txt:
                    continue
                x0, y0, x1, y1 = line["bbox"]
                items.append(dict(x0=x0, y0=y0, x1=x1, y1=y1, w=x1 - x0, h=y1 - y0,
                                  cx=(x0 + x1) / 2, cy=(y0 + y1) / 2, text=txt, score=1.0))
        total = sum(len(i["text"]) for i in items)
        if total >= 80:
            return items, page.rect.width, page.rect.height
    # 2) OCR
    pix = page.get_pixmap(dpi=dpi)
    pix.save(img_path)
    res = engine(img_path)
    items = []
    if getattr(res, "boxes", None) is not None:
        for box, text, score in zip(res.boxes, res.txts, res.scores):
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            items.append(dict(x0=x0, y0=y0, x1=x1, y1=y1, w=x1 - x0, h=y1 - y0,
                              cx=(x0 + x1) / 2, cy=(y0 + y1) / 2, text=text, score=float(score)))
    try:
        os.remove(img_path)
    except OSError:
        pass
    return items, pix.width, pix.height


# ----------------------------------------------------------------------------
# 页面结构分析（自动识别页面类型、标题、栏目、作者）
# ----------------------------------------------------------------------------
def page_height(items):
    return max([i["y1"] for i in items], default=1930) + 60


def find_top_label(items):
    for i in sorted(items, key=lambda z: (z["y0"], z["x0"])):
        if i["y0"] < 200:
            t = i["text"].strip()
            m = LABEL_RE.match(t)
            if m and not re.search(r"[，。！？]", t):
                return m.group(1).strip()
    return ""


def analyze_page(p, items, w, h):
    """返回 dict(kind, title, section, author, mode)"""
    info = dict(kind="continuation", title="", section="", author="", mode="story")
    if p == 1:
        info["kind"] = "cover"
        return info
    text_chars = sum(len(i["text"].strip()) for i in items)
    if len(items) < 6 or text_chars < 70:
        info["kind"] = "graphic"
        return info
    med_h = body_median(items)
    W = w if w else 1475
    label = find_top_label(items)
    info["section"] = label
    all_text = "".join(i["text"] for i in items)
    endnum = sum(1 for i in items if re.search(r"\d{1,3}$", i["text"].strip()) and len(i["text"].strip()) > 3)
    adhits = len(set(AD_KW_RE.findall(all_text)))
    # 1) 目录页（广告页也常有一堆以数字结尾的行，需同时命中多个目录特征词）
    toc_hits = len(TOC_KW_RE.findall(all_text))
    if endnum >= 10 and len(items) >= 60 and (toc_hits >= 2 or re.search(r"目录|总第", all_text)):
        info["kind"] = "toc"
        return info
    # 2) 广告/彩铃/游戏等密集小字页
    if len(items) > 110 or endnum >= 15:
        info["kind"] = "graphic"
        return info
    # 3) 大标题（含竖排大标题），排除栏目标志 logo
    big = [i for i in items if i["h"] >= 2.4 * med_h and i["w"] >= 150 and i["y0"] < 0.8 * h]
    if not label and adhits >= 2 and (endnum >= 8 or not big):
        info["kind"] = "graphic"
        return info
    if label and AD_LABEL_RE.search(label):
        info["kind"] = "graphic"
        return info
    # 整页广告：没有栏目标志，却密集出现多个广告关键词（加盟/诚邀/有限公司/邮编/邮购……）
    if not label and adhits >= 3:
        info["kind"] = "graphic"
        return info
    # 4) 中等标题（笑话/小栏目题）
    medium = [i for i in items if (1.32 * med_h <= i["h"] < 2.4 * med_h and i["w"] >= 120)
              or is_vertical_title(i)]
    # 笑话/幽默类栏目页优先于大标题判断（页内常有“笑话”美术字 logo 会被误当大标题）
    if label and JOKES_LABEL_RE.search(label) and len(medium) >= 2:
        info["kind"] = "jokes"
        info["title"] = label
        centered = sum(1 for i in medium if abs(i["cx"] - W / 2) < 90 and i["w"] < 700 and not is_vertical_title(i))
        info["mode"] = "jokes_center" if centered >= 1 else "jokes"
        return info
    if big:
        vert = sorted([i for i in big if i["w"] < 1.3 * i["h"]], key=lambda z: -z["x0"])
        hori = sorted([i for i in big if i["w"] >= 1.3 * i["h"]], key=lambda z: (z["y0"], z["x0"]))
        title = "".join(i["text"].strip() for i in (vert if len(vert) >= len(hori) and vert else hori))
        title = re.sub(r"\s+", "", title)
        info["kind"] = "story_start"
        info["title"] = title
        body = [i for i in items if i["h"] < 1.3 * med_h and i["w"] >= 180 and i["score"] >= 0.8
                and not re.match(r"^[□■口]", i["text"].strip()) and i["y0"] > 0.3 * h]
        if not body:
            body = [i for i in items if i["h"] < 1.3 * med_h and i["w"] >= 180 and i["y0"] > 200]
        body_start = min([i["y0"] for i in body], default=h * 0.5)
        title_bottom = min(i["y1"] for i in big)
        author = ""
        for i in sorted(items, key=lambda z: (z["y0"], z["x0"])):
            if i["y1"] > body_start + 25 or i in big:
                continue
            t = i["text"].strip()
            if i["y0"] < 200 and LABEL_RE.match(t):
                continue
            if re.match(r"^[□■口]", t):
                cand = re.sub(r"^[□■口]\s*", "", t).strip()
                if 1 <= len(cand) <= 6:
                    author = cand
                    break
        if not author:
            for i in sorted(items, key=lambda z: (z["y0"], z["x0"])):
                t = i["text"].strip()
                if i["y1"] <= body_start + 25 and i["y0"] >= title_bottom - 10 and i["h"] < 1.5 * med_h \
                        and 2 <= len(t) <= 5 and not re.search(r"[，。！？、：；“”\"'（）()]", t) \
                        and i["y0"] > 150 and not (i["y0"] < 200 and LABEL_RE.match(t)):
                    author = t
                    break
        info["author"] = author
        return info
    return info


# ----------------------------------------------------------------------------
# 页面内容 -> 文本块
# ----------------------------------------------------------------------------
def normalize_rec(rec):
    """兼容旧缓存格式（box 坐标）与 OCR 直出格式（x0..y1 扁平字段）。"""
    for it in rec.get("items", []):
        if "x0" not in it:
            b = it.pop("box")
            xs = [float(q[0]) for q in b]; ys = [float(q[1]) for q in b]
            it["x0"], it["x1"], it["y0"], it["y1"] = min(xs), max(xs), min(ys), max(ys)
        it["w"] = it["x1"] - it["x0"]; it["h"] = it["y1"] - it["y0"]
        it["cx"] = (it["x0"] + it["x1"]) / 2; it["cy"] = (it["y0"] + it["y1"]) / 2
        it.setdefault("score", 1.0)
    rec.setdefault("w", 1475); rec.setdefault("h", 1930)
    return rec


def load_items(rec, cfg, fixes):
    items = []
    for it in rec["items"]:
        if it["y0"] >= rec["h"] - 118:          # 页脚（页码/短信/广告条）
            continue
        items.append(dict(it))
    cfg = cfg or {}
    if cfg.get("crop_top"):
        items = [i for i in items if i["y0"] >= cfg["crop_top"]]
    if cfg.get("crop_bottom"):
        items = [i for i in items if i["y0"] < cfg["crop_bottom"]]
    if cfg.get("right_crop_bottom"):
        items = [i for i in items if not (i["cx"] >= rec["w"] / 2 and i["y0"] >= cfg["right_crop_bottom"])]
    for rect in (cfg.get("drop_rect") or []):
        rx0, ry0, rx1, ry1 = rect
        items = [i for i in items if not (rx0 <= i["cx"] <= rx1 and ry0 <= i["cy"] <= ry1)]
    drops = list(cfg.get("drop_text", []))
    items = [i for i in items if i["text"].strip() not in drops]
    return items


def preprocess(items, med_h, section_names):
    kept = []
    for i in items:
        t = i["text"].strip()
        if t in section_names:                       # 栏目标志（如“百姓话题”水印字）
            continue
        if i["y0"] < 300 and LABEL_RE.match(t) and not re.search(r"[，。！？]", t):
            continue
        if i["h"] > 2.6 * med_h and i["w"] > 250:    # logo
            continue
        if i["w"] < 55 and i["h"] > 80:              # 竖排小字/漫画文字碎片
            continue
        if re.match(r"^[□■口]\s*[\u4e00-\u9fff]{2,4}$", t):
            continue
        kept.append(i)
    items = kept
    vert = [i for i in items if is_vertical_title(i)]
    ids = set(id(v) for v in vert)
    items = [i for i in items if id(i) not in ids]
    drops = [i for i in items if len(i["text"].strip()) == 1 and i["h"] > 1.55 * med_h and i["w"] < 1.9 * i["h"]]
    for dc in drops:
        cands = [j for j in items if j is not dc and len(j["text"].strip()) > 1
                 and abs(j["y0"] - dc["y0"]) < 40 and j["x0"] >= dc["x1"] - 25 and j["x0"] < dc["x1"] + 60]
        if cands:
            j = min(cands, key=lambda z: abs(z["y0"] - dc["y0"]))
            j["text"] = dc["text"].strip() + j["text"]
            j["x0"] = dc["x0"]
            j["dropcap"] = True
            items.remove(dc)
            if dc["y1"] > j["y1"] + 15:               # 首字下沉占两行
                for k in items:
                    if k is not j and k["y0"] > j["y0"] + 10 and k["y0"] < dc["y1"] - 12 and k["x0"] >= dc["x1"] - 30:
                        k["dropcap_cont"] = True
    return items, vert


def flow_column(lines, med_h, break_on_sentence_end=False, col=None):
    blocks = []
    if not lines:
        return blocks
    xs0 = sorted(l["x0"] for l in lines if not l.get("dropcap") and not l.get("dropcap_cont"))
    if xs0:
        cl = xs0[min(max(int(0.12 * len(xs0)) - 1, 0), len(xs0) - 1)]
    else:
        cl = min(l["x0"] for l in lines)
    col_right = max(l["x1"] for l in lines)
    colw = max(col_right - cl, 1)
    cur = None
    prev_kind = "start"
    prev_ends = [True]
    prev_line = None

    def flush():
        nonlocal cur
        if cur is not None:
            blocks.append(cur)
            cur = None

    for l in lines:
        t = l["text"].strip()
        if not t:
            continue
        h = l["h"]; x0 = l["x0"]; x1 = l["x1"]; w = x1 - x0
        m = re.fullmatch(r"[（(]([^（）()]{1,24})[）)]", t)
        if m and CREDIT_RE.search(m.group(1)):
            flush(); blocks.append(dict(kind="credit", text=t, y=l["y0"], col=col)); prev_kind = "credit"; prev_line = l
            continue
        is_attr = bool(m) and x0 > cl + 0.25 * colw and w < 0.45 * colw and h < 1.3 * med_h
        if is_attr:
            flush(); blocks.append(dict(kind="attr", text=t, y=l["y0"], col=col)); prev_kind = "attr"; prev_line = l
            continue
        ends_sent = t[-1] in "。！？…；”"
        is_heading = (h >= 1.5 * med_h and w >= 0.22 * colw and t[-1] not in "。！？…；，、”") or \
                     (h >= 1.32 * med_h and 100 < w <= 0.62 * colw
                      and abs((x0 + x1) / 2 - (cl + col_right) / 2) < 0.22 * colw
                      and t[-1] not in "。！？…；，、”")
        if is_heading:
            flush(); blocks.append(dict(kind="heading", text=t, y=l["y0"], col=col)); prev_kind = "heading"; prev_line = l
            continue
        indent = x0 > cl + 40 and not l.get("dropcap_cont")
        if indent and prev_line is not None:
            pl = prev_line
            if not (pl["x0"] <= cl + 40 or x0 > pl["x0"] + 30 or pl.get("dropcap") or pl.get("dropcap_cont")
                    or pl["text"].strip()[-1] in "。！？…；”"):
                indent = False
        start = cur is None or indent or prev_kind in ("heading", "attr", "credit") or l.get("dropcap")
        if cur is not None and prev_kind == "p" and break_on_sentence_end and prev_ends[0]:
            start = True
        if start:
            flush()
        if cur is None:
            cur = dict(kind="p", text=t, y=l["y0"], y_end=l["y1"], col=col)
        else:
            cur["text"] += t
            cur["y_end"] = l["y1"]
        prev_kind = "p"; prev_ends[0] = ends_sent; prev_line = l
    flush()
    return blocks


def build_story_page(items, w, h, section_names, figs=None, page=0, title="", author=""):
    if not items:
        return [], True
    med_h = body_median(items)
    raw_items = items
    items, vert = preprocess(items, med_h, section_names)

    def _nm(t):
        return re.sub(r"\s+", "", t or "").lstrip("□■口").strip()

    names = {_nm(title), _nm(author)} - {""}
    if names:
        # 章节标题/作者已由章节元数据提供，正文里不再重复（如标题排在页面中部时作者行会落到正文区）
        items = [i for i in items if _nm(i["text"]) not in names]
    has_big_title = any(i["h"] >= 2.4 * med_h and i["w"] >= 150 for i in raw_items) or bool(vert)
    body_items = [i for i in items if i["h"] < 1.3 * med_h and i["w"] >= 180 and i["score"] >= 0.8
                  and not re.match(r"^[□■口]", i["text"].strip())]
    if has_big_title:
        # 标题通常在页面上部，标题上方的少量文字多是导读语/栏目口号，不算正文；
        # 但有时标题排在栏中（如“幽默世界”短篇），该侧栏顶部仍有连续多行正文，需要保留。
        top_cut = 0.3 * h
        side_cnt = {0: 0, 1: 0}
        for i in body_items:
            if i["y0"] <= top_cut:
                side_cnt[1 if i["cx"] >= w / 2 else 0] += 1
        keep_sides = {sd for sd, n in side_cnt.items() if n >= 3}
        body_items = [i for i in body_items
                      if i["y0"] > top_cut or (1 if i["cx"] >= w / 2 else 0) in keep_sides]
    if not body_items:
        body_items = [i for i in items if i["h"] < 70]
    body_start = min(i["y0"] for i in body_items)
    rest = [i for i in items if i["y1"] > body_start + 25]
    # 页尾带点的栏目标志（如“·本刊信息传真·”“·公益广告·”）之后是广告/启事，整页截断
    cut_y = None
    for i in rest:
        t = i["text"].strip()
        if i["y0"] > 0.55 * h and re.match(r"^[·\.]{1,2}", t) and re.search(r"广告|信息|启事|声明|征稿|敬告", t):
            cut_y = i["y0"] if cut_y is None else min(cut_y, i["y0"])
    if cut_y is not None:
        rest = [i for i in rest if i["y0"] < cut_y - 6]
    rest.sort(key=lambda i: (i["y0"], i["x0"]))
    wide_min = 0.6 * w
    bands, cur = [], None
    for it in rest:
        kind = "wide" if (it["w"] >= wide_min and it["x0"] < 0.28 * w and it["x1"] > 0.68 * w) else "band"
        if cur is not None and cur[0] == kind:
            cur[1].append(it)
        else:
            if cur is not None:
                bands.append(cur)
            cur = (kind, [it])
    if cur is not None:
        bands.append(cur)

    blocks, first_cont = [], None
    for kind, its in bands:
        if kind == "wide":
            its.sort(key=lambda i: (i["y0"], i["x0"]))
            b = flow_column(its, med_h, col=0)
            cl = min(i["x0"] for i in its)
            cont = its[0]["x0"] <= cl + 40 and not its[0].get("dropcap")
            if blocks and blocks[-1]["kind"] == "p" and b and b[0]["kind"] == "p" and cont:
                blocks[-1]["text"] += b[0]["text"]; b = b[1:]
            blocks.extend(b)
            if first_cont is None:
                first_cont = cont
        else:
            left = sorted([i for i in its if i["cx"] < w / 2], key=lambda i: (i["y0"], i["x0"]))
            right = sorted([i for i in its if i["cx"] >= w / 2], key=lambda i: (i["y0"], i["x0"]))
            for ci, col in enumerate((left, right)):
                if not col:
                    continue
                cb = flow_column(col, med_h, col=ci)
                cl = min(i["x0"] for i in col)
                cont = col[0]["x0"] <= cl + 40 and not col[0].get("dropcap")
                if first_cont is None and ci == 0:
                    first_cont = cont
                if ci == 1 and blocks and blocks[-1]["kind"] == "p" and cb and cb[0]["kind"] == "p" and cont:
                    blocks[-1]["text"] += cb[0]["text"]; cb = cb[1:]
                blocks.extend(cb)
    if first_cont is None:
        first_cont = True
    blocks = insert_figures(blocks, figs or [], w, h, page, cut_y)
    return blocks, first_cont


def process_jokes_band(band_items, vert, med_h, w):
    blocks = []
    left = sorted([i for i in band_items if i["cx"] < w / 2], key=lambda i: (i["y0"], i["x0"]))
    right = sorted([i for i in band_items if i["cx"] >= w / 2], key=lambda i: (i["y0"], i["x0"]))
    for ci, (col, vs) in enumerate(((left, [v for v in vert if v["cx"] < w / 2]), (right, [v for v in vert if v["cx"] >= w / 2]))):
        if not col:
            continue
        xs0 = sorted(i["x0"] for i in col if not i.get("dropcap") and not i.get("dropcap_cont"))
        cl = xs0[0] if xs0 else min(i["x0"] for i in col)
        cuts = []
        for v in vs:
            cands = [idx for idx, l in enumerate(col) if l["y0"] <= v["y0"] + 25]
            k = cands[-1] if cands else 0
            while k > 0:
                l = col[k]; pl = col[k - 1]
                if l.get("dropcap"):
                    break
                if l.get("dropcap_cont"):
                    k -= 1; continue
                if l["x0"] > cl + 40 and not (pl["x0"] > cl + 40 or pl.get("dropcap") or pl.get("dropcap_cont")):
                    break
                k -= 1
            cuts.append((k, v["text"].strip()))
        cuts.sort()
        start = 0
        for idx, txt in cuts:
            if idx > start:
                blocks.extend(flow_column(col[start:idx], med_h, True, col=ci))
            blocks.append(dict(kind="heading", text=txt, y=col[idx]["y0"], col=ci))
            start = idx
        blocks.extend(flow_column(col[start:], med_h, True, col=ci))
    return blocks


def build_jokes_page(items, w, h, section_names, center_headings=False, figs=None, page=0):
    med_h = body_median(items)
    items, vert = preprocess(items, med_h, section_names)
    heads = []
    if center_headings:
        keep = []
        for i in items:
            if abs(i["cx"] - w / 2) < 90 and i["h"] >= 1.25 * med_h and i["w"] < 700:
                heads.append(i)
            else:
                keep.append(i)
        items = keep
    heads.sort(key=lambda i: i["y0"])
    blocks, cur_band, hq = [], [], list(heads)
    for it in sorted(items, key=lambda i: (i["y0"], i["x0"])):
        while hq and it["y0"] > hq[0]["y0"]:
            blocks.extend(process_jokes_band(cur_band, vert, med_h, w))
            cur_band = []
            hd = hq.pop(0)
            blocks.append(dict(kind="heading", text=hd["text"].strip(), y=hd["y0"], col=None))
        cur_band.append(it)
    blocks.extend(process_jokes_band(cur_band, vert, med_h, w))
    blocks = insert_figures(blocks, figs or [], w, h, page)
    return blocks


# ----------------------------------------------------------------------------
# 章节拼装
# ----------------------------------------------------------------------------
def build_chapters(pages, analysis, recs, page_cfg, fixes, skip_pages, manual_chapters=None, figs_by_page=None, no_figures=False):
    """返回 chapters: [{title, section, author, pages, mode, blocks}]"""
    chapters = []

    def chapter_mode(ch):
        if ch.get("mode"):
            return ch["mode"]
        infos = [analysis[p] for p in ch["pages"] if p in analysis]
        if infos and infos[0]["kind"] == "jokes":
            return infos[0].get("mode", "jokes")
        return "story"

    if manual_chapters:
        plan = [dict(title=c.get("title", ""), section=c.get("section", ""), author=c.get("author", ""),
                     pages=list(c["pages"]), mode=c.get("mode", "")) for c in manual_chapters]
    else:
        plan = []
        cur = None
        for p in pages:
            info = analysis.get(p)
            if info is None or p in skip_pages:
                cur = None
                continue
            kind = info["kind"]
            if kind in ("cover", "graphic", "toc"):
                cur = None
                continue
            if kind == "story_start":
                cur = dict(title=info["title"] or "正文", section=info["section"], author=info["author"],
                           pages=[p], mode="story")
                plan.append(cur)
            elif kind == "jokes":
                if cur and cur["mode"].startswith("jokes"):
                    cur["pages"].append(p)
                else:
                    cur = dict(title=info["title"] or info["section"] or "笑话", section=info["section"],
                               author="", pages=[p], mode=info.get("mode", "jokes"))
                    plan.append(cur)
            else:  # continuation
                if cur is not None:
                    cur["pages"].append(p)
                # 前面还没有任何章节时（封面后的广告页等）直接忽略
        # 过滤空章节
        plan = [c for c in plan if c["pages"]]

    for ch in plan:
        mode = chapter_mode(ch)
        ch["mode"] = mode
        blocks = []
        for p in ch["pages"]:
            rec = recs.get(p)
            if rec is None:
                continue
            pc = page_cfg.get(p) or page_cfg.get(str(p)) or {}
            items = load_items(rec, pc, fixes)
            figs = [] if (no_figures or pc.get("no_figures")) else (figs_by_page or {}).get(p, [])
            if mode == "story":
                b, cont = build_story_page(items, rec["w"], rec["h"], {ch["section"]} if ch["section"] else set(), figs, p,
                                           ch.get("title", ""), ch.get("author", ""))
                if blocks and b:
                    j = 0
                    while j < len(b) and b[j]["kind"] == "figure":
                        j += 1
                    if j < len(b) and blocks[-1]["kind"] == "p" and b[j]["kind"] == "p":
                        prev = blocks[-1]["text"].rstrip()
                        if cont or (prev and prev[-1] not in SENT_END):
                            blocks[-1]["text"] += b[j]["text"]; del b[j]
                blocks.extend(b)
            elif mode == "jokes_center":
                blocks.extend(build_jokes_page(items, rec["w"], rec["h"], set(), True, figs, p))
            else:
                blocks.extend(build_jokes_page(items, rec["w"], rec["h"], set(), False, figs, p))
        # 清理
        for b in blocks:
            if b["kind"] == "figure":
                continue
            t = norm_text(b["text"]).strip()
            for k, v in (fixes or {}).items():
                t = t.replace(k, v)
            b["text"] = t
        blocks = [b for b in blocks if b["kind"] == "figure" or b["text"]]
        for b in blocks:
            if b["kind"] == "figure":
                continue
            t = b["text"]
            while t.count("“") > t.count("”"):
                t += "”"
            while t.count("”") > t.count("“"):
                t = "“" + t
            b["text"] = t
        if blocks:
            ch["blocks"] = blocks
            chapters.append(ch)
    return chapters


# ----------------------------------------------------------------------------
# EPUB 生成
# ----------------------------------------------------------------------------
CSS = """@charset "utf-8";
body { font-family: serif; line-height: 1.75; margin: 0 0.4em; text-align: justify; }
p { margin: 0; text-indent: 2em; }
h1.chapter-title { font-size: 1.55em; text-align: center; margin: 1.2em 0 0.2em 0; line-height: 1.35; font-weight: bold; }
p.kicker { text-indent: 0; text-align: center; font-size: 0.82em; letter-spacing: 0.15em; margin: 1.6em 0 0.2em 0; color: #666; }
p.byline { text-indent: 0; text-align: center; font-size: 0.95em; margin: 0.1em 0 1.4em 0; color: #444; }
h2.subhead { font-size: 1.08em; text-align: center; margin: 1.3em 0 0.6em 0; font-weight: bold; line-height: 1.4; }
p.attr { text-indent: 0; text-align: right; margin: 0.2em 0 0.8em 0; font-size: 0.92em; color: #444; }
p.scanlink { text-indent: 0; text-align: center; font-size: 0.85em; margin: 2em 0 1em 0; }
p.scanlink a { color: #555; text-decoration: none; }
div.scan-page { text-align: center; margin: 0 0 1.2em 0; page-break-after: always; }
div.scan-page img { max-width: 100%; height: auto; }
p.scan-cap { text-indent: 0; text-align: center; font-size: 0.8em; color: #777; margin: 0.2em 0 0.3em 0; }
div.cover { text-align: center; margin: 0; padding: 0; }
div.cover img { max-width: 100%; height: auto; }
ul.toc-list { list-style: none; margin: 0; padding: 0; }
ul.toc-list li { margin: 0.55em 0; text-indent: 0; }
ul.toc-list li a { text-decoration: none; }
span.toc-sec { color: #777; font-size: 0.85em; margin-right: 0.4em; }
span.toc-author { color: #666; font-size: 0.85em; margin-left: 0.4em; }
div.toc-scan { text-align: center; margin-top: 1.6em; }
div.toc-scan img { max-width: 100%; height: auto; }
p.note { text-indent: 0; font-size: 0.88em; color: #555; margin: 0.5em 0; }
div.figure { text-align: center; margin: 0.9em 0 0.9em 0; text-indent: 0; page-break-inside: avoid; }
div.figure img { max-width: 100%; height: auto; }
"""

XHTML_HEAD = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN" xml:lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<link rel="stylesheet" type="text/css" href="style.css"/>
</head>
<body>
"""


def esc(s):
    return html.escape(s, quote=False)


def write_epub(out_path, meta, chapters, pages, src_dir, scans=True, images=None):
    out_dir = os.path.join(src_dir, "epub_src")
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(os.path.join(out_dir, "META-INF"))
    os.makedirs(os.path.join(out_dir, "OEBPS", "images"))
    for name, data in (images or {}).items():
        with open(os.path.join(out_dir, "OEBPS", "images", name), "wb") as f:
            f.write(data)
    book_id = "urn:uuid:" + meta.get("uuid", "9f1d2c3e-5a6b-4c7d-8e9f-0a1b2c3d4e5f")

    def w(rel, content):
        path = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)

    w("mimetype", "application/epub+zip")
    w("META-INF/container.xml", """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
""")
    w("OEBPS/style.css", CSS)

    first_page = pages[0]
    has_cover = os.path.exists(os.path.join(out_dir, "OEBPS", "images", f"p{first_page:03d}.jpg"))
    cover_page = ""
    if has_cover:
        w("OEBPS/cover.xhtml", XHTML_HEAD.format(title="封面") +
          f'<div class="cover"><img src="images/p{first_page:03d}.jpg" alt="封面"/></div>\n</body>\n</html>\n')
        cover_page = "cover.xhtml"

    # 目录页
    toc = [XHTML_HEAD.format(title="目录"), '<h1 class="chapter-title">目录</h1>']
    toc.append(f'<p class="note">{esc(meta["title"])}</p>')
    toc.append('<ul class="toc-list">')
    for ch in chapters:
        sec = f'<span class="toc-sec">〔{esc(ch["section"])}〕</span>' if ch.get("section") else ""
        auth = f'<span class="toc-author">{esc(ch["author"])}</span>' if ch.get("author") else ""
        toc.append(f'<li>{sec}<a href="{ch["id"]}.xhtml">{esc(ch["title"])}</a>{auth}</li>')
    if scans:
        toc.append(f'<li><a href="scans_01.xhtml">原刊影印（第 {pages[0]}–{pages[-1]} 页）</a></li>')
    toc.append("</ul>")
    toc.append('<p class="note">说明：本书正文由原 PDF 经文字识别（OCR）后重新排版，可在 Kindle 上调整字号、字体、行距，支持搜索与查词典；受扫描精度所限，个别字词、标点及标题字形可能与原刊略有出入，插图与漫画未重绘。每章末尾附原刊影印链接，可对照原页。</p>')
    toc.append("</body>\n</html>\n")
    w("OEBPS/toc.xhtml", "\n".join(toc))

    scan_files = []
    if scans:
        for s in range(0, len(pages), 10):
            chunk = pages[s:s + 10]
            idx = s // 10 + 1
            fname = f"scans_{idx:02d}.xhtml"
            scan_files.append(fname)
            body = [XHTML_HEAD.format(title="原刊影印"), '<h1 class="chapter-title">原刊影印</h1>',
                    f'<p class="kicker">第 {chunk[0]}–{chunk[-1]} 页</p>']
            for p in chunk:
                body.append(f'<div class="scan-page" id="p{p:03d}"><p class="scan-cap">第 {p} 页</p><img src="images/p{p:03d}.jpg" alt="原刊第{p}页"/></div>')
            body.append("</body>\n</html>\n")
            w("OEBPS/" + fname, "\n".join(body))

    # 章节文件
    for ch in chapters:
        out = [XHTML_HEAD.format(title=esc(f'{ch["title"]}（{ch["section"]}）' if ch.get("section") else ch["title"])),
               '<section epub:type="chapter">']
        if ch.get("section"):
            out.append(f'<p class="kicker">{esc(ch["section"])}</p>')
        out.append(f'<h1 class="chapter-title">{esc(ch["title"])}</h1>')
        if ch.get("author"):
            out.append(f'<p class="byline">{esc(ch["author"])}</p>')
        for b in ch["blocks"]:
            t = esc(b["text"])
            if b["kind"] == "heading":
                out.append(f'<h2 class="subhead">{t}</h2>')
            elif b["kind"] == "attr":
                out.append(f'<p class="attr">{t}</p>')
            elif b["kind"] == "credit":
                continue
            elif b["kind"] == "figure":
                out.append(f'<div class="figure"><img src="images/{b["img"]}" alt="插图"/></div>')
            else:
                out.append(f"<p>{t}</p>")
        if scans:
            p0 = ch["pages"][0]
            f = f"scans_{(pages.index(p0)) // 10 + 1:02d}.xhtml"
            out.append(f'<p class="scanlink"><a href="{f}#p{p0:03d}">☞ 对照原刊影印（第 {ch["pages"][0]}–{ch["pages"][-1]} 页）</a></p>')
        out.append("</section>\n</body>\n</html>\n")
        w(f'OEBPS/{ch["id"]}.xhtml', "\n".join(out))

    # nav.xhtml
    nav = [XHTML_HEAD.format(title="导航"), '<nav epub:type="toc" id="toc"><h1>目录</h1><ol>']
    if cover_page:
        nav.append(f'<li><a href="{cover_page}">封面</a></li>')
    nav.append('<li><a href="toc.xhtml">目录</a></li>')
    for ch in chapters:
        nav.append(f'<li><a href="{ch["id"]}.xhtml">{esc(ch["title"])}</a></li>')
    if scans:
        nav.append(f'<li><a href="scans_01.xhtml">原刊影印（第 {pages[0]}–{pages[-1]} 页）</a></li>')
    nav.append("</ol></nav>")
    landmarks = []
    if cover_page:
        landmarks.append(f'<li><a epub:type="cover" href="{cover_page}">封面</a></li>')
    landmarks.append('<li><a epub:type="toc" href="toc.xhtml">目录</a></li>')
    if chapters:
        landmarks.append(f'<li><a epub:type="bodymatter" href="{chapters[0]["id"]}.xhtml">正文</a></li>')
    nav.append('<nav epub:type="landmarks" hidden="hidden"><ol>' + "".join(landmarks) + "</ol></nav>")
    nav.append("</body>\n</html>\n")
    w("OEBPS/nav.xhtml", "\n".join(nav))

    # toc.ncx
    ncx = ['<?xml version="1.0" encoding="utf-8"?>',
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">',
           f'<head><meta name="dtb:uid" content="{book_id}"/><meta name="dtb:depth" content="1"/><meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>',
           f'<docTitle><text>{esc(meta["title"])}</text></docTitle>', '<navMap>']
    play = [1]

    def np_(label, src):
        s = f'<navPoint id="np{play[0]}" playOrder="{play[0]}"><navLabel><text>{esc(label)}</text></navLabel><content src="{src}"/></navPoint>'
        play[0] += 1
        return s
    if cover_page:
        ncx.append(np_("封面", cover_page))
    ncx.append(np_("目录", "toc.xhtml"))
    for ch in chapters:
        ncx.append(np_(ch["title"], f'{ch["id"]}.xhtml'))
    if scans:
        ncx.append(np_(f"原刊影印（第 {pages[0]}–{pages[-1]} 页）", "scans_01.xhtml"))
    ncx.append("</navMap></ncx>")
    w("OEBPS/toc.ncx", "\n".join(ncx))

    manifest = ['<item id="css" href="style.css" media-type="text/css"/>',
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="toc-page" href="toc.xhtml" media-type="application/xhtml+xml"/>']
    spine = []
    if cover_page:
        manifest.append('<item id="cover-page" href="cover.xhtml" media-type="application/xhtml+xml"/>')
        spine.append('<itemref idref="cover-page"/>')
    spine.append('<itemref idref="toc-page"/>')
    for ch in chapters:
        manifest.append(f'<item id="{ch["id"]}" href="{ch["id"]}.xhtml" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="{ch["id"]}"/>')
    for i, fname in enumerate(scan_files, 1):
        manifest.append(f'<item id="scans{i}" href="{fname}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="scans{i}"/>')
    cover_name = f"p{first_page:03d}.jpg"
    if has_cover:
        manifest.append(f'<item id="cover-image" href="images/{cover_name}" media-type="image/jpeg" properties="cover-image"/>')
    for name in sorted((images or {}).keys()):
        if name == cover_name:
            continue
        iid = "img_" + re.sub(r"[^A-Za-z0-9]+", "_", os.path.splitext(name)[0])
        manifest.append(f'<item id="{iid}" href="images/{name}" media-type="image/jpeg"/>')
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="zh-CN">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">{book_id}</dc:identifier>
<dc:title>{esc(meta["title"])}</dc:title>
<dc:creator>{esc(meta["author"])}</dc:creator>
<dc:language>zh-CN</dc:language>
<dc:date>{esc(meta.get("date", ""))}</dc:date>
<dc:source>{esc(meta.get("source", ""))}</dc:source>
<meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>
{f'<meta name="cover" content="cover-image"/>' if has_cover else ''}
</metadata>
<manifest>
{chr(10).join(manifest)}
</manifest>
<spine toc="ncx">
{chr(10).join(spine)}
</spine>
</package>
"""
    w("OEBPS/content.opf", opf)

    if os.path.exists(out_path):
        os.remove(out_path)
    with zipfile.ZipFile(out_path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for root, dirs, files in os.walk(out_dir):
            for fn in sorted(files):
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, out_dir).replace("\\", "/")
                if rel == "mimetype":
                    continue
                z.write(full, rel, compress_type=zipfile.ZIP_DEFLATED)
    shutil.rmtree(out_dir, ignore_errors=True)


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def collect_pdfs(paths, recursive=False):
    """把命令行里的文件/文件夹展开成 PDF 文件列表（文件夹按文件名排序）。"""
    out = []
    for pth in paths:
        p = os.path.abspath(pth)
        if os.path.isdir(p):
            if recursive:
                for root, dirs, files in os.walk(p):
                    dirs.sort()
                    for fn in sorted(files):
                        if fn.lower().endswith(".pdf"):
                            out.append(os.path.join(root, fn))
            else:
                for fn in sorted(os.listdir(p)):
                    fp = os.path.join(p, fn)
                    if os.path.isfile(fp) and fn.lower().endswith(".pdf"):
                        out.append(fp)
        elif os.path.isfile(p) and p.lower().endswith(".pdf"):
            out.append(p)
        else:
            print("跳过（不是 PDF 或文件夹）：", pth)
    return out


def process_pdf(pdf_path, args, out_path, cfg_override=None, pymupdf=None):
    """处理单个 PDF：OCR（带缓存）→ 版面分析 → 插图检测 → 组装章节 → 写 EPUB。返回 (out_path, chapters, n_figs)。"""
    if pymupdf is None:
        pymupdf = ensure_deps()
    pdf_path = os.path.abspath(pdf_path)
    cfg = cfg_override
    if cfg is None:
        auto_cfg = os.path.splitext(pdf_path)[0] + ".config.json"
        if os.path.exists(auto_cfg):
            with open(auto_cfg, encoding="utf-8") as f:
                cfg = json.load(f)
            print("加载配置文件：", auto_cfg)
    cfg = cfg or {}
    fixes = cfg.get("fixes", {})
    page_cfg = {int(k): v for k, v in cfg.get("page_cfg", {}).items()}
    skip_pages = set(cfg.get("skip_pages", []))
    manual_chapters = cfg.get("chapters")
    no_figures = bool(getattr(args, "no_figures", False) or cfg.get("no_figures", False))

    doc = pymupdf.open(pdf_path)
    n_total = doc.page_count
    start = max(1, args.start)
    end = min(n_total, args.end) if args.end else n_total
    pages = list(range(start, end + 1))
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    title = args.title or cfg.get("title") or stem
    author = args.author or cfg.get("author") or "佚名"
    if not out_path:
        out_path = os.path.join(os.path.dirname(pdf_path), stem + "_重排版.epub")
    cdir = cache_dir_for(pdf_path)

    print(f"PDF：{stem}（共 {n_total} 页，本次处理第 {start}–{end} 页）")
    print(f"OCR 缓存：{cdir}")

    # 1) 逐页 OCR（带缓存）
    recs = {}
    engine = None
    t0 = time.time()
    n_ocr = 0
    for p in pages:
        cfile = os.path.join(cdir, f"p{p:03d}.json")
        if os.path.exists(cfile) and not args.force_ocr:
            try:
                rec = normalize_rec(json.load(open(cfile, encoding="utf-8")))
                if rec.get("items") is not None and rec.get("w"):
                    recs[p] = rec
                    continue
            except Exception:
                pass
        if engine is None:
            import logging
            logging.disable(logging.INFO)
            from rapidocr import RapidOCR
            engine = RapidOCR()
        page = doc[p - 1]
        items, w, h = ocr_page(pymupdf, engine, page, os.path.join(cdir, f"p{p:03d}.png"), args.dpi, not args.force_ocr)
        rec = normalize_rec(dict(page=p, w=w, h=h, items=items))
        with open(cfile, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        recs[p] = rec
        n_ocr += 1
        print(f"  OCR 第 {p} 页 ... {len(items)} 行  ({time.time() - t0:.0f}s)", flush=True)
    print(f"OCR 完成：{len(pages)} 页（新识别 {n_ocr} 页，{time.time() - t0:.0f}s）")

    # 2) 页面类型分析
    analysis = {}
    for p in pages:
        rec = recs[p]
        analysis[p] = analyze_page(p, load_items(rec, page_cfg.get(p), fixes), rec["w"], rec["h"])
    print("页面识别：")
    for p in pages:
        a = analysis[p]
        if a["kind"] in ("story_start", "jokes", "toc"):
            extra = a.get("title", "")
            if a.get("author"):
                extra += f" ／ {a['author']}"
            print(f"  p{p:3d}  {a['kind']:<12} {a.get('section', ''):<8} {extra}")
        elif a["kind"] == "graphic":
            print(f"  p{p:3d}  graphic（广告/漫画/无正文，仅影印）")

    # 3) 插图检测（版面分析）
    figs_by_page = {}
    if not no_figures:
        try:
            import numpy as np
            for p in pages:
                rec = recs[p]
                try:
                    dpi_use = 72.0 * rec["w"] / doc[p - 1].rect.width
                    pix = doc[p - 1].get_pixmap(dpi=int(round(dpi_use)), colorspace=pymupdf.csGRAY)
                    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
                    figs = detect_figures(gray, rec["items"], pix.width, pix.height)
                    if figs:
                        figs_by_page[p] = figs
                except Exception:
                    pass
            print(f"插图检测：共 {sum(len(v) for v in figs_by_page.values())} 处（分布在 {len(figs_by_page)} 页）")
        except Exception as e:
            print("插图检测不可用（缺少 numpy/cv2）：", e)

    # 4) 组装章节
    chapters = build_chapters(pages, analysis, recs, page_cfg, fixes, skip_pages, manual_chapters,
                              figs_by_page, no_figures)
    for i, ch in enumerate(chapters, 1):
        ch["id"] = f"ch{i:03d}"
    print("生成章节：")
    total_figs = 0
    for ch in chapters:
        n_char = sum(len(b["text"]) for b in ch["blocks"])
        n_fig = sum(1 for b in ch["blocks"] if b["kind"] == "figure")
        total_figs += n_fig
        figtxt = f"，插图 {n_fig} 幅" if n_fig else ""
        print(f"  {ch['id']}  {ch['title']}（{ch.get('section', '')}，{ch.get('author', '')}）  第 {ch['pages'][0]}–{ch['pages'][-1]} 页  {n_char} 字{figtxt}")

    # 5) 导出页面图片与插图裁切
    import io
    from PIL import Image
    images = {}
    for p in pages:
        page = doc[p - 1]
        img = None
        try:
            if page.get_images(full=True):
                xref = page.get_images(full=True)[0][0]
                d = doc.extract_image(xref)
                data = d["image"]
                if d["ext"] in ("jpg", "jpeg", "png"):
                    img = data
                else:
                    im = Image.open(io.BytesIO(data)).convert("RGB")
                    buf = io.BytesIO(); im.save(buf, "JPEG", quality=88); img = buf.getvalue()
        except Exception:
            img = None
        if img is None:
            img = page.get_pixmap(dpi=110).tobytes("jpg")
        images[f"p{p:03d}.jpg"] = img

    used_pages = set()
    used_figs = set()
    for ch in chapters:
        used_pages.update(ch["pages"])
        for b in ch["blocks"]:
            if b["kind"] == "figure":
                used_figs.add(b["img"])
    if figs_by_page:
        for p, figs in figs_by_page.items():
            if p not in used_pages or not figs:
                continue
            rec = recs[p]
            page = doc[p - 1]
            raw = None
            try:
                imgs = page.get_images(full=True)
                if imgs:
                    d = doc.extract_image(imgs[0][0])
                    raw = Image.open(io.BytesIO(d["image"])).convert("RGB")
            except Exception:
                raw = None
            if raw is None:
                pix = page.get_pixmap(dpi=200)
                raw = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            scale = raw.width / float(rec["w"])
            for k, (x0, y0, x1, y1) in enumerate(figs):
                if f"fig_p{p:03d}_{k + 1}.jpg" not in used_figs:
                    continue
                pad = 3
                box = (max(0, int((x0 - pad) * scale)), max(0, int((y0 - pad) * scale)),
                       min(raw.width, int((x1 + pad) * scale)), min(raw.height, int((y1 + pad) * scale)))
                if box[2] - box[0] < 20 or box[3] - box[1] < 20:
                    continue
                crop = raw.crop(box)
                buf = io.BytesIO()
                crop.save(buf, "JPEG", quality=88)
                images[f"fig_p{p:03d}_{k + 1}.jpg"] = buf.getvalue()

    # 6) 写 EPUB
    meta = dict(title=title, author=author, source=os.path.basename(pdf_path), date=str(cfg.get("date", "")), uuid="")
    src_tmp = os.path.join(cdir, "_build")
    os.makedirs(src_tmp, exist_ok=True)
    write_epub(out_path, meta, chapters, pages, src_tmp, scans=not args.no_scans, images=images)
    shutil.rmtree(src_tmp, ignore_errors=True)
    print(f"完成：{out_path}（{os.path.getsize(out_path) / 1048576:.2f} MB，插图 {total_figs} 幅）")
    return out_path, chapters, total_figs


def main():
    import argparse
    ap = argparse.ArgumentParser(description="扫描版 PDF -> OCR 重排 EPUB（v2：带插图 + 文件夹批量）")
    ap.add_argument("paths", nargs="+", help="PDF 文件或文件夹（文件夹会批量转换其中所有 PDF）")
    ap.add_argument("-o", "--output", default="", help="输出 EPUB 路径（仅单个 PDF 时有效；默认：PDF 同目录 <文件名>_重排版.epub）")
    ap.add_argument("--config", default="", help="可选 JSON 配置文件（批量时对所有 PDF 生效；也可把配置命名为 <PDF名>.config.json 放在 PDF 旁边自动加载）")
    ap.add_argument("--start", type=int, default=1, help="起始页（1 起，默认 1）")
    ap.add_argument("--end", type=int, default=0, help="结束页（含，默认全部）")
    ap.add_argument("--dpi", type=int, default=144, help="OCR 渲染分辨率（默认 144）")
    ap.add_argument("--title", default="", help="书名（默认取 PDF 文件名）")
    ap.add_argument("--author", default="", help="作者/编者")
    ap.add_argument("--no-scans", action="store_true", help="不生成原刊影印附录（体积小）")
    ap.add_argument("--no-figures", action="store_true", help="不提取/插入文章插图")
    ap.add_argument("--force-ocr", action="store_true", help="忽略文字层与 OCR 缓存，全部重新识别")
    ap.add_argument("--recursive", action="store_true", help="文件夹模式下递归处理子文件夹")
    ap.add_argument("--skip-existing", action="store_true", help="输出 EPUB 已存在则跳过")
    args = ap.parse_args()

    pymupdf = ensure_deps()
    pdfs = collect_pdfs(args.paths, args.recursive)
    if not pdfs:
        print("没有找到 PDF 文件。")
        sys.exit(1)
    cfg_override = None
    if args.config:
        with open(args.config, encoding="utf-8") as f:
            cfg_override = json.load(f)

    single = len(pdfs) == 1
    if not single and (args.title or args.author or args.output):
        print("提示：批量模式下 --title / --author / -o 不生效（各文件使用自己的文件名和配置）。")
    ok, fail = [], []
    t0 = time.time()
    for i, pdf in enumerate(pdfs, 1):
        print("=" * 72)
        print(f"[{i}/{len(pdfs)}] {pdf}")
        out = args.output if single else ""
        if args.skip_existing:
            out_chk = out or os.path.join(os.path.dirname(pdf), os.path.splitext(os.path.basename(pdf))[0] + "_重排版.epub")
            if os.path.exists(out_chk):
                print("已存在，跳过：", out_chk)
                ok.append(out_chk)
                continue
        try:
            out_real, _, _ = process_pdf(pdf, args, out, cfg_override, pymupdf)
            ok.append(out_real)
        except Exception as e:
            import traceback
            traceback.print_exc()
            fail.append((pdf, str(e)))
    print("=" * 72)
    print(f"全部完成：成功 {len(ok)} 个，失败 {len(fail)} 个，用时 {time.time() - t0:.0f}s")
    for f, e in fail:
        print("  失败：", f, "->", e)
    if fail:
        sys.exit(2)


if __name__ == "__main__":
    main()
