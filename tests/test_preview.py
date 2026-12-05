"""Tests for .github/scripts/preview.py and the preview workflows' trust boundary."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

_spec = importlib.util.spec_from_file_location(
    "preview", ROOT / ".github" / "scripts" / "preview.py"
)
assert _spec and _spec.loader
preview = importlib.util.module_from_spec(_spec)
sys.modules["preview"] = preview
_spec.loader.exec_module(preview)

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40


def trial(
    run_id: str,
    status: str | None = "passed",
    stack: str = "fastapi",
    verified: bool = False,
    model: str = "gpt-6-luna",
    harness: str = "codex",
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "status": status,
        "stack": stack,
        "verified": verified,
        "model": model,
        "harness": harness,
        "task": "task-a",
        "task_version": "1",
    }


def run_page(run_id: str, path: str | None = None) -> dict[str, object]:
    return {
        "path": path or f"/runs/{run_id}/",
        "kind": "run",
        "params": {"run_id": run_id, "task": "task-a", "task_version": "1"},
    }


def pages(*run_ids: str) -> dict[str, object]:
    return {
        "pages": [
            {"path": "/", "kind": "home", "params": {}},
            {"path": "/compare/", "kind": "compare", "params": {}},
            {"path": "/tasks/task-a/", "kind": "task", "params": {"task": "task-a"}},
            *[run_page(run_id) for run_id in run_ids],
        ]
    }


def metadata(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "schema_version": 1,
        "repository": "AICSbench/data",
        "pr_number": 53,
        "head_sha": HEAD,
        "base_sha": BASE,
        "merge_sha": MERGE,
        "head_repo": "AICSbench/data",
        "head_ref": "submit",
        "run_id": 123,
        "run_attempt": 1,
        "run_url": "https://github.com/AICSbench/data/actions/runs/123",
        "aicsbench_ref": "d" * 40,
        "web_ref": "e" * 40,
        "preview_url": "https://pr-53.aicsbench-data-preview.pages.dev/",
        "new_bundles": 2,
        "tier_changes": 0,
        "compare_path": "/compare/",
        "affected_runs": [
            {
                "run_id": "run-one",
                "path": "/runs/run-one/",
                "task": "task-a",
                "task_version": "1",
                "task_path": "/tasks/task-a/",
                "models": ["gpt-6-luna"],
                "harnesses": ["codex"],
                "stacks": 6,
                "passed": 18,
                "total": 20,
                "timeouts": 1,
                "verified": False,
                "previous_verified": False,
                "reasons": ["new bundle"],
            },
            {
                "run_id": "run-two",
                "path": "/runs/run-two/",
                "task": "task-a",
                "task_version": "1",
                "task_path": "/tasks/task-a/",
                "models": ["glm-5.3-flash"],
                "harnesses": ["commandcode"],
                "stacks": 3,
                "passed": 4,
                "total": 5,
                "timeouts": 0,
                "verified": True,
                "previous_verified": True,
                "reasons": ["new bundle"],
            },
        ],
    }
    data.update(overrides)
    return data


# --- Input parsing ------------------------------------------------------------


def test_parse_verified_matches_the_export_parser():
    assert preview.parse_verified("# verified\n run-1 \nrun-2 # note\n\nrun-1\n") == [
        "run-1",
        "run-2",
    ]


def test_parse_added_bundles_ignores_non_bundle_paths():
    paths = [
        "submissions/.gitkeep",
        "submissions/task-a/run-1/submission.json",
        "submissions/task-a/run-1/trials/t.json",
        "submissions/task-b/run-2/manifest.json",
    ]
    assert preview.parse_added_bundles(paths) == [
        ("task-a", "run-1"),
        ("task-b", "run-2"),
    ]


def test_parse_raw_added_reads_nul_separated_diff():
    raw = (
        b":000000 100644 0000000 " + b"1" * 40 + b" A\0"
        b"submissions/task-a/run-1/submission.json\0"
    )
    assert preview.parse_raw_added(raw) == ["submissions/task-a/run-1/submission.json"]


# --- Affected runs ------------------------------------------------------------


def test_affected_runs_marks_new_bundles_and_tier_changes():
    affected = preview.affected_runs(
        [("task-a", "run-new"), ("task-a", "run-new")],
        ["run-removed", "run-kept"],
        ["run-added", "run-kept"],
    )
    by_id = {run.run_id: run for run in affected}
    assert set(by_id) == {"run-new", "run-removed", "run-added"}
    assert by_id["run-new"].reasons == ("new bundle",)
    assert by_id["run-new"].previous_verified is False
    assert by_id["run-new"].verified is False
    assert by_id["run-removed"].reasons == ("tier change",)
    assert by_id["run-removed"].previous_verified is True
    assert by_id["run-removed"].verified is False
    assert by_id["run-added"].reasons == ("tier change",)
    assert by_id["run-added"].previous_verified is False
    assert by_id["run-added"].verified is True


def test_new_bundle_that_is_already_verified_is_not_a_tier_change():
    affected = preview.affected_runs([("task-a", "run-new")], [], ["run-new"])
    assert affected[0].reasons == ("new bundle",)
    assert affected[0].verified is True


def test_new_bundle_that_loses_verified_is_both():
    affected = preview.affected_runs([("task-a", "run-new")], ["run-new"], [])
    assert affected[0].reasons == ("new bundle", "tier change")


# --- Per-run summary ----------------------------------------------------------


def test_summarize_run_counts_stacks_passes_and_timeouts():
    run = preview.AffectedRun("run-1", ("new bundle",), False, True)
    page = {
        "path": "/runs/run-1/",
        "params": {"run_id": "run-1", "task": "task-a", "task_version": "1"},
    }
    rows = [
        trial("run-1", "passed", "fastapi", True),
        trial("run-1", "passed", "express", True),
        trial("run-1", "timed_out", "fastapi", True),
    ]
    summary = preview.summarize_run(run, page, rows, {"task-a": "/tasks/task-a/"})
    assert summary["stacks"] == 2
    assert summary["passed"] == 2
    assert summary["total"] == 3
    assert summary["timeouts"] == 1
    assert summary["verified"] is True
    assert summary["task_path"] == "/tasks/task-a/"


def test_summarize_run_leaves_unknown_metrics_unavailable():
    run = preview.AffectedRun("run-1", ("new bundle",), False, False)
    page = {"path": "/runs/run-1/", "params": {"run_id": "run-1"}}
    summary = preview.summarize_run(run, page, [trial("run-1", None)], {})
    assert summary["passed"] is None
    assert summary["timeouts"] is None
    assert summary["total"] == 1
    assert summary["stacks"] == 1


def test_summarize_run_with_unknown_verified_is_unavailable():
    run = preview.AffectedRun("run-1", ("new bundle",), False, False)
    page = {"path": "/runs/run-1/", "params": {"run_id": "run-1"}}
    row = trial("run-1", "passed", verified=None)  # type: ignore[arg-type]
    summary = preview.summarize_run(run, page, [row], {})
    assert summary["verified"] is None
    assert preview._tier(summary) == "unavailable"


def test_summarize_run_with_no_trials_is_unavailable():
    run = preview.AffectedRun("run-1", ("new bundle",), False, False)
    page = {"path": "/runs/run-1/", "params": {"run_id": "run-1"}}
    summary = preview.summarize_run(run, page, [], {})
    assert summary["passed"] is None
    assert summary["timeouts"] is None
    assert summary["stacks"] is None
    assert summary["total"] is None


# --- Comment ------------------------------------------------------------------


def state(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "status": "ready",
        "reason": "",
        "repository": "AICSbench/data",
        "pr_number": 53,
        "head_sha": HEAD,
        "base_sha": BASE,
        "head_repo": "AICSbench/data",
        "run_url": "https://github.com/AICSbench/data/actions/runs/123",
        "deploy_url": "https://pr-53.aicsbench-data-preview.pages.dev/",
        "artifact_name": "",
        "artifact_url": "",
    }
    data.update(overrides)
    return data


MISSING = object()


def render(data: object = MISSING, **overrides: object) -> str:
    meta = metadata() if data is MISSING else data
    return preview.render_comment(
        state(**overrides),
        meta,  # type: ignore[arg-type]
        repository="AICSbench/data",
        pr=53,
        head_sha=HEAD,
    )


def test_comment_links_both_run_pages_and_the_preview():
    body = render()
    assert body.startswith(preview.MARKER)
    assert "✅ ready" in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/runs/run-one/" in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/runs/run-two/" in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/tasks/task-a/" in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/compare/" in body
    assert "18/20" in body
    assert "2 new bundles" in body
    assert "noindex" in body
    assert "does not mark any run verified" in body
    assert "deleted when the PR closes" in body


def test_comment_shows_tier_change_and_new_verified():
    data = metadata()
    data["affected_runs"] = [
        {
            **data["affected_runs"][0],
            "run_id": "run-tier",
            "verified": True,
            "previous_verified": False,
            "reasons": ["tier change"],
        },
        {
            **data["affected_runs"][1],
            "run_id": "run-new-verified",
            "verified": True,
            "previous_verified": False,
            "reasons": ["new bundle"],
        },
    ]
    body = render(data)
    assert "Community → Verified" in body
    assert "Verified (new)" in body


def test_comment_notes_the_live_trim_for_oversized_assets():
    body = render(trimmed=True)
    assert "25 MiB" in body
    assert "artifact fallback keeps the full site" in body


def test_comment_embeds_available_screenshots_only_when_hosted(tmp_path):
    shots = tmp_path / "pr-screenshots"
    shots.mkdir()
    for name in ("leaderboard-before", "leaderboard-after", "run-2"):
        (shots / f"{name}.png").touch()
    kwargs = dict(repository="AICSbench/data", pr=53, head_sha=HEAD, site=tmp_path)
    body = preview.render_comment(state(), metadata(), **kwargs)
    assert body.count("<img src=") == 3
    assert f"/pr-screenshots/run-2.png?v={HEAD}" in body
    assert "/pr-screenshots/run-1.png" not in body
    fallback = preview.render_comment(
        state(status="artifact", artifact_url="https://example.test/artifact"),
        metadata(), **kwargs,
    )
    assert "`pr-screenshots/`" in fallback
    assert "<img src=" not in fallback


def test_preview_deploy_trims_oversized_assets():
    text = (WORKFLOWS / "preview.yml").read_text(encoding="utf-8")
    assert "-size +25M" in text
    assert 'cd "$RUNNER_TEMP/preview"' in text
    assert "pages deploy site-deploy" in text
    assert "artifact fallback" in text


def test_comment_shows_unavailable_for_unknown_metrics():
    data = metadata()
    data["affected_runs"] = [
        {
            **data["affected_runs"][0],
            "passed": None,
            "timeouts": None,
            "verified": None,
        }
    ]
    body = render(data)
    assert "unavailable" in body
    assert "0/20" not in body


def test_comment_escapes_untrusted_table_values_and_skips_unsafe_paths():
    data = metadata()
    data["affected_runs"] = [
        {
            **data["affected_runs"][0],
            "run_id": "run|@user`x",
            "path": "/runs/../secret/",
            "models": ["m|@user`x"],
            "harnesses": ["h"],
        }
    ]
    body = render(data)
    assert "\\|" in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/runs/../secret/" not in body
    assert preview.code_span("a|b") == "`a\\|b`"
    assert preview.code_span("@user") == "`@user`"
    assert preview.code_span("`x`") == "`` `x` ``"


def test_comment_artifact_fallback_is_not_a_live_url():
    body = render(
        status="artifact",
        deploy_url="",
        artifact_name="preview-site-pr-53-abc",
        artifact_url="https://github.com/AICSbench/data/actions/runs/1/artifacts/2",
    )
    assert "artifact only" in body
    assert "No live preview URL" in body
    assert "not a hosted site" in body
    assert "Open the preview" not in body
    assert "https://pr-53.aicsbench-data-preview.pages.dev/runs/" not in body


def test_comment_failure_marks_previous_preview_stale():
    body = render(
        None,
        status="failed",
        reason="The validate job failed.",
        deploy_url="",
    )
    assert "❌ not built" in body
    assert "The validate job failed." in body
    assert "Any earlier preview for this PR is stale" in body


def test_comment_links_the_guard_check_when_blocked():
    body = render(
        None,
        status="blocked",
        reason="The `guard` check has not passed for this commit.",
        run_url="https://github.com/AICSbench/data/actions/runs/1",
        guard_url="https://github.com/AICSbench/data/actions/runs/2/job/3",
    )
    assert (
        "[guard check](https://github.com/AICSbench/data/actions/runs/2/job/3)" in body
    )


def test_comment_ready_without_a_url_or_artifact_fails():
    body = render(None, status="ready", deploy_url="")
    assert "❌ not built" in body
    assert "neither a live URL nor an artifact" in body


def test_comment_expired():
    body = render(None, status="expired", deploy_url="")
    assert "expired" in body
    assert "closed or merged" in body


def test_comment_warns_when_base_moved():
    body = render(base_sha="f" * 40)
    assert "base branch moved" in body


# --- Preview site -------------------------------------------------------------


def test_postprocess_adds_noindex_banner_and_is_idempotent(tmp_path: Path):
    site = tmp_path / "site"
    (site / "about").mkdir(parents=True)
    page = (
        "<!doctype html><html><head><title>x</title></head><body><p>x</p></body></html>"
    )
    (site / "index.html").write_text(page, encoding="utf-8")
    (site / "about" / "index.html").write_text(page, encoding="utf-8")
    (site / "robots.txt").write_text("User-agent: *\nAllow: /\n", encoding="utf-8")

    assert preview.postprocess_site(site, repository="AICSbench/data", pr=53) == 2
    for path in (site / "index.html", site / "about" / "index.html"):
        text = path.read_text(encoding="utf-8")
        assert text.count(preview.NOINDEX_META) == 1
        assert text.count('data-aicsbench-preview="true"') == 1
        assert "PR #53" in text
    assert "Disallow: /" in (site / "robots.txt").read_text(encoding="utf-8")
    assert "X-Robots-Tag: noindex" in (site / "_headers").read_text(encoding="utf-8")

    assert preview.postprocess_site(site, repository="AICSbench/data", pr=53) == 2
    assert (site / "index.html").read_text(encoding="utf-8").count(
        preview.NOINDEX_META
    ) == 1


def test_postprocess_refuses_a_page_without_head(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<html><body>x</body></html>", encoding="utf-8")
    with pytest.raises(preview.PreviewError, match="no <head>"):
        preview.postprocess_site(site, repository="AICSbench/data", pr=53)


def test_postprocess_refuses_symlinks(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    page = "<html><head></head><body></body></html>"
    (site / "index.html").write_text(page, encoding="utf-8")
    (site / "link.html").symlink_to(site / "index.html")
    with pytest.raises(preview.PreviewError, match="symlink"):
        preview.postprocess_site(site, repository="AICSbench/data", pr=53)


# --- Artifact verification ----------------------------------------------------


def make_site(tmp_path: Path, *, noindex: bool = True) -> Path:
    site = tmp_path / "site"
    site.mkdir()
    meta = preview.NOINDEX_META if noindex else ""
    page = f"<!doctype html><html><head>{meta}</head><body></body></html>"
    for path in (
        "index.html",
        "compare/index.html",
        "tasks/task-a/index.html",
        "runs/run-one/index.html",
        "runs/run-two/index.html",
    ):
        target = site / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page, encoding="utf-8")
    (site / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    (site / "_headers").write_text(
        "/*\n  X-Robots-Tag: noindex, nofollow\n", encoding="utf-8"
    )
    return site


def verify(
    site: Path, data: dict[str, object] | None = None, **overrides: object
) -> bool:
    return preview.verify_artifact(
        data or metadata(),
        site,
        repository="AICSbench/data",
        pr=53,
        head_sha=HEAD,
        run_id=123,
        **overrides,
    )


def test_verify_accepts_a_noindex_preview(tmp_path: Path):
    assert verify(make_site(tmp_path)) is False


def test_verify_reports_a_moved_base(tmp_path: Path):
    assert verify(make_site(tmp_path), current_base_sha="f" * 40) is True


def test_verify_rejects_a_different_head(tmp_path: Path):
    with pytest.raises(preview.PreviewError, match="head_sha"):
        verify(make_site(tmp_path), data=metadata(head_sha="f" * 40))


def test_verify_rejects_a_page_without_noindex(tmp_path: Path):
    with pytest.raises(preview.PreviewError, match="noindex"):
        verify(make_site(tmp_path, noindex=False))


def test_verify_rejects_noindex_inside_an_html_comment(tmp_path: Path):
    site = make_site(tmp_path)
    for page in site.rglob("*.html"):
        page.write_text(f"<!-- {preview.NOINDEX_META} -->", encoding="utf-8")
    with pytest.raises(preview.PreviewError, match="noindex"):
        verify(site)


def test_verify_requires_a_root_robots_disallow_line(tmp_path: Path):
    site = make_site(tmp_path)
    (site / "robots.txt").write_text("Disallow: /private\n", encoding="utf-8")
    with pytest.raises(preview.PreviewError, match="does not disallow crawlers"):
        verify(site)


def test_verify_rejects_an_unsafe_run_path(tmp_path: Path):
    data = metadata()
    data["affected_runs"] = [{**data["affected_runs"][0], "path": "/runs/../x/"}]
    with pytest.raises(preview.PreviewError, match="unsafe"):
        verify(make_site(tmp_path), data=data)


def test_verify_rejects_a_missing_run_page(tmp_path: Path):
    site = make_site(tmp_path)
    (site / "runs" / "run-one" / "index.html").unlink()
    with pytest.raises(preview.PreviewError, match="missing"):
        verify(site)


# --- PR selection and Cloudflare cleanup -------------------------------------


def pull(
    number: int = 53,
    *,
    state: str = "open",
    head_sha: str = HEAD,
    head_repo: str = "contributor/data",
    base_ref: str = "main",
    base_repo: str = "AICSbench/data",
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "head": {"sha": head_sha, "repo": {"full_name": head_repo}},
        "base": {"ref": base_ref, "sha": BASE, "repo": {"full_name": base_repo}},
    }


def test_select_pull_request_accepts_a_current_fork_head():
    selected = preview.select_pull_request(
        [pull()],
        repository="AICSbench/data",
        head_sha=HEAD,
        head_repo="contributor/data",
    )
    assert selected is not None and selected["number"] == 53


def test_select_pull_request_rejects_a_stale_head():
    assert (
        preview.select_pull_request(
            [pull(head_sha="f" * 40)],
            repository="AICSbench/data",
            head_sha=HEAD,
            head_repo="contributor/data",
        )
        is None
    )


@pytest.mark.parametrize(
    "candidate",
    [
        pull(state="closed"),
        pull(head_repo="someone/else"),
        pull(base_ref="release"),
        pull(base_repo="someone/else"),
    ],
)
def test_select_pull_request_rejects_non_matching_prs(candidate):
    assert (
        preview.select_pull_request(
            [candidate],
            repository="AICSbench/data",
            head_sha=HEAD,
            head_repo="contributor/data",
        )
        is None
    )


def test_select_pull_request_picks_the_lowest_number():
    selected = preview.select_pull_request(
        [pull(number=9), pull(number=4)],
        repository="AICSbench/data",
        head_sha=HEAD,
        head_repo=None,
    )
    assert selected is not None and selected["number"] == 4


def test_deployment_ids_filters_by_pr_branch():
    payload = {
        "success": True,
        "result": [
            {"id": "1", "deployment_trigger": {"metadata": {"branch": "pr-53"}}},
            {"id": "2", "deployment_trigger": {"metadata": {"branch": "pr-54"}}},
            {"id": "3", "deployment_trigger": {"metadata": {}}},
            {
                "id": "4",
                "deployment_trigger": {"metadata": {}},
                "aliases": ["https://pr-53.aicsbench-data-preview.pages.dev"],
            },
            {
                "id": "5",
                "deployment_trigger": {"metadata": {}},
                "aliases": ["https://fix-pr-53.aicsbench-data-preview.pages.dev"],
            },
        ],
    }
    assert preview.deployment_ids(payload, 53) == ["1"]
    assert preview.deployment_ids(payload, 53, "aicsbench-data-preview") == ["1", "4"]


def test_deployment_ids_raises_on_an_api_error():
    with pytest.raises(preview.PreviewError, match="Cloudflare"):
        preview.deployment_ids({"success": False, "errors": [{"message": "no"}]}, 53)


def test_preview_url_is_stable_and_scoped_to_the_pr():
    assert (
        preview.preview_url("aicsbench-data-preview", 53)
        == "https://pr-53.aicsbench-data-preview.pages.dev/"
    )
    assert preview.preview_url("aicsbench-data-preview", 53) != preview.preview_url(
        "aicsbench-data-preview", 54
    )
    with pytest.raises(preview.PreviewError):
        preview.preview_url("bad project", 53)
    with pytest.raises(preview.PreviewError):
        preview.preview_url("aicsbench-data-preview", 0)


# --- Metadata CLI against a real merge ---------------------------------------


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def test_build_metadata_reads_a_real_merge(tmp_path: Path):
    repo = tmp_path / "data"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "submissions" / "task-a" / "run-base").mkdir(parents=True)
    (repo / "submissions" / "task-a" / "run-base" / "submission.json").write_text(
        "{}", encoding="utf-8"
    )
    (repo / "verified-runs.txt").write_text("run-base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-b", "head")
    for task, run in (("task-a", "run-new"), ("task-b", "run-two")):
        folder = repo / "submissions" / task / run
        folder.mkdir(parents=True)
        (folder / "submission.json").write_text("{}", encoding="utf-8")
    # run-base loses Verified and run-other gains it.
    (repo / "verified-runs.txt").write_text("run-other\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", base_sha)
    _git(repo, "merge", "--no-ff", "head", "-m", "merge")
    merge_sha = _git(repo, "rev-parse", "HEAD")

    export = tmp_path / "export"
    (export / "data").mkdir(parents=True)
    (export / "pages.json").write_text(
        json.dumps(pages("run-base", "run-other", "run-new", "run-two")),
        encoding="utf-8",
    )
    (export / "data" / "trials.json").write_text(
        json.dumps(
            [
                trial("run-base", "passed", "fastapi", False),
                trial("run-other", "passed", "express", True),
                trial("run-new", "passed", "fastapi", False),
                trial("run-two", "timed_out", "laravel", False),
            ]
        ),
        encoding="utf-8",
    )

    data = preview.build_metadata(
        repo,
        export,
        pr=53,
        repository="AICSbench/data",
        head_sha=head_sha,
        base_sha=base_sha,
        merge_sha=merge_sha,
        head_repo="contributor/data",
        head_ref="head",
        run_id=123,
        run_attempt=1,
        run_url="https://github.com/AICSbench/data/actions/runs/123",
        aicsbench_ref="d" * 40,
        web_ref="e" * 40,
        preview_url_value="https://pr-53.aicsbench-data-preview.pages.dev/",
    )
    by_id = {run["run_id"]: run for run in data["affected_runs"]}
    assert data["new_bundles"] == 2
    assert data["tier_changes"] == 2
    assert set(by_id) == {"run-new", "run-two", "run-base", "run-other"}
    assert by_id["run-new"]["reasons"] == ["new bundle"]
    assert by_id["run-base"]["reasons"] == ["tier change"]
    assert by_id["run-base"]["previous_verified"] is True
    assert by_id["run-base"]["verified"] is False
    assert by_id["run-other"]["previous_verified"] is False
    assert by_id["run-other"]["verified"] is True
    assert data["compare_path"] == "/compare/"


def test_build_metadata_rejects_a_run_missing_from_the_export(tmp_path: Path):
    repo = tmp_path / "data"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "submissions" / "task-a" / "run-base").mkdir(parents=True)
    (repo / "submissions" / "task-a" / "run-base" / "submission.json").write_text(
        "{}", encoding="utf-8"
    )
    (repo / "verified-runs.txt").write_text("", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "head")
    folder = repo / "submissions" / "task-a" / "run-new"
    folder.mkdir(parents=True)
    (folder / "submission.json").write_text("{}", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", base_sha)
    _git(repo, "merge", "--no-ff", "head", "-m", "merge")
    merge_sha = _git(repo, "rev-parse", "HEAD")

    export = tmp_path / "export"
    (export / "data").mkdir(parents=True)
    (export / "pages.json").write_text(json.dumps(pages("run-base")), encoding="utf-8")
    (export / "data" / "trials.json").write_text("[]", encoding="utf-8")
    with pytest.raises(preview.PreviewError, match="no page"):
        preview.build_metadata(
            repo,
            export,
            pr=53,
            repository="AICSbench/data",
            head_sha=head_sha,
            base_sha=base_sha,
            merge_sha=merge_sha,
            head_repo="contributor/data",
            head_ref="head",
            run_id=123,
            run_attempt=1,
            run_url="https://example.invalid",
            aicsbench_ref="d" * 40,
            web_ref="e" * 40,
            preview_url_value="https://pr-53.aicsbench-data-preview.pages.dev/",
        )


# --- Workflow trust boundary --------------------------------------------------


def _workflow(name: str) -> dict[str, object]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 reads `on` as true
    return data


def _steps(workflow: dict[str, object]) -> list[dict[str, object]]:
    return [step for job in workflow["jobs"].values() for step in job.get("steps", [])]


def _checkouts(workflow: dict[str, object]) -> list[dict[str, object]]:
    return [
        step
        for step in _steps(workflow)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]


def test_preview_build_is_unprivileged_and_needs_validation():
    workflow = _workflow("validate.yml")
    job = workflow["jobs"]["preview-build"]
    assert job["needs"] == "validate"
    assert job["permissions"] == {"contents": "read"}
    assert "secrets" not in yaml.safe_dump(job)
    checkouts = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkouts) == 3
    pr_checkout = checkouts[0]
    assert "ref" not in pr_checkout["with"]
    assert pr_checkout["with"]["fetch-depth"] == 2
    assert checkouts[2]["with"]["repository"] == "aicsbench/web"
    assert checkouts[2]["with"]["ref"] == "${{ env.WEB_REF }}"
    upload = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(upload) == 1
    assert "head.sha" in upload[0]["with"]["name"]
    assert upload[0]["with"]["retention-days"] == 14
    assert upload[0]["with"]["overwrite"] is True


def test_preview_workflow_runs_from_the_base_branch_only():
    workflow = _workflow("preview.yml")
    assert set(workflow["on"]) == {"workflow_run", "workflow_dispatch"}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["preview"]
    assert job["permissions"] == {
        "actions": "read",
        "contents": "read",
        "pull-requests": "write",
    }
    resolver = workflow["jobs"]["resolve-pr"]
    assert resolver["permissions"] == {"actions": "read", "pull-requests": "read"}
    assert resolver["outputs"]["pr_number"] == "${{ steps.resolve.outputs.pr_number }}"
    resolver_script = resolver["steps"][0]["run"]
    assert "head_sha" in resolver_script and "head_repo" in resolver_script
    assert 'echo "pr_number=$pr_number"' in resolver_script
    checkouts = _checkouts(workflow)
    assert len(checkouts) == 1
    with_ = checkouts[0]["with"]
    assert with_["ref"] == "${{ github.event.repository.default_branch }}"
    assert "repository" not in with_
    for step in _steps(workflow):
        assert "github.event.pull_request" not in str(step.get("run", ""))
    resolve = next(
        step
        for step in _steps(workflow)
        if step.get("name") == "Resolve the pull request and validate run"
    )
    assert "head=${head_repo%%/*}:${head_branch}" in resolve["run"]
    assert 'if [ "$pr_number" != "$LOCKED_PR_NUMBER" ]' in resolve["run"]
    assert "echo \"skip=true\"" in resolve["run"]
    assert "INPUT_PR_NUMBER" not in resolve["env"]
    fallback = next(
        step
        for step in _steps(workflow)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert fallback["with"]["overwrite"] is True


def test_cleanup_workflow_never_checks_out_the_pr():
    workflow = _workflow("preview-cleanup.yml")
    assert set(workflow["on"]) == {"pull_request_target"}
    assert workflow["on"]["pull_request_target"]["types"] == ["closed"]
    assert workflow["permissions"] == {}
    checkouts = _checkouts(workflow)
    assert len(checkouts) == 1
    with_ = checkouts[0]["with"]
    assert "ref" not in with_
    assert "repository" not in with_


def test_production_publish_is_unchanged():
    workflow = _workflow("publish.yml")
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert workflow["jobs"]["export"]["permissions"] == {"contents": "write"}
    notify = yaml.safe_dump(workflow["jobs"]["notify-web"])
    assert "WEB_DISPATCH_TOKEN" in notify
    assert "data-published" in notify
    assert "preview" not in yaml.safe_dump(workflow).lower()


def test_preview_project_is_the_same_everywhere_and_fork_safe():
    values = set()
    for name in ("validate.yml", "preview.yml", "preview-cleanup.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        found = [
            value
            for value in re.findall(r"PREVIEW_PROJECT:\s*(\S+)", text)
            if not value.startswith("${{")
        ]
        assert found, name
        assert all(value == "aicsbench-data-preview" for value in found), name
        values.update(found)
    assert values == {"aicsbench-data-preview"}


def test_preview_deploy_steps_require_a_successful_guard():
    workflow = _workflow("preview.yml")
    steps = {
        step["name"]: step
        for step in _steps(workflow)
        if isinstance(step.get("name"), str)
    }
    for name in (
        "Record a failed validation run",
        "Download the preview build",
        "Verify the preview build",
        "Record a missing preview build",
        "Publish the preview",
        "Upload the artifact fallback",
    ):
        condition = steps[name]["if"]
        assert "steps.guard.outputs.state == 'ready'" in condition, name
        assert "||" not in condition, name


def test_cleanup_skips_a_reopened_pr():
    workflow = _workflow("preview-cleanup.yml")
    steps = {
        step["name"]: step
        for step in _steps(workflow)
        if isinstance(step.get("name"), str)
    }
    assert steps["Check the pull request is still closed"]["id"] == "state"
    for name in ("Delete the preview deployments", "Mark the preview comment expired"):
        assert steps[name]["if"] == "steps.state.outputs.skip != 'true'", name


def test_preview_and_cleanup_share_per_pr_concurrency():
    preview = _workflow("preview.yml")
    preview_concurrency = preview["jobs"]["preview"]["concurrency"]
    cleanup_concurrency = _workflow("preview-cleanup.yml")["concurrency"]
    assert "concurrency" not in preview
    assert preview["jobs"]["preview"]["needs"] == "resolve-pr"
    assert preview["jobs"]["resolve-pr"]["outputs"]["pr_number"]
    assert preview_concurrency["group"] == "preview-pr-${{ needs.resolve-pr.outputs.pr_number }}"
    assert "github.run_id" not in preview_concurrency["group"]
    assert cleanup_concurrency["group"] == "preview-pr-${{ github.event.pull_request.number }}"
    assert preview_concurrency["cancel-in-progress"] is False
    assert cleanup_concurrency["cancel-in-progress"] is False
    assert preview_concurrency["queue"] == cleanup_concurrency["queue"] == "max"


def test_preview_guard_gate_uses_the_trusted_guard_workflow():
    text = (WORKFLOWS / "preview.yml").read_text(encoding="utf-8")
    assert "event=pull_request_target" in text
    assert '.path == ".github/workflows/guard.yml"' in text
    assert 'select(.name == "guard")' in text
    assert "check-runs" not in text


def test_preview_rechecks_the_pr_before_deploy_and_comment():
    text = (WORKFLOWS / "preview.yml").read_text(encoding="utf-8")
    assert text.count('gh api "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER"') >= 3
    assert "immediately before deployment" in text
    assert "before the comment update" in text


def test_cleanup_forces_deletion_of_aliased_pages_deployments():
    text = (WORKFLOWS / "preview-cleanup.yml").read_text(encoding="utf-8")
    assert '"$api/$id?force=true"' in text


def test_manual_preview_dispatch_requires_pr_number():
    inputs = _workflow("preview.yml")["on"]["workflow_dispatch"]["inputs"]
    assert inputs["run_id"]["required"] is True
    assert inputs["pr_number"]["required"] is True


def test_artifact_comment_reports_deploy_failure_reason():
    body = preview.render_comment(
        {
            "status": "artifact",
            "reason": "Cloudflare Pages deploy failed; static site is available as an artifact.",
            "artifact_url": "https://example.test/artifact",
        },
        None,
        repository="AICSbench/data",
        pr=53,
        head_sha=HEAD,
    )
    assert "artifact only" in body
    assert "Cloudflare Pages deploy failed" in body
    assert "hosting not configured" not in body


def test_comment_script_uses_the_same_marker():
    script = (ROOT / ".github" / "scripts" / "upsert-comment.sh").read_text(
        encoding="utf-8"
    )
    assert preview.MARKER in script
    assert os.access(ROOT / ".github" / "scripts" / "upsert-comment.sh", os.X_OK)
