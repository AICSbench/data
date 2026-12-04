"""Build metadata, verify and describe a per-PR data preview.

The unprivileged ``pull_request`` job in ``validate.yml`` builds the site and
writes ``preview.json``. The trusted ``workflow_run`` job in ``preview.yml``
verifies that file and the static site before publishing it and updating one
PR comment.

Only the standard library is used so the script runs before the benchmark is
installed. The pure functions are covered by ``tests/test_preview.py``.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

MARKER = "<!-- aicsbench-data-preview -->"
PREVIEW_SCHEMA = 1
NOINDEX_META = '<meta name="robots" content="noindex">'
SAFE_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SHA = re.compile(r"[0-9a-fA-F]{7,40}\Z")
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}\Z")

DOCS_URL = "https://github.com/aicsbench/data/blob/main/docs/previews.md"


class PreviewError(Exception):
    """The preview data is invalid or cannot be rendered."""


@dataclass(frozen=True)
class AffectedRun:
    """One run a PR adds or moves between Community and Verified."""

    run_id: str
    reasons: tuple[str, ...]
    previous_verified: bool
    verified: bool


# --- Small formatting helpers -------------------------------------------------


def code_span(value: object, limit: int = 80) -> str:
    """A Markdown code span that cannot break a table or mention a user."""
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    if not text:
        return "—"
    # A pipe ends a table cell even inside a code span, so escape it first.
    text = text.replace("|", "\\|")
    fence = "`"
    while fence in text:
        fence += "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def md_text(value: object, limit: int = 300) -> str:
    """Plain Markdown text with HTML escaped and pipes kept inside a table cell."""
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return html.escape(text, quote=False).replace("|", "\\|")


def short_sha(sha: object) -> str:
    text = str(sha) if sha else ""
    return text[:7] if SHA.fullmatch(text) else "unknown"


def commit_url(repo: str | None, sha: object) -> str | None:
    text = str(sha) if sha else ""
    if not repo or not REPO.fullmatch(repo) or not SHA.fullmatch(text):
        return None
    return f"https://github.com/{repo}/commit/{text}"


def commit_link(repo: str | None, sha: object) -> str:
    label = code_span(short_sha(sha))
    url = commit_url(repo, sha)
    return f"[{label}]({url})" if url else label


def safe_path(value: object) -> bool:
    """True for a root-relative export path that is safe to put in a link."""
    if not isinstance(value, str) or not value.startswith("/"):
        return False
    if "\\" in value or "//" in value or ".." in value.split("/"):
        return False
    return bool(SAFE_PATH.fullmatch(value))


def preview_url(project: str, pr: int) -> str:
    """The stable Cloudflare Pages branch alias for one Data PR."""
    if not PROJECT.fullmatch(project):
        raise PreviewError(f"invalid Cloudflare Pages project name {project!r}")
    if not isinstance(pr, int) or pr <= 0:
        raise PreviewError(f"invalid PR number {pr!r}")
    return f"https://pr-{pr}.{project}.pages.dev/"


# --- Git input ----------------------------------------------------------------


def parse_verified(text: str) -> list[str]:
    """Run IDs from verified-runs.txt, matching the export's parser."""
    runs: list[str] = []
    for line in text.splitlines():
        run_id = line.split("#", 1)[0].strip()
        if run_id and run_id not in runs:
            runs.append(run_id)
    return runs


def parse_raw_added(data: bytes) -> list[str]:
    """Paths from ``git diff --raw -z --diff-filter=A`` output."""
    fields = data.split(b"\0")
    paths: list[str] = []
    for meta, name in zip(fields[0::2], fields[1::2]):
        if not name or not meta.startswith(b":") or not meta.rstrip().endswith(b"A"):
            continue
        paths.append(name.decode("utf-8", "surrogateescape"))
    return paths


def parse_added_bundles(paths: Iterable[str]) -> list[tuple[str, str]]:
    """``submissions/<task>/<run>/file`` paths to unique ``(task, run)`` pairs."""
    bundles: list[tuple[str, str]] = []
    for path in paths:
        parts = path.split("/")
        if len(parts) < 4 or parts[0] != "submissions" or not parts[1] or not parts[2]:
            continue
        bundle = (parts[1], parts[2])
        if bundle not in bundles:
            bundles.append(bundle)
    return bundles


def _git(cwd: Path, *args: str) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, check=False
    )
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise PreviewError(f"git {' '.join(args)} failed: {message}")
    return done.stdout


