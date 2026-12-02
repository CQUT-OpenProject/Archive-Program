import base64
from collections import defaultdict
from functools import lru_cache
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import unicodedata
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from markdown_it import MarkdownIt

COURSE_ROOT = "课程目录"
CATEGORIES = {
    "01-历年真题",
    "02-课件与教材",
    "03-笔记与复习资料",
    "04-实验与作业",
}
MATERIAL_EXTENSIONS = {
    ".7z", ".csv", ".doc", ".docx", ".gif", ".jpeg", ".jpg", ".odt", ".pdf",
    ".png", ".ppt", ".pptx", ".rar", ".svg", ".txt", ".webp", ".xls", ".xlsx", ".zip",
}
LARGE_FILE_BYTES = 25 * 1024 * 1024
EXAM_NAME = re.compile(r"(?:\d{2}|\d{4})[-–](?:\d{2}|\d{4})_[12]_[^_]+_.+\.pdf", re.I)
MARKDOWN = MarkdownIt("commonmark")


def github_json(endpoint):
    api = os.environ["GITHUB_API_URL"]
    repo = os.environ["GITHUB_REPOSITORY"]
    request = Request(
        f"{api}/repos/{repo}/{endpoint}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        },
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def git_tree(ref):
    if ref == "0" * 40:
        return {}
    result = github_json(f"git/trees/{ref}?recursive=1")
    if result["truncated"]:
        raise RuntimeError(f"GitHub returned an incomplete tree for {ref}")
    return {entry["path"]: entry for entry in result["tree"]}


def is_file(entry):
    return entry["type"] == "blob" and entry["mode"] != "120000"


def grouped_paths(paths, key):
    groups = defaultdict(set)
    for path in paths:
        groups[key(path)].add(path)
    return groups


def normalized_path(path):
    return unicodedata.normalize("NFC", path.casefold())


@lru_cache(maxsize=None)
def markdown_links(sha):
    blob = github_json(f"git/blobs/{sha}")
    content = base64.b64decode(blob["content"]).decode("utf-8-sig")
    links = []
    for token in MARKDOWN.parse(content):
        for child in token.children or ():
            if child.type == "link_open":
                href = child.attrGet("href")
            elif child.type == "image":
                href = child.attrGet("src")
            else:
                continue
            if href:
                links.append(href)
    return tuple(links)


def local_link_target(source, href):
    try:
        url = urlsplit(href)
    except ValueError:
        return None
    if url.scheme or url.netloc or not url.path:
        return None
    path = unquote(url.path)
    if path.startswith("/"):
        return posixpath.normpath(path.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(source), path))


def broken_links(tree):
    links = set()
    for path, entry in tree.items():
        if not path.lower().endswith(".md") or not is_file(entry):
            continue
        for href in markdown_links(entry["sha"]):
            target = local_link_target(path, href)
            if target is not None and target != "." and target not in tree:
                links.add((path, href))
    return links


def check_content(base, head):
    errors = []
    warnings = []
    changed = {
        path for path, entry in head.items()
        if is_file(entry) and any(
            base.get(path, {}).get(field) != entry[field] for field in ("sha", "mode")
        )
    }

    old_names = grouped_paths(base, normalized_path)
    for key, paths in grouped_paths(head, normalized_path).items():
        if len(paths) > 1 and paths - old_names.get(key, set()):
            errors.append(f"路径在大小写或 Unicode 规范化后冲突 {sorted(paths)!r}")

    materials = {
        path: entry for path, entry in head.items()
        if path.startswith(f"{COURSE_ROOT}/") and is_file(entry)
    }
    for path in sorted(changed & materials.keys()):
        parts = path.split("/")
        entry = materials[path]
        suffix = PurePosixPath(path).suffix.lower()
        if len(parts) < 4 or parts[2] not in CATEGORIES:
            errors.append(f"资料应放在 {COURSE_ROOT}/课程名称/资料分类/ 下 {path!r}")
        if entry["size"] == 0 and suffix in MATERIAL_EXTENSIONS:
            errors.append(f"资料文件为空 {path!r}")
        if any(char in path for char in "[]\\*?"):
            warnings.append(f"路径含有贡献规范不推荐的字符 {path!r}")
        if len(parts) >= 4 and parts[2] == "01-历年真题" and suffix == ".pdf":
            if not EXAM_NAME.fullmatch(parts[-1]):
                warnings.append(f"真题文件名建议使用 学年_学期_卷型_课程名.pdf {path!r}")
        if entry["size"] > LARGE_FILE_BYTES:
            size = entry["size"] / (1024 * 1024)
            warnings.append(f"资料超过 25 MiB（{size:.1f} MiB） {path!r}")

    nonempty = (path for path, entry in materials.items() if entry["size"] > 0)
    duplicates = grouped_paths(nonempty, lambda path: materials[path]["sha"])
    for paths in duplicates.values():
        if len(paths) > 1 and paths & changed:
            warnings.append(f"资料内容相同，请核对是否重复 {sorted(paths)!r}")

    for path, href in sorted(broken_links(head) - broken_links(base)):
        errors.append(f"Markdown 引用的仓库文件或目录不存在 {path!r} → {href!r}")
    return errors, warnings


def main():
    head_ref = os.environ["GITHUB_SHA"]
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name == "pull_request":
        # The first parent is the exact base used for GitHub's test merge commit.
        base_ref = github_json(f"git/commits/{head_ref}")["parents"][0]["sha"]
    elif event_name == "push":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        base_ref = event["before"]
    else:
        raise RuntimeError(f"Unsupported event: {event_name}")

    errors, warnings = check_content(git_tree(base_ref), git_tree(head_ref))
    for message in warnings:
        print(f"WARNING: {message}")
    for message in errors:
        print(f"ERROR: {message}")
    print(f"资料校验完成，{len(errors)} 项错误，{len(warnings)} 项提示。")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
