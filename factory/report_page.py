"""The run report as one self-contained HTML page (docs/report/index.html), published with GitHub Pages.

No external fonts, scripts or styles: the page works from the repo, from Pages and offline. Every value
that came from a model, an issue or the repo is escaped. Text is redacted before it is written.
"""

from __future__ import annotations

import html
import re
import shutil
from pathlib import Path

PAGE_DIR = "docs/report"
MAX_SCREENSHOTS = 24

STATUS_LABEL = {"done": "Merged", "blocked": "Blocked", "deferred": "Deferred", "todo": "Not started",
                "met": "Met", "partly_met": "Partly met", "not_met": "Not met"}


def esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def inline(text: str) -> str:
    """Escaped text with `code`, **bold** and [links](http...) (http/https only)."""
    out = esc(text)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', out)
    return out


def markdown(md: str) -> str:
    """Small Markdown subset: headings, paragraphs, lists, tables, fenced code, quotes."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if s.startswith("```"):
            body = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            out.append(f"<pre><code>{esc(chr(10).join(body))}</code></pre>")
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            level = min(len(m.group(1)) + 1, 6)  # the page owns <h1>
            out.append(f"<h{level}>{inline(m.group(2))}</h{level}>")
            i += 1
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i + 1].strip()):
            head = [c.strip() for c in s.strip("|").split("|")]
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            out.append("<div class=\"scroll\"><table><thead><tr>" + "".join(f"<th>{inline(h)}</th>" for h in head)
                       + "</tr></thead><tbody>" + "".join(
                           "<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>" for r in rows)
                       + "</tbody></table></div>")
            continue
        if re.match(r"^([-*]|\d+\.)\s+", s):
            ordered = bool(re.match(r"^\d+\.", s))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*]|\d+\.)\s+", lines[i]):
                item = re.sub(r"^\s*([-*]|\d+\.)\s+", "", lines[i])
                item = re.sub(r"^\[( |x|X)\]\s*", lambda c: "☑ " if c.group(1).lower() == "x" else "☐ ", item)
                items.append(f"<li>{inline(item)}</li>")
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        if s.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append(f"<blockquote>{inline(' '.join(quote))}</blockquote>")
            continue
        if not s or s.startswith("<!--"):
            i += 1
            continue
        para = [s]
        i += 1
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#|```|\||>|[-*]\s|\d+\.\s)", lines[i].strip()):
            para.append(lines[i].strip())
            i += 1
        out.append(f"<p>{inline(' '.join(para))}</p>")
    return "\n".join(out)


def link(url: str, label: str) -> str:
    if url.startswith("http://") or url.startswith("https://"):
        return f'<a href="{esc(url)}">{esc(label)}</a>'
    return esc(label)


CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#64645f;--line:#e3e2dd;--accent:#2f5bea;
--ok:#1f7a4d;--okbg:#e5f4ec;--bad:#b3261e;--badbg:#fbe9e7;--warn:#8a5a00;--warnbg:#fdf3dc}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--ink:#ecebe6;--muted:#a3a29b;
--line:#33332f;--accent:#8aa6ff;--ok:#6fd3a0;--okbg:#17301f;--bad:#ff9b8f;--badbg:#3a1c19;--warn:#f1c36b;--warnbg:#3a2e14}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding:40px 20px 80px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:20px;margin:40px 0 12px}h3,h4,h5,h6{margin:24px 0 8px}
.sub{color:var(--muted);margin:0 0 24px}a{color:var(--accent)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card .k{color:var(--muted);font-size:13px}.card .v{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;background:var(--card);
border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:13px;color:var(--muted);font-weight:600}tr:last-child td{border-bottom:0}
.pill{display:inline-block;padding:1px 9px;border-radius:99px;font-size:12px;font-weight:600;white-space:nowrap}
.done,.met{background:var(--okbg);color:var(--ok)}.blocked,.not_met{background:var(--badbg);color:var(--bad)}
.deferred,.todo,.partly_met{background:var(--warnbg);color:var(--warn)}
pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;overflow-x:auto;font-size:13px}
code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.92em}
.report{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 24px 16px}
blockquote{margin:12px 0;padding:4px 14px;border-left:3px solid var(--line);color:var(--muted)}
.shots{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}
.shots figure{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.shots img{width:100%;display:block}.shots figcaption{font-size:12px;color:var(--muted);padding:6px 10px}
footer{margin-top:48px;color:var(--muted);font-size:13px}
"""


def pill(status: str) -> str:
    return f'<span class="pill {esc(status)}">{esc(STATUS_LABEL.get(status, status))}</span>'


