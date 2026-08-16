#!/usr/bin/env python3
"""Fetch a Google Code Wiki (codewiki.google) for any public GitHub repo and save it locally.

codewiki.google is an Angular app; the wiki content is served by a single
unauthenticated batchexecute RPC (rpcid VSX6ub). This script calls that RPC
directly — no cookies, tokens, or browser needed — and saves:

  <outdir>/<owner>__<repo>/wiki.md        combined wiki as one markdown doc,
                                          repo-file links rewritten to github.com
  <outdir>/<owner>__<repo>/pages/NN-*.md  one file per wiki section
  <outdir>/<owner>__<repo>/diagrams/*.dot Graphviz sources for the diagrams
  <outdir>/<owner>__<repo>/raw.json       full parsed RPC payload
  <outdir>/<owner>__<repo>/meta.json      repo, commit sha, fetch time

Usage:
  codewiki_fetch.py owner/repo [more repos ...] [--out DIR]
  codewiki_fetch.py https://github.com/owner/repo
  codewiki_fetch.py https://codewiki.google/github.com/owner/repo
"""

import argparse
import datetime
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RPC_URL = "https://codewiki.google/_/BoqAngularSdlcAgentsUi/data/batchexecute?rpcids=VSX6ub"
RETRIES = 3


def parse_repo(arg: str) -> str:
    """Normalize any accepted input form to 'owner/repo'."""
    arg = arg.strip().rstrip("/")
    m = re.search(r"github\.com/([^/]+)/([^/#?]+)", arg)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    if re.fullmatch(r"[\w.-]+/[\w.-]+", arg):
        return arg
    raise ValueError(f"cannot parse repo from {arg!r}")


def call_rpc(repo: str) -> list:
    """POST the batchexecute RPC and return the parsed inner payload."""
    inner_req = json.dumps([f"https://github.com/{repo}"])
    f_req = json.dumps([[["VSX6ub", inner_req, None, "generic"]]])
    body = urllib.parse.urlencode({"f.req": f_req}).encode()
    req = urllib.request.Request(
        RPC_URL,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "User-Agent": "codewiki-fetch/1.0",
        },
    )
    last_err = None
    for attempt in range(RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read().decode("utf-8")
            break
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            time.sleep(2**attempt)
    else:
        raise RuntimeError(f"RPC failed after {RETRIES} attempts: {last_err}")

    # Response starts with the anti-JSON-hijacking prefix )]}' then blank line.
    payload = raw.split("\n", 2)[2] if raw.startswith(")]}'") else raw
    outer = json.loads(payload)
    frame = outer[0]
    if frame[0] != "wrb.fr" or frame[1] != "VSX6ub":
        raise RuntimeError(f"unexpected RPC frame: {frame[:3]}")
    if frame[2] is None:
        # Error code lives at frame[5], e.g. [13]. No wiki exists (yet) or bad repo.
        code = frame[5] if len(frame) > 5 else None
        raise RuntimeError(
            f"no wiki returned for {repo} (rpc error {code}). "
            "The repo may not exist, or its wiki hasn't been generated — "
            f"visit https://codewiki.google/github.com/{repo} once to trigger generation."
        )
    inner = json.loads(frame[2])
    if not inner or inner[0] is None or len(inner) < 3:
        raise RuntimeError(
            f"codewiki has no wiki for {repo}. The repo may not exist or its wiki "
            f"hasn't been generated yet — open https://codewiki.google/github.com/{repo} "
            "in a browser once to trigger generation, then retry."
        )
    return inner


def rewrite_links(md: str, sha: str) -> str:
    """Rewrite codewiki-internal repo-file links (%2Fowner%2Frepo%2Fpath#Lnn) to github.com blob URLs."""

    def fix(match: re.Match) -> str:
        path = urllib.parse.unquote(match.group(1)).lstrip("/")
        frag = match.group(2) or ""
        parts = path.split("/", 2)
        if len(parts) < 3:  # link to the repo root itself
            return f"(https://github.com/{path})"
        owner, repo, filepath = parts
        return f"(https://github.com/{owner}/{repo}/blob/{sha}/{filepath}{frag})"

    return re.sub(r"\((%2F[^)#\s]+)(#L\d+)?\)", fix, md)


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "untitled"


def save_wiki(inner: list, outdir: Path) -> dict:
    data = inner[0]
    repo_name, sha = data[0][0], data[0][1]
    pages = data[1]
    combined_md = inner[2]

    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "raw.json").write_text(json.dumps(inner, indent=1))
    (outdir / "wiki.md").write_text(rewrite_links(combined_md, sha))

    pages_dir = outdir / "pages"
    diagrams_dir = outdir / "diagrams"
    pages_dir.mkdir(exist_ok=True)
    n_diagrams = 0
    for i, p in enumerate(pages, 1):
        title, level, desc = p[0], p[1], p[2]
        linked_md = p[5] or p[4] or ""
        slug = slugify(title)
        header = f"{'#' * max(level, 1)} {title}\n\n"
        if desc:
            header += f"> {desc}\n\n"
        (pages_dir / f"{i:02d}-{slug}.md").write_text(header + rewrite_links(linked_md, sha))
        for j, diag in enumerate(p[7] or [], 1):
            dot = diag[2][0] if diag and len(diag) > 2 and diag[2] else None
            if dot:
                diagrams_dir.mkdir(exist_ok=True)
                (diagrams_dir / f"{i:02d}-{slug}-{j}.dot").write_text(dot)
                n_diagrams += 1

    meta = {
        "repo": repo_name,
        "commit": sha,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "source": f"https://codewiki.google/github.com/{repo_name}",
        "pages": len(pages),
        "diagrams": n_diagrams,
    }
    (outdir / "meta.json").write_text(json.dumps(meta, indent=2))
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repos", nargs="+", help="owner/repo, github.com URL, or codewiki.google URL")
    ap.add_argument("--out", default="codewiki", help="output directory (default: ./codewiki)")
    args = ap.parse_args()

    failures = 0
    for arg in args.repos:
        try:
            repo = parse_repo(arg)
            inner = call_rpc(repo)
            outdir = Path(args.out) / repo.replace("/", "__")
            meta = save_wiki(inner, outdir)
            print(f"ok  {repo}: {meta['pages']} pages, {meta['diagrams']} diagrams @ {meta['commit'][:12]} -> {outdir}/")
        except Exception as e:
            failures += 1
            print(f"ERR {arg}: {e}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
