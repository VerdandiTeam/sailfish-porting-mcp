#!/usr/bin/env python3
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "sfos-porting-mcp"
LOG_DIR = Path(__file__).resolve().parent / "logs"
CACHE_SECONDS = 24 * 3600
SYNC_SECONDS = 3600
SYNC_WORKERS = 4
TIMEOUT_SECONDS = 60

LOGS_URL = "https://irclogs.sailfishos.org/logs/%23sailfishos-porters"
DOCS = {
    "faq": {
        "name": "hadk-faq",
        "fetch": "https://raw.githubusercontent.com/mer-hybris/hadk-faq/master/README.rst",
        "page": "https://github.com/mer-hybris/hadk-faq/blob/master/README.rst",
    },
    "hot": {
        "name": "hadk-hot",
        "fetch": "https://sailfishos.wiki/books/hardware/page/hadk-hot/export/markdown",
        "page": "https://sailfishos.wiki/books/hardware/page/hadk-hot",
    },
}
SOURCES = [*DOCS, "irc"]

MAX_SNIPPET_CHARS = 1500
MAX_SECTION_CHARS = 20000
MAX_IRC_LINE_CHARS = 500
MAX_CONTEXT_LINES = 100

HTML_TAG = re.compile(r"</?(?:div|span|br|p|a|ul|ol|li|strong|em|b|i|u|s|table|tbody|thead|tr|td|th)\b[^>]*>", re.I)
MARKDOWN_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+.!<>~|-])")
RST_UNDERLINE = re.compile(r"^([=\-~^*+#\"'`])\1{2,}\s*$")
LOG_YEAR = re.compile(r'href="(\d{4})/"')
LOG_DAY = re.compile(r'href="%23sailfishos-porters\.(\d{4}-\d\d-\d\d)\.log\.html"')


def download(url):
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:
        return response.read()


