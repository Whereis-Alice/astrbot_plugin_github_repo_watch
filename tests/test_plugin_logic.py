from __future__ import annotations

import asyncio
import base64
import json

import httpx
from quart import Quart

import main


class Config(dict):
    def save_config(self) -> None:
        self.saved = True


class FakeContext:
    def __init__(self, send_results: list[bool] | None = None) -> None:
        self.send_results = list(send_results or [])
        self.sent: list[tuple[str, object]] = []

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain))
        return self.send_results.pop(0) if self.send_results else True


class FakeGitHub:
    def __init__(self, commits=None, releases=None, commit_pages=None) -> None:
        self.commits = commits or []
        self.releases = releases or []
        self.commit_pages = commit_pages or {}
        self.commit_requests: list[tuple[str, int, int]] = []
        self.per_page = None

    async def list_commits(self, repo, *, branch, per_page, page=1):
        self.per_page = per_page
        self.commit_requests.append((branch, per_page, page))
        if self.commit_pages:
            return self.commit_pages.get(page, [])
        return self.commits if page == 1 else []

    async def get_repo(self, repo):
        return {"name": repo.rsplit("/", 1)[-1], "html_url": f"https://github.com/{repo}"}

    async def list_releases(self, repo, *, per_page=100, page=1):
        return self.releases if page == 1 else []

    def rate_limit_status(self):
        return None


def make_plugin(config: dict | None = None) -> main.GitHubRepoWatchPlugin:
    plugin = object.__new__(main.GitHubRepoWatchPlugin)
    plugin.config = Config(config or {})
    plugin._state = {"repos": {}, "subscriptions": {}, "outbox": [], "events": [], "status": {}}
    plugin._state_lock = asyncio.Lock()
    plugin._config_lock = asyncio.Lock()
    plugin._run_lock = asyncio.Lock()
    plugin._task = None
    plugin._client = None
    return plugin


def test_unsubscribe_from_inherited_targets_becomes_explicit_route():
    first = "default:GroupMessage:100"
    second = "default:GroupMessage:200"
    plugin = make_plugin(
        {
            "default_targets": [
                {"umo": first, "enabled": True},
                {"umo": second, "enabled": True},
            ],
            "repositories": [{"name": "owner/repo", "enabled": True}],
        }
    )

    assert plugin._remove_repo_subscription("owner/repo", first)
    repo = plugin._load_repo_configs()[0]
    assert repo.target_mode == "specific"
    assert repo.target_umos == [second]
    assert [target.umo for target in plugin._resolve_repo_targets(repo)] == [second]
    assert "owner/repo" not in plugin._repos_for_umo(first)
    assert "owner/repo" in plugin._repos_for_umo(second)


def test_empty_specific_route_does_not_fall_back_to_global_targets():
    plugin = make_plugin(
        {
            "default_targets": [{"umo": "default:GroupMessage:100", "enabled": True}],
            "repositories": [
                {
                    "name": "owner/repo",
                    "target_mode": "specific",
                    "target_umos": "",
                }
            ],
        }
    )

    repo = plugin._load_repo_configs()[0]
    assert repo.target_mode == "specific"
    assert plugin._resolve_repo_targets(repo) == []


def test_subscribing_to_inherited_repo_preserves_existing_global_recipients():
    first = "default:GroupMessage:100"
    second = "default:GroupMessage:200"
    plugin = make_plugin(
        {
            "default_targets": [{"umo": first, "enabled": True}],
            "repositories": [{"name": "owner/repo", "enabled": True}],
        }
    )

    assert plugin._ensure_repo_subscription("owner/repo", second)
    repo = plugin._load_repo_configs()[0]
    assert repo.target_mode == "specific"
    assert set(repo.target_umos) == {first, second}


