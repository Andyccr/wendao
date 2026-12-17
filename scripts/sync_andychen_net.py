#!/usr/bin/env python3
"""
将 Hugo 项目 wendao 中的文章同步到静态博客仓库 Blog（andychen.net）。

用法:
    python3 scripts/sync_andychen_net.py --wendao PATH --blog PATH \
        [--dry-run] [--update-existing] [--json-report FILE]

说明:
    - 本地手动运行: 先加 --dry-run 查看将要发生的变化，确认后去掉该参数实际写入。
    - 在 CI 中运行: 可加 --json-report 输出机器可读报告；致命错误返回非零退出码。
    - 已存在且内容有变化的文章，仅在同时指定 --update-existing 且非 --dry-run 时才会改写。
    - 目标文件已存在但文章没有 andychen.net 的 original_url 时：若该文件 <title> 与文章标题一致，
      视为本脚本此前生成的页面，内容有变化时自动更新；否则记为 CONFLICT，不会覆盖。
    - 只会修改 Blog/index.html 和新增/（按需）更新的文章 HTML，不会触碰其他文件。
    - 依赖: Python 3 标准库 + markdown 包（pip install markdown）。
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import html
import json
import re
import sys
import urllib.parse
from pathlib import Path

try:
    import markdown
except ImportError:  # pragma: no cover
    markdown = None


SITE_HOSTS = {"andychen.net", "www.andychen.net"}
ASSET_BASE = "https://www.andyccr.com/"
VISIBLE_COUNT = 15
MARKDOWN_EXTENSIONS = ["extra", "sane_lists"]

PAGE_TEMPLATE = "".join([
    "<!DOCTYPE html>\n",
    "<html>\n",
    "<head>\n",
    '<meta charset="UTF-8">\n',
    '<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>{TITLE}</title>\n',
    '<link rel="stylesheet" href="styles.css">\n',
    "</style>\n",
    '<script type="module" src="dark.js"></script>\n',
    "</head>\n",
    "<body>\n",
    "<h1>{TITLE}</h1>\n",
    "<br><br><button onclick=\"document.body.classList.toggle('dark')\">Change theme</button>\n",
    "<br><br>\n",
    "{DATE}\n",
    "<br>\n",
    "\n",
    "{BODY}\n",
    "\n",
    "</body>\n",
    "</html>\n",
])
PLACEHOLDER_RE = re.compile(r"\{(TITLE|DATE|BODY)\}")

INDEX_LIST_OPEN = '<ul class="post-list" id="postList">\n'
INDEX_LIST_CLOSE = "</ul>\n"
ENTRY_RE = re.compile(
    r'<li class="post-item(?: hidden-post)?">\n'
    r'<a href="([^"\n]*)">([^\n]*?)</a>\n'
    r'<div class="post-date">([^<\n]*)</div>\n'
    r"</li>\n"
)

DATE_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})"
    r"(?:[Tt ]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?"
    r"\s*(?:Z|[+-]\d{2}:?\d{2})?$"
)
DATE_LINE_RE = re.compile(r"\n\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\n<br>\n")
TAG_RE = re.compile(r"<[^>]*>")
WS_RE = re.compile(r"\s+")
ATTR_RE = re.compile(r"""(?<![\w-])((?:src|href)=)(["'])(.*?)\2""", re.S)
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")


class IndexFormatError(Exception):
    pass


def die(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


# ---------------------------------------------------------------- front matter

def _parse_scalar(raw: str):
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] == "'":
        out = []
        i = 1
        while i < len(raw):
            ch = raw[i]
            if ch == "'":
                if i + 1 < len(raw) and raw[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out)
            out.append(ch)
            i += 1
        raise ValueError("unterminated single-quoted string")
    if raw[0] == '"':
        escapes = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "/": "/"}
        out = []
        i = 1
        while i < len(raw):
            ch = raw[i]
            if ch == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                out.append(escapes.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                return "".join(out)
            out.append(ch)
            i += 1
        raise ValueError("unterminated double-quoted string")
    m = re.search(r"\s#", raw)
    if m:
        raw = raw[: m.start()].rstrip()
    if raw.lower() == "true":
        return True
    if raw.lower() == "false":
        return False
    return raw


def parse_front_matter(path: Path):
    text = read_text(path)
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.split("\n")
    if not lines or lines[0].rstrip("\r") != "---":
        raise ValueError("missing front matter")
    end = None
    for j in range(1, len(lines)):
        if lines[j].rstrip("\r") == "---":
            end = j
            break
    if end is None:
        raise ValueError("unterminated front matter")
    fm = {}
    for line in lines[1:end]:
        line = line.rstrip("\r")
        if not line or line[0] in " \t-#":
            continue
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:(.*)$", line)
        if not m:
            continue
        fm[m.group(1)] = _parse_scalar(m.group(2))
    body = "\n".join(lines[end + 1:])
    return fm, body


def _is_true(value) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def parse_date(raw) -> datetime.datetime:
    m = DATE_RE.match(str(raw or "").strip())
    if not m:
        raise ValueError(f"unsupported date: {raw!r}")
    return datetime.datetime(
        int(m.group(1)), int(m.group(2)), int(m.group(3)),
        int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
    )


def andychen_filename(url: str):
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host not in SITE_HOSTS:
        return None
    name = urllib.parse.unquote(parts.path.rsplit("/", 1)[-1])
    return name or None


def safe_filename(name: str) -> bool:
    return bool(name) and name not in (".", "..") and not any(c in name for c in "/\\\x00")


def load_posts(content_dir: Path, errors: list):
    posts = []
    drafts = 0
    for path in sorted(content_dir.glob("*.md")):
        source = path.name
        if source.startswith("_"):
            continue  # 跳过 _index.md 等 Hugo 分区文件
        try:
            fm, body = parse_front_matter(path)
            if _is_true(fm.get("draft")):
                drafts += 1
                continue
            title = fm.get("title")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("missing title")
            dt = parse_date(fm.get("date"))
            original_url = fm.get("original_url")
            andy_name = andychen_filename(original_url if isinstance(original_url, str) else "")
            if andy_name:
                filename = andy_name
                andy = True
            else:
                andy = False
                slug = fm.get("slug")
                stem = slug.strip() if isinstance(slug, str) and slug.strip() else path.stem
                filename = stem + ".html"
            if not safe_filename(filename):
                raise ValueError(f"unsafe target filename {filename!r}")
        except (ValueError, UnicodeDecodeError) as exc:
            errors.append({"source": source, "message": str(exc)})
            continue
        posts.append({
            "source": source,
            "title": title,
            "date": dt.strftime("%Y-%m-%d"),
            "datetime": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "filename": filename,
            "andy": andy,
            "body": body,
        })
    posts.sort(key=lambda p: (p["datetime"], p["filename"]))
    return posts, drafts


# ---------------------------------------------------------------- rendering

def _absolutize(value: str) -> str:
    if not value or value.startswith("#") or value.startswith("//") or SCHEME_RE.match(value):
        return value
    path = value
    while True:
        if path.startswith("./"):
            path = path[2:]
        elif path.startswith("/"):
            path = path[1:]
        else:
            break
    return ASSET_BASE + path


def rewrite_urls(fragment: str) -> str:
    return ATTR_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{_absolutize(m.group(3))}{m.group(2)}",
        fragment,
    )


