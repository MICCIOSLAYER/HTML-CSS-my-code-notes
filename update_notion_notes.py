#!/usr/bin/env python3
"""
Notion → GitHub one-way sync (Markdown exporter + git push)

Requisiti:
  pip install notion-client python-dotenv

Uso:
  1) Crea un file .env nella root della repo (vedi README/istruzioni).
  2) Esegui: python update_notion_notes.py
"""

import os
import re
import subprocess
from pathlib import Path
from typing import List, Dict, Any

from notion_client import Client
from dotenv import load_dotenv

# ---------------------------
# Config
# ---------------------------

def load_config():
    env_path = Path(__file__).parent / ".env"
    load_dotenv(dotenv_path=env_path, encoding="utf-8", override=True)
    cfg = {
        "NOTION_TOKEN": os.getenv("NOTION_TOKEN", ""),
        "NOTION_PAGE_IDS": [pid.strip() for pid in os.getenv("NOTION_PAGE_IDS", "").split(",") if pid.strip()],
        "OUTPUT_DIR": os.getenv("OUTPUT_DIR", "notes"),
        "GIT_REPO_DIR": os.getenv("GIT_REPO_DIR", "."),
        "GIT_COMMIT_MESSAGE": os.getenv("GIT_COMMIT_MESSAGE", "sync: update notes from Notion"),
        "GIT_REMOTE": os.getenv("GIT_REMOTE", "origin"),
        "GIT_BRANCH": os.getenv("GIT_BRANCH", "main"),
    }
    if not cfg["NOTION_TOKEN"]:
        raise SystemExit("ERROR: NOTION_TOKEN mancante. Crea un’integrazione su https://www.notion.so/my-integrations e condividi le pagine.")
    if not cfg["NOTION_PAGE_IDS"]:
        raise SystemExit("ERROR: NOTION_PAGE_IDS è vuoto. Inserisci uno o più Page ID (separati da virgole) nel file .env.")
    return cfg

# ---------------------------
# Utilities
# ---------------------------

def sanitize_filename(name: str) -> str:
    name = name.strip().replace(" ", "-")
    name = re.sub(r"[^A-Za-z0-9\-\_]", "", name)
    return name or "Untitled"

def rich_text_to_md(rich: List[Dict[str,Any]]) -> str:
    out = ""
    for r in rich:
        if r["type"] != "text":
            if r["type"] == "equation":
                txt = f"${r['equation'].get('expression','')}$"
            else:
                txt = r.get(r["type"], {}).get("plain_text", "")
        else:
            txt = r["text"].get("content","")
        ann = r.get("annotations", {})
        if ann.get("code"):
            txt = f"`{txt}`"
        if ann.get("bold"):
            txt = f"**{txt}**"
        if ann.get("italic"):
            txt = f"*{txt}*"
        if ann.get("strikethrough"):
            txt = f"~~{txt}~~"
        if ann.get("underline"):
            txt = f"<u>{txt}</u>"
        href = r.get("href")
        if href:
            txt = f"[{txt}]({href})"
        out += txt
    return out

# ---------------------------
# Notion rendering
# ---------------------------