def write_atomically(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    partial.write_bytes(data)
    partial.replace(path)


def is_fresh(path, seconds):
    return path.exists() and time.time() - path.stat().st_mtime < seconds


def fetch(url):
    cached = CACHE_DIR / hashlib.sha256(url.encode()).hexdigest()
    if not is_fresh(cached, CACHE_SECONDS):
        try:
            write_atomically(cached, download(url))
        except OSError:
            if not cached.exists():
                raise
    return cached.read_text(encoding="utf-8", errors="replace")


def log_url(date):
    return f"{LOGS_URL}/{date[:4]}/%23sailfishos-porters.{date}.log"


def is_complete(date):
    path = LOG_DIR / f"{date}.log"
    day_over = datetime.fromisoformat(date).replace(tzinfo=timezone.utc) + timedelta(days=1, hours=6)
    return path.exists() and path.stat().st_mtime > day_over.timestamp()


def sync_logs():
    def list_days(year):
        return LOG_DAY.findall(download(f"{LOGS_URL}/{year}/").decode("utf-8", "replace"))

    def save_day(date):
        write_atomically(LOG_DIR / f"{date}.log", download(log_url(date)))

    with ThreadPoolExecutor(SYNC_WORKERS) as pool:
        years = LOG_YEAR.findall(download(f"{LOGS_URL}/").decode("utf-8", "replace"))
        if not years:
            raise ValueError("the IRC log index lists no years, its format may have changed")
        days = sorted({day for listed in pool.map(list_days, years) for day in listed})
        missing = [day for day in days if not is_complete(day)]
        list(pool.map(save_day, missing))
    (LOG_DIR / "last-sync").touch()
    return len(missing), len(days)


def split_terms(query):
    terms = [quoted or word for quoted, word in re.findall(r'"([^"]+)"|(\S+)', query)]
    if not terms:
        raise ValueError("query is empty")
    return [term.lower() for term in terms]


def rst_headings(lines):
    levels = []
    for i in range(1, len(lines)):
        underline = RST_UNDERLINE.match(lines[i])
        title = lines[i - 1]
        if not underline or not title.strip() or title[0].isspace() or RST_UNDERLINE.match(title):
            continue
        if len(lines[i].rstrip()) < len(title.rstrip()):
            continue
        overlined = i >= 2 and lines[i - 2].rstrip() == lines[i].rstrip()
        style = (underline[1], overlined)
        if style not in levels:
            levels.append(style)
        yield i - 1 - overlined, i + 1, levels.index(style) + 1, title.strip()


def markdown_headings(lines):
    in_code = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_code = not in_code
        heading = None if in_code else re.match(r"(#{1,6})\s+(\S.*)", line)
        if heading:
            yield i, i + 1, len(heading[1]), heading[2].strip()


def load_sections(source):
    text = fetch(DOCS[source]["fetch"])
    if source == "hot":
        text = re.sub(r"</div>|<br\s*/?>", "\n", text)
        text = html.unescape(HTML_TAG.sub("", text)).replace("\xa0", " ")
        text = re.sub(r"\n\s*\n+", "\n\n", text)
        parts = re.split(r"(```.*?```)", text, flags=re.S)
        parts[::2] = [MARKDOWN_ESCAPE.sub(r"\1", part) for part in parts[::2]]
        text = "".join(parts)
    lines = text.splitlines()
    headings = list((rst_headings if source == "faq" else markdown_headings)(lines))
    if not headings:
        raise ValueError(f"{DOCS[source]['name']} returned no sections, its format may have changed")
    sections, path = [], []
    ends = [heading[0] for heading in headings[1:]] + [len(lines)]
    for number, ((_, start, level, title), end) in enumerate(zip(headings, ends), 1):
        path = [parent for parent in path if parent[0] < level] + [(level, title)]
        sections.append({
            "id": f"{source}:{number}",
            "title": " > ".join(name for _, name in path),
            "lines": lines[start:end],
        })
    return sections


def clip(text, limit):
    return text if len(text) <= limit else text[:limit].rstrip() + " […]"


def snippet(lines, terms):
    scores = [sum(term in line.lower() for term in terms) for line in lines]
    chosen, size = set(), 0
    for i in sorted((i for i, score in enumerate(scores) if score), key=lambda i: -scores[i]):
        for j in range(max(0, i - 2), min(len(lines), i + 5)):
            if j not in chosen and size < MAX_SNIPPET_CHARS:
                chosen.add(j)
                size += len(lines[j])
    output, previous = [], None
    for i in sorted(chosen):
        if previous is not None and i != previous + 1:
            output.append("[…]")
        output.append(clip(lines[i], MAX_SNIPPET_CHARS))
        previous = i
    return "\n".join(output).strip()


def search_doc(source, terms, limit):
    ranked = []
    for section in load_sections(source):
        title = section["title"].lower()
        body = "\n".join(section["lines"]).lower()
        matched = sum(term in title or term in body for term in terms)
        if matched:
            in_title = sum(term in title for term in terms)
            ranked.append((matched, in_title, sum(body.count(term) for term in terms), section))
    ranked.sort(key=lambda entry: entry[:3], reverse=True)
    complete = [entry for entry in ranked if entry[0] == len(terms)]
    shown = complete or ranked
    heading = f"## {DOCS[source]['name']}: {len(complete)} section(s) match all terms"
    if not complete and ranked:
        heading += f", {len(ranked)} match some of them"
    parts = [f"{heading}\n{DOCS[source]['page']}"]
    for *_, section in shown[:limit]:
        parts.append(f"### [{section['id']}] {section['title']}\n{snippet(section['lines'], terms)}")
    return "\n\n".join(parts)


def log_lines(path):
    return path.read_text(encoding="utf-8", errors="replace").split("\n")


def search_irc(terms, limit):
    if not (LOG_DIR / "last-sync").exists():
        raise ValueError(f"IRC logs are not downloaded yet, run: python3 {Path(__file__).resolve()} sync")
    warning = ""
    if not is_fresh(LOG_DIR / "last-sync", SYNC_SECONDS):
        try:
            sync_logs()
        except (OSError, ValueError) as error:
            warning = f" (WARNING: could not update the logs: {error})"
    paths = sorted(LOG_DIR.glob("*.log"), reverse=True)
    total, shown = 0, []
    for path in paths:
        for number, line in reversed(list(enumerate(log_lines(path), 1))):
            lowered = line.lower()
            if all(term in lowered for term in terms):
                total += 1
                if len(shown) < limit:
                    shown.append(f"[{path.stem}:{number}] {clip(line.strip(), MAX_IRC_LINE_CHARS)}")
    heading = f"## IRC logs {paths[-1].stem} to {paths[0].stem}: {total} line(s) match all terms"
    if total > limit:
        heading += f", newest {limit} shown"
    return "\n".join([heading + warning, *shown])


def search(query, sources=None, limit=8):
    terms = split_terms(query)
    sources = sources or SOURCES
    unknown = set(sources) - set(SOURCES)
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(sorted(unknown))}")
    limit = max(1, min(int(limit), 50))

    def run(source):
        try:
            return search_irc(terms, limit * 3) if source == "irc" else search_doc(source, terms, limit)
        except (OSError, ValueError) as error:
            return f"## {source}: SEARCH FAILED, not searched ({error})"

    with ThreadPoolExecutor(len(SOURCES)) as pool:
        return "\n\n".join(pool.map(run, sources))


