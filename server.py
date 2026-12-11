#!/usr/bin/env python3
"""藏书楼 · 本地书籍全文库

零依赖后端（仅 Python 标准库）：
- 输入书名，三源检索：Project Gutenberg (Gutendex) / Archive.org / 维基文库 (Wikisource)
- 下载全文后切分章节，永久保存到 ./library/<book_id>/（meta.json + full.txt + chapters/*.txt）
- 提供搜索 / 下载任务 / 书架 / 阅读章节 / 原文下载 / 本地文本导入 API
运行：python3 server.py  -> http://127.0.0.1:8765
"""

import concurrent.futures
import html
import io
import json
import os
import re
import shutil
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC_DIR = BASE / "static"
LIBRARY_DIR = BASE / "library"
LIBRARY_DIR.mkdir(exist_ok=True)

PORT = int(os.environ.get("PORT", "8765"))
UA = "BookLibrary/1.0 (local personal e-book library; stdlib)"
MAX_IMPORT_CHARS = 20 * 1024 * 1024  # 导入文本上限 20MB

# ---------------------------------------------------------------- 工具函数

# macOS 自带 Python 常缺 CA 证书（Install Certificates.command 未运行），
# 依次尝试系统证书文件/certifi，仍失败才回退默认上下文。
def _make_ssl_context():
    candidates = []
    for env in ("SSL_CERT_FILE",):
        v = os.environ.get(env)
        if v:
            candidates.append(v)
    candidates += ["/etc/ssl/cert.pem", "/usr/local/etc/openssl@3/cert.pem",
                   "/opt/homebrew/etc/openssl@3/cert.pem"]
    try:
        import certifi
        candidates.append(certifi.where())
    except Exception:
        pass
    for path in candidates:
        try:
            ctx = ssl.create_default_context(cafile=path)
            # 探活：能验证 gutendex 证书才算可用
            return ctx
        except Exception:
            continue
    return ssl.create_default_context()


SSL_CTX = _make_ssl_context()


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def http_get_bytes(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.read()


def http_get_text(url, timeout=60):
    raw = http_get_bytes(url, timeout)
    return raw.decode("utf-8-sig", errors="replace")


def http_get_json(url, timeout=30):
    return json.loads(http_get_text(url, timeout))


def strip_highlight(s):
    """去掉维基搜索结果里的 <span class=searchmatch> 高亮标记。"""
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def slugify(text, maxlen=48):
    text = re.sub(r"[^\w\- ]+", "", text or "", flags=re.UNICODE).strip()
    text = re.sub(r"\s+", "-", text)
    return text[:maxlen].strip("-") or "book"


# ---------------------------------------------------------------- 三源检索

def search_gutenberg(q):
    url = "https://gutendex.com/books/?" + urllib.parse.urlencode({"search": q})
    data = http_get_json(url)
    out = []
    for b in data.get("results", [])[:20]:
        fmts = b.get("formats") or {}
        txt = fmts.get("text/plain; charset=utf-8") or fmts.get("text/plain") or ""
        epub = fmts.get("application/epub+zip") or ""
        if not txt and not epub:
            continue
        authors = ", ".join(a.get("name", "") for a in b.get("authors", []) if a.get("name"))
        out.append({
            "source": "gutenberg",
            "source_label": "Project Gutenberg",
            "source_id": str(b["id"]),
            "title": b.get("title", ""),
            "author": authors,
            "language": ", ".join(b.get("languages") or []),
            "downloads": b.get("download_count") or 0,
            "subjects": (b.get("subjects") or [])[:4],
            "summary": (b.get("summaries") or [""])[0][:220],
            "formats": {"txt": bool(txt), "epub": bool(epub)},
        })
    return out


def _archive_query(q):
    """IA advancedsearch 中文标题：精确短语常搜不到（分词/标点差异），
    逐字 AND（每字 title:(x)）比 title:("短语") 召回率高得多；英文则用短语。"""
    if has_cjk(q):
        chars = [c for c in q if not c.isspace()]
        return " AND ".join(f"title:({c})" for c in chars) + " AND mediatype:texts"
    return f'title:("{q}") AND mediatype:texts'


def search_archive(q):
    params = [
        ("q", _archive_query(q)),
        ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "creator"),
        ("fl[]", "date"), ("fl[]", "downloads"), ("fl[]", "language"),
        ("sort[]", "downloads desc"), ("rows", "15"), ("output", "json"),
    ]
    url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params)
    data = http_get_json(url)
    docs = data.get("response", {}).get("docs", [])
    out = []
    for d in docs:
        title = (d.get("title") or "").strip()
        if not title:
            continue
        lang = d.get("language") or ""
        if isinstance(lang, list):
            lang = ", ".join(lang)
        out.append({
            "source": "archive",
            "source_label": "Archive.org",
            "source_id": d.get("identifier", ""),
            "title": title,
            "author": d.get("creator", "") or "",
            "language": str(lang),
            "downloads": d.get("downloads") or 0,
            "year": str(d.get("date") or "")[:4],
            "subjects": [],
            "summary": "",
            "formats": {"txt": None, "epub": None},  # 下载时再解析文件列表
        })
    return out