def render(*, title: str, report_md: str, plan: dict, coverage: list, tests: str, baseline: str,
           timeline: list, decisions: list, repo_url: str, screenshots: list[str], generated: str,
           human_answers: int = 0) -> str:
    tasks = plan.get("tasks", [])
    count = {k: sum(t.get("status") == k for t in tasks) for k in ("done", "blocked", "deferred", "todo")}
    points = {p.get("id"): p.get("text", "") for p in plan.get("requirement_points", [])}

    cards = [("Tasks merged", f"{count['done']} / {len(tasks)}"), ("Blocked", count["blocked"]),
             ("Deferred", count["deferred"] + count["todo"]), ("Tests (final run)", tests or "not run"),
             ("Human answers", human_answers)]
    task_rows = "".join(
        f"<tr><td>{esc(t.get('id'))}</td><td>{esc(t.get('title'))}"
        + (f"<br><small>{esc(t.get('blocked_reason') or t.get('deferred_reason'))}</small>"
           if t.get("blocked_reason") or t.get("deferred_reason") else "")
        + f"</td><td>{esc(', '.join(t.get('covers', [])))}</td><td>{pill(t.get('status', ''))}</td>"
        f"<td>{link(str(t.get('pr', '')), 'pull request') if t.get('pr') else '—'}"
        + (" · " + ", ".join(f"#{n}" for n in t.get("issues", [])) if t.get("issues") else "")
        + "</td></tr>"
        for t in tasks)
    cov_rows = "".join(
        f"<tr><td>{esc(c.get('id'))}</td><td>{esc(points.get(c.get('id'), ''))}</td>"
        f"<td>{pill(c.get('status', ''))}</td><td>{esc(c.get('evidence', ''))}</td></tr>"
        for c in coverage if isinstance(c, dict))
    dec_rows = "".join(
        f"<tr><td>{esc(d.get('question'))}</td><td>{esc(d.get('answer'))}</td><td>{esc(d.get('decided_by'))}</td></tr>"
        for d in decisions)
    tl_rows = "".join(f"<tr><td><code>{esc(e.get('time', '')[11:19])}</code></td><td>{esc(e.get('event'))}</td></tr>"
                      for e in timeline[-80:])
    shots = "".join(f'<figure><a href="{esc(s)}"><img src="{esc(s)}" alt="{esc(Path(s).stem)}" loading="lazy"></a>'
                    f"<figcaption>{esc(Path(s).stem)}</figcaption></figure>" for s in screenshots)

    parts = [
        "<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{esc(title)}: software factory report</title><style>{CSS}</style></head><body><main>",
        f"<h1>{esc(title)}</h1>",
        f'<p class="sub">Software factory run report · generated {esc(generated)}'
        + (f" · {link(repo_url, 'repository')}" if repo_url else "") + "</p>",
        '<div class="cards">' + "".join(f'<div class="card"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
                                        for k, v in cards) + "</div>",
        "<h2>Tasks</h2>",
        '<div class="scroll"><table><thead><tr><th>ID</th><th>Task</th><th>Covers</th><th>Status</th><th>Delivery</th>'
        f"</tr></thead><tbody>{task_rows or '<tr><td colspan=5>No tasks planned.</td></tr>'}</tbody></table></div>",
    ]
    if cov_rows:
        parts += ["<h2>Requirement coverage</h2>",
                  '<div class="scroll"><table><thead><tr><th>ID</th><th>Requirement</th><th>Status</th><th>Evidence</th>'
                  f"</tr></thead><tbody>{cov_rows}</tbody></table></div>"]
    parts += ["<h2>Tests</h2>", f"<p>Before the run: {esc(baseline)}</p><p>After the run: {esc(tests or 'not run')}</p>"]
    if dec_rows:
        parts += ["<h2>Decisions on unclear points</h2>",
                  '<div class="scroll"><table><thead><tr><th>Question</th><th>Answer</th><th>Decided by</th>'
                  f"</tr></thead><tbody>{dec_rows}</tbody></table></div>"]
    if shots:
        parts += ["<h2>Browser checks</h2>", f'<div class="shots">{shots}</div>']
    parts += ["<h2>Full report (FACTORY.md)</h2>", f'<div class="report">{markdown(report_md)}</div>']
    if tl_rows:
        parts += ["<h2>Timeline (UTC)</h2>",
                  f'<div class="scroll"><table><tbody>{tl_rows}</tbody></table></div>']
    parts += ["<footer>Built by the software factory. The full trail (agent transcripts, plan, logs) is in "
              "<code>factory-logs/</code> in the repository.</footer>", "</main></body></html>"]
    return "\n".join(parts) + "\n"


def copy_screenshots(src: Path, dest_dir: Path) -> list[str]:
    """Copy the newest screenshots next to the page; returns their paths relative to the page."""
    if not src.is_dir():
        return []
    shots = sorted(src.glob("*.png"), key=lambda p: p.stat().st_mtime)[-MAX_SCREENSHOTS:]
    out_dir = dest_dir / "screenshots"
    if shots:
        out_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for p in shots:
        shutil.copy2(p, out_dir / p.name)
        out.append(f"screenshots/{p.name}")
    return out


def enable_pages(slug: str, branch: str, gh) -> str:
    """Turn on GitHub Pages from <branch>:/docs (or point it there). Returns '' or why it failed.
    Private repositories need a paid plan for Pages; then this fails and the page stays in the repo."""
    args = ["-f", f"source[branch]={branch}", "-f", "source[path]=/docs"]
    try:
        gh("api", "-X", "POST", f"repos/{slug}/pages", *args)
        return ""
    except Exception as first:
        try:  # already on: update the source instead
            gh("api", "-X", "PUT", f"repos/{slug}/pages", *args)
            return ""
        except Exception as e:
            return f"{first}; {e}"[:300]


def pages_url(slug: str) -> str:
    """Where GitHub Pages serves docs/report/ when Pages publishes main:/docs."""
    owner, _, name = slug.partition("/")
    if not owner or not name:
        return ""
    if name.lower() == f"{owner.lower()}.github.io":
        return f"https://{name.lower()}/report/"
    return f"https://{owner.lower()}.github.io/{name}/report/"