def test_subscribing_to_inherited_repo_preserves_disabled_global_recipients():
    enabled = "default:GroupMessage:100"
    disabled = "default:GroupMessage:200"
    added = "default:GroupMessage:300"
    plugin = make_plugin(
        {
            "default_targets": [
                {"umo": enabled, "enabled": True},
                {"umo": disabled, "enabled": False},
            ],
            "repositories": [{"name": "owner/repo", "target_mode": "default"}],
        }
    )

    assert plugin._ensure_repo_subscription("owner/repo", added)
    repo = plugin._load_repo_configs()[0]

    assert repo.target_mode == "specific"
    assert set(repo.target_umos) == {enabled, disabled, added}
    assert {target.umo for target in plugin._resolve_repo_targets(repo)} == {enabled, added}


def test_unsubscribing_from_inherited_repo_retains_other_disabled_targets():
    removed = "default:GroupMessage:100"
    disabled = "default:GroupMessage:200"
    plugin = make_plugin(
        {
            "default_targets": [
                {"umo": removed, "enabled": True},
                {"umo": disabled, "enabled": False},
            ],
            "repositories": [{"name": "owner/repo", "target_mode": "default"}],
        }
    )

    assert plugin._remove_repo_subscription("owner/repo", removed)
    repo = plugin._load_repo_configs()[0]

    assert repo.target_mode == "specific"
    assert repo.target_umos == [disabled]


def test_branch_change_uses_a_fresh_commit_cursor():
    old_sha = "a" * 40
    new_sha = "b" * 40
    plugin = make_plugin({"skip_initial_history": True, "changelog_cache_ttl_seconds": 900})
    plugin._client = FakeGitHub(commits=[{"sha": new_sha, "commit": {}}])
    state = {
        "last_commit_sha": old_sha,
        "last_seen_branch": "main",
        "commit_cursors": {"main": old_sha},
    }
    repo = main.RepoConfig(name="owner/repo", changelog_enabled=False)

    notice = asyncio.run(
        plugin._build_commit_notification(
            repo,
            state,
            branch="feature",
            default_branch="main",
            repo_html_url="https://github.com/owner/repo",
            manual=False,
        )
    )

    assert notice is None
    assert state["commit_cursors"]["feature"] == new_sha
    assert state["commit_cursors"]["main"] == old_sha


def test_commit_page_size_is_capped_at_github_limit():
    plugin = make_plugin({"max_commits_per_check": 500, "skip_initial_history": False})
    plugin._client = FakeGitHub(commits=[{"sha": "new", "commit": {}}])
    repo = main.RepoConfig(name="owner/repo", changelog_enabled=False)

    notice = asyncio.run(
        plugin._build_commit_notification(
            repo,
            {},
            branch="main",
            default_branch="main",
            repo_html_url="https://github.com/owner/repo",
            manual=True,
        )
    )

    assert notice is not None
    assert plugin._client.per_page == 100


def test_commit_cursor_paginates_and_advances_in_bounded_batches():
    plugin = make_plugin(
        {
            "max_commits_per_check": 2,
            "skip_initial_history": False,
            "changelog_enabled": False,
        }
    )
    pages = {
        1: [{"sha": "c6", "commit": {}}, {"sha": "c5", "commit": {}}],
        2: [{"sha": "c4", "commit": {}}, {"sha": "c3", "commit": {}}],
        3: [
            {"sha": "c2", "commit": {}},
            {"sha": "c1", "commit": {}},
            {"sha": "old", "commit": {}},
        ],
    }
    plugin._client = FakeGitHub(commit_pages=pages)
    state = {"last_commit_sha": "old", "last_seen_branch": "main", "commit_cursors": {"main": "old"}}
    repo = main.RepoConfig(name="owner/repo", changelog_enabled=False)

    first = asyncio.run(
        plugin._build_commit_notification(
            repo,
            state,
            branch="main",
            default_branch="main",
            repo_html_url="https://github.com/owner/repo",
            manual=False,
        )
    )
    assert first is not None
    assert [commit["sha"] for commit in first.commits] == ["c1", "c2"]
    assert first.latest_sha == "c2"
    assert plugin._client.commit_requests == [
        ("main", 2, 1),
        ("c6", 2, 2),
        ("c6", 2, 3),
    ]

    state["commit_cursors"]["main"] = first.latest_sha
    state["last_commit_sha"] = first.latest_sha
    plugin._client.commit_requests.clear()
    second = asyncio.run(
        plugin._build_commit_notification(
            repo,
            state,
            branch="main",
            default_branch="main",
            repo_html_url="https://github.com/owner/repo",
            manual=False,
        )
    )

    assert second is not None
    assert [commit["sha"] for commit in second.commits] == ["c3", "c4"]
    assert second.latest_sha == "c4"


