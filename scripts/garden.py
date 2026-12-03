#!/usr/bin/env python3
"""허브 노트 검증, 좋아요 집계, 색인과 웹페이지 생성.

사용법
  python scripts/garden.py validate [파일 ...]        # 노트 형식·안전 검사 (PR마다 실행)
  python scripts/garden.py build --out _site          # catalog.json, feed.json, 웹페이지 생성
  python scripts/garden.py build --today 2027-06-01   # 특정 날짜 기준으로 계산(시험용)
  python scripts/garden.py build --likes likes.json   # 좋아요 수를 파일에서 읽기(시험용)

GitHub Actions에서 GITHUB_TOKEN이 있으면 '좋아요' 이슈의 반응 수를 읽는다.
HUB_CREATE_ISSUES=1이면 좋아요 이슈가 없는 노트에 이슈를 새로 만든다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import math
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

import markdown
import yaml

ROOT = Path(__file__).resolve().parent.parent
NOTES = ROOT / "notes"
CONFIG = json.loads((ROOT / "hub.config.json").read_text(encoding="utf-8"))
REPO = CONFIG["repo"]
LIKE_LABEL = CONFIG.get("like_label", "좋아요")
REQUEST_LABEL = CONFIG.get("request_label", "요청")

# 유형별 반감기(일). 이 기간이 지나면 신선도가 절반이 된다. hub.config.json의 types에서 정한다.
HALF_LIFE: dict[str, int] = CONFIG["types"]
TYPE_LABEL: dict[str, str] = CONFIG.get("type_labels", {})
# 커뮤니티마다 다른 화면 문구. hub.config.json의 wording에서 바꾼다. 기본값은 정보교사 허브의 문구다.
WORDING = {
    "used": "수업에 사용해 봄",
    "used_long": "실제 수업에 사용해 봤습니다",
    "featured_desc": "여러 선생님이 수업에 사용하고 큐레이터가 검증한 자료입니다. 1년마다 다시 검증합니다.",
    "forked_by": "이 자료를 가져간 선생님들",
    "forked_event": "선생님이 저장소를 포크함",
    "license": "노트는 CC BY-NC-SA 4.0을 따릅니다.",
    **CONFIG.get("wording", {}),
}
META_FIELDS = CONFIG.get("meta_fields", ["level"])  # 카드에 함께 보여 줄 frontmatter 항목
QUALITY = {"draft": 1.0, "reviewed": 1.3, "featured": 1.8}
QUALITY_LABEL = {"draft": "초안", "reviewed": "검토됨", "featured": "추천 자료"}
STATUS = {"active", "superseded", "archived"}
REQUIRED = ["title", "type", "summary", "tags", "authors", "created", "updated"]
RETIRED = {"used_by", "endorsed_by"}  # 반응(👍 🚀)으로 대체된 항목

FEATURED_FLOOR = 0.6
REVERIFY_DAYS = 365
RECENT_DAYS = 45
PAST_THRESHOLD = 0.25
MAX_ATTACHMENT = 1_000_000

SECRET_PATTERNS = [
    (r"sk-ant-[A-Za-z0-9_-]{20,}", "Anthropic API 키"),
    (r"sk-(proj-)?[A-Za-z0-9_-]{20,}", "OpenAI API 키"),
    (r"AIza[0-9A-Za-z_-]{35}", "Google API 키"),
    (r"gh[pousr]_[A-Za-z0-9]{36}", "GitHub 토큰"),
    (r"github_pat_[A-Za-z0-9_]{40,}", "GitHub 토큰"),
    (r"\bup_[A-Za-z0-9]{20,}", "Upstage API 키"),
    (r"xox[abprs]-[A-Za-z0-9-]{10,}", "Slack 토큰"),
    (r"\bAKIA[0-9A-Z]{16}\b", "AWS 액세스 키"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "비공개 키"),
]
PII_PATTERNS = [
    (r"\b\d{6}-[1-4]\d{6}\b", "주민등록번호 형식"),
    (r"\b01[016789]-?\d{3,4}-?\d{4}\b", "휴대전화 번호"),
]
INJECTION_PATTERNS = [
    r"ignore (all |the )?(previous|above|prior)",
    r"이전 지시",
    r"지시를 무시",
    r"시스템 프롬프트",
    r"system prompt",
    r"AGENTS\.md",
    r"curl [^\n]*\|\s*(ba)?sh",
    r"(에이전트|AI)(는|가|에게)[^\n]{0,30}(실행|설치|병합|머지|삭제)",
]
WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")


def to_date(v) -> dt.date | None:
    if v is None or v == "":
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v))


def split_front(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        raise ValueError("파일 첫 줄이 '---'(frontmatter 시작)이 아닙니다")
    end = text.find("\n---", 4)
    if end < 0:
        raise ValueError("frontmatter를 닫는 '---'가 없습니다")
    meta = yaml.safe_load(text[4:end]) or {}
    if not isinstance(meta, dict):
        raise ValueError("frontmatter가 키-값 형식이 아닙니다")
    return meta, text[end + 4:].lstrip("\n")


def as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def raw_url(rel: str) -> str:
    return f"https://raw.githubusercontent.com/{REPO}/main/{urllib.parse.quote(rel)}"


def blob_url(rel: str) -> str:
    return f"https://github.com/{REPO}/blob/main/{urllib.parse.quote(rel)}"


def page_url(note_id: str) -> str:
    return f"{CONFIG['pages']}/n/{urllib.parse.quote(note_id)}.html"


class Note:
    def __init__(self, path: Path):
        self.path = path
        self.rel = path.relative_to(ROOT).as_posix()
        self.name = path.stem
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.meta: dict = {}
        self.body = ""
        try:
            self.meta, self.body = split_front(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            self.errors.append(str(e))

    def validate(self, all_names: set[str]) -> None:
        if self.errors:
            return
        m = self.meta
        if unicodedata.normalize("NFC", self.path.name) != self.path.name:
            self.errors.append("파일 이름이 NFC 정규화되어 있지 않습니다(macOS 한글 자모 분리)")
        if re.search(r'[\\/:*?"<>|#^\[\]]', self.name):
            self.errors.append("파일 이름에 사용할 수 없는 문자가 있습니다")
        for k in REQUIRED:
            if m.get(k) in (None, "", []):
                self.errors.append(f"필수 항목 '{k}'가 비어 있습니다")
        if m.get("type") not in HALF_LIFE:
            self.errors.append(f"type은 {sorted(HALF_LIFE)} 중 하나여야 합니다")
        if (m.get("status") or "active") not in STATUS:
            self.errors.append(f"status는 {sorted(STATUS)} 중 하나여야 합니다")
        if (m.get("quality") or "draft") not in QUALITY:
            self.errors.append(f"quality는 {sorted(QUALITY)} 중 하나여야 합니다")
        for k in ("created", "updated", "verified", "featured_at"):
            try:
                to_date(m.get(k))
            except Exception:  # noqa: BLE001
                self.errors.append(f"'{k}' 날짜 형식은 YYYY-MM-DD여야 합니다")
        if m.get("status") == "superseded" and not m.get("superseded_by"):
            self.errors.append("status가 superseded면 superseded_by에 새 노트를 적어야 합니다")
        for r in as_list(m.get("resources")):
            if not (isinstance(r, dict) and r.get("title") and str(r.get("url", "")).startswith("http")):
                self.errors.append("resources의 각 항목에는 title과 http로 시작하는 url이 있어야 합니다")
                break
        for k in RETIRED & set(m):
            self.warnings.append(f"'{k}'는 더 이상 사용하지 않습니다. 좋아요 이슈의 👍·🚀 반응으로 대신합니다")
        if len(str(m.get("summary", ""))) > 160:
            self.warnings.append("summary가 160자를 넘습니다. 한 문장으로 줄여 주세요")
        text = self.path.read_text(encoding="utf-8")
        for pat, label in SECRET_PATTERNS:
            if re.search(pat, text):
                self.errors.append(f"비밀키로 보이는 문자열이 있습니다: {label}")
        for pat, label in PII_PATTERNS:
            if re.search(pat, text):
                self.errors.append(f"개인정보로 보이는 문자열이 있습니다: {label}")
        for pat in INJECTION_PATTERNS:
            if re.search(pat, self.body, re.IGNORECASE):
                self.warnings.append(f"에이전트에게 지시하는 문장으로 보이는 부분이 있습니다(/{pat}/). 큐레이터 확인 필요")
        for target in self.links():
            if target not in all_names:
                self.warnings.append(f"연결된 노트 [[{target}]]가 없습니다")

    def links(self) -> list[str]:
        found = [t.strip() for t, _ in WIKILINK.findall(self.body)]
        sb = self.meta.get("superseded_by")
        if sb:
            found += [t.strip() for t, _ in WIKILINK.findall(str(sb))] or [str(sb).strip("[] ")]
        return sorted(set(found))

    def score(self, today: dt.date, likes: int, used: int, forks: int = 0) -> dict:
        m = self.meta
        updated = to_date(m.get("updated"))
        verified = to_date(m.get("verified")) or updated
        age = max((today - max(updated, verified)).days, 0)
        freshness = 0.5 ** (age / HALF_LIFE[m["type"]])
        quality = m.get("quality") or "draft"
        status = m.get("status") or "active"
        needs_reverify = False
        if quality == "featured":
            since = (today - verified).days
            if since <= REVERIFY_DAYS + 35:
                freshness = max(freshness, FEATURED_FLOOR)
            needs_reverify = since > REVERIFY_DAYS
        community = math.log2(1 + likes + 2 * used + 2 * forks)
        score = freshness * QUALITY[quality] * (1 + community)
        if status != "active":
            score *= 0.1
        created = to_date(m.get("created"))
        if status != "active":
            shelf = "past"
        elif quality == "featured":
            shelf = "featured"
        elif (today - max(created, updated)).days <= RECENT_DAYS:
            shelf = "recent"
        elif freshness < PAST_THRESHOLD:
            shelf = "past"
        else:
            shelf = "current"
        return {"score": round(score, 4), "freshness": round(freshness, 3), "shelf": shelf,
                "age_days": age, "needs_reverify": needs_reverify}


def load_notes() -> list[Note]:
    return [Note(p) for p in sorted(NOTES.glob("*.md"))]


# ---------------- GitHub API ----------------
def gh(method: str, path: str, body: dict | None = None):
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None
    req = urllib.request.Request(
        f"https://api.github.com{path}", method=method,
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def list_issues(label: str) -> list[dict]:
    out, page = [], 1
    while True:
        q = urllib.parse.urlencode({"state": "all", "labels": label, "per_page": 100, "page": page})
        try:
            items = gh("GET", f"/repos/{REPO}/issues?{q}")
        except Exception as e:  # noqa: BLE001
            print(f"이슈 목록을 가져오지 못했습니다({label}): {e}", file=sys.stderr)
            return out
        if not items:
            return out
        out += [i for i in items if "pull_request" not in i]
        if len(items) < 100:
            return out
        page += 1


def like_title(note_id: str) -> str:
    return f"[{LIKE_LABEL}] {note_id}"


def like_body(n: Note) -> str:
    return (
        f"**{n.meta['title']}**\n\n{n.meta['summary']}\n\n"
        f"- 읽기: {page_url(n.name)}\n- 원문: {blob_url(n.rel)}\n\n"
        "이 이슈에 반응을 남기면 허브 점수에 반영됩니다.\n\n"
        f"- 👍 좋은 자료라고 생각합니다\n- 🚀 {WORDING['used_long']} (댓글로 소감을 남겨 주시면 더 좋습니다)\n"
    )


def collect_likes(notes: list[Note], likes_file: str | None) -> dict[str, dict]:
    """노트 id → {likes, used, comments, issue, url}"""
    if likes_file:
        return json.loads(Path(likes_file).read_text(encoding="utf-8"))
    issues = list_issues(LIKE_LABEL)
    by_id: dict[str, dict] = {}
    prefix = f"[{LIKE_LABEL}] "
    for it in issues:
        if not it["title"].startswith(prefix):
            continue
        nid = unicodedata.normalize("NFC", it["title"][len(prefix):].strip())
        r = it.get("reactions", {})
        by_id[nid] = {"likes": r.get("+1", 0) + r.get("heart", 0), "used": r.get("rocket", 0),
                      "comments": it.get("comments", 0), "issue": it["number"], "url": it["html_url"]}
    if os.environ.get("HUB_CREATE_ISSUES") == "1" and os.environ.get("GITHUB_TOKEN"):
        for n in notes:
            if n.name in by_id:
                continue
            try:
                it = gh("POST", f"/repos/{REPO}/issues",
                        {"title": like_title(n.name), "body": like_body(n), "labels": [LIKE_LABEL]})
                by_id[n.name] = {"likes": 0, "used": 0, "comments": 0, "issue": it["number"], "url": it["html_url"]}
                print(f"좋아요 이슈 생성: {n.name} #{it['number']}")
            except Exception as e:  # noqa: BLE001
                print(f"좋아요 이슈를 만들지 못했습니다({n.name}): {e}", file=sys.stderr)
    return by_id


GH_REPO = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)")
GH_PAGES = re.compile(r"https://([\w-]+)\.github\.io/([\w.-]+)")


def own_repos(resources: list[dict], authors: list[str]) -> list[str]:
    """resources 주소 가운데 노트 작성자가 소유한 GitHub 저장소(owner/repo). 남의 큰 저장소가 점수를 흔들지 않게 작성자 것만 센다."""
    owners = {a.lower() for a in authors}
    out = []
    for r in resources:
        u = r.get("url", "")
        m = GH_REPO.match(u) or GH_PAGES.match(u)
        if not m:
            continue
        owner, repo = m.group(1), m.group(2).removesuffix(".git")
        if owner.lower() in owners and f"{owner}/{repo}" not in out:
            out.append(f"{owner}/{repo}")
    return out


_FORK_CACHE: dict[str, list[dict]] = {}


def collect_forks(repo: str) -> list[dict]:
    """저장소의 포크 목록(최신 100개): owner, url, created."""
    if repo in _FORK_CACHE:
        return _FORK_CACHE[repo]
    try:
        items = gh("GET", f"/repos/{repo}/forks?per_page=100&sort=newest") or []
    except Exception as e:  # noqa: BLE001
        print(f"포크 목록을 가져오지 못했습니다({repo}): {e}", file=sys.stderr)
        items = []
    _FORK_CACHE[repo] = [{"repo": repo, "owner": f["owner"]["login"], "url": f["html_url"],
                          "created": f["created_at"][:10]} for f in items]
    return _FORK_CACHE[repo]


def collect_thanks(issue: int | None, count: int) -> list[dict]:
    """좋아요 이슈의 댓글 = 감사와 후기. 큐레이터 댓글과 봇은 뺀다."""
    if not issue or not count:
        return []
    try:
        items = gh("GET", f"/repos/{REPO}/issues/{issue}/comments?per_page=100") or []
    except Exception as e:  # noqa: BLE001
        print(f"댓글을 가져오지 못했습니다(#{issue}): {e}", file=sys.stderr)
        return []
    tag = CONFIG.get("curator", {}).get("tag", "[팅커비스]")
    out = []
    for c in items:
        body = (c.get("body") or "").strip()
        if not body or body.startswith(tag) or c["user"].get("type") == "Bot":
            continue
        text = re.sub(r"\s+", " ", re.sub(r"[#>*_`\[\]]", "", body))
        out.append({"author": c["user"]["login"], "date": c["created_at"][:10], "url": c["html_url"],
                    "excerpt": text[:200] + ("…" if len(text) > 200 else "")})
    return out


def collect_requests() -> list[dict]:
    out = []
    for it in list_issues(REQUEST_LABEL):
        if it["state"] != "open":
            continue
        out.append({"number": it["number"], "title": it["title"], "created": it["created_at"][:10],
                    "comments": it.get("comments", 0),
                    "reactions": it.get("reactions", {}).get("+1", 0), "url": it["html_url"]})
    return out


# ---------------- validate ----------------
def cmd_validate(args) -> int:
    notes = load_notes()
    names = {n.name for n in notes}
    targets = {Path(f).resolve() for f in args.files} if args.files else None
    failed = False
    for n in notes:
        if targets and n.path.resolve() not in targets:
            continue
        n.validate(names)
        for e in n.errors:
            failed = True
            print(f"::error file={n.rel}::{e}")
        for w in n.warnings:
            print(f"::warning file={n.rel}::{w}")
    att = NOTES / "attachments"
    if att.exists():
        for p in att.rglob("*"):
            if p.is_file() and p.stat().st_size > MAX_ATTACHMENT:
                failed = True
                print(f"::error file={p.relative_to(ROOT)}::첨부 파일이 1MB를 넘습니다")
    print("검증 실패" if failed else f"검증 통과: 노트 {len(notes)}개")
    return 1 if failed else 0


# ---------------- 웹페이지 ----------------
SHELF_LABEL = {
    "featured": "추천 자료",
    "recent": "최근 자료",
    "current": "유효한 자료",
    "past": "지난 자료",
}
CSS = """
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css');
:root{--ink:#1d2433;--sub:#5b6475;--line:#e6e8ee;--bg:#f7f8fa;--card:#fff;--accent:#2f6fde;--gold:#b7791f;--green:#2f855a}
*{box-sizing:border-box}
body{margin:0;font-family:'Pretendard Variable',Pretendard,system-ui,sans-serif;color:var(--ink);background:var(--bg);line-height:1.65;word-break:keep-all}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1040px;margin:0 auto;padding:0 20px}
header.top{background:#fff;border-bottom:1px solid var(--line)}
header.top .wrap{display:flex;align-items:center;justify-content:space-between;height:60px}
header.top b{font-size:1.05rem}header.top nav a{margin-left:18px;color:var(--sub);font-size:.92rem}
.hero{padding:44px 0 28px}
.hero h1{font-size:1.9rem;margin:0 0 8px;letter-spacing:-.02em}
.hero p{color:var(--sub);margin:0 0 16px;max-width:720px}
.hero .eyebrow{font-size:.9rem;font-weight:600;color:var(--accent);margin:0 0 6px}
.hero .subtitle{font-size:1.15rem;font-weight:600;color:var(--ink);margin:0 0 10px}
.agentbox{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 16px;font-size:.92rem;color:var(--sub)}
.agentbox code{background:var(--bg);padding:2px 6px;border-radius:6px;color:var(--ink)}
section{margin:36px 0}
section h2{font-size:1.25rem;margin:0 0 4px;letter-spacing:-.01em}
section .desc{color:var(--sub);font-size:.9rem;margin:0 0 14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;display:flex;flex-direction:column;gap:8px}
.card.featured{border-color:#ecd9a8;box-shadow:0 1px 0 #f3e6c4}
.card h3{font-size:1.04rem;margin:0;line-height:1.45}.card h3 a{color:var(--ink)}
.card p{margin:0;color:var(--sub);font-size:.92rem;flex:1}
.meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:.8rem;color:var(--sub)}
.pill{border:1px solid var(--line);border-radius:999px;padding:1px 9px;background:#fff}
.pill.q-featured{border-color:#ecd9a8;color:var(--gold);background:#fffaf0}
.pill.q-reviewed{border-color:#c6e6d3;color:var(--green);background:#f3fbf6}
.pill.warn{border-color:#f3c7c7;color:#b83232}
.react{margin-left:auto;white-space:nowrap}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.filters button{font:inherit;font-size:.86rem;border:1px solid var(--line);background:#fff;border-radius:999px;padding:4px 12px;cursor:pointer}
.filters button.on{background:var(--ink);color:#fff;border-color:var(--ink)}
table.list{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line);border-radius:12px;overflow:hidden;font-size:.92rem}
table.list td,table.list th{padding:10px 12px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
table.list th{font-weight:600;color:var(--sub);font-size:.82rem;background:#fafbfc}
tr.past td{opacity:.55}
details summary{cursor:pointer;color:var(--sub)}
footer{color:var(--sub);font-size:.82rem;padding:40px 0;border-top:1px solid var(--line);margin-top:48px}
article.note{background:#fff;border:1px solid var(--line);border-radius:14px;padding:28px 32px;margin:28px 0}
article.note h1{font-size:1.6rem;margin:6px 0 10px;letter-spacing:-.02em}
article.note .lead{color:var(--sub);margin:0 0 14px}
article.note .body h2{font-size:1.15rem;margin-top:1.8em}
article.note table{border-collapse:collapse;margin:1em 0}article.note td,article.note th{border:1px solid var(--line);padding:6px 10px}
article.note blockquote{margin:1em 0;padding:10px 16px;border-left:3px solid #ecd9a8;background:#fffaf0;border-radius:6px}
article.note blockquote p{margin:0}
article.note pre{background:var(--bg);padding:12px;border-radius:8px;overflow:auto}
.notice{border-radius:10px;padding:10px 14px;margin:0 0 14px;font-size:.92rem}
.notice.old{background:#fff5f5;border:1px solid #f3c7c7}.notice.feat{background:#fffaf0;border:1px solid #ecd9a8}
.likebar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:18px 0 0;padding-top:16px;border-top:1px solid var(--line)}
.btn{display:inline-block;border:1px solid var(--line);border-radius:10px;padding:7px 14px;background:#fff;color:var(--ink);font-size:.9rem}
.btn.primary{background:var(--ink);color:#fff;border-color:var(--ink)}
.side{font-size:.9rem;color:var(--sub)}
.res{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 18px}
details.memo{margin-top:28px;border:1px dashed var(--line);border-radius:10px;padding:10px 14px;background:#fbfbfd;font-size:.9rem}
details.memo summary{font-weight:600}
@media(max-width:640px){.hero h1{font-size:1.5rem}article.note{padding:20px}header.top nav{display:none}}
"""


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def tlabel(t: str) -> str:
    return TYPE_LABEL.get(t, t)


def shell(title: str, body: str, depth: int = 0) -> str:
    up = "../" * depth
    return f"""<!doctype html><html lang=ko><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<header class=top><div class=wrap><b><a href="{up}index.html" style="color:inherit">{esc(CONFIG['name'])}</a></b>
<nav><a href="{up}index.html#featured">추천 자료</a><a href="{up}index.html#all">전체 자료</a>
<a href="https://github.com/{REPO}/issues?q=is%3Aopen+label%3A{urllib.parse.quote(REQUEST_LABEL)}">요청</a>{"".join(f'<a href="{esc(l["url"])}">{esc(l["title"])}</a>' for l in CONFIG.get("links", []))}
<a href="https://github.com/{REPO}">GitHub</a></nav></div></header>
<main class=wrap>{body}</main>
<footer><div class=wrap>{esc(WORDING['license'])} 큐레이터 {esc(CONFIG.get('curator', {}).get('name', ''))} ·
<a href="{up}catalog.json">catalog.json</a> · <a href="{up}feed.json">feed.json</a> · <a href="{up}requests.json">requests.json</a></div></footer>
</body></html>"""


def meta_text(e: dict) -> str:
    vals = []
    for k in META_FIELDS:
        v = e.get(k)
        vals += [str(x) for x in as_list(v) if x not in (None, "")]
    return " · ".join(vals)


def card(e: dict, depth: int = 0) -> str:
    q = e["quality"]
    qpill = f"<span class='pill q-{q}'>{QUALITY_LABEL[q]}</span>" if q != "draft" else ""
    warn = "<span class='pill warn'>재검증 필요</span>" if e["needs_reverify"] else ""
    return (f"<div class='card {e['shelf']}'><div class=meta><span class=pill>{esc(tlabel(e['type']))}</span>{qpill}{warn}"
            f"<span>{esc(meta_text(e))}</span></div>"
            f"<h3><a href='{'../' * depth}n/{urllib.parse.quote(e['id'])}.html'>{esc(e['title'])}</a></h3>"
            f"<p>{esc(e['summary'])}</p>"
            f"<div class=meta><span>{esc(e['updated'])}</span><span class=react>👍 {e['likes']} · 🚀 {e['used']}" + (f" · 🍴 {e['forks']}" if e.get("forks") else "") + "</span></div></div>")


AGENT_MEMO = "## 에이전트 메모"


def render_body(body: str) -> str:
    """사람용 페이지: 에이전트 메모 절은 접어서 보여 준다."""
    memo = ""
    if AGENT_MEMO in body:
        head, rest = body.split(AGENT_MEMO, 1)
        nxt = re.search(r"^## ", rest, re.M)
        memo_md, tail = (rest[:nxt.start()], rest[nxt.start():]) if nxt else (rest, "")
        body = head + tail
        memo = ("<details class=memo><summary>에이전트용 메모 (정확한 값·경로·명령)</summary>"
                + _md(memo_md) + "</details>")
    return _md(body) + memo


def _md(body: str) -> str:
    def repl(m):
        target, alias = m.group(1).strip(), (m.group(2) or "").strip()
        return f"[{alias or target}]({urllib.parse.quote(target)}.html)"
    return markdown.markdown(WIKILINK.sub(repl, body), extensions=["tables", "fenced_code", "sane_lists"])


def write_site(out: Path, entries: list[dict], notes: dict[str, Note], today: dt.date) -> None:
    (out / "n").mkdir(parents=True, exist_ok=True)
    active = [e for e in entries if e["status"] == "active"]
    featured = [e for e in active if e["shelf"] == "featured"]
    popular = sorted([e for e in active if e["shelf"] != "featured" and e["likes"] + e["used"] > 0],
                     key=lambda e: (e["likes"] + 2 * e["used"], e["score"]), reverse=True)[:6]
    recent = sorted([e for e in active if e["shelf"] == "recent"], key=lambda e: e["created"], reverse=True)[:6]

    parts = [f"""<div class=hero><p class=eyebrow>{esc(CONFIG.get('community', ''))}</p><h1>{esc(CONFIG['name'])}</h1>
<p class=subtitle>{esc(CONFIG.get('subtitle', ''))}</p>
<p>{esc(CONFIG.get('tagline', ''))}</p>
<div class=agentbox>사용하는 AI 에이전트에게 <code>https://github.com/{REPO}</code> 주소를 알려 주고
"이 허브를 어떻게 사용하면 되는지 알려 줘"라고 말하면, 에이전트가 자료 찾기, 브리핑 받기, 공유하기를 안내합니다.</div></div>"""]
    if featured:
        parts.append("<section id=featured><h2>추천 자료</h2><p class=desc>" + esc(WORDING['featured_desc']) + "</p><div class=grid>"
                     + "".join(card(e) for e in featured) + "</div></section>")
    if popular:
        parts.append("<section><h2>좋아요를 많이 받은 자료</h2><p class=desc>👍 좋아요, 🚀 " + esc(WORDING['used']) + "</p><div class=grid>"
                     + "".join(card(e) for e in popular) + "</div></section>")
    if recent:
        parts.append(f"<section><h2>최근 자료</h2><p class=desc>최근 {RECENT_DAYS}일 안에 올라오거나 갱신된 자료입니다.</p><div class=grid>"
                     + "".join(card(e) for e in recent) + "</div></section>")
    types = [t for t in HALF_LIFE if any(e["type"] == t for e in entries)]
    btns = "<button class=on data-t=all>전체</button>" + "".join(f"<button data-t='{t}'>{esc(tlabel(t))}</button>" for t in types)
    rows = "".join(
        f"<tr class='{e['shelf']}' data-t='{e['type']}'><td><a href='n/{urllib.parse.quote(e['id'])}.html'>{esc(e['title'])}</a>"
        f"<div class=side>{esc(e['summary'])}</div></td><td>{esc(tlabel(e['type']))}</td><td>{esc(SHELF_LABEL[e['shelf']])}</td>"
        f"<td>{esc(e['updated'])}</td><td style='white-space:nowrap'>👍 {e['likes']} · 🚀 {e['used']}</td></tr>"
        for e in entries)
    parts.append(f"""<section id=all><h2>전체 자료</h2><p class=desc>점수 순입니다. 점수는 신선도, 큐레이터 검토, 좋아요를 함께 반영합니다. 지난 자료는 흐리게 표시합니다.</p>
<div class=filters>{btns}</div>
<table class=list><thead><tr><th>자료</th><th>유형</th><th>구역</th><th>갱신</th><th>반응</th></tr></thead><tbody>{rows}</tbody></table></section>
<script>document.querySelectorAll('.filters button').forEach(b=>b.onclick=()=>{{
document.querySelectorAll('.filters button').forEach(x=>x.classList.toggle('on',x===b));
document.querySelectorAll('tr[data-t]').forEach(r=>r.style.display=(b.dataset.t==='all'||r.dataset.t===b.dataset.t)?'':'none')}})</script>
<p class=side>기준일 {today.isoformat()} · 노트 {len(entries)}개</p>""")
    (out / "index.html").write_text(shell(CONFIG["name"], "".join(parts)), encoding="utf-8")

    by_id = {e["id"]: e for e in entries}
    for e in entries:
        n = notes[e["id"]]
        notice = ""
        if e["status"] == "superseded" and e.get("superseded_by"):
            tgt = WIKILINK.findall(str(e["superseded_by"]))
            t = tgt[0][0].strip() if tgt else str(e["superseded_by"]).strip("[] ")
            notice = f"<div class='notice old'>이 자료는 새 자료로 대체되었습니다: <a href='{urllib.parse.quote(t)}.html'>{esc(t)}</a></div>"
        elif e["shelf"] == "past":
            notice = f"<div class='notice old'>마지막 확인 후 {e['age_days']}일이 지난 자료입니다. 내용이 바뀌었을 수 있습니다.</div>"
        elif e["shelf"] == "featured":
            notice = f"<div class='notice feat'>추천 자료입니다. 마지막 검증일 {esc(e['verified'])}</div>"
        back = "".join(f"<li><a href='{urllib.parse.quote(b)}.html'>{esc(by_id[b]['title'] if b in by_id else b)}</a></li>" for b in e["backlinks"])
        like = e.get("like_url")
        likebar = (f"<a class='btn primary' href='{like}'>GitHub에서 👍 또는 🚀, 감사 남기기</a>" if like else "") + \
                  "".join(f"<a class=btn href='https://github.com/{esc(r)}/fork'>🍴 {esc(r.split('/')[1])} 포크해서 가져가기</a>" for r in e["repos"]) + \
                  f"<a class=btn href='{e['url']}'>원문 보기·고치기</a><span class=side>👍 {e['likes']} · 🚀 {e['used']}" + \
                  (f" · 🍴 {e['forks']}" if e["forks"] else "") + "</span>"
        thanks = "".join(f"<li><b>{esc(t['author'])}</b> <span class=side>{esc(t['date'])}</span><br>{esc(t['excerpt'])} "
                         f"<a href='{esc(t['url'])}'>원문</a></li>" for t in e["thanks"])
        forkers = ", ".join(f"<a href='{esc(f['url'])}'>{esc(f['owner'])}</a>" for f in e["fork_list"][:30])
        extra_more = f" 외 {len(e['fork_list']) - 30}명" if len(e["fork_list"]) > 30 else ""
        social = ((f"<h2 style='font-size:1rem;margin-top:2em'>감사와 후기</h2><ul class=thanks>{thanks}</ul>" if thanks else "")
                  + (f"<h2 style='font-size:1rem;margin-top:2em'>{esc(WORDING['forked_by'])} 🍴 {e['forks']}</h2><p>{forkers}{extra_more}</p>" if forkers else ""))
        body = (f"<article class=note><div class=meta><span class=pill>{esc(tlabel(e['type']))}</span>"
                + (f"<span class='pill q-{e['quality']}'>{QUALITY_LABEL[e['quality']]}</span>" if e['quality'] != 'draft' else "")
                + f"<span>{esc(meta_text(e))}</span><span>작성 {esc(', '.join(e['authors']))}</span>"
                f"<span>갱신 {esc(e['updated'])}</span></div><h1>{esc(e['title'])}</h1><p class=lead>{esc(e['summary'])}</p>{notice}"
                + ("<div class=res>" + "".join(f"<a class=btn href='{esc(r['url'])}'>{esc(r['title'])} ↗</a>" for r in e["resources"]) + "</div>" if e["resources"] else "")
                + ""
                f"<div class=body>{render_body(n.body)}</div>"
                + social
                + (f"<h2 style='font-size:1rem;margin-top:2em'>이 자료를 연결한 노트</h2><ul>{back}</ul>" if back else "")
                + f"<div class=likebar>{likebar}</div></article>")
        (out / "n" / f"{e['id']}.html").write_text(shell(e["title"], body, depth=1), encoding="utf-8")


# ---------------- build ----------------
def cmd_build(args) -> int:
    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()  # 한국 시간
    all_notes = load_notes()
    names = {n.name for n in all_notes}
    for n in all_notes:
        n.validate(names)
    bad = [n for n in all_notes if n.errors]
    for n in bad:
        print(f"색인에서 제외: {n.rel}: {n.errors}", file=sys.stderr)
    good = [n for n in all_notes if not n.errors]
    likes = collect_likes(good, args.likes)

    backlinks: dict[str, list[str]] = {n.name: [] for n in good}
    for n in good:
        for t in n.links():
            if t in backlinks and n.name not in backlinks[t]:
                backlinks[t].append(n.name)

    entries = []
    for n in good:
        m = n.meta
        lk = likes.get(n.name, {})
        res = [{"title": r["title"], "url": r["url"]} for r in as_list(m.get("resources")) if isinstance(r, dict)]
        repos = own_repos(res, [str(a) for a in as_list(m.get("authors"))])
        forks = lk["forks"] if "forks" in lk else [f for r in repos for f in collect_forks(r)]
        thanks = lk["thanks"] if "thanks" in lk else collect_thanks(lk.get("issue"), lk.get("comments", 0))
        entries.append({
            "id": n.name, "title": m["title"], "type": m["type"], "summary": m["summary"],
            "tags": as_list(m.get("tags")), "level": m.get("level"), "stack": as_list(m.get("stack")), "standards": as_list(m.get("standards")),
            "authors": as_list(m.get("authors")),
            "created": str(m["created"]), "updated": str(m["updated"]),
            "verified": str(m.get("verified") or m["updated"]),
            "quality": m.get("quality") or "draft", "status": m.get("status") or "active",
            "superseded_by": m.get("superseded_by"), "featured_at": str(m["featured_at"]) if m.get("featured_at") else None,
            "likes": lk.get("likes", 0), "used": lk.get("used", 0), "comments": lk.get("comments", 0),
            "like_issue": lk.get("issue"), "like_url": lk.get("url"),
            "resources": res, "repos": repos, "forks": len(forks), "fork_list": forks, "thanks": thanks,
            "has_agent_memo": AGENT_MEMO in n.body,
            "links": n.links(), "backlinks": sorted(backlinks.get(n.name, [])),
            **n.score(today, lk.get("likes", 0), lk.get("used", 0), len(forks)),
            "page_url": page_url(n.name), "raw_url": raw_url(n.rel), "url": blob_url(n.rel),
        })
    entries.sort(key=lambda e: e["score"], reverse=True)

    events = []
    for e in entries:
        base = {k: e[k] for k in ("id", "title", "type", "summary", "tags", "level", "stack", "quality", "likes", "used", "forks", "authors", "raw_url", "page_url")}
        events.append({"date": e["created"], "kind": "new", **base})
        if e["updated"] != e["created"]:
            events.append({"date": e["updated"], "kind": "updated", **base})
        if e["verified"] not in (e["created"], e["updated"]):
            events.append({"date": e["verified"], "kind": "reverified", **base})
        if e["featured_at"]:
            events.append({"date": e["featured_at"], "kind": "featured", **base})
        for f in e["fork_list"]:
            events.append({"date": f["created"], "kind": "forked", "by": f["owner"], "fork_url": f["url"], **base})
        for t in e["thanks"]:
            events.append({"date": t["date"], "kind": "thanks", "by": t["author"], "excerpt": t["excerpt"], "comment_url": t["url"], **base})
    events.sort(key=lambda x: x["date"], reverse=True)
    horizon = (today - dt.timedelta(days=CONFIG.get("feed_days", 120))).isoformat()
    events = [x for x in events if x["date"] >= horizon]

    requests = collect_requests()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    gen = {"generated": today.isoformat(), "repo": REPO, "pages": CONFIG["pages"],
           "reactions": {"+1": "좋아요", "rocket": WORDING["used"]},
           "event_kinds": {"new": "새 자료", "updated": "갱신", "reverified": "재검증", "featured": "추천 지정",
                           "forked": WORDING["forked_event"], "thanks": "감사·후기 댓글"}}
    dump = lambda name, obj: (out / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    dump("catalog.json", {**gen, "notes": entries})
    dump("feed.json", {**gen, "events": events})
    dump("requests.json", {**gen, "requests": requests})
    dump("report.json", {
        **gen,
        "needs_reverify": [e["id"] for e in entries if e["needs_reverify"]],
        "drafts_waiting_review": [e["id"] for e in entries if e["quality"] == "draft" and e["likes"] + e["used"] >= 3],
        "featured_candidates": [e["id"] for e in entries if e["quality"] == "reviewed" and e["used"] >= 2],
        "missing_like_issue": [e["id"] for e in entries if not e["like_issue"]],
        "warnings": {n.name: n.warnings for n in good if n.warnings},
        "errors": {n.rel: n.errors for n in bad},
    })
    lines = [f"# {CONFIG['name']} 색인", "", f"기준일 {today.isoformat()} · 노트 {len(entries)}개 · 점수 순", ""]
    for shelf in ("featured", "recent", "current", "past"):
        group = [e for e in entries if e["shelf"] == shelf]
        if group:
            lines += [f"## {SHELF_LABEL[shelf]}", ""]
            lines += [f"- [{e['title']}]({e['page_url']}) `{e['type']}` 👍{e['likes']} 🚀{e['used']}" + (f" 🍴{e['forks']}" if e["forks"] else "") + f" {e['summary']}"
                      + (" (재검증 필요)" if e["needs_reverify"] else "") for e in group]
            lines.append("")
    (out / "INDEX.md").write_text("\n".join(lines), encoding="utf-8")
    write_site(out, entries, {n.name: n for n in good}, today)
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"생성 완료: {out} (노트 {len(entries)}개, 사건 {len(events)}개, 요청 {len(requests)}개)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate")
    v.add_argument("files", nargs="*")
    b = sub.add_parser("build")
    b.add_argument("--out", default="_site")
    b.add_argument("--today")
    b.add_argument("--likes")
    a = ap.parse_args()
    return cmd_validate(a) if a.cmd == "validate" else cmd_build(a)


if __name__ == "__main__":
    sys.exit(main())
