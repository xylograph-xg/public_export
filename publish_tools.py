"""Publish each committed first-level tool as an independent GitHub repository."""
import argparse
import html
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import tarfile
import tempfile
import time
import zipfile
from urllib.parse import quote, unquote, urlsplit

from export_public import included, public_text

OWNER = "xylograph-xg"
WEB = "https://github.com/" + OWNER
HUB = Path(__file__).resolve().parents[1]
DESKTOP = Path.home() / "Desktop/prompts/GitHub项目链接.html"


def cmd(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def github(path, *, missing_ok=False):
    for attempt in range(3):
        reply = subprocess.run(["gh", "api", path], text=True, capture_output=True)
        if not reply.returncode:
            return json.loads(reply.stdout)
        if missing_ok and "HTTP 404" in reply.stderr:
            return None
        if attempt < 2:
            time.sleep(1)
    raise RuntimeError(reply.stderr.strip())


def tree_tools(source):
    directories = cmd("git", "ls-tree", "-d", "--name-only", source, cwd=HUB).splitlines()
    for name in directories:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            raise ValueError(f"Review repository name for {name!r}")
        cmd("git", "cat-file", "-e", f"{source}:{name}/README.md", cwd=HUB)
    return directories


def relative_links(text, path, name, names):
    def target(match):
        link = urlsplit(match[1])
        if link.scheme or link.netloc or not link.path.startswith("../"):
            return match[0]
        dest = posixpath.normpath(posixpath.join("tools", posixpath.dirname(path), unquote(link.path)))
        parts = dest.split("/")
        if parts[:2] == ["tools", name] or parts[0] not in {"tools", "paper", "plot"}:
            return match[0]
        repo = parts.pop(0)
        if repo == "tools" and parts and parts[0] in names:
            repo = parts.pop(0)
        url = WEB + "/" + repo
        if parts:
            kind = "tree" if not Path(parts[-1]).suffix else "blob"
            url += f"/{kind}/main/" + quote("/".join(parts))
        return "](" + url + ("#" + link.fragment if link.fragment else "") + ")"
    return re.sub(r"\]\(([^()\s]+)\)", target, text)


def export_one(source, name, names, folder):
    payload = subprocess.check_output(["git", "archive", source, "--", name], cwd=HUB)
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        for item in archive:
            if not item.isfile():
                continue
            path = Path(item.name)
            if path.parts[0] != name or ".." in path.parts:
                raise ValueError(f"Unexpected archive entry {path}")
            if name == "public_export":
                if path.suffix not in {".md", ".py"}:
                    continue
            elif item.name == "fetchpdf/INTERFACE.generated.md" or not included("tools", item.name):
                continue
            out = folder / path.relative_to(name)
            data = archive.extractfile(item).read()
            # Current public tools contain text only. New binary formats need review.
            text = public_text("tools", item.name, data.decode("utf-8"))
            if path.suffix == ".md":
                text = relative_links(text, item.name, name, names)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            out.chmod(0o755 if item.mode & 0o111 else 0o644)
    if not (folder / "README.md").is_file():
        raise ValueError(f"Empty export: {name}")


def scan_public(base, source):
    registry = json.loads(cmd("git", "show", source + ":registry.json", cwd=HUB))
    roots = {Path(t["source_dir"]).parts[0]: Path(t["source_dir"]) for t in registry["tools"]}
    with tempfile.TemporaryDirectory() as temp:
        report = Path(temp) / "scan.json"
        result = subprocess.run(["gitleaks", "dir", str(base), "--no-banner", "--redact",
                                 "--log-level", "error", "--report-path", str(report)])
        if result.returncode == 0:
            return
        if result.returncode != 1 or not report.exists():
            raise RuntimeError("Credential scan failed")
        findings = json.loads(report.read_text())
        if not findings:
            raise RuntimeError("Missing credential scan results")
        for finding in findings:
            path = Path(finding["File"])
            tool = path.parent.name
            if (finding["RuleID"] == "generic-api-key" and tool in roots
                    and path.resolve() == (base / tool / "INTERFACE.generated.md").resolve()
                    and finding["StartLine"] == finding["EndLine"]):
                line = path.read_text().splitlines()[finding["StartLine"] - 1]
                match = re.fullmatch(r'\s*"([^"]+)": "([0-9a-f]{64})",?', line)
                if match:
                    blob = subprocess.check_output(["git", "show", f"{source}:{roots[tool] / match[1]}"], cwd=HUB)
                    if hashlib.sha256(blob).hexdigest() == match[2]:
                        continue
            raise ValueError(f"Review {path.name}:{finding['StartLine']} ({finding['RuleID']})")


def snapshot(name, folder):
    cmd("git", "init", "-q", "-b", "main", cwd=folder)
    cmd("git", "add", "-f", "-A", "--", ".", cwd=folder)
    return cmd("git", "write-tree", cwd=folder)


def push_one(name, folder, tree, source, author):
    slug = OWNER + "/" + name
    url = WEB + "/" + name + ".git"
    tag = "Tool-Source: " + OWNER + "/tools/" + name
    description = "Independent public source for " + OWNER + "/tools/" + name
    endpoint = "repos/" + slug
    repo = github(endpoint, missing_ok=True)
    if repo is None:
        result = subprocess.run(["gh", "api", "--method", "POST", "user/repos", "-f", "name=" + name,
                                 "-f", "description=" + description, "-F", "private=false", "-F", "auto_init=false"],
                                capture_output=True, text=True)
        # Check the receipt even if the connection closed during creation.
        repo = github(endpoint, missing_ok=True)
        if repo is None:
            raise RuntimeError("Repository creation failed: " + result.stderr.strip())
    if repo["clone_url"] != url or repo["visibility"] != "public" or not repo["permissions"]["push"]:
        raise ValueError(f"Unexpected GitHub destination: {slug}")
    branches = github(endpoint + "/branches?per_page=100")
    parent = next((b["commit"]["sha"] for b in branches if b["name"] == "main"), None)
    parents = []
    if parent:
        previous = github(endpoint + "/git/commits/" + parent)
        if tag not in previous["message"].splitlines() or repo["default_branch"] != "main":
            raise ValueError(f"Unmanaged branch in {slug}; inspect before publishing")
        if previous["tree"]["sha"] == tree:
            return parent, "unchanged"
        cmd("git", "fetch", "-q", "--depth=1", url, parent, cwd=folder)
        parents = ["-p", parent]
    elif branches or repo["description"] != description:
        raise ValueError(f"Unmanaged repository: {slug}")
    commit = cmd("git", "-c", "user.name=" + OWNER, "-c", "user.email=" + author,
                 "commit-tree", tree, *parents, "-m", f"Publish {name}", "-m",
                 tag + "\nSource-Commit: " + source, cwd=folder)
    for attempt in range(3):
        result = subprocess.run(["git", "-c", "http.postBuffer=12582912", "-c", "http.lowSpeedTime=40",
                                 "-c", "http.lowSpeedLimit=1", "push", url, commit + ":refs/heads/main"],
                                cwd=folder, capture_output=True, text=True)
        branches = github(endpoint + "/branches?per_page=100")
        current = next((b["commit"]["sha"] for b in branches if b["name"] == "main"), None)
        if current == commit:
            return commit, "pushed"
        if current != parent or attempt == 2:
            raise RuntimeError(f"{slug}: remote changed or push failed: " + result.stderr.strip())


def verify_public(name, commit, folder):
    url = WEB + "/" + name
    status = cmd("curl", "--disable", "--http1.1", "-fsSL", "--retry", "3", "--retry-all-errors", "--connect-timeout", "8", "--max-time", "30",
                 "-o", os.devnull, "-w", "%{http_code} %{url_effective}", url)
    if status != "200 " + url:
        raise ValueError(f"Public page check failed for {name}")
    files = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=folder)
                .decode().rstrip("\0").split("\0"))
    for attempt in range(3):
        data = subprocess.check_output(["curl", "--disable", "--http1.1", "-fsSL", "--retry", "3", "--retry-all-errors", "--connect-timeout", "8", "--max-time", "60",
                                        url + "/archive/refs/heads/main.zip"])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = {entry.filename.partition("/")[2]: entry for entry in archive.infolist() if not entry.is_dir()}
            if (archive.comment.decode() in ("", commit) and entries.keys() == files
                    and all(archive.read(entry) == (folder / path).read_bytes() for path, entry in entries.items())):
                return
        if attempt < 2:
            time.sleep(2)
    raise ValueError(f"Downloaded ZIP differs from {name} at {commit}")