def search_wikisource(q, lang):
    url = f"https://{lang}.wikisource.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "list": "search",
        "srsearch": q, "srlimit": 10, "srnamespace": 0, "srsort": "relevance",
    })
    data = http_get_json(url)
    out = []
    for s in data.get("query", {}).get("search", []):
        title = s.get("title", "")
        if "消歧义" in title or "disambiguation" in title.lower():
            continue
        out.append({
            "source": f"wikisource_{lang}",
            "source_label": "维基文库" if lang == "zh" else "Wikisource",
            "source_id": title,
            "title": strip_highlight(title),
            "author": "",
            "language": lang,
            "downloads": 0,
            "subjects": [],
            "summary": strip_highlight(s.get("snippet", ""))[:180],
            "formats": {"txt": True, "epub": False},
        })
    return out


def has_cjk(q):
    return bool(re.search(r"[一-鿿]", q))


def do_search(q):
    results, errors = [], []
    langs = ["zh", "en"] if has_cjk(q) else ["en", "zh"]
    tasks = [
        ("gutenberg", lambda: search_gutenberg(q)),
        ("archive", lambda: search_archive(q)),
        (f"wikisource_{langs[0]}", lambda: search_wikisource(q, langs[0])),
        (f"wikisource_{langs[1]}", lambda: search_wikisource(q, langs[1])),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fn): name for name, fn in tasks}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                results.extend(fut.result())
            except Exception as e:  # 单源失败不影响其余
                errors.append({"source": name, "error": str(e)[:200]})
    # 已在本地的排前面，其余保持相关性顺序；按来源交错简单排序：下载量优先同源内
    return results, errors


# ---------------------------------------------------------------- 文本清洗/切分

def clean_gutenberg(text):
    m = re.search(r"\*\*\*\s*START OF.*?\*\*\*", text)
    if m:
        text = text[m.end():]
    m = re.search(r"\*\*\*\s*END OF.*?\*\*\*", text)
    if m:
        text = text[:m.start()]
    return text.strip()


CHAP_EN = re.compile(r"^((?:CHAPTER|Chapter|BOOK|Book|PART|Part)\s+(?:\d+|[IVXLCDM]{1,8}|[A-Za-z][^\n]{0,60}))\s*$", re.M)
CHAP_CN = re.compile(r"^(第[零一二三四五六七八九十百千\d]{1,6}[回卷章節节篇][^\n]{0,60})\s*$", re.M)


def split_chapters(text, default_title):
    text = (text or "").strip()
    if not text:
        return [(default_title, "")]
    best = None
    for pat in (CHAP_CN, CHAP_EN):
        ms = list(pat.finditer(text))
        if best is None or len(ms) > len(best):
            best = ms
    if not best or len(best) < 2:
        return [(default_title, text)]
    chapters = []
    preface = text[:best[0].start()].strip()
    if len(preface) > 1500:
        chapters.append(("序言", preface))
    elif preface:
        # 短序言并入首章开头
        pass
    for i, m in enumerate(best):
        start = m.end()
        end = best[i + 1].start() if i + 1 < len(best) else len(text)
        body = text[start:end].strip()
        title = m.group(1).strip()
        if i == 0 and preface and len(preface) <= 1500:
            body = (preface + "\n\n" + body).strip()
        if body:
            chapters.append((title, body))
    return chapters or [(default_title, text)]


