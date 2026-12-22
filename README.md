## x-toolset

> 平时经常用到的效率小脚本

### 自动生成markdown目录

为markdown生成目录,方便在github上阅读

[gittoc源码](/lib/gittoc.py)

使用方式:`python gittoc.py xxxx.md`

### 将幕布思维导图转成markdown并标上序号

[opml2Md源码](/lib/opml2Md.py)

使用方式: `python opml2Md.py a.opml`

### 为markdown标题添加序号

[AddTitleNumber源码](/lib/AddTitleNumber.py)

使用方式: `python AddTitleNumber.py a.md`

### 扫描版 PDF 转重排 EPUB（适配 Kindle）

扫描版 PDF 没有文字层，直接转成图片版 EPUB 在 Kindle 上依然看不清。本脚本逐页 OCR 后重新排版：文字按设备分辨率重新渲染，可调字号、换字体、搜索、查词典；自动识别封面、目录、广告页、文章起始页与栏目页并分章；自动提取文章插图、题图、四格漫画按阅读顺序插回正文；每章末尾附原刊影印链接。

[pdf2epub 源码](/lib/pdf2epub.py) ｜ [示例配置](/lib/pdf2epub.config.example.json)

使用方式:

```bash
# 单个 PDF，输出到同目录 <文件名>_重排版.epub
python pdf2epub.py "故事会 2006第02期.pdf"

# 批量：转换文件夹里所有 PDF
python pdf2epub.py "D:/杂志/故事会"

# 批量：含子文件夹，已生成的跳过
python pdf2epub.py "D:/杂志" --recursive --skip-existing

# 先试跑前 50 页
python pdf2epub.py 某书.pdf --end 50

# 不要原刊影印附录 / 不要插图
python pdf2epub.py 某书.pdf --no-scans --no-figures
```

首次运行会自动 `pip install` 缺失的依赖（pymupdf、pillow、rapidocr、onnxruntime、numpy、opencv-python-headless），无需手动安装。

常用参数:

| 参数 | 说明 |
| --- | --- |
| `-o, --output` | 输出 EPUB 路径（仅单个 PDF 时有效；默认 PDF 同目录 `<文件名>_重排版.epub`） |
| `--start` / `--end` | 起止页（1 起，含结束页；默认全部） |
| `--dpi` | OCR 渲染分辨率，默认 144 |
| `--title` / `--author` | 书名 / 作者（默认取 PDF 文件名） |
| `--no-scans` | 不生成原刊影印附录（体积小） |
| `--no-figures` | 不提取/插入文章插图 |
| `--force-ocr` | 忽略缓存，全部重新 OCR |
| `--recursive` | 文件夹模式下递归处理子文件夹 |
| `--skip-existing` | 输出 EPUB 已存在则跳过 |
| `--config` | 指定 JSON 配置文件（批量时对所有 PDF 生效） |

工作流程:

1. 逐页 OCR，结果缓存在 `~/.pdf2epub_cache/<PDF文件名>/pNNN.json`，中断后重跑会接着上次进度
2. 识别页面类型：封面、目录、整页广告/彩铃/漫画页（只保留影印）、文章起始页（含竖排大标题）、笑话/幽默栏目页、续页
3. 检测插图：把 OCR 文字框从页面墨迹中涂掉，剩余墨迹的连通块即插图区域，从原图高清裁切（保留彩色）
4. 组装章节：合并跨页段落、清理首字下沉、识别小标题和作者署名、处理双栏/居中标题栏目
5. 生成 EPUB 3（含 NCX、封面、带链接目录、每章链接到原刊影印），兼容 Kindle「发送到 Kindle」和 Calibre

可选配置（JSON）：把配置文件命名为 `<PDF文件名>.config.json` 放在 PDF 旁边会自动加载，也可用 `--config` 指定。示例见 [lib/pdf2epub.config.example.json](/lib/pdf2epub.config.example.json)。

```json
{
  "title": "书名",
  "author": "作者",
  "skip_pages": [2, 3, 12],
  "no_figures": false,
  "page_cfg": {
    "15": {"crop_top": 950},
    "40": {"right_crop_bottom": 1280},
    "27": {"crop_bottom": 1345},
    "20": {"drop_text": ["百姓话题"]},
    "90": {"drop_rect": [[780, 1580, 1460, 1810]]},
    "13": {"no_figures": true}
  },
  "chapters": [
    {"title": "笑话16则", "section": "笑话", "author": "杨思路 等", "pages": [6, 7, 8, 9], "mode": "jokes"}
  ],
  "fixes": {"识别错的词": "正确的词"}
}
```

- `skip_pages`：这些页不进入正文（只保留影印）
- `page_cfg`：按页裁剪/过滤，`crop_top` 只保留 y>= 指定值的内容，`crop_bottom` 去掉 y>= 指定值的内容，`right_crop_bottom` 去掉右栏 y>= 指定值的广告框，`drop_text` 丢弃包含指定文字的行，`drop_rect` 丢弃矩形 `[x0, y0, x1, y1]` 内的文字（页内小广告、启事），`no_figures` 该页不提取插图（像素坐标以 OCR 渲染图 1475x1930 为基准）
- `chapters`：手工指定章节，不给则自动识别；`mode` 取值为 `story`（故事正文，默认）、`jokes`（笑话栏目，左栏读完读右栏）、`jokes_center`（跨栏居中标题的栏目，如快乐辞典）
- `fixes`：全文替换，用于修正 OCR 常见错字

注意:

- 自动分章偶尔会把竖排作者名漏掉、把页尾「敬告作者」等小启事混进正文，可用 `chapters` 手工指定章节、`page_cfg` 裁剪处理
- 插图检测基于墨迹块的启发式规则，遇到整页艺术字、大面积底纹等特殊版式可能多检或漏检，可用 `page_cfg` 对单页关闭
- OCR 难免有少量错字，介意可在 `fixes` 中补充替换词
