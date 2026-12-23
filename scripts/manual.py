"""
Manual archive: builds an archive report page for files someone captured by hand, when the auto archiver can't
(e.g. geo-blocked content). See "Manual archives" in README_QUEUE.md.

    python3 scripts/manual.py <folder> <entry_number>

<folder> holds the captured files and the investigator's notes (a .txt with "Key: value" lines such as
"Target URL:", "Description:", "Exhibit Reference:"). The files are copied, not moved, into <folder>/output with
unguessable names (24 hex characters, like the S3 storage's random names), and <random>.html lists them with their
sizes and SHA-256 hashes. Upload everything in <folder>/output to the same S3 folder. Standard library only.
"""

import hashlib
import html
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone

KINDS = {
    ".wacz": ("Web archive", "WACZ - open in replayweb.page"),
    ".mht": ("Page snapshot", "MHTML - open in Chrome or Edge"),
    ".mhtml": ("Page snapshot", "MHTML - open in Chrome or Edge"),
    ".png": ("Screenshot", "Image"),
    ".jpg": ("Screenshot", "Image"),
    ".webm": ("Video", "Media"),
    ".mp4": ("Video", "Media"),
    ".pdf": ("Document", "PDF"),
    ".txt": ("Acquisition notes", "Text"),
}


def random_name(ext: str) -> str:
    # same as auto_archiver.utils.misc.random_str(24)
    return uuid.uuid4().hex[:24] + ext.lower()


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(16_000_000):
            h.update(chunk)
    return h.hexdigest()


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def parse_notes(text: str) -> dict:
    # first occurrence of each "Key: value" line, e.g. "Target URL: https://..."
    fields = {}
    for key, value in re.findall(r"^([A-Za-z/ ]+?)\s*:\s*(.+?)\s*$", text, re.MULTILINE):
        fields.setdefault(key.strip(), value)
    return fields


def git_commit() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=here, capture_output=True, text=True)
    return result.stdout.strip() or "unknown"


def file_card(f: dict) -> str:
    e = html.escape
    kind, hint = KINDS.get(f["ext"], ("File", f["ext"].lstrip(".").upper()))
    return f"""
    <li class="file">
      <div class="file-kind"><span class="ext">{e(f["ext"].lstrip(".").upper())}</span></div>
      <div class="file-body">
        <div class="file-top">
          <a class="file-name" href="{e(f["stored"])}" download="{e(f["original"])}">{e(f["original"])}</a>
          <span class="file-size">{e(human_size(f["size"]))}</span>
        </div>
        <div class="file-meta">{e(kind)} &middot; {e(hint)} &middot; stored as <code>{e(f["stored"])}</code></div>
        <div class="hash"><span class="hash-label">SHA-256</span><code>{e(f["sha256"])}</code>
          <button type="button" data-copy="{e(f["sha256"])}">Copy</button></div>
      </div>
    </li>"""