def render_body(markdown_text: str) -> str:
    return rewrite_urls(markdown.markdown(markdown_text, extensions=MARKDOWN_EXTENSIONS))


def build_page(title: str, datetime_str: str, body_html: str) -> str:
    values = {
        "TITLE": html.escape(title, quote=False),
        "DATE": datetime_str,
        "BODY": body_html,
    }
    return PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], PAGE_TEMPLATE)


def extract_body(page_text: str):
    m = DATE_LINE_RE.search(page_text)
    if not m:
        return None
    end = page_text.rfind("</body>")
    if end < m.end():
        return None
    return page_text[m.end():end]


def visible_text(fragment: str) -> str:
    return WS_RE.sub("", html.unescape(TAG_RE.sub("", fragment)))


# ---------------------------------------------------------------- index.html

def parse_index(text: str):
    start = text.find(INDEX_LIST_OPEN)
    if start < 0:
        raise IndexFormatError("post list opening tag not found")
    header = text[: start + len(INDEX_LIST_OPEN)]
    end = text.find(INDEX_LIST_CLOSE, len(header))
    if end < 0:
        raise IndexFormatError("post list closing tag not found")
    footer = text[end:]
    region = text[len(header):end]
    entries = []
    pos = 0
    while pos < len(region):
        m = ENTRY_RE.match(region, pos)
        if not m:
            snippet = region[pos:pos + 80].replace("\n", "\\n")
            raise IndexFormatError(f"unexpected content in post list at offset {pos}: {snippet!r}")
        entries.append({"href": m.group(1), "title": m.group(2), "date": m.group(3)})
        pos = m.end()
    return header, entries, footer