def _file_at(cwd: Path, rev: str, path: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), "show", f"{rev}:{path}"],
        capture_output=True,
        check=False,
    )
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""


# --- Affected runs ------------------------------------------------------------


def affected_runs(
    new_bundles: Sequence[tuple[str, str]],
    verified_before: Iterable[str],
    verified_after: Iterable[str],
) -> list[AffectedRun]:
    """Runs the PR adds, plus existing runs whose verified tier changes."""
    before, after = set(verified_before), set(verified_after)
    new_ids = {run_id for _, run_id in new_bundles}
    run_ids = sorted(new_ids | (before ^ after))
    affected: list[AffectedRun] = []
    for run_id in run_ids:
        reasons: list[str] = []
        if run_id in new_ids:
            reasons.append("new bundle")
            if run_id in before and run_id not in after:
                reasons.append("tier change")
        elif (run_id in before) != (run_id in after):
            reasons.append("tier change")
        affected.append(
            AffectedRun(
                run_id=run_id,
                reasons=tuple(reasons),
                previous_verified=run_id in before,
                verified=run_id in after,
            )
        )
    return affected


def _unique(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value)
        if text and text not in result:
            result.append(text)
    return result


def summarize_run(
    run: AffectedRun,
    page: Mapping[str, Any],
    trials: Sequence[Mapping[str, Any]],
    task_paths: Mapping[str, str],
) -> dict[str, Any]:
    """The short per-run summary shown in the PR comment."""
    params = page.get("params") or {}
    rows = [row for row in trials if row.get("run_id") == run.run_id]
    task = params.get("task") or (rows[0].get("task") if rows else None)
    task_version = params.get("task_version") or (
        rows[0].get("task_version") if rows else None
    )
    models = _unique(row.get("model") for row in rows)
    harnesses = _unique(row.get("harness") or row.get("agent") for row in rows)
    stacks = _unique(row.get("stack") for row in rows)
    statuses = [row.get("status") for row in rows]
    statuses_known = bool(rows) and all(isinstance(status, str) for status in statuses)
    return {
        "run_id": run.run_id,
        "path": page.get("path"),
        "task": task,
        "task_version": task_version,
        "task_path": task_paths.get(task) if isinstance(task, str) else None,
        "models": models,
        "harnesses": harnesses,
        "stacks": len(stacks) if stacks else None,
        "passed": (
            sum(status == "passed" for status in statuses) if statuses_known else None
        ),
        "total": len(rows) if rows else None,
        "timeouts": (
            sum(status == "timed_out" for status in statuses)
            if statuses_known
            else None
        ),
        "verified": (
            any(row.get("verified") is True for row in rows)
            if rows and all(isinstance(row.get("verified"), bool) for row in rows)
            else None
        ),
        "previous_verified": run.previous_verified,
        "reasons": list(run.reasons),
    }