def build_page(entry: str, fields: dict, notes: str, files: list, generated: str, commit: str) -> str:
    e = html.escape
    url = fields.get("Target URL", "")
    title = fields.get("Description") or url or entry
    images = [f for f in files if f["ext"] in (".png", ".jpg")]
    videos = [f for f in files if f["ext"] in (".webm", ".mp4")]
    total = sum(f["size"] for f in files)

    facts = [
        ("Target URL", f'<a href="{e(url)}" rel="noreferrer">{e(url)}</a>' if url else ""),
        ("Entry number", e(entry)),
        ("Exhibit reference", e(fields.get("Exhibit Reference", ""))),
        ("Captured", e(" ".join(filter(None, [fields.get("Date/Time"), fields.get("Current Time Zone")])))),
        ("Investigator", e(fields.get("Investigator", ""))),
        ("Files", f"{len(files)} &middot; {e(human_size(total))}"),
    ]
    facts_html = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in facts if v)
    note = fields.get("Note")
    note_html = f'<aside class="callout"><strong>Why manual</strong><p>{e(note)}</p></aside>' if note else ""

    media_html = ""
    for v in videos:
        media_html += f"""<figure><video controls preload="metadata" src="{e(v["stored"])}"></video>
        <figcaption>{e(v["original"])} &middot; {e(human_size(v["size"]))}</figcaption></figure>"""
    for i in images:
        media_html += f"""<figure><a href="{e(i["stored"])}"><img src="{e(i["stored"])}" alt="Screenshot"></a>
        <figcaption>{e(i["original"])} &middot; click to open full size</figcaption></figure>"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{e(entry)} &middot; Manual archive</title>
<style>
  :root {{
    --bg: #f6f5f1; --paper: #ffffff; --ink: #1c1d21; --muted: #6b6e76; --line: #e4e2dc;
    --accent: #8a3b12; --accent-soft: #f7ebe3; --code: #f3f2ee;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #151619; --paper: #1d1f23; --ink: #ecebe7; --muted: #9a9ca3; --line: #2e3036;
      --accent: #e39a6c; --accent-soft: #2c221c; --code: #25272c;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink);
    font: 16px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }}
  main {{ max-width: 980px; margin: 0 auto; padding: 48px 24px 64px; }}
  a {{ color: var(--accent); }}
  code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; }}
  .eyebrow {{ display: flex; gap: 10px; align-items: center; font-size: 13px; letter-spacing: .08em;
    text-transform: uppercase; color: var(--muted); }}
  .pill {{ background: var(--accent); color: var(--paper); padding: 3px 10px; border-radius: 999px;
    font-weight: 600; letter-spacing: .06em; }}
  h1 {{ font-family: Georgia, "Iowan Old Style", "Times New Roman", serif; font-weight: 500;
    font-size: clamp(28px, 4vw, 40px); line-height: 1.15; margin: 14px 0 28px; }}
  h2 {{ font-size: 13px; letter-spacing: .1em; text-transform: uppercase; color: var(--muted);
    margin: 48px 0 14px; padding-bottom: 8px; border-bottom: 1px solid var(--line); }}
  .card {{ background: var(--paper); border: 1px solid var(--line); border-radius: 14px; }}
  dl.facts {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); margin: 0; padding: 8px; }}
  dl.facts div {{ padding: 12px 16px; }}
  dt {{ font-size: 12px; letter-spacing: .06em; text-transform: uppercase; color: var(--muted); }}
  dd {{ margin: 4px 0 0; overflow-wrap: anywhere; }}
  .callout {{ margin-top: 16px; background: var(--accent-soft); border-left: 4px solid var(--accent);
    border-radius: 10px; padding: 14px 18px; }}
  .callout p {{ margin: 4px 0 0; }}
  figure {{ margin: 0 0 20px; }}
  video, figure img {{ display: block; width: 100%; border-radius: 12px; border: 1px solid var(--line);
    background: #000; }}
  figure img {{ max-height: 640px; object-fit: contain; object-position: top; background: var(--paper); }}
  figcaption {{ font-size: 13px; color: var(--muted); margin-top: 8px; }}
  ul.files {{ list-style: none; margin: 0; padding: 0; }}
  .file {{ display: flex; gap: 16px; padding: 18px; }}
  .file + .file {{ border-top: 1px solid var(--line); }}
  .file-kind {{ flex: none; width: 56px; height: 56px; border-radius: 12px; background: var(--accent-soft);
    display: grid; place-items: center; }}
  .ext {{ font-weight: 700; font-size: 12px; color: var(--accent); letter-spacing: .04em; }}
  .file-body {{ flex: 1; min-width: 0; }}
  .file-top {{ display: flex; justify-content: space-between; gap: 12px; align-items: baseline; }}
  .file-name {{ font-weight: 600; text-decoration: none; overflow-wrap: anywhere; }}
  .file-name:hover {{ text-decoration: underline; }}
  .file-size {{ color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .file-meta {{ font-size: 13px; color: var(--muted); margin-top: 2px; overflow-wrap: anywhere; }}
  .hash {{ display: flex; gap: 10px; align-items: center; margin-top: 10px; background: var(--code);
    border-radius: 8px; padding: 6px 6px 6px 10px; }}
  .hash code {{ flex: 1; min-width: 0; overflow-wrap: anywhere; }}
  .hash-label {{ font-size: 11px; font-weight: 700; color: var(--muted); letter-spacing: .06em; }}
  button {{ font: inherit; font-size: 12px; border: 1px solid var(--line); background: var(--paper);
    color: var(--ink); border-radius: 6px; padding: 4px 10px; cursor: pointer; }}
  button:hover {{ border-color: var(--accent); }}
  pre.notes {{ margin: 0; padding: 20px; white-space: pre-wrap; overflow-wrap: anywhere; }}
  .verify {{ padding: 18px 20px; }}
  .verify p {{ margin: 0 0 10px; }}
  .verify pre {{ margin: 0; background: var(--code); border-radius: 8px; padding: 10px 12px; overflow-x: auto; }}
  footer {{ margin-top: 48px; font-size: 13px; color: var(--muted); }}
  @media print {{
    body {{ background: #fff; }} button, video {{ display: none; }} .card {{ break-inside: avoid; }}
  }}
</style>
</head>
<body>
<main>
  <div class="eyebrow"><span class="pill">Manual archive</span><span>{e(entry)}</span></div>
  <h1>{e(title)}</h1>

  <section class="card"><dl class="facts">{facts_html}</dl></section>
  {note_html}

  {"<h2>Capture</h2>" + media_html if media_html else ""}

  <h2>Archived files</h2>
  <ul class="files card">{"".join(file_card(f) for f in files)}</ul>

  <h2>Verify a file</h2>
  <div class="card verify">
    <p>Download a file and compare its SHA-256 hash with the one above. The name doesn't matter, only the hash.</p>
    <pre>sha256sum &lt;file&gt;                      # Linux / macOS: shasum -a 256 &lt;file&gt;
Get-FileHash &lt;file&gt; -Algorithm SHA256   # Windows PowerShell</pre>
  </div>

  <h2>Acquisition notes</h2>
  <div class="card"><pre class="notes">{e(notes)}</pre></div>

  <footer>Page generated {e(generated)} by auto-archiver <code>scripts/manual.py</code> at commit
  <code>{e(commit)}</code>. Files captured by hand; the auto archiver did not fetch them.</footer>
</main>
<script>
  document.querySelectorAll("button[data-copy]").forEach(b => b.addEventListener("click", () => {{
    navigator.clipboard.writeText(b.dataset.copy).then(() => {{
      b.textContent = "Copied"; setTimeout(() => b.textContent = "Copy", 1500);
    }});
  }}));
</script>
</body>
</html>
"""


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    folder, entry = sys.argv[1], sys.argv[2]
    out = os.path.join(folder, "output")
    if os.path.isdir(out) and os.listdir(out):
        sys.exit(f"{out} is not empty: delete it first, or every run adds another copy of the files")
    os.makedirs(out, exist_ok=True)

    names = sorted(n for n in os.listdir(folder) if os.path.isfile(os.path.join(folder, n)))
    notes = ""
    files = []
    for name in names:
        src = os.path.join(folder, name)
        ext = os.path.splitext(name)[1].lower()
        if ext == ".txt" and not notes:
            with open(src, encoding="utf-8-sig", errors="replace") as f:
                notes = f.read()
        stored = random_name(ext)
        print(f"copying {name} -> {stored}")
        # the hash is of the original, so a bad copy can't be published with a hash that matches it
        original_hash = sha256(src)
        shutil.copy2(src, os.path.join(out, stored))
        if sha256(os.path.join(out, stored)) != original_hash:
            sys.exit(f"the copy of {name} doesn't match the original: delete {out} and run this again")
        files.append({"original": name, "stored": stored, "ext": ext, "size": os.path.getsize(src),
                      "sha256": original_hash})

    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    page = build_page(entry, parse_notes(notes), notes, files, generated, git_commit())
    page_name = random_name(".html")
    with open(os.path.join(out, page_name), "w", encoding="utf-8") as f:
        f.write(page)
    print(f"\nwrote {os.path.join(out, page_name)}")
    print(f"upload everything in {out} to the same S3 folder; the sheet link is <s3 folder>/{page_name}")


if __name__ == "__main__":
    main()