def update_links(names):
    old = DESKTOP.read_bytes()
    document = old.decode("utf-8")
    # Keep the existing local page presentation. Replace only its URL list.
    before, sep, remaining = document.partition("<pre>")
    _, end, after = remaining.partition("</pre>")
    if not sep or not end:
        raise ValueError("Missing preformatted link list")
    home = WEB + "/project"
    tree = github("repos/" + OWNER + "/project/git/trees/main")
    projects = sorted((r["path"] for r in tree["tree"] if r["type"] == "tree"), key=lambda n: (n == "tools", n))
    if "tools" not in projects:
        raise ValueError("Missing tools entry in project")
    def link(url, depth=0):
        safe = html.escape(url, quote=True)
        return "\t" * depth + f'<a href="{safe}">{safe}</a>'
    rows = [link(home)] + [link(home + "/tree/main/" + quote(p), 1) for p in projects]
    rows += [link(WEB + "/" + n, 2) for n in names]
    rows += [""] * 3
    for n in ["project", *(p for p in projects if p != "tools"), *names]:
        rows.append(link(WEB + "/" + n + "/archive/refs/heads/main.zip", 2 if n in names else 0))
    new = (before + sep + "\n".join(rows) + "\n" + end + after).encode()
    if new == old:
        return
    with tempfile.NamedTemporaryFile(dir=DESKTOP.parent, delete=False) as stream:
        stage = Path(stream.name)
        stream.write(new)
    try:
        stage.chmod(DESKTOP.stat().st_mode & 0o777)
        if old != DESKTOP.read_bytes():
            raise RuntimeError("Desktop file changed during publication")
        os.replace(stage, DESKTOP)
    finally:
        stage.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--push", action="store_true", help="publish; default prints candidate tree hashes")
    parser.add_argument("--tool", help="publish only this tool; a full run also refreshes desktop links")
    args = parser.parse_args()
    source = cmd("git", "rev-parse", "HEAD", cwd=HUB)
    names = tree_tools(source)
    if args.tool and args.tool not in names:
        parser.error("Unknown tool")
    selected = [args.tool] if args.tool else names
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        for name in selected:
            export_one(source, name, names, base / name)
        scan_public(base, source)
        author = None
        if args.push:
            user = github("user")
            if user["login"] != OWNER:
                raise ValueError("Wrong GitHub account")
            author = f"{user['id']}+{OWNER}@users.noreply.github.com"
        failed = []
        for name in selected:
            tree = snapshot(name, base / name)
            try:
                result = push_one(name, base / name, tree, source, author) if args.push else (tree, "preview")
                if args.push:
                    verify_public(name, result[0], base / name)
                print(name, *result, flush=True)
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
                failed.append(name)
                print(f"{name}: {error}", flush=True)
        if failed:
            raise SystemExit("Verify and rerun publication for: " + ", ".join(failed))
        if args.push and not args.tool:
            update_links(names)


if __name__ == "__main__":
    main()