def read_section(id):
    source = id.split(":")[0]
    if source not in DOCS:
        raise ValueError(f"unknown section id: {id}")
    for section in load_sections(source):
        if section["id"] == id:
            body = clip("\n".join(section["lines"]).strip(), MAX_SECTION_CHARS)
            return f"# {section['title']}\n{DOCS[source]['page']}\n\n{body}"
    raise ValueError(f"unknown section id: {id}")


def list_sections(source):
    if source not in DOCS:
        raise ValueError(f"unknown source: {source}")
    return "\n".join(f"[{section['id']}] {section['title']}" for section in load_sections(source))


def irc_context(date, line, before=15, after=25):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", date):
        raise ValueError("date must be YYYY-MM-DD")
    path = LOG_DIR / f"{date}.log"
    if not path.exists():
        raise ValueError(f"no log for {date}")
    line = int(line)
    first = line - max(0, min(int(before), MAX_CONTEXT_LINES))
    last = line + max(0, min(int(after), MAX_CONTEXT_LINES))
    rows = [
        f"{'>' if number == line else ' '} {number} {text.strip()}"
        for number, text in enumerate(log_lines(path), 1)
        if first <= number <= last and text.strip()
    ]
    if not rows:
        raise ValueError(f"no log lines at {date}:{line}")
    return "\n".join([f"{log_url(date)}.html", *rows])


def tool(function, description, properties, required):
    return {
        "function": function,
        "definition": {
            "name": function.__name__,
            "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required},
            "annotations": {"readOnlyHint": True, "openWorldHint": True},
        },
    }


TOOLS = {entry["definition"]["name"]: entry for entry in [
    tool(
        search,
        "Search known Sailfish OS porting fixes in hadk-faq, hadk-hot and the #sailfishos-porters IRC logs at once. "
        "Use before implementing any own fix for a porting problem. Terms are case-insensitive substrings and all must "
        "match (in the same line for IRC), so prefer one or two distinctive words such as a package, library or error "
        "fragment, and retry with other wording before concluding nothing is known.",
        {
            "query": {"type": "string", "description": 'Search terms; "quote" an exact phrase'},
            "sources": {"type": "array", "items": {"type": "string", "enum": SOURCES}, "description": "Default: all"},
            "limit": {"type": "integer", "description": "Sections per document, default 8; IRC shows three times as many lines"},
        },
        ["query"],
    ),
    tool(
        read_section,
        "Read a full hadk-faq or hadk-hot section by the id shown in search or list_sections results.",
        {"id": {"type": "string", "description": "For example hot:5"}},
        ["id"],
    ),
    tool(
        list_sections,
        "List all section titles and ids of hadk-faq or hadk-hot, e.g. to find recommended package revisions.",
        {"source": {"type": "string", "enum": list(DOCS)}},
        ["source"],
    ),
    tool(
        irc_context,
        "Read the IRC conversation around a search hit shown as [date:line]. Answers usually follow the matching line.",
        {
            "date": {"type": "string", "description": "YYYY-MM-DD"},
            "line": {"type": "integer"},
            "before": {"type": "integer", "description": "Default 15, at most 100"},
            "after": {"type": "integer", "description": "Default 25, at most 100"},
        },
        ["date", "line"],
    ),
]}


def call_tool(params):
    entry = TOOLS.get(params.get("name"))
    if not entry:
        return {"content": [{"type": "text", "text": f"unknown tool: {params.get('name')}"}], "isError": True}
    try:
        text, failed = entry["function"](**params.get("arguments") or {}), False
    except Exception as error:
        text, failed = f"{type(error).__name__}: {error}", True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(method, params):
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sfos-porting", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [entry["definition"] for entry in TOOLS.values()]}
    if method == "tools/call":
        return call_tool(params)
    return None


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        if "id" not in request or "method" not in request:
            continue
        result = handle(request["method"], request.get("params") or {})
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            response["error"] = {"code": -32601, "message": f"method not found: {request['method']}"}
        else:
            response["result"] = result
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["sync"]:
        print("downloaded {} of {} daily logs".format(*sync_logs()))
    else:
        main()
