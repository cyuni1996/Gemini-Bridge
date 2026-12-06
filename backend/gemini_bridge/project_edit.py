import asyncio
import bisect
import difflib
import hashlib
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .platform_files import open_read, set_file_mode, pin_parents
from .files import commit_temp_file, prepare_write_target


MAX_FILE = 8 * 1024 * 1024
RESPONSE_LIMIT = 48_000
_writers = threading.Lock()


def read_text(path):
    fd = open_read(path)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Only regular UTF-8 text files are supported.")
        raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE or b"\x00" in raw:
        raise ValueError("Use read_file for binary files or files above 8 MiB.")
    return hashlib.sha256(raw).hexdigest(), raw.decode("utf-8")


class Edit(BaseModel, extra="forbid"):
    old_text: Annotated[str, Field(min_length=1, max_length=96_000)]
    new_text: Annotated[str, Field(max_length=96_000)]
    start_line: Annotated[int | None, Field(ge=1)] = None


class FilePage(BaseModel, extra="forbid"):
    path: str
    start_line: Annotated[int, Field(ge=1)] = 1
    max_lines: Annotated[int, Field(ge=1, le=1000)] = 100


def lines_at(path, start, count):
    sha, content = read_text(path)
    # Source-file line numbers use LF/CRLF, not Unicode paragraph separators.
    lines = re.findall(r"[^\n]*\n|[^\n]+$", content)
    if start > len(lines) + 1:
        raise ValueError(f"File has {len(lines)} lines; first line is 1.")
    page = []
    size = 0
    for line in lines[start-1:start-1+count]:
        if size + len(line) > RESPONSE_LIMIT:
            if not page:
                raise ValueError("Line exceeds response limit; use read_file with byte offsets.")
            break
        page.append(line)
        size += len(line)
    following = start + len(page)
    return {"path": str(path), "sha256": sha, "start_line": start, "total_lines": len(lines),
            "text": "".join(page), "next_line": following if following <= len(lines) else None}


def make_edit(original, edits):
    offsets = [0] + [m.end() for m in re.finditer("\n", original)]
    spans = []
    for i, edit in enumerate(edits, 1):
        needle = edit.old_text.replace("\r\n", "\n")
        pattern = re.compile(r"\r?\n".join(re.escape(s) for s in needle.split("\n")))
        beg, end = 0, len(original)
        if edit.start_line is not None:
            if edit.start_line > len(offsets):
                raise ValueError(f"Edit {i}: start_line outside document.")
            beg = offsets[edit.start_line - 1]
            end = offsets[edit.start_line] if edit.start_line < len(offsets) else len(original)
        match = pattern.search(original, beg)
        if not match or (edit.start_line is not None and match.start() >= end):
            hint = _mismatch_hint(original, needle)
            raise ValueError(f"Edit {i}: old_text does not match; read_lines again.{hint}")
        second = pattern.search(original, match.start() + 1)
        if second and (edit.start_line is None or second.start() < end):
            raise ValueError(f"Edit {i}: old_text is ambiguous; include context or a start_line.")
        # Preserve the local newline convention even when the client supplied LF.
        line_idx = bisect.bisect_right(offsets, match.start()) - 1
        nearby = original[offsets[line_idx]:offsets[line_idx+1]] if line_idx+1 < len(offsets) else original
        sample = match.group() if "\n" in match.group() else nearby
        first_nl = sample.find("\n")
        sep = "\r\n" if first_nl > 0 and sample[first_nl-1] == "\r" else "\n"
        spans.append((match.start(), match.end(), edit.new_text.replace("\r\n", "\n").replace("\n", sep)))
    parts, last = [], 0
    for a, b, value in sorted(spans):
        if a < last:
            raise ValueError("Overlapping edits; nothing was written.")
        parts.extend([original[last:a], value])
        last = b
    return "".join([*parts, original[last:]])