def test_commit_cursor_page_limit_reports_error_without_advancing(monkeypatch):
    monkeypatch.setattr(main, "MAX_COMMIT_PAGES_PER_CHECK", 2)
    plugin = make_plugin({"max_commits_per_check": 1, "skip_initial_history": False})
    plugin._client = FakeGitHub(
        commit_pages={
            1: [{"sha": "new", "commit": {}}],
            2: [{"sha": "older", "commit": {}}],
        }
    )
    state = {"last_commit_sha": "old", "last_seen_branch": "main", "commit_cursors": {"main": "old"}}

    try:
        asyncio.run(
            plugin._build_commit_notification(
                main.RepoConfig(name="owner/repo", changelog_enabled=False),
                state,
                branch="main",
                default_branch="main",
                repo_html_url="https://github.com/owner/repo",
                manual=False,
            )
        )
    except RuntimeError as exc:
        assert "within 2 pages" in str(exc)
    else:
        raise AssertionError("expected the page limit to report an unresolved cursor")

    assert state["commit_cursors"]["main"] == "old"
    assert state["last_commit_sha"] == "old"
    assert plugin._client.commit_requests == [("main", 1, 1), ("new", 1, 2)]


def test_multiple_releases_between_checks_are_returned_in_order():
    plugin = make_plugin({"skip_initial_history": False, "changelog_enabled": False})
    plugin._client = FakeGitHub(
        releases=[
            {"id": 3, "tag_name": "v3"},
            {"id": 2, "tag_name": "v2"},
            {"id": 1, "tag_name": "v1"},
        ]
    )

    notices = asyncio.run(
        plugin._build_release_notifications(
            main.RepoConfig(name="owner/repo", changelog_enabled=False),
            {"last_release_id": "1"},
            branch="main",
            repo_html_url="https://github.com/owner/repo",
            manual=False,
        )
    )

    assert [notice.release_id for notice in notices] == ["2", "3"]


def test_failed_delivery_is_persisted_and_retried(tmp_path):
    umo = "default:GroupMessage:100"
    plugin = make_plugin(
        {
            "repositories": [{"name": "owner/repo", "enabled": True}],
            "default_targets": [],
        }
    )
    plugin.context = FakeContext([False, True])
    plugin._state_file = tmp_path / "state.json"
    plugin._state["outbox"] = [
        {
            "id": "owner/repo:commit:abc",
            "repo": "owner/repo",
            "message": "new commit",
            "targets": [{"umo": umo, "enabled": True, "mention_all": False, "prefix": ""}],
            "sent_targets": [],
            "attempts": {},
            "retry_at": {},
        }
    ]

    async def run():
        await plugin._deliver_outbox()
        assert len(plugin._state["outbox"]) == 1
        assert plugin._state["outbox"][0]["attempts"][umo] == 1
        plugin._state["outbox"][0]["retry_at"][umo] = 0
        await plugin._deliver_outbox()

    asyncio.run(run())

    assert plugin._state["outbox"] == []
    assert len(plugin.context.sent) == 2
    assert json.loads(plugin._state_file.read_text(encoding="utf-8"))["outbox"] == []