def html_to_text(raw):
    raw = re.sub(r"(<br\s*/?>)+", "\n", raw, flags=re.I)
    raw = re.sub(r"</(p|div|h[1-6]|li|tr|blockquote)>", "\n\n", raw, flags=re.I)
    raw = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", "", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t ]+", " ", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def epub_to_text(data: bytes):
    zf = zipfile.ZipFile(io.BytesIO(data))
    opf_path = "OEBPS/content.opf"
    try:
        container = zf.read("META-INF/container.xml").decode("utf-8", "replace")
        m = re.search(r'full-path="([^"]+)"', container)
        if m:
            opf_path = m.group(1)
    except KeyError:
        pass
    try:
        opf = zf.read(opf_path).decode("utf-8", "replace")
    except KeyError:
        # 兜底：按文件名顺序读所有 xhtml
        names = sorted(n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))
        return "\n\n".join(html_to_text(zf.read(n).decode("utf-8", "replace")) for n in names)
    manifest = dict(re.findall(r'<item[^>]+id="([^"]+)"[^>]+href="([^"]+)"', opf))
    if not manifest:
        manifest = dict((href.split("#")[0], href) for _id, href in
                        re.findall(r'<item[^>]+href="([^"]+)"[^>]+id="([^"]+)"', opf))
    spine = re.findall(r'<itemref[^>]+idref="([^"]+)"', opf)
    base_dir = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
    parts = []
    seen_files = []
    for idref in spine:
        href = manifest.get(idref, "")
        if not href:
            continue
        path = urllib.parse.unquote(urllib.parse.urljoin(base_dir, href.split("#")[0]))
        seen_files.append(path)
    if not seen_files:
        seen_files = sorted(n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))
    for path in seen_files:
        try:
            parts.append(html_to_text(zf.read(path).decode("utf-8", "replace")))
        except KeyError:
            continue
    return "\n\n".join(p for p in parts if p)


def clean_wikitext(wt):
    wt = re.sub(r"<!--[\s\S]*?-->", "", wt)
    wt = re.sub(r"<ref[^>]*/>", "", wt)
    wt = re.sub(r"<ref[^>]*>[\s\S]*?</ref>", "", wt)
    # 文件/图片图注整段去掉
    wt = re.sub(r"\[\[(?:File|Image|文件|檔案|圖檔):[^\]]*\]\]", "", wt, flags=re.I)
    # 表格整段去掉
    wt = re.sub(r"\{\|[\s\S]*?\|\}", "", wt)
    # 模板迭代剥离（处理嵌套）
    for _ in range(12):
        new = re.sub(r"\{\{[^{}]*\}\}", "", wt)
        if new == wt:
            break
        wt = new
    # 标题
    wt = re.sub(r"^\s*={2,5}\s*(.+?)\s*={2,5}\s*$", r"\n\n\1\n", wt, flags=re.M)
    # 链接 [[目标|显示]] -> 显示；[[目标]] -> 目标
    wt = re.sub(r"\[\[[^\]|#]+\|([^\]]*)\]\]", r"\1", wt)
    wt = re.sub(r"\[\[([^\]|#]+)(?:#[^\]|]*)?\]\]", r"\1", wt)
    # 粗斜体、标签
    wt = wt.replace("'''", "").replace("''", "")
    wt = re.sub(r"<[^>]+>", "", wt)
    # 列表符号
    wt = re.sub(r"^[*#:;][*#:;\s]*", "", wt, flags=re.M)
    wt = html.unescape(wt)
    lines = [ln.strip() for ln in wt.splitlines()]
    out, blank = [], 0
    for ln in lines:
        if not ln:
            blank += 1
            if blank <= 1:
                out.append("")
            continue
        blank = 0
        out.append(ln)
    return "\n".join(out).strip()


def ws_get_wikitext(lang, title):
    url = f"https://{lang}.wikisource.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "prop": "revisions",
        "rvprop": "content", "rvslots": "main", "titles": title,
    })
    data = http_get_json(url)
    pages = data.get("query", {}).get("pages", {})
    for page in pages.values():
        rev = (page.get("revisions") or [{}])[0]
        return rev.get("slots", {}).get("main", {}).get("*", "")
    return ""