def render_index(header: str, entries: list, footer: str) -> str:
    parts = [header]
    for i, e in enumerate(entries):
        cls = "post-item" if i < VISIBLE_COUNT else "post-item hidden-post"
        parts.append(
            f'<li class="{cls}">\n'
            f'<a href="{e["href"]}">{e["title"]}</a>\n'
            f'<div class="post-date">{e["date"]}</div>\n'
            "</li>\n"
        )
    parts.append(footer)
    return "".join(parts)


def index_self_test(text: str) -> None:
    header, entries, footer = parse_index(text)
    if render_index(header, entries, footer) != text:
        raise IndexFormatError("regenerated index with no additions differs from the original")


def match_post(href: str, produced: dict):
    if href in produced:
        return produced[href]
    return produced.get(urllib.parse.unquote(href))


# ---------------------------------------------------------------- summary

def print_summary(r: dict) -> None:
    print("=== sync_andychen_net summary ===")
    print(f"mode: {'DRY-RUN' if r['dry_run'] else 'WRITE'}, update_existing={r['update_existing']}")
    print(f"posts parsed: {r['posts_parsed']}, drafts skipped: {r['drafts_skipped']}, "
          f"errors: {len(r['errors'])}")

    print(f"ADDED ({len(r['added'])}):")
    for a in r["added"]:
        print(f"  - {a['filename']}  [{a['date']}] {a['title']}")

    print(f"CHANGED ({len(r['changed'])}):")
    for c in r["changed"]:
        print(f"  - {c['filename']}  similarity={c['ratio']:.4f}  {c['action']}")

    print(f"UNCHANGED: {r['unchanged_count']}")

    print(f"CONFLICT ({len(r['conflict'])}):")
    for c in r["conflict"]:
        print(f"  - {c['filename']} (from {c['source']}): {c['reason']}")

    print(f"INDEX_MISMATCH ({len(r['index_mismatch'])}):")
    for m in r["index_mismatch"]:
        print(f"  - {m['href']}: index title={m['index_title']!r} date={m['index_date']} | "
              f"wendao title={m['wendao_title']!r} date={m['wendao_date']}")

    print(f"INDEX_ONLY ({len(r['index_only'])}):")
    for href in r["index_only"]:
        print(f"  - {href}")

    print(f"INDEX_SKIPPED ({len(r['index_skipped'])}):")
    for s in r["index_skipped"]:
        print(f"  - {s['filename']}: {s['reason']}")

    print(f"ERRORS ({len(r['errors'])}):")
    for e in r["errors"]:
        print(f"  - {e['source']}: {e['message']}")

    print(f"index.html would change: {'yes' if r['index_changed'] else 'no'} "
          f"(written: {'yes' if r['index_written'] else 'no'})")


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sync wendao posts into the andychen.net Blog repo.")
    ap.add_argument("--wendao", required=True, help="path to the Hugo 'wendao' repo")
    ap.add_argument("--blog", required=True, help="path to the static 'Blog' repo")
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    ap.add_argument("--update-existing", action="store_true",
                    help="rewrite existing posts whose visible text changed")
    ap.add_argument("--json-report", metavar="FILE", help="write the report as JSON")
    args = ap.parse_args(argv)

    if markdown is None:
        die("missing dependency 'markdown' (pip install markdown)")

    wendao = Path(args.wendao)
    blog = Path(args.blog)
    content_dir = wendao / "content" / "zhs" / "posts"
    if not content_dir.is_dir():
        die(f"posts directory not found: {content_dir}")
    if not blog.is_dir():
        die(f"Blog directory not found: {blog}")
    index_path = blog / "index.html"
    if not index_path.is_file():
        die(f"index.html not found: {index_path}")

    index_text = read_text(index_path)
    try:
        index_self_test(index_text)
    except IndexFormatError as exc:
        die(f"index.html self-test failed, aborting: {exc}")
    header, entries, footer = parse_index(index_text)

    errors: list = []
    posts, drafts = load_posts(content_dir, errors)

    added: list = []
    changed: list = []
    conflicts: list = []
    unchanged = 0
    produced: dict = {}

    for p in posts:
        fn = p["filename"]
        if fn in produced:
            conflicts.append({
                "filename": fn,
                "source": p["source"],
                "reason": f"duplicate target filename, already produced by {produced[fn]['source']}",
            })
            continue
        produced[fn] = p

        target = blog / fn
        exists = target.exists()
        owned = False  # 由本脚本以 slug 生成的页面（非 andychen.net 旧文）
        if exists and not p["andy"]:
            m_title = re.search(r"<title>(.*?)</title>", read_text(target), re.S)
            if m_title and m_title.group(1) == html.escape(p["title"], quote=False):
                owned = True
        if exists and not p["andy"] and not owned:
            conflicts.append({
                "filename": fn,
                "source": p["source"],
                "reason": "target exists but post has no andychen.net original_url",
            })
            continue

        body_html = render_body(p["body"])

        if exists:
            try:
                old_body = extract_body(read_text(target))
            except UnicodeDecodeError as exc:
                errors.append({"source": fn, "message": f"cannot decode existing file: {exc}"})
                continue
            if old_body is None:
                errors.append({"source": fn, "message": "cannot locate body in existing file"})
                continue
            old_norm = visible_text(old_body)
            new_norm = visible_text(body_html)
            if old_norm == new_norm:
                unchanged += 1
                continue
            ratio = round(difflib.SequenceMatcher(None, old_norm, new_norm).ratio(), 4)
            if args.update_existing or owned:
                if args.dry_run:
                    action = "would update (dry-run)"
                else:
                    write_text(target, build_page(p["title"], p["datetime"], body_html))
                    action = "updated"
            else:
                action = "not updated (use --update-existing)"
            changed.append({
                "filename": fn,
                "source": p["source"],
                "ratio": ratio,
                "action": action,
                "written": action == "updated",
            })
        else:
            added.append(p)
            if not args.dry_run:
                write_text(target, build_page(p["title"], p["datetime"], body_html))

    # INDEX_MISMATCH and INDEX_ONLY (based on the original entries)
    index_mismatch = []
    index_only = []
    for e in entries:
        p = match_post(e["href"], produced)
        if p is None:
            index_only.append(e["href"])
            continue
        index_title = html.unescape(e["title"])
        if index_title != p["title"] or e["date"] != p["date"]:
            index_mismatch.append({
                "href": e["href"],
                "index_title": index_title,
                "wendao_title": p["title"],
                "index_date": e["date"],
                "wendao_date": p["date"],
                "source": p["source"],
            })

    # Insert ADDED posts, keeping descending date order
    new_entries = list(entries)
    existing_hrefs = {e["href"] for e in entries}
    index_skipped = []
    for p in added:
        if p["filename"] in existing_hrefs:
            index_skipped.append({
                "filename": p["filename"],
                "reason": "index already has an entry with this href; not inserted",
            })
            continue
        entry = {
            "href": p["filename"],
            "title": html.escape(p["title"], quote=False),
            "date": p["date"],
        }
        pos = len(new_entries)
        for i, e in enumerate(new_entries):
            if e["date"] < p["date"]:
                pos = i
                break
        new_entries.insert(pos, entry)
        existing_hrefs.add(p["filename"])

    new_index_text = render_index(header, new_entries, footer)
    index_changed = new_index_text != index_text
    index_written = False
    if index_changed and not args.dry_run:
        write_text(index_path, new_index_text)
        index_written = True

    report = {
        "dry_run": args.dry_run,
        "update_existing": args.update_existing,
        "posts_parsed": len(posts),
        "drafts_skipped": drafts,
        "added": [
            {"filename": p["filename"], "title": p["title"], "date": p["date"], "source": p["source"]}
            for p in added
        ],
        "changed": changed,
        "unchanged_count": unchanged,
        "conflict": conflicts,
        "index_mismatch": index_mismatch,
        "index_only": index_only,
        "index_skipped": index_skipped,
        "index_changed": index_changed,
        "index_written": index_written,
        "errors": errors,
    }

    print_summary(report)

    if args.json_report:
        Path(args.json_report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0




if __name__ == "__main__":
    sys.exit(main())