def build_metadata(
    repo: Path,
    export: Path,
    *,
    pr: int,
    repository: str,
    head_sha: str,
    base_sha: str,
    merge_sha: str,
    head_repo: str,
    head_ref: str,
    run_id: int,
    run_attempt: int,
    run_url: str,
    aicsbench_ref: str,
    web_ref: str,
    preview_url_value: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the prospective merge and export, and describe what the PR changes."""
    diff = _git(
        repo,
        "diff",
        "--raw",
        "-z",
        "--no-renames",
        "--diff-filter=A",
        base_sha,
        merge_sha,
        "--",
        "submissions/",
    )
    new_bundles = parse_added_bundles(parse_raw_added(diff))
    verified_before = parse_verified(_file_at(repo, base_sha, "verified-runs.txt"))
    verified_after = parse_verified(_file_at(repo, merge_sha, "verified-runs.txt"))
    affected = affected_runs(new_bundles, verified_before, verified_after)

    pages_doc = load_json(export / "pages.json")
    trials_doc = load_json(export / "data" / "trials.json")
    if not isinstance(pages_doc, dict) or not isinstance(pages_doc.get("pages"), list):
        raise PreviewError(f"{export / 'pages.json'}: expected a pages list")
    if not isinstance(trials_doc, list):
        raise PreviewError(f"{export / 'data/trials.json'}: expected a list")
    pages = [page for page in pages_doc["pages"] if isinstance(page, dict)]
    run_pages = {
        page["params"]["run_id"]: page
        for page in pages
        if page.get("kind") == "run"
        and isinstance(page.get("params"), dict)
        and isinstance(page["params"].get("run_id"), str)
    }
    task_paths = {
        page["params"]["task"]: page["path"]
        for page in pages
        if page.get("kind") == "task"
        and isinstance(page.get("params"), dict)
        and isinstance(page["params"].get("task"), str)
        and isinstance(page.get("path"), str)
    }
    compare_path = next(
        (page.get("path") for page in pages if page.get("kind") == "compare"), None
    )
    trials = [row for row in trials_doc if isinstance(row, dict)]

    summaries: list[dict[str, Any]] = []
    for run in affected:
        page = run_pages.get(run.run_id)
        if page is None:
            raise PreviewError(
                f"run {run.run_id} has no page in pages.json; "
                "the bundle is invalid or was skipped by the export"
            )
        summaries.append(summarize_run(run, page, trials, task_paths))

    tier_changes = [
        run
        for run in affected
        if "tier change" in run.reasons and "new bundle" not in run.reasons
    ]
    return {
        "schema_version": PREVIEW_SCHEMA,
        "repository": repository,
        "pr_number": pr,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "merge_sha": merge_sha,
        "head_repo": head_repo,
        "head_ref": head_ref,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "run_url": run_url,
        "aicsbench_ref": aicsbench_ref,
        "web_ref": web_ref,
        "preview_url": preview_url_value,
        "built_at": (now or datetime.now(UTC))
        .isoformat()
        .replace("+00:00", "Z"),
        "new_bundles": len({new_run_id for _, new_run_id in new_bundles}),
        "tier_changes": len(tier_changes),
        "affected_runs": summaries,
        "compare_path": compare_path,
    }


# --- Trusted-workflow checks --------------------------------------------------


def select_pull_request(
    pulls: Sequence[Mapping[str, Any]],
    *,
    repository: str,
    head_sha: str,
    head_repo: str | None,
    base_ref: str = "main",
) -> Mapping[str, Any] | None:
    """The open PR whose current head is exactly ``head_sha``, or None."""
    candidates = []
    for pr in pulls:
        base = pr.get("base") or {}
        head = pr.get("head") or {}
        if (
            pr.get("state") == "open"
            and base.get("ref") == base_ref
            and (base.get("repo") or {}).get("full_name") == repository
            and head.get("sha") == head_sha
            and (
                head_repo is None
                or (head.get("repo") or {}).get("full_name") == head_repo
            )
        ):
            candidates.append(pr)
    if not candidates:
        return None
    return min(candidates, key=lambda pr: int(pr.get("number", 0)))


def _check_site_files(site: Path) -> int:
    root = site.resolve()
    html_count = 0
    for path in site.rglob("*"):
        if path.is_symlink():
            raise PreviewError(f"{path}: symlinks are not allowed in a preview")
        if not path.resolve().is_relative_to(root):
            raise PreviewError(f"{path}: escapes the preview directory")
        if path.is_file() and path.suffix.lower() in (".html", ".htm"):
            html_count += 1
            text = path.read_text(encoding="utf-8", errors="replace")
            if not _has_noindex_meta(text):
                raise PreviewError(f"{path}: missing {NOINDEX_META}")
    if html_count == 0:
        raise PreviewError(f"{site}: no HTML pages")
    return html_count


def _has_noindex_meta(text: str) -> bool:
    class RobotsMetaParser(HTMLParser):
        found = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() != "meta":
                return
            values = {key.lower(): (value or "") for key, value in attrs}
            if values.get("name", "").lower() == "robots" and "noindex" in {
                token.strip().lower()
                for token in values.get("content", "").split(",")
            }:
                self.found = True

    parser = RobotsMetaParser()
    parser.feed(text)
    return parser.found


def verify_artifact(
    metadata: Mapping[str, Any],
    site: Path,
    *,
    repository: str,
    pr: int,
    head_sha: str,
    run_id: int,
    current_base_sha: str | None = None,
) -> bool:
    """Validate a downloaded preview. Returns True when the base branch moved."""
    if metadata.get("schema_version") != PREVIEW_SCHEMA:
        raise PreviewError(
            f"preview.json: unsupported schema_version {metadata.get('schema_version')!r}"
        )
    for key, expected in (
        ("repository", repository),
        ("pr_number", pr),
        ("head_sha", head_sha),
        ("run_id", run_id),
    ):
        if metadata.get(key) != expected:
            raise PreviewError(
                f"preview.json: {key} is {metadata.get(key)!r}, expected {expected!r}"
            )
    if not (site / "index.html").is_file():
        raise PreviewError(f"{site}: index.html is missing")
    robots = site / "robots.txt"
    robots_rules = (
        robots.read_text(encoding="utf-8", errors="replace").splitlines()
        if robots.is_file()
        else []
    )
    if not any(re.fullmatch(r"\s*Disallow:\s*/\s*(?:#.*)?", line, re.IGNORECASE)
               for line in robots_rules):
        raise PreviewError(f"{robots}: does not disallow crawlers")
    headers = site / "_headers"
    header_lines = (
        headers.read_text(encoding="utf-8", errors="replace").splitlines()
        if headers.is_file()
        else []
    )
    if not any(re.fullmatch(r"\s*X-Robots-Tag:\s*noindex(?:\s*,\s*nofollow)?\s*", line, re.IGNORECASE)
               for line in header_lines):
        raise PreviewError(f"{headers}: does not send X-Robots-Tag: noindex")
    _check_site_files(site)

    runs = metadata.get("affected_runs")
    if not isinstance(runs, list):
        raise PreviewError("preview.json: affected_runs is not a list")
    for run in runs:
        if not isinstance(run, dict):
            raise PreviewError(f"preview.json: malformed affected run {run!r}")
        for key in ("path", "task_path"):
            value = run.get(key)
            if value is None:
                continue
            if not safe_path(value):
                raise PreviewError(f"preview.json: unsafe {key} {value!r}")
            page = site / value.lstrip("/") / "index.html"
            if not page.is_file():
                raise PreviewError(f"{page}: linked page is missing")
    compare_path = metadata.get("compare_path")
    if compare_path is not None:
        if not safe_path(compare_path):
            raise PreviewError(f"preview.json: unsafe compare path {compare_path!r}")
        page = site / compare_path.lstrip("/") / "index.html"
        if not page.is_file():
            raise PreviewError(f"{page}: linked page is missing")
    return bool(current_base_sha and metadata.get("base_sha") != current_base_sha)


# --- Preview site -------------------------------------------------------------


def _banner(repository: str, pr: int) -> str:
    repo = html.escape(repository, quote=True)
    pr_url = f"https://github.com/{repo}/pull/{pr}"
    return (
        "<style>body{padding-bottom:64px!important}</style>\n"
        '<div data-aicsbench-preview="true" style="position:fixed;inset:auto 0 0 0;'
        "z-index:2147483647;background:#111827;color:#f9fafb;padding:8px 14px;"
        "font:13px/1.45 system-ui,sans-serif;text-align:center;"
        'box-shadow:0 -2px 8px rgba(0,0,0,.25)">'
        f'AICSbench data preview for <a href="{pr_url}" style="color:#93c5fd">'
        f"PR #{pr}</a> — not the production site. "
        f'<a href="{DOCS_URL}#manual-review-checklist" style="color:#93c5fd">'
        "What to check</a></div>"
    )


def postprocess_site(site: Path, *, repository: str, pr: int) -> int:
    """Make every page noindex and add a preview banner; returns the HTML count."""
    if not site.is_dir():
        raise PreviewError(f"{site}: not a directory")
    root = site.resolve()
    html_files: list[Path] = []
    for path in site.rglob("*"):
        if path.is_symlink():
            raise PreviewError(f"{path}: symlinks are not allowed in a preview")
        if not path.resolve().is_relative_to(root):
            raise PreviewError(f"{path}: escapes the preview directory")
        if path.is_file() and path.suffix.lower() in (".html", ".htm"):
            html_files.append(path)
    if not html_files:
        raise PreviewError(f"{site}: no HTML pages")

    banner = _banner(repository, pr)
    for path in html_files:
        text = path.read_text(encoding="utf-8")
        if 'data-aicsbench-preview="true"' in text:
            continue
        text, count = re.subn(
            r"(<head\b[^>]*>)",
            r"\1\n\t" + NOINDEX_META,
            text,
            count=1,
            flags=re.IGNORECASE,
        )
        if count != 1:
            raise PreviewError(f"{path}: no <head> element")
        text, count = re.subn(
            r"(<body\b[^>]*>)", r"\1\n" + banner, text, count=1, flags=re.IGNORECASE
        )
        if count != 1:
            raise PreviewError(f"{path}: no <body> element")
        path.write_text(text, encoding="utf-8")

    (site / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    (site / "_headers").write_text(
        "/*\n  X-Robots-Tag: noindex, nofollow\n  Cache-Control: no-store\n",
        encoding="utf-8",
    )
    return len(html_files)


def deployment_ids(
    payload: Mapping[str, Any], pr: int, project: str | None = None
) -> list[str]:
    """Cloudflare Pages deployment IDs for the ``pr-<number>`` branch."""
    if payload.get("success") is False:
        raise PreviewError(f"Cloudflare API error: {payload.get('errors')}")
    result = payload.get("result")
    if not isinstance(result, list):
        raise PreviewError("Cloudflare API response has no result list")
    branch = f"pr-{pr}"
    alias = f"pr-{pr}.{project}.pages.dev" if project else None
    ids: list[str] = []
    for deployment in result:
        if not isinstance(deployment, dict):
            continue
        trigger = deployment.get("deployment_trigger") or {}
        metadata = trigger.get("metadata") or {}
        aliases = deployment.get("aliases") or []
        matched = metadata.get("branch") == branch or (
            alias is not None
            and any(
                isinstance(entry, str)
                and entry.removeprefix("https://").removeprefix("http://").rstrip("/") == alias
                for entry in aliases
            )
        )
        if matched and isinstance(deployment.get("id"), str):
            ids.append(deployment["id"])
    return ids


# --- Comment ------------------------------------------------------------------


def _tier(run: Mapping[str, Any]) -> str:
    verified = run.get("verified")
    previous = run.get("previous_verified")
    reasons = run.get("reasons") or []
    if not isinstance(verified, bool):
        return "unavailable"
    current = "Verified" if verified else "Community"
    if "new bundle" in reasons:
        return f"{current} (new)"
    if "tier change" in reasons and isinstance(previous, bool):
        old = "Verified" if previous else "Community"
        return f"{old} → {current}"
    return current


def _run_row(run: Mapping[str, Any], base_url: str) -> str:
    run_id = str(run.get("run_id") or "")
    label = code_span(run_id)
    path = run.get("path")
    if base_url and safe_path(path):
        label = f"[{label}]({urljoin(base_url, path.lstrip('/'))})"

    setup: list[str] = []
    models = run.get("models") or []
    harnesses = run.get("harnesses") or []
    if models:
        text = " / ".join(code_span(value) for value in models[:2])
        if len(models) > 2:
            text += f" +{len(models) - 2}"
        setup.append(text)
    else:
        setup.append("unavailable")
    if harnesses:
        text = " / ".join(code_span(value) for value in harnesses[:2])
        if len(harnesses) > 2:
            text += f" +{len(harnesses) - 2}"
        setup.append(text)
    else:
        setup.append("unavailable")

    task = run.get("task")
    task_label = code_span(task) if task else "unavailable"
    if base_url and safe_path(run.get("task_path")):
        task_label = (
            f"[{task_label}]({urljoin(base_url, run['task_path'].lstrip('/'))})"
        )
    if run.get("task_version"):
        task_label += f" ({code_span(run['task_version'])})"

    stacks = run.get("stacks")
    passed, total = run.get("passed"), run.get("total")
    timeouts = run.get("timeouts")
    passed_text = (
        f"{passed}/{total}"
        if isinstance(passed, int) and isinstance(total, int)
        else "unavailable"
    )
    return (
        f"| {label} | {' · '.join(setup)} | {task_label} | "
        f"{stacks if isinstance(stacks, int) else 'unavailable'} | "
        f"{passed_text} | "
        f"{timeouts if isinstance(timeouts, int) else 'unavailable'} | "
        f"{_tier(run)} |"
    )


def render_comment(
    state: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    *,
    repository: str,
    pr: int,
    head_sha: str,
    site: Path | None = None,
) -> str:
    """One deterministic PR comment for the current preview state."""
    status = str(state.get("status") or "failed")
    reason = str(state.get("reason") or "")
    run_url = str(state.get("run_url") or "")
    deploy_url = str(state.get("deploy_url") or "")
    artifact_url = str(state.get("artifact_url") or "")
    artifact_name = str(state.get("artifact_name") or "")
    guard_url = str(state.get("guard_url") or "")
    trimmed = bool(state.get("trimmed"))

    if status == "ready" and not deploy_url:
        status = "artifact" if artifact_url else "failed"
        if status == "failed" and not reason:
            reason = "The preview build produced neither a live URL nor an artifact."
    if status == "artifact" and not artifact_url:
        status = "failed"
        reason = reason or "The artifact fallback was not uploaded."
    if status == "failed" and not reason:
        reason = "The preview could not be built."
    if status == "blocked" and not reason:
        reason = "The preview is blocked."

    labels = {
        "ready": "✅ ready",
        "artifact": "⚠️ artifact only",
        "failed": "❌ not built",
        "blocked": "⏳ blocked",
        "expired": "⌛ expired",
    }
    lines = [
        MARKER,
        f"## AICSbench data preview: {labels.get(status, labels['failed'])}",
        "",
    ]

    if status == "ready":
        link = f"[**Open the preview**]({deploy_url})"
        if run_url:
            link += f" · [validation run]({run_url})"
        lines.append(link)
    elif status == "artifact":
        cause = md_text(reason) if reason else "Cloudflare Pages hosting is not configured."
        lines.append(
            f"**No live preview URL.** {cause} "
            "The built static site is an Actions artifact."
        )
        if artifact_url:
            name = f" (`{artifact_name}`)" if artifact_name else ""
            lines.append(
                f"[Download the artifact]({artifact_url}){name}. "
                "It is not a hosted site; GitHub sign-in is required."
            )
    elif status == "expired":
        lines.append(
            "The pull request was closed or merged, so this preview has expired."
        )
    else:
        links = []
        if run_url:
            links.append(f"[Workflow run]({run_url})")
        if guard_url:
            links.append(f"[guard check]({guard_url})")
        if links:
            lines.append(f"{md_text(reason)} {' · '.join(links)}")
        else:
            lines.append(md_text(reason))
        lines.append("")
        lines.append(
            "**Any earlier preview for this PR is stale** and may not match this commit."
        )

    if status != "expired":
        head = head_sha or str(state.get("head_sha") or "")
        head_repo = str(
            (metadata or {}).get("head_repo") or state.get("head_repo") or repository
        )
        tested_base = str(
            (metadata or {}).get("base_sha") or state.get("base_sha") or ""
        )
        current_base = str(state.get("base_sha") or "")
        merge_sha = str((metadata or {}).get("merge_sha") or "")
        details: list[str] = []
        if head:
            details.append(f"tested head {commit_link(head_repo, head)}")
        if tested_base:
            details.append(f"base {code_span(short_sha(tested_base))}")
        if merge_sha:
            details.append(f"prospective merge {code_span(short_sha(merge_sha))}")
        if details:
            lines.append("")
            lines.append(" · ".join(details))
        if metadata:
            lines.append(
                "Built with `aicsbench` "
                f"{commit_link('aicsbench/aicsbench', metadata.get('aicsbench_ref'))} "
                "and `web` "
                f"{commit_link('aicsbench/web', metadata.get('web_ref'))}."
            )
        if status in ("ready", "artifact"):
            lines.append("")
            lines.append(
                "The preview site is **noindex**, on a separate origin from "
                "production, and does not mark any run verified."
            )
        if tested_base and current_base and tested_base != current_base:
            lines.append("")
            lines.append(
                f"⚠️ The base branch moved to {code_span(short_sha(current_base))} "
                "after this build; push an update to rebuild against it."
            )

    if status in ("ready", "artifact") and metadata:
        runs = metadata.get("affected_runs")
        if isinstance(runs, list) and runs:
            lines.append("")
            lines.append("### Runs changed by this PR")
            lines.append("")
            lines.append(
                "| Run | Model / harness | Task (version) | Stacks | Passed | "
                "Timeouts | Tier |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            live_base = deploy_url if status == "ready" else ""
            for run in runs:
                if isinstance(run, dict):
                    lines.append(_run_row(run, live_base))
            summary: list[str] = []
            new = metadata.get("new_bundles")
            tiers = metadata.get("tier_changes")
            if isinstance(new, int) and new:
                summary.append(f"{new} new bundle{'s' if new != 1 else ''}")
            if isinstance(tiers, int) and tiers:
                summary.append(f"{tiers} tier change{'s' if tiers != 1 else ''}")
            if summary:
                lines.append("")
                lines.append(" · ".join(summary))
            shots = site / "pr-screenshots" if site is not None else None
            if shots and all((shots / f"leaderboard-{side}.png").is_file()
                             for side in ("before", "after")):
                lines.extend(["", "### Screenshots", ""])
                if status == "ready":
                    def image(name: str, label: str) -> str:
                        url = urljoin(deploy_url, f"pr-screenshots/{name}.png")
                        return f'<img src="{url}?v={head_sha}" alt="{label}" width="420">'

                    before = image("leaderboard-before", "Leaderboard before")
                    after = image("leaderboard-after", "Leaderboard after")
                    lines.extend(["| Leaderboard before (base) | Leaderboard after (PR) |",
                                  "| --- | --- |", f"| {before} | {after} |"])
                    new_runs = [(i, run) for i, run in enumerate(runs, 1)
                                if "new bundle" in run.get("reasons", [])
                                and (shots / f"run-{i}.png").is_file()]
                    for i, run in new_runs[:6]:
                        lines.extend(["", f"New run: {code_span(run.get('run_id'))}", "",
                                      image(f"run-{i}", "New run detail")])
                    if len(new_runs) > 6:
                        lines.extend(["", "More run screenshots are in the validation artifact."])
                else:
                    lines.append("Download the artifact above and open `pr-screenshots/` to see the PNGs.")
            compare_path = metadata.get("compare_path")
            if status == "ready" and safe_path(compare_path):
                lines.append("")
                lines.append(
                    f"[Compare view]({urljoin(deploy_url, compare_path.lstrip('/'))})"
                )
            if status == "ready" and trimmed:
                lines.append("")
                lines.append(
                    "The live preview omits files over Cloudflare Pages' 25 MiB "
                    "limit (the DuckDB-WASM bundle), so the Compare page shows its "
                    "static fallback. The artifact fallback keeps the full site."
                )
        else:
            lines.append("")
            lines.append(
                "This PR does not add a run bundle or change a verified tier; "
                "the preview still renders the merged dataset."
            )

        lines.append("")
        lines.append("<details><summary>Manual review checklist</summary>")
        lines.append("")
        lines.append(
            "- Open each run page and confirm model, harness, task/version, "
            "stack versions, and expected trial count."
        )
        lines.append(
            "- Compare pass/fail/timeout totals and tier with the submitted bundle; "
            "unknown metrics show as unavailable, not zero."
        )
        lines.append(
            "- Open the task page or compare view and confirm the runs appear under "
            "the right Community or Verified section."
        )
        lines.append(
            "- Check links and layout at desktop and mobile sizes. The preview "
            "supplements CI; it never marks a run Verified."
        )
        lines.append("")
        lines.append("</details>")

    lines.append("")
    lines.append(
        "_Previews are deleted when the PR closes. Artifacts expire after 14 days. "
        f"[Preview docs]({DOCS_URL})._"
    )
    return "\n".join(lines).rstrip() + "\n"


# --- CLI ----------------------------------------------------------------------


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PreviewError(f"{path}: {exc}") from exc


def _cmd_metadata(args: argparse.Namespace) -> int:
    data = build_metadata(
        args.repo,
        args.export,
        pr=args.pr,
        repository=args.repository,
        head_sha=args.head_sha,
        base_sha=args.base_sha,
        merge_sha=args.merge_sha,
        head_repo=args.head_repo,
        head_ref=args.head_ref,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        run_url=args.run_url,
        aicsbench_ref=args.aicsbench_ref,
        web_ref=args.web_ref,
        preview_url_value=args.preview_url,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(
        f"preview: {len(data['affected_runs'])} affected run(s), "
        f"{data['new_bundles']} new bundle(s), "
        f"{data['tier_changes']} tier change(s)"
    )
    return 0


def _cmd_select_pr(args: argparse.Namespace) -> int:
    pulls = load_json(args.pulls)
    if not isinstance(pulls, list):
        raise PreviewError(f"{args.pulls}: expected a list")
    pr = select_pull_request(
        [pull for pull in pulls if isinstance(pull, dict)],
        repository=args.repository,
        head_sha=args.head_sha,
        head_repo=args.head_repo,
        base_ref=args.base_ref,
    )
    if pr is None:
        print("preview: no open pull request matches", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(pr, indent=2) + "\n", encoding="utf-8")
    print(f"preview: PR #{pr.get('number')}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    metadata = load_json(args.metadata)
    if not isinstance(metadata, dict):
        raise PreviewError(f"{args.metadata}: expected an object")
    base_moved = verify_artifact(
        metadata,
        args.site,
        repository=args.repository,
        pr=args.pr,
        head_sha=args.head_sha,
        run_id=args.run_id,
        current_base_sha=args.current_base_sha,
    )
    print("preview: base moved since the build" if base_moved else "preview: verified")
    return 3 if base_moved else 0


def _cmd_postprocess(args: argparse.Namespace) -> int:
    count = postprocess_site(args.site, repository=args.repository, pr=args.pr)
    print(f"preview: noindex applied to {count} HTML page(s)")
    return 0


def _cmd_deployment_ids(args: argparse.Namespace) -> int:
    payload = load_json(args.deployments)
    if not isinstance(payload, dict):
        raise PreviewError(f"{args.deployments}: expected an object")
    for deployment_id in deployment_ids(payload, args.pr, args.project):
        print(deployment_id)
    return 0


def _cmd_comment(args: argparse.Namespace) -> int:
    if args.state:
        state = load_json(args.state)
        if not isinstance(state, dict):
            raise PreviewError(f"{args.state}: expected an object")
    else:
        state = {}
    if args.status:
        state["status"] = args.status
    if args.reason:
        state["reason"] = args.reason
    state.setdefault("repository", args.repository)
    state.setdefault("pr_number", args.pr)
    state.setdefault("head_sha", args.head_sha)
    metadata = None
    if args.metadata and args.metadata.is_file():
        metadata = load_json(args.metadata)
        if not isinstance(metadata, dict):
            raise PreviewError(f"{args.metadata}: expected an object")
    body = render_comment(
        state,
        metadata,
        repository=args.repository,
        pr=args.pr,
        head_sha=args.head_sha,
        site=args.site,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(body, encoding="utf-8")
    print(f"preview: wrote comment to {args.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    metadata = sub.add_parser("metadata", help="write preview.json for a PR build")
    metadata.add_argument("--repo", type=Path, required=True)
    metadata.add_argument("--export", type=Path, required=True)
    metadata.add_argument("--pr", type=int, required=True)
    metadata.add_argument("--repository", required=True)
    metadata.add_argument("--head-sha", required=True)
    metadata.add_argument("--base-sha", required=True)
    metadata.add_argument("--merge-sha", required=True)
    metadata.add_argument("--head-repo", required=True)
    metadata.add_argument("--head-ref", required=True)
    metadata.add_argument("--run-id", type=int, required=True)
    metadata.add_argument("--run-attempt", type=int, required=True)
    metadata.add_argument("--run-url", required=True)
    metadata.add_argument("--aicsbench-ref", required=True)
    metadata.add_argument("--web-ref", required=True)
    metadata.add_argument("--preview-url", required=True)
    metadata.add_argument("--out", type=Path, required=True)
    metadata.set_defaults(func=_cmd_metadata)

    select = sub.add_parser("select-pr", help="find the open PR for a head SHA")
    select.add_argument("--pulls", type=Path, required=True)
    select.add_argument("--repository", required=True)
    select.add_argument("--head-sha", required=True)
    select.add_argument("--head-repo")
    select.add_argument("--base-ref", default="main")
    select.add_argument("--out", type=Path, required=True)
    select.set_defaults(func=_cmd_select_pr)

    verify = sub.add_parser("verify-artifact", help="validate a downloaded preview")
    verify.add_argument("--metadata", type=Path, required=True)
    verify.add_argument("--site", type=Path, required=True)
    verify.add_argument("--repository", required=True)
    verify.add_argument("--pr", type=int, required=True)
    verify.add_argument("--head-sha", required=True)
    verify.add_argument("--run-id", type=int, required=True)
    verify.add_argument("--current-base-sha")
    verify.set_defaults(func=_cmd_verify)

    postprocess = sub.add_parser("postprocess", help="make a built site noindex")
    postprocess.add_argument("--site", type=Path, required=True)
    postprocess.add_argument("--repository", required=True)
    postprocess.add_argument("--pr", type=int, required=True)
    postprocess.set_defaults(func=_cmd_postprocess)

    deployments = sub.add_parser(
        "deployment-ids", help="Cloudflare deployment IDs for a PR branch"
    )
    deployments.add_argument("--deployments", type=Path, required=True)
    deployments.add_argument("--pr", type=int, required=True)
    deployments.add_argument("--project")
    deployments.set_defaults(func=_cmd_deployment_ids)

    comment = sub.add_parser("comment", help="render the single PR comment")
    comment.add_argument("--state", type=Path)
    comment.add_argument("--metadata", type=Path)
    comment.add_argument("--site", type=Path)
    comment.add_argument("--status")
    comment.add_argument("--reason")
    comment.add_argument("--repository", required=True)
    comment.add_argument("--pr", type=int, required=True)
    comment.add_argument("--head-sha", required=True)
    comment.add_argument("--out", type=Path, required=True)
    comment.set_defaults(func=_cmd_comment)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PreviewError as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