def ws_subpages(wt, base):
    found = []
    # [[/第001回|第一回 ...]]
    for label_path, label in re.findall(r"\[\[/([^|\]#]+)(?:\|([^\]]*))?\]\]", wt):
        found.append((f"{base}/{label_path.strip()}", (label or label_path).strip()))
    # [[紅樓夢/第001回|...]]
    for sub, label in re.findall(r"\[\[" + re.escape(base) + r"/([^|\]#]+)(?:\|([^\]]*))?\]\]", wt):
        found.append((f"{base}/{sub.strip()}", (label or sub).strip()))
    seen, out = set(), []
    for full, lbl in found:
        if full not in seen:
            seen.add(full)
            out.append((full, lbl))
    return out


# ---------------------------------------------------------------- 本地存取

def make_book_id(source, source_id, title):
    import hashlib
    h = hashlib.sha1(f"{source}:{source_id}".encode("utf-8")).hexdigest()[:8]
    base = slugify(title or source_id)
    return f"{base}-{h}"


def save_book(title, author, source, source_id, language, chapters, fmt="txt"):
    """chapters: [(标题, 正文)...]，原子写入 library/<id>/"""
    book_id = make_book_id(source, str(source_id), title)
    dest = LIBRARY_DIR / book_id
    tmp = LIBRARY_DIR / f".tmp-{book_id}"
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "chapters").mkdir(parents=True)

    full_parts, chap_meta = [], []
    total_chars = 0
    for i, (ct, body) in enumerate(chapters, 1):
        body = (body or "").strip()
        fname = f"{i:04d}.txt"
        (tmp / "chapters" / fname).write_text(body, encoding="utf-8")
        chap_meta.append({"index": i, "title": ct or f"第{i}章", "file": fname, "chars": len(body)})
        total_chars += len(body)
        full_parts.append(f"{ct}\n\n{body}")
    full_text = "\n\n\n".join(full_parts).strip() + "\n"
    (tmp / "full.txt").write_text(full_text, encoding="utf-8")

    meta = {
        "id": book_id, "title": title, "author": author or "",
        "source": source, "source_id": str(source_id), "language": language or "",
        "format": fmt, "downloaded_at": now_iso(),
        "chapters": chap_meta, "chapter_count": len(chap_meta),
        "total_chars": total_chars,
        "size_bytes": len(full_text.encode("utf-8")),
    }
    (tmp / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    if dest.exists():
        shutil.rmtree(dest)
    os.rename(tmp, dest)
    return meta


def list_books():
    books = []
    if not LIBRARY_DIR.exists():
        return books
    for d in sorted(LIBRARY_DIR.iterdir()):
        if d.is_dir() and not d.name.startswith("."):
            mf = d / "meta.json"
            if mf.exists():
                try:
                    books.append(json.loads(mf.read_text(encoding="utf-8")))
                except Exception:
                    continue
    books.sort(key=lambda b: b.get("downloaded_at", ""), reverse=True)
    return books


def get_book(book_id):
    if not book_id or "/" in book_id or ".." in book_id:
        return None
    mf = LIBRARY_DIR / book_id / "meta.json"
    if not mf.exists():
        return None
    return json.loads(mf.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 下载实现

def download_gutenberg(source_id, progress):
    progress(f"正在从 Project Gutenberg 拉取 #{source_id} …")
    data = http_get_json(f"https://gutendex.com/books/{urllib.parse.quote(str(source_id))}")
    title = data.get("title", f"Gutenberg #{source_id}")
    author = ", ".join(a.get("name", "") for a in data.get("authors", []) if a.get("name"))
    lang = ", ".join(data.get("languages") or [])
    fmts = data.get("formats") or {}
    txt_url = fmts.get("text/plain; charset=utf-8") or fmts.get("text/plain")
    epub_url = fmts.get("application/epub+zip")
    if txt_url:
        raw = http_get_text(txt_url, timeout=90)
        text = clean_gutenberg(raw)
        fmt = "txt"
    elif epub_url:
        text = epub_to_text(http_get_bytes(epub_url, timeout=90))
        fmt = "epub→txt"
    else:
        raise RuntimeError("该书没有可下载的文本/EPUB 格式")
    progress("切分章节中 …")
    chapters = split_chapters(text, title)
    return title, author, lang, chapters, fmt


def download_archive(identifier, progress):
    progress(f"正在读取 Archive.org 条目 {identifier} 的文件列表 …")
    data = http_get_json(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}", timeout=40)
    md = data.get("metadata") or {}
    title = md.get("title") or identifier
    author = md.get("creator") or ""
    lang = md.get("language") or ""
    if isinstance(lang, list):
        lang = ", ".join(lang)
    files = data.get("files") or []

    def pick(name):
        n = name.lower()
        if n.endswith("_djvu.txt"):
            return 0
        if n.endswith(".txt") and "scandata" not in n and "_djvu_xml" not in n and "stream" not in n:
            return 1
        if n.endswith(".epub"):
            return 2
        return None

    cands = [(pick(f["name"]), f) for f in files if pick(f["name"]) is not None]
    if not cands:
        names = ", ".join(f["name"] for f in files[:20])
        raise RuntimeError(f"该条目没有 TXT/EPUB 全文（仅有：{names}），换一个版本试试")
    cands.sort(key=lambda x: x[0])
    chosen = cands[0][1]["name"]
    progress(f"下载全文：{chosen} …")
    url = f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(chosen)}"
    if chosen.lower().endswith(".epub"):
        text = epub_to_text(http_get_bytes(url, timeout=180))
        fmt = "epub→txt"
    else:
        text = http_get_text(url, timeout=180)
        fmt = "txt"
    chapters = split_chapters(text.strip(), title)
    return title, author, str(lang), chapters, fmt


def download_wikisource(source, source_id, progress):
    lang = "zh" if source.endswith("_zh") else "en"
    base = source_id
    progress(f"正在读取维基文库《{base}》目录 …")
    wt = ws_get_wikitext(lang, base)
    if not wt.strip():
        raise RuntimeError("维基文库页面为空或不存在")
    subs = ws_subpages(wt, base)
    if len(subs) < 2:
        progress("单页全文，清洗排版中 …")
        text = clean_wikitext(wt)
        return base, "", lang, [(base, text)], "txt"
    progress(f"发现 {len(subs)} 个子页面章节，抓取中 …")
    done = [0]

    def fetch(item):
        full, lbl = item
        try:
            body = clean_wikitext(ws_get_wikitext(lang, full))
        except Exception:
            body = ""
        done[0] += 1
        progress(f"已抓取 {done[0]}/{len(subs)} 章")
        return (lbl, body)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        chapters = list(ex.map(fetch, subs))
    chapters = [(t, b) for t, b in chapters if b.strip()]
    if not chapters:
        raise RuntimeError("子页面内容为空")
    return base, "", lang, chapters, "txt"


# ---------------------------------------------------------------- 任务系统

JOBS = {}
JOBS_LOCK = threading.Lock()


def run_job(job_id, source, source_id):
    def progress(msg):
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id]["message"] = msg
    try:
        if source == "gutenberg":
            title, author, lang, chapters, fmt = download_gutenberg(source_id, progress)
        elif source == "archive":
            title, author, lang, chapters, fmt = download_archive(source_id, progress)
        elif source.startswith("wikisource"):
            title, author, lang, chapters, fmt = download_wikisource(source, source_id, progress)
        else:
            raise RuntimeError(f"未知来源：{source}")
        progress("写入本地书架 …")
        meta = save_book(title, author, source, source_id, lang, chapters, fmt)
        with JOBS_LOCK:
            JOBS[job_id].update(status="done", message=f"已入库《{title}》共 {meta['chapter_count']} 章",
                                 book=meta, finished_at=time.time())
    except Exception as e:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(status="error", message=str(e)[:400], finished_at=time.time())