def _mismatch_hint(original: str, needle: str) -> str:
    first_line = next((ln.strip() for ln in needle.splitlines() if ln.strip()), "")
    if not first_line:
        return ""
    doc_lines = original.splitlines()
    for idx, ln in enumerate(doc_lines, 1):
        if first_line in ln:
            return f" Closest anchor at line {idx}: {ln.strip()[:120]!r}."
    stripped = [ln.strip() for ln in doc_lines]
    close = difflib.get_close_matches(first_line, stripped, n=1, cutoff=0.6)
    if close:
        idx = stripped.index(close[0]) + 1
        return f" Similar line {idx}: {doc_lines[idx - 1].strip()[:120]!r}."
    return ""


def unified(before, after, name):
    pieces = []
    for line in difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile=f"a/{name}", tofile=f"b/{name}"):
        pieces.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(pieces)


def patch_at(path, name, expected, edits, dry_run):
    with _writers, pin_parents(path):
        sha, before = read_text(path)
        if sha != expected:
            raise ValueError(f"Stale sha256. Current sha256={sha}; re-read before editing.")
        after = make_edit(before, edits)
        data = after.encode()
        if len(data) > MAX_FILE:
            raise ValueError("Result would exceed the 8 MiB project text limit.")
        diff = unified(before, after, name)
        changed = before != after
        if changed and not dry_run:
            _, mode = prepare_write_target(path, overwrite=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bridge-edit-")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    set_file_mode(f.fileno(), mode)
                if read_text(path)[0] != sha:
                    raise ValueError("File changed while staging this edit; nothing was written.")
                commit_temp_file(tmp, path, exists=True, overwrite=True)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return {"path": str(path), "before_sha256": sha, "after_sha256": hashlib.sha256(data).hexdigest(),
            "changed": changed, "written": changed and not dry_run,
            "diff": diff[:RESPONSE_LIMIT], "diff_truncated": len(diff) > RESPONSE_LIMIT}


def _read_batch(projects, files, project, worktree):
    _, _, checkout = projects.select(project, worktree)
    results = []
    for item in files:
        try:
            page = lines_at(projects.path(checkout, item.path), item.start_line, item.max_lines)
            results.append({"requested_path": item.path, "ok": True, **page})
        except (OSError, ValueError, UnicodeError) as exc:
            results.append({"requested_path": item.path, "ok": False, "error": str(exc)})
    return {"checkout": str(checkout), "results": results}


def add_edit_tools(mcp, projects):
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    def read_lines(path: str, start_line: Annotated[int, Field(ge=1)] = 1,
                   max_lines: Annotated[int, Field(ge=1, le=1000)] = 100,
                   project: str | None = None, worktree: str | None = None) -> dict:
        """Read numbered lines (1-based) of a local UTF-8 source/project file (按行号读取本机项目代码/文本文件). Returns exact text, next_line and whole-file sha256 for apply_patch."""
        _, _, checkout = projects.select(project, worktree)
        return lines_at(projects.path(checkout, path), start_line, max_lines)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def read_project_files(
        files: Annotated[list[FilePage], Field(min_length=1, max_length=12)],
        project: str | None = None, worktree: str | None = None,
    ) -> dict:
        """Batch-read up to 12 local project UTF-8 file ranges in one call (批量读取本机项目多个代码/文本文件). Each result includes its full-file sha256 for apply_patch, numbered range and next_line. Paths stay in the selected checkout; a failed file is reported separately without losing other results."""
        return await asyncio.to_thread(_read_batch, projects, files, project, worktree)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    def apply_patch(path: str, expected_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
                    edits: Annotated[list[Edit], Field(min_length=1, max_length=24)],
                    dry_run: bool = False, project: str | None = None, worktree: str | None = None) -> dict:
        """Edit an existing local project file by replacing exact old_text with new_text (精准修改本机代码/项目文件，优先使用，会弹出本机 Diff 审批); all edits refer to the original. Rejects stale hashes, ambiguous or overlapping matches. Optional start_line disambiguates; dry_run previews the unified diff."""
        _, _, checkout = projects.select(project, worktree)
        dest = projects.path(checkout, path)
        return patch_at(dest, str(dest.relative_to(checkout)), expected_sha256, edits, dry_run)