def test_changelog_reads_inline_api_content_without_download_host():
    requests = []

    async def handler(request):
        requests.append(request)
        payload = {
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(b"# Changes\n- Added feature\n").decode(),
            "size": 26,
        }
        return httpx.Response(200, json=payload)

    async def run():
        client = main.GitHubApiClient(
            base_url="https://api.github.com",
            token="test-token",
            timeout_seconds=5,
            transport=httpx.MockTransport(handler),
        )
        try:
            text = await client.get_text_file_if_exists("owner/repo", "CHANGELOG.md", branch="main")
        finally:
            await client.close()
        return text

    result = asyncio.run(run())

    assert result == "# Changes\n- Added feature\n"
    assert len(requests) == 1
    assert str(requests[0].url.host) == "api.github.com"
    assert requests[0].headers["Authorization"] == "Bearer test-token"


def test_dashboard_payload_never_returns_github_token():
    plugin = make_plugin({"github_token": "private-test-token", "repositories": []})
    plugin._state = {"repos": {}, "outbox": [], "events": [], "status": {}}

    payload = plugin._build_dashboard_payload()

    assert payload["settings"]["github_token_configured"] is True
    assert "github_token" not in payload["settings"]
    assert "private-test-token" not in json.dumps(payload)


def test_plugin_registers_dashboard_routes(monkeypatch, tmp_path):
    class RouteContext:
        def __init__(self):
            self.routes = []

        def register_web_api(self, route, handler, methods, description):
            self.routes.append((route, handler, methods, description))

    monkeypatch.setattr(main.StarTools, "get_data_dir", staticmethod(lambda _: tmp_path))
    context = RouteContext()
    main.GitHubRepoWatchPlugin(context, Config({"enabled": True}))

    assert [route[0] for route in context.routes] == [
        "/astrbot_plugin_github_repo_watch/page/dashboard",
        "/astrbot_plugin_github_repo_watch/page/repositories",
        "/astrbot_plugin_github_repo_watch/page/targets",
        "/astrbot_plugin_github_repo_watch/page/settings",
        "/astrbot_plugin_github_repo_watch/page/check",
    ]


def test_dashboard_web_api_returns_summary_without_token():
    plugin = make_plugin({"github_token": "private-test-token", "repositories": []})
    app = Quart("github-repo-watch-test")
    app.add_url_rule("/dashboard", view_func=plugin.web_dashboard, methods=["GET"])

    async def run():
        response = await app.test_client().get("/dashboard")
        return await response.get_json()

    payload = asyncio.run(run())

    assert payload["settings"]["github_token_configured"] is True
    assert "private-test-token" not in json.dumps(payload)


def test_web_repository_update_preserves_custom_fields(tmp_path):
    plugin = make_plugin(
        {
            "repositories": [
                {
                    "name": "owner/repo",
                    "enabled": True,
                    "target_mode": "default",
                    "target_umos": "",
                    "include_commit_diff_url": False,
                    "changelog_paths": "docs/RELEASES.md\nHISTORY.md",
                    "silent_on_empty_target": False,
                }
            ]
        }
    )
    plugin._state_file = tmp_path / "state.json"
    plugin._client = FakeGitHub()

    async def no_op():
        return None

    plugin._ensure_client_fresh = no_op
    plugin._ensure_started = no_op
    app = Quart("github-repo-watch-update-test")
    app.add_url_rule("/repositories", view_func=plugin.web_repositories, methods=["POST"])

    async def run():
        async with app.test_client() as client:
            response = await client.post(
                "/repositories",
                json={
                    "action": "upsert",
                    "name": "owner/repo",
                    "branch": "main",
                    "enabled": True,
                    "watch_commits": True,
                    "watch_releases": True,
                    "changelog_enabled": True,
                    "target_mode": "default",
                },
            )
            assert response.status_code == 200

    asyncio.run(run())

    repo = plugin.config["repositories"][0]
    assert repo["include_commit_diff_url"] is False
    assert repo["changelog_paths"] == "docs/RELEASES.md\nHISTORY.md"
    assert repo["silent_on_empty_target"] is False