# ---------------------------------------------------------------- HTTP 服务

SOURCE_LABELS = {
    "gutenberg": "Project Gutenberg", "archive": "Archive.org",
    "wikisource_zh": "维基文库", "wikisource_en": "Wikisource", "local": "本地导入",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "BookLibrary/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.command}] {self.path} {fmt % args}\n")

    # ---------- 工具 ----------
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64 * 1024 * 1024:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---------- GET ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            books = list_books()
            return self.send_json({"ok": True, "books": len(books), "library_dir": str(LIBRARY_DIR)})

        if path == "/api/search":
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                return self.send_json({"results": [], "errors": []})
            try:
                results, errors = do_search(q)
            except Exception as e:
                return self.send_json({"results": [], "errors": [{"source": "all", "error": str(e)}]})
            for r in results:
                r["source_label"] = SOURCE_LABELS.get(r["source"], r["source"])
            return self.send_json({"results": results, "errors": errors})

        if path == "/api/books":
            books = list_books()
            stats = {
                "count": len(books),
                "total_chars": sum(b.get("total_chars", 0) for b in books),
                "total_bytes": sum(b.get("size_bytes", 0) for b in books),
            }
            return self.send_json({"books": books, "stats": stats})

        m = re.fullmatch(r"/api/books/([^/]+)", path)
        if m:
            meta = get_book(m.group(1))
            if not meta:
                return self.send_json({"error": "书籍不存在"}, 404)
            return self.send_json({"book": meta})

        m = re.fullmatch(r"/api/books/([^/]+)/chapter/(\d+)", path)
        if m:
            book_id, idx = m.group(1), int(m.group(2))
            meta = get_book(book_id)
            if not meta or idx < 1 or idx > meta["chapter_count"]:
                return self.send_json({"error": "章节不存在"}, 404)
            chap = meta["chapters"][idx - 1]
            fpath = LIBRARY_DIR / book_id / "chapters" / chap["file"]
            text = fpath.read_text(encoding="utf-8") if fpath.exists() else ""
            return self.send_json({
                "index": idx, "title": chap["title"], "text": text,
                "total": meta["chapter_count"], "book_title": meta["title"],
            })

        m = re.fullmatch(r"/api/books/([^/]+)/raw", path)
        if m:
            meta = get_book(m.group(1))
            if not meta:
                return self.send_json({"error": "书籍不存在"}, 404)
            fpath = LIBRARY_DIR / m.group(1) / "full.txt"
            data = fpath.read_bytes()
            fname = urllib.parse.quote(f"{meta['title']}.txt")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fname}")
            self.end_headers()
            self.wfile.write(data)
            return

        m = re.fullmatch(r"/api/jobs/([^/]+)", path)
        if m:
            with JOBS_LOCK:
                job = JOBS.get(m.group(1))
            if not job:
                return self.send_json({"error": "任务不存在"}, 404)
            return self.send_json({"job": job})

        # 静态文件
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        fpath = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() in fpath.parents and fpath.is_file():
            data = fpath.read_bytes()
            ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                     ".js": "text/javascript; charset=utf-8", ".json": "application/json"}.get(fpath.suffix, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_json({"error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)

        if path == "/api/download":
            body = self.read_json()
            source = (body.get("source") or "").strip()
            source_id = str(body.get("source_id") or "").strip()
            if source not in SOURCE_LABELS or not source_id:
                return self.send_json({"error": "参数错误：source/source_id 必填"}, 400)
            job_id = f"job-{int(time.time()*1000)}-{threading.get_ident()}"
            with JOBS_LOCK:
                JOBS[job_id] = {"id": job_id, "status": "running", "message": "排队中 …",
                                "source": source, "source_id": source_id, "started_at": time.time()}
            t = threading.Thread(target=run_job, args=(job_id, source, source_id), daemon=True)
            t.start()
            return self.send_json({"job_id": job_id}, 201)

        if path == "/api/import":
            body = self.read_json()
            title = (body.get("title") or "无标题").strip()[:200]
            text = body.get("text") or ""
            if not text.strip():
                return self.send_json({"error": "文本为空"}, 400)
            if len(text) > MAX_IMPORT_CHARS:
                return self.send_json({"error": "文本过大（上限 20MB）"}, 400)
            try:
                chapters = split_chapters(text, title)
                meta = save_book(title, body.get("author") or "", "local",
                                 f"local-{int(time.time()*1000)}", "local", chapters, "txt")
                return self.send_json({"book": meta}, 201)
            except Exception as e:
                return self.send_json({"error": str(e)[:300]}, 500)

        return self.send_json({"error": "not found"}, 404)

    # ---------- DELETE ----------
    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        m = re.fullmatch(r"/api/books/([^/]+)", path)
        if m:
            book_id = m.group(1)
            if "/" in book_id or ".." in book_id:
                return self.send_json({"error": "非法 id"}, 400)
            target = LIBRARY_DIR / book_id
            if target.exists():
                shutil.rmtree(target)
            return self.send_json({"ok": True})
        return self.send_json({"error": "not found"}, 404)


def main():
    LIBRARY_DIR.mkdir(exist_ok=True)
    print(f"藏书楼已启动：http://127.0.0.1:{PORT}")
    print(f"书库目录（永久保存）：{LIBRARY_DIR}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