class NotionExporter:
    def __init__(self, client: Client):
        self.client = client

    def get_page_title(self, page_id: str) -> str:
        page = self.client.pages.retrieve(page_id=page_id)
        props = page.get("properties", {})
        for prop in props.values():
            if prop.get("type") == "title":
                rt = prop.get("title", [])
                return rich_text_to_md(rt) or "Untitled"
        return page.get("url", "Untitled")

    def children(self, block_id: str) -> List[Dict[str,Any]]:
        blocks = []
        start_cursor = None
        while True:
            resp = self.client.blocks.children.list(block_id=block_id, start_cursor=start_cursor)
            results = resp.get("results", [])
            blocks.extend(results)
            if not resp.get("has_more"):
                break
            start_cursor = resp.get("next_cursor")
        return blocks

    def render_block(self, block: Dict[str,Any], depth: int = 0) -> str:
        t = block.get("type")
        data = block.get(t, {})
        md = ""

        if t == "paragraph":
            md = rich_text_to_md(data.get("rich_text", [])) + "\n"
        elif t == "heading_1":
            md = f"# {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "heading_2":
            md = f"## {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "heading_3":
            md = f"### {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "bulleted_list_item":
            md = "  " * depth + f"- {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "numbered_list_item":
            md = "  " * depth + f"1. {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "to_do":
            checked = "x" if data.get("checked") else " "
            md = f"- [{checked}] {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "quote":
            md = f"> {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "code":
            lang = data.get("language", "") or ""
            md = f"```{lang}\n{''.join([r.get('text',{}).get('content','') for r in data.get('rich_text',[])])}\n```\n"
        elif t == "callout":
            md = f"> **Note:** {rich_text_to_md(data.get('rich_text', []))}\n"
        elif t == "toggle":
            summary = rich_text_to_md(data.get("rich_text", []))
            md = f"<details>\n<summary>{summary}</summary>\n"
            if block.get("has_children"):
                ch = self.children(block["id"])
                for c in ch:
                    md += self.render_block(c, depth+1)
            md += "\n</details>\n"
            return md
        elif t == "divider":
            md = "\n---\n"
        elif t in ("image","file","video","pdf","bookmark","embed","equation","table","table_row"):
            md = f"\n> [{t.upper()} not exported]\n"
        else:
            md = ""

        if block.get("has_children") and t not in ("toggle",):
            ch = self.children(block["id"])
            for c in ch:
                md += self.render_block(c, depth + (1 if t in ("bulleted_list_item","numbered_list_item") else 0))

        return md

    def render_page(self, page_id: str) -> str:
        title = self.get_page_title(page_id)
        md = f"# {title}\n\n"
        blocks = self.children(page_id)
        for b in blocks:
            md += self.render_block(b)
            if not md.endswith("\n"):
                md += "\n"
        return md

# ---------------------------
# Git helpers
# ---------------------------

def run(cmd, cwd=None, check=True):
    print("$", " ".join(cmd))
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if res.stdout:
        print(res.stdout.strip())
    if res.stderr:
        print(res.stderr.strip())
    if check and res.returncode != 0:
        raise SystemExit(f"Command failed: {' '.join(cmd)}")
    return res

def ensure_git_repo(repo_dir: Path):
    if not (repo_dir / ".git").exists():
        raise SystemExit(f"ERROR: {repo_dir} non è una repo git. Inizializza e configura il remote prima.")
    return True

# ---------------------------
# Main
# ---------------------------

def main():
    cfg = load_config()

    repo_dir = Path(cfg["GIT_REPO_DIR"]).resolve()
    out_dir = repo_dir / cfg["OUTPUT_DIR"]
    out_dir.mkdir(parents=True, exist_ok=True)

    ensure_git_repo(repo_dir)

    notion = Client(auth=cfg["NOTION_TOKEN"])
    exporter = NotionExporter(notion)

    changed_files = []

    for pid in cfg["NOTION_PAGE_IDS"]:
        try:
            md = exporter.render_page(pid)
            title = exporter.get_page_title(pid)
            fname = sanitize_filename(title) + ".md"
            fpath = out_dir / fname
            before = fpath.read_text(encoding="utf-8") if fpath.exists() else None
            if before != md:
                fpath.write_text(md, encoding="utf-8")
                changed_files.append(str(fpath.relative_to(repo_dir)))
                print(f"Wrote: {fpath}")
            else:
                print(f"No changes: {fpath}")
        except Exception as e:
            print(f"ERROR exporting page {pid}: {e}")

    if not changed_files:
        print("No changes to commit.")
        return

    run(["git", "add"] + changed_files, cwd=str(repo_dir))
    run(["git", "commit", "-m", cfg["GIT_COMMIT_MESSAGE"]], cwd=str(repo_dir))
    run(["git", "push", cfg["GIT_REMOTE"], cfg["GIT_BRANCH"]], cwd=str(repo_dir))

if __name__ == "__main__":
    main()