def test_web_target_update_preserves_mention_and_prefix(tmp_path):
    umo = "default:GroupMessage:100"
    plugin = make_plugin(
        {
            "default_targets": [
                {
                    "__template_key": "target",
                    "umo": umo,
                    "enabled": True,
                    "mention_all": True,
                    "prefix": "[Repo Watch]",
                }
            ]
        }
    )
    plugin._state_file = tmp_path / "state.json"
    app = Quart("github-repo-watch-target-update-test")
    app.add_url_rule("/targets", view_func=plugin.web_targets, methods=["POST"])

    async def run():
        async with app.test_client() as client:
            response = await client.post("/targets", json={"action": "upsert", "umo": umo, "enabled": False})
            assert response.status_code == 200

    asyncio.run(run())

    target = plugin.config["default_targets"][0]
    assert target["enabled"] is False
    assert target["mention_all"] is True
    assert target["prefix"] == "[Repo Watch]"


def test_concurrent_repo_delete_does_not_invalidate_pending_update_index(tmp_path):
    plugin = make_plugin(
        {
            "repositories": [
                {"name": "owner/first", "target_mode": "specific", "target_umos": ""},
                {"name": "owner/second", "target_mode": "specific", "target_umos": ""},
            ]
        }
    )
    plugin._state_file = tmp_path / "state.json"
    validation_started = asyncio.Event()
    allow_validation = asyncio.Event()

    class DelayedGitHub:
        async def get_repo(self, name):
            validation_started.set()
            await allow_validation.wait()
            return {}

    plugin._client = DelayedGitHub()

    async def no_op():
        return None

    plugin._ensure_client_fresh = no_op
    plugin._ensure_started = no_op
    app = Quart("github-repo-watch-concurrency-test")
    app.add_url_rule("/repositories", view_func=plugin.web_repositories, methods=["POST"])

    async def run():
        async with app.test_client() as client:
            update = asyncio.create_task(
                client.post(
                    "/repositories",
                    json={
                        "action": "upsert",
                        "name": "owner/second",
                        "branch": "feature",
                        "enabled": True,
                        "watch_commits": True,
                        "watch_releases": True,
                        "target_mode": "specific",
                    },
                )
            )
            await asyncio.wait_for(validation_started.wait(), timeout=2)
            delete = await client.post("/repositories", json={"action": "delete", "name": "owner/first"})
            assert delete.status_code == 200
            allow_validation.set()
            update_response = await asyncio.wait_for(update, timeout=2)
            assert update_response.status_code == 200

    asyncio.run(run())

    assert [repo["name"] for repo in plugin.config["repositories"]] == ["owner/second"]
    assert plugin.config["repositories"][0]["branch"] == "feature"


def test_web_target_change_waits_for_check_cycle(tmp_path):
    umo = "default:GroupMessage:100"
    plugin = make_plugin(
        {
            "repositories": [{"name": "owner/repo", "target_mode": "specific", "target_umos": umo}],
            "default_targets": [{"umo": umo, "enabled": True}],
        }
    )
    plugin._state_file = tmp_path / "state.json"
    plugin._client = FakeGitHub()
    check_started = asyncio.Event()
    finish_check = asyncio.Event()

    async def no_op():
        return None

    async def delayed_check(repo, *, manual):
        check_started.set()
        await finish_check.wait()
        return {"summary": repo.name, "commit_notice_count": 0, "release_notice_count": 0}

    plugin._ensure_client_fresh = no_op
    plugin._check_repo = delayed_check
    app = Quart("github-repo-watch-cycle-lock-test")
    app.add_url_rule("/targets", view_func=plugin.web_targets, methods=["POST"])

    async def run():
        async with app.test_client() as client:
            cycle = asyncio.create_task(plugin._run_check_cycle(manual=True))
            await asyncio.wait_for(check_started.wait(), timeout=2)
            update = asyncio.create_task(client.post("/targets", json={"action": "delete", "umo": umo}))
            done, _ = await asyncio.wait({update}, timeout=0.05)
            assert not done
            assert plugin.config["default_targets"]
            finish_check.set()
            await asyncio.wait_for(cycle, timeout=2)
            response = await asyncio.wait_for(update, timeout=2)
            assert response.status_code == 200

    asyncio.run(run())

    assert plugin.config["default_targets"] == []
