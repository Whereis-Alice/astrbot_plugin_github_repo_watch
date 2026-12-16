from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import AtAll
from astrbot.api.star import Context, Star
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.star_tools import StarTools
from quart import jsonify, request

STATE_FILE_NAME = "state.json"
DEFAULT_CHANGELOG_CANDIDATES = [
    "CHANGELOG.md",
    "CHANGELOG",
    "changelog.md",
    "docs/CHANGELOG.md",
    "RELEASE_NOTES.md",
]
DEFAULT_POLL_INTERVAL = 300
DEFAULT_TIMEOUT = 20
DEFAULT_MAX_COMMITS = 10
MAX_COMMIT_PAGES_PER_CHECK = 20
MAX_CHANGELOG_FILE_BYTES = 1_000_000


@dataclass
class TargetConfig:
    umo: str
    enabled: bool = True
    mention_all: bool = False
    prefix: str = ""


@dataclass
class RepoConfig:
    name: str
    enabled: bool = True
    branch: str = ""
    watch_commits: bool = True
    watch_releases: bool = True
    include_commit_diff_url: bool = True
    changelog_enabled: bool = True
    changelog_paths: list[str] = field(default_factory=list)
    target_umos: list[str] = field(default_factory=list)
    target_mode: str = "default"
    silent_on_empty_target: bool = True


@dataclass
class CommitNotification:
    repo_full_name: str
    branch: str
    default_branch: str
    commits: list[dict[str, Any]]
    compare_url: str = ""
    changelog_text: str = ""
    latest_sha: str = ""


@dataclass
class ReleaseNotification:
    repo_full_name: str
    release_name: str
    tag_name: str
    published_at: str
    html_url: str
    body: str
    prerelease: bool
    draft: bool
    changelog_text: str = ""
    release_id: str = ""


class GitHubApiClient:
    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_seconds: int,
        debug_logger: Callable[..., None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "astrbot-plugin-github-repo-watch",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout_seconds,
            follow_redirects=True,
            transport=transport,
        )
        self._debug_logger = debug_logger
        self._last_rate_limit: dict[str, Any] | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def get_repo(self, repo_full_name: str) -> dict[str, Any]:
        return await self._get_json(f"/repos/{repo_full_name}")

    async def list_commits(
        self,
        repo_full_name: str,
        *,
        branch: str,
        per_page: int,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        params = {"per_page": min(100, max(1, per_page)), "page": max(1, page)}
        if branch:
            params["sha"] = branch
        return await self._get_json(f"/repos/{repo_full_name}/commits", params=params)

    async def list_releases(
        self,
        repo_full_name: str,
        *,
        per_page: int = 100,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        return await self._get_json(
            f"/repos/{repo_full_name}/releases",
            params={"per_page": min(100, max(1, per_page)), "page": max(1, page)},
        )

    async def get_text_file_if_exists(
        self,
        repo_full_name: str,
        path: str,
        *,
        branch: str,
    ) -> str | None:
        params: dict[str, str] = {}
        if branch:
            params["ref"] = branch
        safe_path = quote(path, safe="/")
        response = await self._request(
            "GET",
            f"/repos/{repo_full_name}/contents/{safe_path}",
            params=params,
        )
        if response.status_code == 404:
            self._debug(
                "github content missing repo=%s path=%s branch=%s",
                repo_full_name,
                path,
                branch,
            )
            return None
        response.raise_for_status()
        payload = response.json()
        if payload.get("type") != "file":
            self._debug(
                "github content is not file repo=%s path=%s payload_type=%s",
                repo_full_name,
                path,
                payload.get("type"),
            )
            return None
        content = payload.get("content")
        size = self._safe_int(payload.get("size")) or 0
        if size > MAX_CHANGELOG_FILE_BYTES:
            self._debug("github content exceeds changelog limit repo=%s path=%s size=%s", repo_full_name, path, size)
            return None
        if payload.get("encoding") == "base64" and content:
            try:
                return base64.b64decode(content, validate=False).decode("utf-8-sig", errors="replace")
            except (ValueError, UnicodeDecodeError):
                self._debug("github content decode failed repo=%s path=%s", repo_full_name, path)
                return None

        blob_sha = payload.get("sha")
        if blob_sha:
            blob = await self._get_json(f"/repos/{repo_full_name}/git/blobs/{blob_sha}")
            if blob.get("encoding") == "base64" and blob.get("content"):
                try:
                    return base64.b64decode(blob["content"], validate=False).decode(
                        "utf-8-sig", errors="replace"
                    )
                except (ValueError, UnicodeDecodeError):
                    self._debug("github blob decode failed repo=%s path=%s", repo_full_name, path)
                    return None

        if not content:
            self._debug(
                "github content omitted inline body repo=%s path=%s",
                repo_full_name,
                path,
            )
            return None
        return None

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._request("GET", path, params=params)
        response.raise_for_status()
        return response.json()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._debug(
            "github request method=%s url=%s params=%s",
            method,
            url,
            kwargs.get("params"),
        )
        response = await self._client.request(method, url, **kwargs)
        limit = response.headers.get("X-RateLimit-Limit")
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")
        if limit or remaining or reset:
            self._last_rate_limit = {
                "limit": self._safe_int(limit),
                "remaining": self._safe_int(remaining),
                "reset_at": self._rate_reset_iso(reset),
            }
        self._debug(
            "github response status=%s url=%s remaining=%s reset=%s",
            response.status_code,
            str(response.request.url),
            response.headers.get("X-RateLimit-Remaining"),
            response.headers.get("X-RateLimit-Reset"),
        )
        if response.status_code >= 400:
            self._debug(
                "github error body status=%s url=%s body=%s",
                response.status_code,
                str(response.request.url),
                self._truncate_debug_text(response.text),
            )
        return response

    def rate_limit_status(self) -> dict[str, Any] | None:
        return dict(self._last_rate_limit) if self._last_rate_limit else None

    def _safe_int(self, value: str | None) -> int | None:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _rate_reset_iso(self, value: str | None) -> str | None:
        timestamp = self._safe_int(value)
        if timestamp is None:
            return None
        return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()

    def _debug(self, message: str, *args: Any) -> None:
        if self._debug_logger:
            self._debug_logger(message, *args)

    def _truncate_debug_text(self, text: str, max_length: int = 1200) -> str:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(normalized) <= max_length:
            return normalized
        return normalized[: max(0, max_length - 3)] + "..."


class GitHubRepoWatchPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config or AstrBotConfig()
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._run_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._state: dict[str, Any] = {
            "repos": {},
            "subscriptions": {},
            "outbox": [],
            "events": [],
            "status": {},
        }
        self._client: GitHubApiClient | None = None
        self._client_signature: tuple[str, str, int] | None = None
        self._changelog_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, str | None, str | None]] = {}
        self._data_dir = StarTools.get_data_dir("astrbot_plugin_github_repo_watch")
        self._state_file = self._data_dir / STATE_FILE_NAME
        self._register_web_apis()

    def _register_web_apis(self) -> None:
        register = getattr(self.context, "register_web_api", None)
        if not callable(register):
            logger.warning("github repo watch dashboard APIs are unavailable in this AstrBot version")
            return
        route_prefix = "/astrbot_plugin_github_repo_watch/page"
        routes = [
            ("dashboard", self.web_dashboard, ["GET"], "Get GitHub Repo Watch dashboard data"),
            ("repositories", self.web_repositories, ["POST"], "Manage monitored repositories"),
            ("targets", self.web_targets, ["POST"], "Manage notification targets"),
            ("settings", self.web_settings, ["POST"], "Update polling settings"),
            ("check", self.web_check, ["POST"], "Run a manual repository check"),
        ]
        for path, handler, methods, description in routes:
            register(f"{route_prefix}/{path}", handler, methods, description)

    async def initialize(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._migrate_legacy_config_if_needed()
        await self._load_state()
        await self._recreate_client()
        if self._bool("enabled", True):
            self._start_background_task()
        self._debug(
            "plugin initialized data_dir=%s state_file=%s enabled=%s poll_interval=%s repos=%s targets=%s",
            self._data_dir,
            self._state_file,
            self._bool("enabled", True),
            self._poll_interval_seconds(),
            len(self._load_repo_configs()),
            len(self._load_targets()),
        )

    async def web_dashboard(self):
        return jsonify(self._build_dashboard_payload())

    async def web_repositories(self):
        payload = await request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求内容必须是 JSON 对象。"}), 400
        action = str(payload.get("action") or "").strip().lower()
        name = self._normalize_repo_name(payload.get("name"))
        if not name:
            return jsonify({"ok": False, "error": "仓库名格式应为 owner/repo。"}), 400

        if action not in {"upsert", "delete"}:
            return jsonify({"ok": False, "error": "action 仅支持 upsert 或 delete。"}), 400

        target_mode = str(payload.get("target_mode") or "default").strip().lower()
        if target_mode not in {"default", "specific"}:
            return jsonify({"ok": False, "error": "推送范围无效。"}), 400
        target_umos = self._normalize_target_umos(payload.get("target_umos"))
        if target_mode == "specific" and len(target_umos) > 100:
            return jsonify({"ok": False, "error": "单仓库最多配置 100 个推送会话。"}), 400

        if action == "upsert":
            await self._ensure_client_fresh()
            assert self._client is not None
            try:
                await self._client.get_repo(name)
            except httpx.HTTPStatusError as exc:
                return jsonify({"ok": False, "error": self._format_http_error(exc)}), 400
            except (httpx.RequestError, ValueError):
                logger.exception("failed to validate repository %s", name)
                return jsonify({"ok": False, "error": "无法连接 GitHub，请稍后重试。"}), 502

        async with self._config_lock:
            repositories = self.config.setdefault("repositories", [])
            index = next(
                (
                    i
                    for i, item in enumerate(repositories)
                    if isinstance(item, dict) and self._normalize_repo_name(item.get("name")) == name
                ),
                None,
            )
            if action == "delete":
                if index is None:
                    return jsonify({"ok": False, "error": f"仓库 {name} 不存在。"}), 404
                repositories.pop(index)
                self._state.setdefault("repos", {}).pop(name, None)
                self._state["outbox"] = [item for item in self._state.get("outbox", []) if item.get("repo") != name]
                for event in self._state.get("events", []):
                    if event.get("repo") == name and event.get("status") in {"pending", "retrying"}:
                        event["status"] = "cancelled"
                self.config.save_config()
                await self._save_state()
                return jsonify({"ok": True, "message": f"已移除 {name}。"})

            if index is None and len(repositories) >= self._max_repositories():
                return jsonify({"ok": False, "error": f"已达到仓库上限 {self._max_repositories()}。"}), 400

            is_new = index is None
            repo_item = repositories[index] if index is not None else {
                "__template_key": "repo",
                "include_commit_diff_url": True,
                "changelog_paths": "\n".join(DEFAULT_CHANGELOG_CANDIDATES),
                "silent_on_empty_target": True,
            }
            repo_item.update(
                {
                    "__template_key": "repo",
                    "name": name,
                    "enabled": self._payload_bool(payload, "enabled", True),
                    "branch": str(payload.get("branch") or "").strip(),
                    "watch_commits": self._payload_bool(payload, "watch_commits", True),
                    "watch_releases": self._payload_bool(payload, "watch_releases", True),
                    "changelog_enabled": self._payload_bool(payload, "changelog_enabled", True),
                    "target_mode": target_mode,
                    "target_umos": "\n".join(target_umos),
                }
            )
            if is_new:
                repositories.append(repo_item)
            self.config.save_config()
            configured_repo = next(
                (repo for repo in self._load_repo_configs(include_disabled=True) if repo.name == name),
                None,
            )
            if configured_repo:
                if configured_repo.target_mode == "default":
                    allowed_targets = {target.umo for target in self._load_all_targets()}
                else:
                    allowed_targets = set(configured_repo.target_umos)
                self._prune_outbox_repo_targets(name, allowed_targets)
                await self._save_state()

        await self._ensure_started()
        return jsonify({"ok": True, "message": f"已保存 {name}。"})

    async def web_targets(self):
        payload = await request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求内容必须是 JSON 对象。"}), 400
        action = str(payload.get("action") or "").strip().lower()
        umo = self._normalize_umo(payload.get("umo"))
        if not umo:
            return jsonify({"ok": False, "error": "请输入有效的会话 UMO。"}), 400
        if action not in {"upsert", "delete"}:
            return jsonify({"ok": False, "error": "action 仅支持 upsert 或 delete。"}), 400
        async with self._config_lock:
            targets = self.config.setdefault("default_targets", [])
            index = next(
                (
                    i
                    for i, item in enumerate(targets)
                    if self._target_item_umo(item) == umo
                ),
                None,
            )
            if action == "delete":
                if index is None:
                    return jsonify({"ok": False, "error": "推送会话不存在。"}), 404
                targets.pop(index)
                for repo in self._load_repo_configs(include_disabled=True):
                    if repo.target_mode == "default":
                        self._prune_outbox_target(repo.name, umo)
            else:
                if index is None:
                    target = {"__template_key": "target", "umo": umo, "enabled": self._payload_bool(payload, "enabled", True)}
                    targets.append(target)
                else:
                    existing = targets[index]
                    if isinstance(existing, dict):
                        updated = dict(existing)
                        updated.update({"umo": umo, "enabled": self._payload_bool(payload, "enabled", True)})
                        updated.setdefault("__template_key", "target")
                        targets[index] = updated
                    else:
                        targets[index] = {
                            "__template_key": "target",
                            "umo": umo,
                            "enabled": self._payload_bool(payload, "enabled", True),
                        }
            self.config.save_config()
            await self._save_state()
        return jsonify({"ok": True, "message": "推送会话已更新。"})

    async def web_settings(self):
        payload = await request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求内容必须是 JSON 对象。"}), 400
        async with self._config_lock:
            enabled = self._payload_bool(payload, "enabled", self._bool("enabled", True))
            interval = max(60, min(86400, self._payload_int(payload, "poll_interval_seconds", self._poll_interval_seconds())))
            self.config["enabled"] = enabled
            self.config["poll_interval_seconds"] = interval
            self.config.save_config()
            if enabled:
                await self._stop_background_task()
                self._start_background_task()
            else:
                await self._stop_background_task()
        return jsonify({"ok": True, "message": "监控设置已更新。"})

    async def web_check(self):
        await self._ensure_client_fresh()
        result = await self._run_check_cycle(manual=True)
        return jsonify({"ok": not result["errors"], "result": result})

    def _build_dashboard_payload(self) -> dict[str, Any]:
        repos = self._load_repo_configs(include_disabled=True)
        targets = self._load_all_targets()
        status = self._state.get("status", {})
        outbox = self._state.get("outbox", [])
        pending_by_repo: dict[str, int] = {}
        for item in outbox:
            pending_by_repo[item.get("repo", "")] = pending_by_repo.get(item.get("repo", ""), 0) + 1

        default_targets = {target.umo for target in targets if target.enabled}
        subscribed_count = sum(
            len(repo.target_umos) if repo.target_mode == "specific" else len(default_targets)
            for repo in repos
        )
        last_check_at = status.get("last_check_at")
        next_check_in = self._poll_interval_seconds()
        next_check_at = self._parse_datetime(status.get("next_check_at"))
        if next_check_at:
            next_check_in = max(0, int((next_check_at - datetime.now(UTC)).total_seconds()))
        elif last_check_at:
            last_dt = self._parse_datetime(last_check_at)
            if last_dt:
                next_check_in = max(0, int(self._poll_interval_seconds() - (datetime.now(UTC) - last_dt).total_seconds()))

        repository_data = []
        for repo in repos:
            repo_state = self._get_repo_state(repo.name)
            cursor = repo_state.get("commit_cursors", {}).get(repo.branch or repo_state.get("last_seen_branch", ""), "")
            if not cursor:
                cursor = repo_state.get("last_commit_sha", "")
            repository_data.append(
                {
                    "name": repo.name,
                    "enabled": repo.enabled,
                    "branch": repo.branch,
                    "watch_commits": repo.watch_commits,
                    "watch_releases": repo.watch_releases,
                    "changelog_enabled": repo.changelog_enabled,
                    "target_mode": repo.target_mode,
                    "target_umos": repo.target_umos,
                    "last_commit_at": repo_state.get("last_commit_at", ""),
                    "last_release": repo_state.get("last_release_tag", ""),
                    "last_seen_sha": cursor,
                    "pending_notifications": pending_by_repo.get(repo.name, 0),
                }
            )

        return {
            "summary": {
                "repositories": len(repos),
                "targets": sum(1 for target in targets if target.enabled),
                "subscribed": subscribed_count,
                "pending": len(outbox),
                "last_check_at": last_check_at or "",
                "next_check_in": next_check_in,
                "status": "running" if self._task is not None and not self._task.done() else "stopped",
                "error": status.get("last_error", ""),
                "rate_limit": self._client.rate_limit_status() if self._client else status.get("rate_limit"),
            },
            "settings": {
                "enabled": self._bool("enabled", True),
                "poll_interval_seconds": self._poll_interval_seconds(),
                "github_token_configured": bool(self._text("github_token", "").strip()),
            },
            "targets": [asdict(target) for target in targets],
            "repositories": repository_data,
            "recent_events": list(reversed(self._state.get("events", [])[-30:])),
        }

    async def terminate(self) -> None:
        self._debug("plugin terminate requested")
        await self._stop_background_task()
        if self._client:
            await self._client.close()
            self._client = None
            self._debug("http client closed")

    @filter.command("当前会话", alias=["ghwatchumo"])
    async def ghwatchumo(self, event: AstrMessageEvent):
        """查看当前会话 UMO"""
        yield event.plain_result(
            "当前会话 UMO:\n"
            f"{event.unified_msg_origin}\n\n"
            "可直接复制到插件配置的推送会话 UMO 中。"
        )

    @filter.command("监控状态", alias=["ghwatchstatus", "仓库状态"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchstatus(self, event: AstrMessageEvent):
        """查看 GitHub 监控插件状态"""
        repos = self._load_repo_configs()
        targets = self._load_targets()
        task_running = self._task is not None and not self._task.done()
        lines = [
            f"启用状态: {'开启' if self._bool('enabled', True) else '关闭'}",
            f"后台任务: {'运行中' if task_running else '未运行'}",
            f"调试模式: {'开启' if self._debug_enabled() else '关闭'}",
            f"轮询间隔: {self._poll_interval_seconds()} 秒",
            f"仓库数量: {len(repos)}",
            f"推送会话数量: {len(targets)}",
            f"待处理通知: {len(self._state.get('outbox', []))}",
        ]
        status = self._state.get("status", {})
        if status.get("last_check_at"):
            lines.append(f"最近检查: {self._format_iso_datetime(str(status['last_check_at']))}")
        rate_limit = self._client.rate_limit_status() if self._client else status.get("rate_limit")
        if rate_limit and rate_limit.get("remaining") is not None:
            lines.append(f"GitHub API 剩余额度: {rate_limit['remaining']}/{rate_limit.get('limit') or '?'}")
        if status.get("last_error"):
            lines.extend(["", "最近错误:", self._truncate_text(str(status["last_error"]), 600)])
        if repos:
            lines.append("")
            lines.append("仓库列表:")
            for repo in repos:
                lines.append(
                    f"- {repo.name} | commits={'on' if repo.watch_commits else 'off'} | "
                    f"releases={'on' if repo.watch_releases else 'off'} | "
                    f"changelog={'on' if repo.changelog_enabled else 'off'}"
                )
        yield event.plain_result("\n".join(lines))

    @filter.command("检查更新", alias=["ghwatchcheck", "立即检查"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchcheck(self, event: AstrMessageEvent):
        """立即执行一次 GitHub 仓库检查"""
        await self._ensure_client_fresh()
        result = await self._run_check_cycle(manual=True)
        if result["errors"]:
            yield event.plain_result(
                "本次检查已完成，但存在异常：\n" + "\n".join(result["errors"])
            )
            return
        return

    @filter.command("测试推送", alias=["ghwatchtest"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchtest(self, event: AstrMessageEvent):
        """向当前会话发送测试通知"""
        target = self._target_from_umo(event.unified_msg_origin)
        ok = await self._send_chain_to_target(
            target,
            self._build_text_chain(
                target,
                "GitHub Repo Watch 测试通知\n这条消息说明插件可以正常主动推送到当前会话。",
            ),
        )
        if ok:
            yield event.plain_result("测试通知已发送到当前会话。")
        else:
            yield event.plain_result("测试通知发送失败，请查看后台日志。")

    @filter.command("订阅", alias=["ghwatchsub"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchsub(self, event: AstrMessageEvent):
        """在当前会话快捷订阅一个仓库"""
        repo_name = self._extract_command_args(event.message_str, ["订阅", "ghwatchsub"])
        repo_name = self._normalize_repo_name(repo_name)
        if not repo_name:
            yield event.plain_result("用法：/订阅 owner/repo，例如 /订阅 AstrBotDevs/AstrBot")
            return

        if self._is_repo_subscribed_for_umo(repo_name, event.unified_msg_origin):
            yield event.plain_result(f"当前会话已经订阅过仓库 {repo_name}。")
            return

        await self._ensure_client_fresh()
        assert self._client is not None
        try:
            await self._client.get_repo(repo_name)
        except httpx.HTTPStatusError as exc:
            yield event.plain_result(f"无法订阅 {repo_name}：{self._format_http_error(exc)}")
            return
        except (httpx.RequestError, ValueError):
            logger.exception("failed to validate repository %s", repo_name)
            yield event.plain_result(f"无法验证仓库 {repo_name}，请稍后重试。")
            return

        async with self._config_lock:
            limit_reached = False
            if self._is_repo_subscribed_for_umo(repo_name, event.unified_msg_origin):
                repo_changed = False
                already_subscribed = True
            elif not self._repo_exists_in_config(repo_name) and len(self.config.get("repositories") or []) >= self._max_repositories():
                repo_changed = False
                already_subscribed = False
                limit_reached = True
            else:
                already_subscribed = False
                limit_reached = False
                repo_changed = self._ensure_repo_subscription(repo_name, event.unified_msg_origin)
                if repo_changed:
                    self.config.save_config()

        if limit_reached:
            yield event.plain_result(f"已达到仓库上限 {self._max_repositories()}，请先移除其他仓库。")
            return
        if already_subscribed:
            yield event.plain_result(f"当前会话已经订阅过仓库 {repo_name}。")
            return
        if repo_changed:
            await self._ensure_started()

        yield event.plain_result(
            f"已将当前会话订阅到仓库 {repo_name}。\n"
            "后续提交和 Release 更新会推送到这里。"
        )

    @filter.command("退订", alias=["ghwatchunsub", "取消订阅"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchunsub(self, event: AstrMessageEvent):
        """取消当前会话对某个仓库的订阅"""
        repo_name = self._extract_command_args(event.message_str, ["退订", "取消订阅", "ghwatchunsub"])
        repo_name = self._normalize_repo_name(repo_name)
        if not repo_name:
            yield event.plain_result("用法：/退订 owner/repo")
            return

        async with self._config_lock:
            removed = self._remove_repo_subscription(repo_name, event.unified_msg_origin)
            if removed:
                self.config.save_config()
                self._prune_outbox_target(repo_name, event.unified_msg_origin)
                await self._save_state()
        if removed:
            yield event.plain_result(f"已取消当前会话对仓库 {repo_name} 的订阅。")
            return
        yield event.plain_result(f"当前会话未订阅仓库 {repo_name}。")

    @filter.command("订阅列表", alias=["ghwatchsubs", "我的订阅"])
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def ghwatchsubs(self, event: AstrMessageEvent):
        """查看当前会话订阅的仓库"""
        repos = self._repos_for_umo(event.unified_msg_origin)
        if not repos:
            yield event.plain_result("当前会话还没有订阅任何仓库。")
            return
        yield event.plain_result(
            "当前会话已订阅的仓库:\n" + "\n".join(f"- {repo}" for repo in repos)
        )

    def _start_background_task(self) -> None:
        if self._task and not self._task.done():
            self._debug("background task already running")
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._poll_loop(), name="github-repo-watch")
        self._debug("background task started")

    async def _stop_background_task(self) -> None:
        self._stop_event.set()
        if self._task:
            self._debug("stopping background task")
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - keep shutdown safe after any task failure
                logger.exception("github repo watch background task stopped with error")
        self._task = None
        self._debug("background task cleared")

    async def _ensure_started(self) -> None:
        await self._ensure_client_fresh()
        if self._bool("enabled", True) and (self._task is None or self._task.done()):
            self._start_background_task()

    async def _recreate_client(self) -> None:
        if self._client:
            await self._client.close()
        base_url = self._text("github_api_base_url", "https://api.github.com")
        token = self._text("github_token", "")
        timeout_seconds = self._request_timeout_seconds()
        self._client = GitHubApiClient(
            base_url=base_url,
            token=token,
            timeout_seconds=timeout_seconds,
            debug_logger=self._debug,
        )
        self._client_signature = (base_url, token, timeout_seconds)
        self._debug(
            "http client recreated base_url=%s timeout=%s token_configured=%s",
            base_url,
            timeout_seconds,
            bool(token),
        )

    async def _ensure_client_fresh(self) -> None:
        signature = (
            self._text("github_api_base_url", "https://api.github.com"),
            self._text("github_token", ""),
            self._request_timeout_seconds(),
        )
        if self._client is None or self._client_signature != signature:
            self._debug("client signature changed or missing, recreating client")
            await self._recreate_client()

    async def _poll_loop(self) -> None:
        delay_seconds = self._poll_interval_seconds()
        while not self._stop_event.is_set():
            try:
                self._debug("poll loop cycle start")
                result = await self._run_check_cycle(manual=False)
                if result["errors"] and result["errors"] != ["未配置任何仓库。"]:
                    interval = self._poll_interval_seconds()
                    delay_seconds = min(max(interval, delay_seconds * 2), max(interval, 21600))
                else:
                    delay_seconds = self._poll_interval_seconds()
                self._debug("poll loop cycle finished")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the polling service alive after unexpected failures
                logger.exception("github repo watch poll loop failed")
                interval = self._poll_interval_seconds()
                delay_seconds = min(max(interval, delay_seconds * 2), max(interval, 21600))
                status = self._state.setdefault("status", {})
                status["last_check_at"] = datetime.now(UTC).isoformat()
                status["last_error"] = f"检查失败：{exc}"
                status["last_check_success"] = False
                await self._save_state()
            try:
                self._debug("poll loop sleeping seconds=%s", delay_seconds)
                status = self._state.setdefault("status", {})
                status["next_check_at"] = datetime.now(UTC).timestamp() + delay_seconds
                await self._save_state()
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=delay_seconds,
                )
            except asyncio.TimeoutError:
                continue

    async def _run_check_cycle(self, *, manual: bool) -> dict[str, Any]:
        async with self._run_lock, self._config_lock:
            repos = self._load_repo_configs()
            targets = self._load_targets()
            if not targets:
                logger.warning("github repo watch has no enabled targets configured")
            self._debug(
                "run check cycle manual=%s repo_count=%s target_count=%s",
                manual,
                len(repos),
                len(targets),
            )

            await self._ensure_client_fresh()
            assert self._client is not None

            results: list[str] = []
            errors: list[str] = [] if repos else ["未配置任何仓库。"]
            commit_notice_count = 0
            release_notice_count = 0

            await self._deliver_outbox()

            for repo in repos:
                try:
                    repo_result = await self._check_repo(repo, manual=manual)
                    results.append(repo_result["summary"])
                    commit_notice_count += repo_result["commit_notice_count"]
                    release_notice_count += repo_result["release_notice_count"]
                    self._debug(
                        "repo cycle summary repo=%s summary=%s",
                        repo.name,
                        repo_result["summary"],
                    )
                except httpx.HTTPStatusError as exc:
                    self._log_http_status_error(repo.name, exc)
                    msg = self._format_http_error(exc)
                    logger.warning("[github_repo_watch] repo=%s %s", repo.name, msg)
                    errors.append(f"{repo.name}: {msg}")
                except Exception as exc:  # noqa: BLE001 - isolate failures to the affected repository
                    logger.exception("failed to check repository %s", repo.name)
                    errors.append(f"{repo.name}: 检查失败 - {exc}")

            await self._deliver_outbox()
            status = self._state.setdefault("status", {})
            status["last_check_at"] = datetime.now(UTC).isoformat()
            status["last_error"] = "\n".join(errors[:10])
            status["last_check_success"] = not errors
            status["rate_limit"] = self._client.rate_limit_status()
            status["repo_count"] = len(repos)
            status["commit_notice_count"] = commit_notice_count
            status["release_notice_count"] = release_notice_count
            await self._save_state()

            self._debug(
                "run check cycle done manual=%s commit_notices=%s release_notices=%s results=%s errors=%s",
                manual,
                commit_notice_count,
                release_notice_count,
                results,
                errors,
            )
            return {
                "errors": errors,
                "results": results,
                "commit_notice_count": commit_notice_count,
                "release_notice_count": release_notice_count,
            }

    async def _check_repo(self, repo: RepoConfig, *, manual: bool) -> dict[str, Any]:
        assert self._client is not None
        repo_meta = await self._client.get_repo(repo.name)
        default_branch = repo_meta.get("default_branch") or ""
        branch = repo.branch or default_branch
        repo_html_url = str(repo_meta.get("html_url") or f"https://github.com/{repo.name}").rstrip("/")

        repo_state = self._get_repo_state(repo.name)

        summary_bits: list[str] = [repo.name]
        commit_notice_count = 0
        release_notice_count = 0
        self._debug(
            "checking repo=%s branch=%s default_branch=%s state_keys=%s manual=%s",
            repo.name,
            branch,
            default_branch,
            sorted(repo_state.keys()),
            manual,
        )

        if repo.watch_commits:
            commit_notice = await self._build_commit_notification(
                repo,
                repo_state,
                branch=branch,
                default_branch=default_branch,
                repo_html_url=repo_html_url,
                manual=manual,
            )
            if commit_notice:
                await self._send_commit_notification(repo, commit_notice)
                cursor_map = repo_state.setdefault("commit_cursors", {})
                cursor_map[branch] = commit_notice.latest_sha
                repo_state["last_commit_sha"] = commit_notice.latest_sha
                repo_state["last_seen_branch"] = branch
                repo_state["last_commit_at"] = self._commit_datetime(commit_notice.commits[-1])
                commit_notice_count += 1
                summary_bits.append(f"commits +{len(commit_notice.commits)}")
            else:
                summary_bits.append("commits unchanged")

        if repo.watch_releases:
            release_notices = await self._build_release_notifications(
                repo,
                repo_state,
                branch=branch,
                repo_html_url=repo_html_url,
                manual=manual,
            )
            if release_notices:
                for release_notice in release_notices:
                    await self._send_release_notification(repo, release_notice)
                    repo_state["last_release_id"] = release_notice.release_id
                    repo_state["last_release_tag"] = release_notice.tag_name or release_notice.release_name
                    repo_state["last_release_at"] = release_notice.published_at
                    release_notice_count += 1
                summary_bits.append(f"releases +{len(release_notices)}")
            else:
                summary_bits.append("release unchanged")

        if repo.changelog_enabled:
            await self._refresh_changelog_state(repo, repo_state, branch=branch)

        await self._save_state()

        return {
            "summary": " | ".join(summary_bits),
            "commit_notice_count": commit_notice_count,
            "release_notice_count": release_notice_count,
        }

    async def _build_commit_notification(
        self,
        repo: RepoConfig,
        repo_state: dict[str, Any],
        *,
        branch: str,
        default_branch: str,
        repo_html_url: str,
        manual: bool,
    ) -> CommitNotification | None:
        assert self._client is not None
        per_page = min(100, max(1, self._int("max_commits_per_check", DEFAULT_MAX_COMMITS)))
        commits = await self._client.list_commits(repo.name, branch=branch, per_page=per_page)
        if not commits:
            return None

        latest_sha = commits[0]["sha"]
        cursor_map = repo_state.setdefault("commit_cursors", {})
        if branch in cursor_map:
            last_seen_sha = str(cursor_map.get(branch) or "")
            commit_first_seen = not bool(last_seen_sha)
        elif repo_state.get("last_seen_branch") == branch and repo_state.get("last_commit_sha"):
            last_seen_sha = str(repo_state["last_commit_sha"])
            commit_first_seen = False
            cursor_map[branch] = last_seen_sha
        else:
            last_seen_sha = ""
            commit_first_seen = True
        self._debug(
            "commit state repo=%s branch=%s latest_sha=%s last_seen_sha=%s first_seen=%s",
            repo.name,
            branch,
            latest_sha,
            last_seen_sha,
            commit_first_seen,
        )

        if commit_first_seen and self._bool("skip_initial_history", True) and not manual:
            cursor_map[branch] = latest_sha
            repo_state["last_commit_sha"] = latest_sha
            repo_state["last_seen_branch"] = branch
            return None

        fetched_commits = list(commits)
        cursor_found = not last_seen_sha
        if last_seen_sha:
            cursor_found = any(item.get("sha") == last_seen_sha for item in fetched_commits)
            page = 2
            while not cursor_found and page <= MAX_COMMIT_PAGES_PER_CHECK:
                page_commits = await self._client.list_commits(
                    repo.name,
                    branch=latest_sha,
                    per_page=per_page,
                    page=page,
                )
                if not page_commits:
                    raise RuntimeError(
                        f"commit cursor for {branch} was not found in the latest history; "
                        "the cursor was kept unchanged"
                    )
                fetched_commits.extend(page_commits)
                cursor_found = any(item.get("sha") == last_seen_sha for item in page_commits)
                page += 1
            if not cursor_found:
                raise RuntimeError(
                    f"commit cursor for {branch} was not found within "
                    f"{MAX_COMMIT_PAGES_PER_CHECK} pages; the cursor was kept unchanged"
                )

        new_commits: list[dict[str, Any]] = []
        for item in fetched_commits:
            if item.get("sha") == last_seen_sha:
                break
            new_commits.append(item)
        new_commits.reverse()
        if len(new_commits) > per_page:
            new_commits = new_commits[:per_page]
        next_cursor_sha = str(new_commits[-1].get("sha") or latest_sha) if new_commits else latest_sha
        self._debug(
            "commit diff repo=%s branch=%s fetched=%s new=%s",
            repo.name,
            branch,
            len(fetched_commits),
            len(new_commits),
        )

        if not new_commits:
            return None

        compare_url = ""
        if repo.include_commit_diff_url and last_seen_sha:
            compare_url = f"{repo_html_url}/compare/{last_seen_sha}...{next_cursor_sha}"

        changelog_text = ""
        if repo.changelog_enabled and self._bool("send_changelog_for_commits", True):
            changelog_text = await self._maybe_extract_changelog_delta(repo, repo_state, branch=branch)

        return CommitNotification(
            repo_full_name=repo.name,
            branch=branch,
            default_branch=default_branch,
            commits=new_commits,
            compare_url=compare_url,
            changelog_text=changelog_text,
            latest_sha=next_cursor_sha,
        )

    async def _build_release_notifications(
        self,
        repo: RepoConfig,
        repo_state: dict[str, Any],
        *,
        branch: str,
        repo_html_url: str,
        manual: bool,
    ) -> list[ReleaseNotification]:
        assert self._client is not None
        releases = await self._client.list_releases(repo.name, per_page=100)
        if not releases:
            return []

        published = [item for item in releases if not item.get("draft")]
        if not published:
            return []

        last_release_id = str(repo_state.get("last_release_id", ""))
        release_first_seen = "last_release_id" not in repo_state
        latest = published[0]
        latest_id = str(latest.get("id") or latest.get("tag_name") or "")
        self._debug(
            "release state repo=%s latest_release_id=%s last_release_id=%s first_seen=%s",
            repo.name,
            latest_id,
            last_release_id,
            release_first_seen,
        )

        if release_first_seen and self._bool("skip_initial_history", True) and not manual:
            repo_state["last_release_id"] = latest_id
            repo_state["last_release_tag"] = latest.get("tag_name") or latest.get("name") or ""
            repo_state["last_release_at"] = latest.get("published_at") or latest.get("created_at") or ""
            return []

        if release_first_seen:
            new_releases = [latest]
        elif latest_id == last_release_id:
            return []
        else:
            new_releases = []
            found_cursor = False
            for page in range(1, 6):
                raw_page = releases if page == 1 else await self._client.list_releases(
                    repo.name, per_page=100, page=page
                )
                page_items = [item for item in raw_page if not item.get("draft")]
                for item in page_items:
                    if str(item.get("id") or item.get("tag_name") or "") == last_release_id:
                        found_cursor = True
                        break
                    new_releases.append(item)
                if found_cursor or len(raw_page) < 100:
                    break
            if not found_cursor and new_releases:
                logger.warning(
                    "release history cursor for %s was not found in the latest 500 releases; sending fetched updates",
                    repo.name,
                )
            new_releases.reverse()

        notices: list[ReleaseNotification] = []
        changelog_text = ""
        if new_releases and repo.changelog_enabled and self._bool("send_changelog_for_releases", True):
            changelog_text = await self._maybe_extract_changelog_delta(repo, repo_state, branch=branch)

        for index, release in enumerate(new_releases):
            release_id = str(release.get("id") or release.get("tag_name") or "")
            if not release_id:
                continue
            notices.append(
                ReleaseNotification(
                    repo_full_name=repo.name,
                    release_name=release.get("name") or release.get("tag_name") or "Unnamed Release",
                    tag_name=release.get("tag_name") or "",
                    published_at=release.get("published_at") or release.get("created_at") or "",
                    html_url=release.get("html_url") or f"{repo_html_url}/releases",
                    body=self._truncate_text(
                        release.get("body") or "",
                        self._int("max_release_body_length", 1200),
                    ),
                    prerelease=bool(release.get("prerelease")),
                    draft=bool(release.get("draft")),
                    changelog_text=changelog_text if index == len(new_releases) - 1 else "",
                    release_id=release_id,
                )
            )
        return notices

    async def _maybe_extract_changelog_delta(
        self,
        repo: RepoConfig,
        repo_state: dict[str, Any],
        *,
        branch: str,
    ) -> str:
        text, path = await self._fetch_changelog(repo, branch=branch, force=True)
        if not text:
            self._debug("no changelog text repo=%s branch=%s", repo.name, branch)
            return ""

        changelog_state = repo_state.setdefault("changelog", {})
        previous_text = str(changelog_state.get("content", ""))
        self._debug(
            "changelog compare repo=%s path=%s previous_len=%s current_len=%s",
            repo.name,
            path,
            len(previous_text),
            len(text),
        )
        if not previous_text:
            return ""

        delta = self._extract_added_prefix(previous_text, text)
        if not delta:
            self._debug("changelog unchanged repo=%s path=%s", repo.name, path)
            return ""
        self._debug(
            "changelog delta repo=%s path=%s delta_len=%s",
            repo.name,
            path,
            len(delta),
        )
        return self._truncate_text(
            delta.strip(),
            self._int("max_changelog_length", 1500),
        )

    async def _refresh_changelog_state(
        self,
        repo: RepoConfig,
        repo_state: dict[str, Any],
        *,
        branch: str,
    ) -> None:
        text, path = await self._fetch_changelog(repo, branch=branch)
        if text is None:
            self._debug("skip changelog state refresh repo=%s branch=%s no file", repo.name, branch)
            return
        changelog_state = repo_state.setdefault("changelog", {})
        changelog_state["path"] = path
        changelog_state["content"] = text
        self._debug(
            "changelog state refreshed repo=%s path=%s content_len=%s",
            repo.name,
            path,
            len(text),
        )

    async def _fetch_changelog(
        self,
        repo: RepoConfig,
        *,
        branch: str,
        force: bool = False,
    ) -> tuple[str | None, str]:
        assert self._client is not None
        candidates = (repo.changelog_paths or DEFAULT_CHANGELOG_CANDIDATES)[:20]
        cache_key = (repo.name, branch, tuple(candidates))
        cached = self._changelog_cache.get(cache_key)
        cache_ttl = max(60, self._int("changelog_cache_ttl_seconds", 900))
        if cached and not force and time.monotonic() - cached[0] < cache_ttl:
            return cached[2], cached[1] or ""

        paths_to_check = list(candidates)
        if force and cached and cached[1] in paths_to_check:
            paths_to_check.remove(cached[1])
            paths_to_check.insert(0, cached[1])

        for path in paths_to_check:
            normalized = path.strip().lstrip("/")
            if not normalized:
                continue
            self._debug(
                "trying changelog repo=%s branch=%s path=%s",
                repo.name,
                branch,
                normalized,
            )
            text = await self._client.get_text_file_if_exists(
                repo.name,
                normalized,
                branch=branch,
            )
            if text is not None:
                self._changelog_cache[cache_key] = (time.monotonic(), normalized, text)
                self._debug(
                    "found changelog repo=%s branch=%s path=%s content_len=%s",
                    repo.name,
                    branch,
                    normalized,
                    len(text),
                )
                return text, normalized
        self._changelog_cache[cache_key] = (time.monotonic(), None, None)
        return None, ""

    async def _send_commit_notification(
        self,
        repo: RepoConfig,
        notice: CommitNotification,
    ) -> None:
        targets = self._resolve_repo_targets(repo)
        if not targets:
            if not repo.silent_on_empty_target:
                logger.warning("repository %s has no targets", repo.name)
            return
        self._debug(
            "sending commit notification repo=%s target_count=%s commit_count=%s",
            repo.name,
            len(targets),
            len(notice.commits),
        )

        lines = [
            f"GitHub Commit 更新 | {notice.repo_full_name}",
            f"分支: {notice.branch or notice.default_branch}",
            f"新增提交数: {len(notice.commits)}",
            "",
        ]
        for commit in notice.commits:
            sha = str(commit.get("sha", ""))[:7]
            commit_meta = commit.get("commit", {}) or {}
            message = (commit_meta.get("message") or "").strip()
            first_line = message.splitlines()[0] if message else "(no message)"
            author = (
                ((commit_meta.get("author") or {}).get("name")) or
                ((commit.get("author") or {}).get("login")) or
                "unknown"
            )
            url = commit.get("html_url") or f"https://github.com/{notice.repo_full_name}/commit/{commit.get('sha', '')}"
            lines.append(f"- {sha} {first_line}")
            lines.append(f"  作者: {author}")
            lines.append(f"  链接: {url}")

        if notice.compare_url:
            lines.extend(["", f"对比链接: {notice.compare_url}"])

        if notice.changelog_text:
            lines.extend(["", "CHANGELOG 新增:", notice.changelog_text])

        message = "\n".join(lines).strip()
        await self._enqueue_notification(
            repo,
            f"{repo.name}:commit:{notice.latest_sha}",
            "commit",
            message,
            targets,
        )

    async def _send_release_notification(
        self,
        repo: RepoConfig,
        notice: ReleaseNotification,
    ) -> None:
        targets = self._resolve_repo_targets(repo)
        if not targets:
            if not repo.silent_on_empty_target:
                logger.warning("repository %s has no targets", repo.name)
            return
        self._debug(
            "sending release notification repo=%s target_count=%s release=%s",
            repo.name,
            len(targets),
            notice.tag_name or notice.release_name,
        )

        lines = [
            f"GitHub Release 更新 | {notice.repo_full_name}",
            f"名称: {notice.release_name}",
            f"Tag: {notice.tag_name or '(none)'}",
        ]
        if notice.published_at:
            lines.append(f"发布时间: {self._format_iso_datetime(notice.published_at)}")
        lines.append(f"预发布: {'是' if notice.prerelease else '否'}")
        lines.append(f"链接: {notice.html_url}")
        if notice.body:
            lines.extend(["", "Release 说明:", notice.body])
        if notice.changelog_text:
            lines.extend(["", "CHANGELOG 新增:", notice.changelog_text])

        message = "\n".join(lines).strip()
        await self._enqueue_notification(
            repo,
            f"{repo.name}:release:{notice.release_id}",
            "release",
            message,
            targets,
        )

    async def _enqueue_notification(
        self,
        repo: RepoConfig,
        event_id: str,
        event_type: str,
        message: str,
        targets: list[TargetConfig],
    ) -> None:
        if not targets:
            return
        outbox = self._state.setdefault("outbox", [])
        if any(item.get("id") == event_id for item in outbox):
            return
        now = datetime.now(UTC).isoformat()
        target_data = [asdict(target) for target in targets]
        outbox.append(
            {
                "id": event_id,
                "repo": repo.name,
                "type": event_type,
                "message": message,
                "targets": target_data,
                "sent_targets": [],
                "attempts": {},
                "retry_at": {},
                "created_at": now,
            }
        )
        events = self._state.setdefault("events", [])
        events.append(
            {
                "id": event_id,
                "type": event_type,
                "repo": repo.name,
                "title": message.splitlines()[0] if message else event_type,
                "at": now,
                "status": "pending",
            }
        )
        self._state["events"] = events[-100:]
        await self._save_state()

    async def _deliver_outbox(self) -> None:
        outbox = self._state.setdefault("outbox", [])
        if not outbox:
            return
        now = datetime.now(UTC)
        changed = False
        enabled_repos = {repo.name for repo in self._load_repo_configs()}
        for item in list(outbox):
            if not isinstance(item, dict):
                outbox.remove(item)
                changed = True
                continue
            if item.get("repo") not in enabled_repos:
                continue
            sent = set(item.setdefault("sent_targets", []))
            attempts = item.setdefault("attempts", {})
            retry_at = item.setdefault("retry_at", {})
            for raw_target in item.get("targets", []):
                if not isinstance(raw_target, dict):
                    continue
                target = TargetConfig(
                    umo=self._normalize_umo(raw_target.get("umo")),
                    enabled=bool(raw_target.get("enabled", True)),
                    mention_all=bool(raw_target.get("mention_all", False)),
                    prefix=str(raw_target.get("prefix") or ""),
                )
                if not target.umo or target.umo in sent or not target.enabled:
                    continue
                deadline = self._parse_datetime(retry_at.get(target.umo))
                if deadline and deadline > now:
                    continue
                if self._configured_target_is_disabled(target.umo):
                    continue
                ok = await self._send_chain_to_target(
                    target,
                    self._build_text_chain(target, str(item.get("message") or "")),
                )
                if ok:
                    sent.add(target.umo)
                    item["sent_targets"] = sorted(sent)
                    retry_at.pop(target.umo, None)
                    self._set_event_status(item.get("id", ""), "sent" if self._outbox_complete(item) else "pending")
                    changed = True
                    await self._save_state()
                    continue

                try:
                    attempt_count = int(attempts.get(target.umo, 0)) + 1
                except (TypeError, ValueError):
                    attempt_count = 1
                attempts[target.umo] = attempt_count
                delay = min(3600, 60 * (2 ** min(attempt_count - 1, 6)))
                retry_at[target.umo] = (now.timestamp() + delay)
                item["attempts"] = attempts
                item["retry_at"] = retry_at
                self._set_event_status(item.get("id", ""), "retrying")
                changed = True

            if self._outbox_complete(item):
                outbox.remove(item)
                changed = True
        if changed:
            self._state["outbox"] = outbox
            await self._save_state()

    def _outbox_complete(self, item: dict[str, Any]) -> bool:
        targets = {
            self._normalize_umo(target.get("umo"))
            for target in item.get("targets", [])
            if isinstance(target, dict) and self._normalize_umo(target.get("umo"))
        }
        return targets.issubset(set(item.get("sent_targets", [])))

    def _set_event_status(self, event_id: str, status: str) -> None:
        for event in self._state.get("events", []):
            if event.get("id") == event_id:
                event["status"] = status

    def _configured_target_is_disabled(self, umo: str) -> bool:
        for target in self._load_all_targets():
            if target.umo == umo:
                return not target.enabled
        return False

    def _prune_outbox_target(self, repo_name: str | None, umo: str) -> None:
        normalized_umo = self._normalize_umo(umo)
        remaining = []
        for item in self._state.setdefault("outbox", []):
            if repo_name and item.get("repo") != repo_name:
                remaining.append(item)
                continue
            item["targets"] = [
                target
                for target in item.get("targets", [])
                if self._normalize_umo(target.get("umo")) != normalized_umo
            ]
            item["sent_targets"] = [
                value for value in item.get("sent_targets", []) if self._normalize_umo(value) != normalized_umo
            ]
            item.get("attempts", {}).pop(normalized_umo, None)
            item.get("retry_at", {}).pop(normalized_umo, None)
            if self._outbox_complete(item):
                self._set_event_status(item.get("id", ""), "cancelled")
            else:
                remaining.append(item)
        self._state["outbox"] = remaining

    def _prune_outbox_repo_targets(self, repo_name: str, allowed_umos: set[str]) -> None:
        remaining = []
        for item in self._state.setdefault("outbox", []):
            if item.get("repo") != repo_name:
                remaining.append(item)
                continue
            item["targets"] = [
                target
                for target in item.get("targets", [])
                if self._normalize_umo(target.get("umo")) in allowed_umos
            ]
            item["sent_targets"] = [
                value for value in item.get("sent_targets", []) if self._normalize_umo(value) in allowed_umos
            ]
            for values_key in ("attempts", "retry_at"):
                values = item.get(values_key, {})
                for target_umo in list(values):
                    if target_umo not in allowed_umos:
                        values.pop(target_umo, None)
            if self._outbox_complete(item):
                self._set_event_status(item.get("id", ""), "cancelled")
            else:
                remaining.append(item)
        self._state["outbox"] = remaining

    def _parse_datetime(self, value: Any) -> datetime | None:
        if not value:
            return None
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(value, tz=UTC)
            except (OSError, OverflowError, ValueError):
                return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None

    def _build_text_chain(self, target: TargetConfig, message: str) -> MessageChain:
        chain = MessageChain()
        if target.mention_all:
            chain.chain.append(AtAll())
            chain.message(" ")
        if target.prefix:
            chain.message(f"{target.prefix}\n")
        chain.message(message)
        return chain

    async def _send_chain_to_target(self, target: TargetConfig, chain: MessageChain) -> bool:
        try:
            plain_text = chain.get_plain_text(with_other_comps_mark=True)
            self._debug(
                "sending message target_umo=%s preview=%s",
                target.umo,
                self._truncate_text(plain_text, 240),
            )
            result = await self.context.send_message(target.umo, chain)
            self._debug(
                "send result target_umo=%s result=%s",
                target.umo,
                result,
            )
            return result
        except Exception:  # noqa: BLE001 - a target failure must not stop other deliveries
            logger.exception("failed to send github watch message to target %s", target.umo)
            return False

    def _resolve_repo_targets(self, repo: RepoConfig) -> list[TargetConfig]:
        if repo.target_mode == "default":
            targets = self._load_targets()
            self._debug("repo=%s uses default targets count=%s", repo.name, len(targets))
            return targets

        target_map = {target.umo: target for target in self._load_all_targets()}
        results: list[TargetConfig] = []
        for umo in repo.target_umos:
            normalized = self._normalize_umo(umo)
            if not normalized:
                continue
            target = target_map.get(normalized)
            if target and target.enabled:
                results.append(target)
            elif target is None:
                results.append(self._target_from_umo(normalized))
        self._debug(
            "repo=%s resolved target_umos=%s matched=%s",
            repo.name,
            repo.target_umos,
            [target.umo for target in results],
        )
        return results

    def _load_all_targets(self) -> list[TargetConfig]:
        raw_targets = self.config.get("default_targets") or []
        results: list[TargetConfig] = []
        seen: set[str] = set()
        for item in raw_targets:
            if isinstance(item, str):
                umo = self._normalize_umo(item)
                if not umo or umo in seen:
                    continue
                seen.add(umo)
                results.append(TargetConfig(umo=umo))
                continue
            if not isinstance(item, dict):
                continue
            enabled = self._coerce_bool(item.get("enabled", True), True)
            umo = self._build_umo_from_target(item)
            if not umo or umo in seen:
                continue
            seen.add(umo)
            results.append(
                TargetConfig(
                    umo=umo,
                    enabled=enabled,
                    mention_all=self._coerce_bool(item.get("mention_all", False), False),
                    prefix=str(item.get("prefix") or "").strip(),
                )
            )
        self._debug("loaded targets count=%s umos=%s", len(results), [item.umo for item in results])
        return results

    def _load_targets(self) -> list[TargetConfig]:
        return [target for target in self._load_all_targets() if target.enabled]

    def _migrate_legacy_config_if_needed(self) -> None:
        changed = False

        migrated_targets = self._migrate_default_targets_config(self.config.get("default_targets"))
        if migrated_targets is not None:
            self.config["default_targets"] = migrated_targets
            changed = True

        migrated_repositories = self._migrate_repositories_config(self.config.get("repositories"))
        if migrated_repositories is not None:
            self.config["repositories"] = migrated_repositories
            changed = True

        if changed:
            self.config.save_config()
            self._debug("legacy config migrated and saved")

    def _migrate_default_targets_config(self, raw_targets: Any) -> list[dict[str, Any]] | None:
        if raw_targets is None:
            return None

        changed = False
        migrated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_targets:
            normalized_item, item_changed = self._normalize_target_config_item(item)
            if item_changed:
                changed = True
            if not normalized_item:
                if item is not None:
                    changed = True
                continue
            umo = normalized_item["umo"]
            if umo in seen:
                changed = True
                continue
            seen.add(umo)
            migrated.append(normalized_item)

        if not changed and isinstance(raw_targets, list) and len(migrated) == len(raw_targets):
            return None
        return migrated

    def _migrate_repositories_config(self, raw_repositories: Any) -> list[dict[str, Any]] | None:
        if raw_repositories is None:
            return None

        changed = False
        migrated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_repositories:
            normalized_item, item_changed = self._normalize_repository_config_item(item)
            if item_changed:
                changed = True
            if not normalized_item:
                if item is not None:
                    changed = True
                continue
            repo_name = normalized_item["name"]
            if repo_name in seen:
                changed = True
                continue
            seen.add(repo_name)
            migrated.append(normalized_item)

        if not changed and isinstance(raw_repositories, list) and len(migrated) == len(raw_repositories):
            return None
        return migrated

    def _normalize_target_config_item(self, item: Any) -> tuple[dict[str, Any] | None, bool]:
        if isinstance(item, str):
            umo = self._normalize_umo(item)
            if not umo:
                return None, True
            return {
                "__template_key": "target",
                "umo": umo,
                "enabled": True,
            }, True

        if not isinstance(item, dict):
            return None, item is not None

        umo = self._build_umo_from_target(item)
        enabled = self._coerce_bool(item.get("enabled", True), True)
        if not umo:
            return None, True

        normalized = {
            "__template_key": "target",
            "umo": umo,
            "enabled": enabled,
        }
        if item.get("mention_all") is True:
            normalized["mention_all"] = True
        prefix = str(item.get("prefix") or "").strip()
        if prefix:
            normalized["prefix"] = prefix

        changed = item != normalized
        return normalized, changed

    def _normalize_repository_config_item(self, item: Any) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(item, dict):
            return None, item is not None

        repo_name = self._normalize_repo_name(item.get("name"))
        if not repo_name:
            return None, True

        target_umos = self._extract_target_umos(item)
        target_text = "\n".join(target_umos)
        target_mode = str(item.get("target_mode") or ("specific" if target_umos else "default")).strip().lower()
        if target_mode not in {"default", "specific"}:
            target_mode = "specific" if target_umos else "default"
        changelog_paths = self._split_lines(item.get("changelog_paths")) or DEFAULT_CHANGELOG_CANDIDATES.copy()
        normalized = {
            "__template_key": "repo",
            "name": repo_name,
            "enabled": self._coerce_bool(item.get("enabled", True), True),
            "branch": str(item.get("branch") or "").strip(),
            "watch_commits": self._coerce_bool(item.get("watch_commits", True), True),
            "watch_releases": self._coerce_bool(item.get("watch_releases", True), True),
            "include_commit_diff_url": self._coerce_bool(item.get("include_commit_diff_url", True), True),
            "changelog_enabled": self._coerce_bool(item.get("changelog_enabled", True), True),
            "changelog_paths": "\n".join(changelog_paths),
            "target_mode": target_mode,
            "target_umos": target_text,
            "silent_on_empty_target": self._coerce_bool(item.get("silent_on_empty_target", True), True),
        }

        changed = False
        if item.get("__template_key") != "repo":
            changed = True
        if self._normalize_repo_name(item.get("name")) != repo_name:
            changed = True
        if self._split_lines(item.get("target_umos")) != target_umos:
            changed = True
        if self._split_lines(item.get("changelog_paths")) != changelog_paths:
            changed = True
        if item.get("target_names") or item.get("target"):
            changed = True
        if item != normalized:
            changed = True

        return normalized, changed

    def _load_repo_configs(self, *, include_disabled: bool = False) -> list[RepoConfig]:
        raw_repos = self.config.get("repositories") or []
        repos: list[RepoConfig] = []
        for item in raw_repos:
            if not isinstance(item, dict):
                continue
            name = self._normalize_repo_name(item.get("name"))
            if not name:
                continue
            paths = self._split_lines(item.get("changelog_paths")) or DEFAULT_CHANGELOG_CANDIDATES.copy()
            target_umos = self._extract_target_umos(item)
            target_mode = str(item.get("target_mode") or ("specific" if target_umos else "default")).strip().lower()
            if target_mode not in {"default", "specific"}:
                target_mode = "specific" if target_umos else "default"
            repos.append(
                RepoConfig(
                    name=name,
                    enabled=self._coerce_bool(item.get("enabled", True), True),
                    branch=str(item.get("branch") or "").strip(),
                    watch_commits=self._coerce_bool(item.get("watch_commits", True), True),
                    watch_releases=self._coerce_bool(item.get("watch_releases", True), True),
                    include_commit_diff_url=self._coerce_bool(item.get("include_commit_diff_url", True), True),
                    changelog_enabled=self._coerce_bool(item.get("changelog_enabled", True), True),
                    changelog_paths=paths,
                    target_umos=target_umos,
                    target_mode=target_mode,
                    silent_on_empty_target=self._coerce_bool(item.get("silent_on_empty_target", True), True),
                )
            )
        selected_repos = repos if include_disabled else [repo for repo in repos if repo.enabled]
        self._debug("loaded repos count=%s names=%s", len(selected_repos), [repo.name for repo in selected_repos])
        return selected_repos

    def _extract_target_umos(self, item: dict[str, Any]) -> list[str]:
        direct = self._split_lines(item.get("target_umos"))
        if direct:
            return [umo for umo in (self._normalize_umo(v) for v in direct) if umo]

        # Compatibility with old config styles.
        old_names = set(self._split_lines(item.get("target_names")))
        if old_names:
            matched = []
            for target in self.config.get("default_targets") or []:
                if not isinstance(target, dict):
                    continue
                target_name = str(target.get("name") or "").strip()
                if target_name and target_name in old_names:
                    umo = self._build_umo_from_target(target)
                    if umo:
                        matched.append(umo)
            if matched:
                return matched

        old_target = item.get("target")
        if isinstance(old_target, dict):
            umo = self._build_umo_from_target(old_target)
            if umo:
                return [umo]
        return []

    def _build_umo_from_target(self, item: dict[str, Any]) -> str:
        umo = self._normalize_umo(item.get("umo"))
        if umo:
            return umo
        platform_id = str(item.get("platform_id") or "").strip()
        session_type = str(item.get("session_type") or "").strip()
        session_id = str(item.get("session_id") or "").strip()
        if not (platform_id and session_type and session_id):
            return ""
        try:
            message_type = MessageType(session_type)
        except ValueError:
            return ""
        return str(
            MessageSession(
                platform_name=platform_id,
                message_type=message_type,
                session_id=session_id,
            )
        )

    def _target_from_umo(self, umo: str) -> TargetConfig:
        return TargetConfig(umo=self._normalize_umo(umo))

    def _ensure_target_exists(self, umo: str) -> bool:
        normalized = self._normalize_umo(umo)
        if not normalized:
            return False
        targets = self.config.setdefault("default_targets", [])
        for item in targets:
            if isinstance(item, dict) and self._build_umo_from_target(item) == normalized:
                return False
            if isinstance(item, str) and self._normalize_umo(item) == normalized:
                return False
        targets.append(
            {
                "__template_key": "target",
                "umo": normalized,
                "enabled": True,
            }
        )
        self._debug("added target umo=%s", normalized)
        return True

    def _ensure_repo_subscription(self, repo_name: str, umo: str) -> bool:
        normalized_repo = self._normalize_repo_name(repo_name)
        normalized_umo = self._normalize_umo(umo)
        if not normalized_repo or not normalized_umo:
            return False

        repositories = self.config.setdefault("repositories", [])
        repo_item = None
        for item in repositories:
            if isinstance(item, dict) and self._normalize_repo_name(item.get("name")) == normalized_repo:
                repo_item = item
                break
        if repo_item is None:
            repo_item = {
                "__template_key": "repo",
                "name": normalized_repo,
                "enabled": True,
                "watch_commits": True,
                "watch_releases": True,
                "include_commit_diff_url": True,
                "changelog_enabled": True,
                "changelog_paths": "\n".join(DEFAULT_CHANGELOG_CANDIDATES),
                "target_mode": "specific",
                "target_umos": "",
                "silent_on_empty_target": True,
            }
            repositories.append(repo_item)
        else:
            repo_item.setdefault("__template_key", "repo")

        target_umos = self._extract_target_umos(repo_item)
        target_mode = str(repo_item.get("target_mode") or ("specific" if target_umos else "default")).strip().lower()
        if target_mode == "default":
            target_umos = [target.umo for target in self._load_all_targets()]
            target_mode = "specific"
        if normalized_umo in [self._normalize_umo(v) for v in target_umos]:
            return False
        target_umos.append(normalized_umo)
        repo_item["target_mode"] = target_mode
        repo_item["target_umos"] = "\n".join(target_umos)
        repo_item["enabled"] = True
        self._debug("subscribed repo=%s umo=%s", normalized_repo, normalized_umo)
        return True

    def _remove_repo_subscription(self, repo_name: str, umo: str) -> bool:
        normalized_repo = self._normalize_repo_name(repo_name)
        normalized_umo = self._normalize_umo(umo)
        if not normalized_repo or not normalized_umo:
            return False

        repositories = self.config.get("repositories") or []
        for item in repositories:
            if not isinstance(item, dict):
                continue
            if self._normalize_repo_name(item.get("name")) != normalized_repo:
                continue
            target_umos = self._extract_target_umos(item)
            target_mode = str(item.get("target_mode") or ("specific" if target_umos else "default")).strip().lower()
            if target_mode == "default":
                default_targets = [target.umo for target in self._load_all_targets()]
                if normalized_umo not in default_targets:
                    return False
                target_umos = [target for target in default_targets if target != normalized_umo]
                item["target_mode"] = "specific"
                item["target_umos"] = "\n".join(target_umos)
                item.setdefault("__template_key", "repo")
                self._debug("unsubscribed inherited target repo=%s umo=%s", normalized_repo, normalized_umo)
                return True
            filtered = [v for v in target_umos if self._normalize_umo(v) != normalized_umo]
            if len(filtered) == len(target_umos):
                return False
            item.setdefault("__template_key", "repo")
            item["target_mode"] = "specific"
            item["target_umos"] = "\n".join(filtered)
            self._debug("unsubscribed repo=%s umo=%s", normalized_repo, normalized_umo)
            return True
        return False

    def _repos_for_umo(self, umo: str) -> list[str]:
        normalized_umo = self._normalize_umo(umo)
        default_target_umos = {
            self._normalize_umo(target.umo) for target in self._load_targets() if target.enabled
        }
        names: list[str] = []
        for repo in self._load_repo_configs():
            repo_target_umos = [self._normalize_umo(v) for v in repo.target_umos]
            if repo.target_mode == "specific":
                if normalized_umo in repo_target_umos and not self._configured_target_is_disabled(normalized_umo):
                    names.append(repo.name)
                continue
            if normalized_umo in default_target_umos:
                names.append(repo.name)
        return names

    def _is_repo_subscribed_for_umo(self, repo_name: str, umo: str) -> bool:
        normalized_repo = self._normalize_repo_name(repo_name)
        normalized_umo = self._normalize_umo(umo)
        if not normalized_repo or not normalized_umo:
            return False

        return normalized_repo in self._repos_for_umo(normalized_umo)

    async def _load_state(self) -> None:
        async with self._state_lock:
            if not self._state_file.exists():
                self._state = {"repos": {}, "subscriptions": {}, "outbox": [], "events": [], "status": {}}
                self._debug("state file not found, using empty state path=%s", self._state_file)
                return
            try:
                self._state = json.loads(self._state_file.read_text(encoding="utf-8"))
                if not isinstance(self._state, dict):
                    raise TypeError("state root must be an object")
                self._state.setdefault("repos", {})
                self._state.setdefault("subscriptions", {})
                self._state.setdefault("outbox", [])
                self._state.setdefault("events", [])
                self._state.setdefault("status", {})
                if not isinstance(self._state["repos"], dict):
                    self._state["repos"] = {}
                if not isinstance(self._state["subscriptions"], dict):
                    self._state["subscriptions"] = {}
                if not isinstance(self._state["outbox"], list):
                    self._state["outbox"] = []
                self._state["outbox"] = [item for item in self._state["outbox"] if isinstance(item, dict)]
                if not isinstance(self._state["events"], list):
                    self._state["events"] = []
                self._state["events"] = [item for item in self._state["events"] if isinstance(item, dict)]
                if not isinstance(self._state["status"], dict):
                    self._state["status"] = {}
                self._debug(
                    "state loaded path=%s repo_count=%s",
                    self._state_file,
                    len(self._state.get("repos", {})),
                )
            except (OSError, UnicodeError, ValueError, TypeError):
                logger.exception("failed to load github watch state, resetting")
                self._state = {"repos": {}, "subscriptions": {}, "outbox": [], "events": [], "status": {}}

    async def _save_state(self) -> None:
        async with self._state_lock:
            serialized = json.dumps(self._state, ensure_ascii=False, indent=2)
            await asyncio.to_thread(self._atomic_write_state, serialized)
            self._debug(
                "state saved path=%s repo_count=%s",
                self._state_file,
                len(self._state.get("repos", {})),
            )

    def _atomic_write_state(self, serialized: str) -> None:
        temporary_file = self._state_file.with_suffix(self._state_file.suffix + ".tmp")
        temporary_file.write_text(serialized, encoding="utf-8")
        temporary_file.replace(self._state_file)

    def _get_repo_state(self, repo_full_name: str) -> dict[str, Any]:
        repos = self._state.setdefault("repos", {})
        return repos.setdefault(repo_full_name, {})

    def _normalize_repo_name(self, value: Any) -> str:
        text = str(value or "").strip()
        text = text.removeprefix("https://github.com/")
        text = text.removeprefix("http://github.com/")
        text = text.split("?", 1)[0].split("#", 1)[0]
        text = text.strip("/")
        if "/tree/" in text:
            text = text.split("/tree/", 1)[0]
        if "/blob/" in text:
            text = text.split("/blob/", 1)[0]
        text = text.removesuffix(".git")
        parts = [part for part in text.split("/") if part]
        if len(parts) < 2 or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[0]) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+", parts[1]
        ):
            return ""
        return f"{parts[0]}/{parts[1]}"

    def _normalize_umo(self, value: Any) -> str:
        text = str(value or "").strip()
        parts = text.split(":", 2)
        if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2] or any(char.isspace() for char in text):
            return ""
        return text

    def _normalize_target_umos(self, value: Any) -> list[str]:
        values = value if isinstance(value, list) else self._split_lines(value)
        result: list[str] = []
        seen: set[str] = set()
        for item in values:
            umo = self._normalize_umo(item)
            if umo and umo not in seen:
                seen.add(umo)
                result.append(umo)
        return result

    def _target_item_umo(self, item: Any) -> str:
        if isinstance(item, str):
            return self._normalize_umo(item)
        if isinstance(item, dict):
            return self._build_umo_from_target(item)
        return ""

    def _repo_exists_in_config(self, repo_name: str) -> bool:
        return any(
            isinstance(item, dict) and self._normalize_repo_name(item.get("name")) == repo_name
            for item in (self.config.get("repositories") or [])
        )

    def _max_repositories(self) -> int:
        return min(500, max(1, self._int("max_repositories", 100)))

    def _payload_int(self, payload: dict[str, Any], key: str, default: int) -> int:
        try:
            return int(payload.get(key, default))
        except (TypeError, ValueError):
            return default

    def _payload_bool(self, payload: dict[str, Any], key: str, default: bool) -> bool:
        if key not in payload:
            return default
        return self._coerce_bool(payload.get(key), default)

    def _coerce_bool(self, value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off", ""}:
                return False
            return default
        if value is None:
            return default
        return bool(value)

    def _commit_datetime(self, commit: dict[str, Any]) -> str:
        commit_meta = commit.get("commit", {}) or {}
        committer = commit_meta.get("committer", {}) or {}
        author = commit_meta.get("author", {}) or {}
        return str(committer.get("date") or author.get("date") or "")

    def _extract_added_prefix(self, old_text: str, new_text: str) -> str:
        if new_text == old_text:
            return ""
        if new_text.startswith(old_text):
            return new_text[len(old_text):]
        if new_text.endswith(old_text):
            return new_text[: len(new_text) - len(old_text)]
        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        idx = 0
        max_len = min(len(old_lines), len(new_lines))
        while idx < max_len and old_lines[-(idx + 1)] == new_lines[-(idx + 1)]:
            idx += 1
        if idx == 0:
            return new_text
        if idx >= len(new_lines):
            return ""
        return "\n".join(new_lines[: len(new_lines) - idx])

    def _truncate_text(self, text: str, max_length: int) -> str:
        normalized = self._normalize_text(text)
        if len(normalized) <= max_length:
            return normalized
        return normalized[: max(0, max_length - 3)].rstrip() + "..."

    def _normalize_text(self, text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _format_iso_datetime(self, value: str) -> str:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (ValueError, TypeError, OverflowError):
            return value

    def _extract_command_args(self, message: str, command_names: list[str]) -> str:
        pattern = r"^/?(?:" + "|".join(re.escape(name) for name in command_names) + r")\s*"
        return re.sub(pattern, "", message or "", count=1, flags=re.IGNORECASE).strip()

    def _split_lines(self, value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        text = str(value or "")
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _format_http_error(self, exc: httpx.HTTPStatusError) -> str:
        status = exc.response.status_code
        if status == 401:
            return "GitHub Token 无效或未授权"
        if status == 403:
            return "GitHub API 被限流或无权限访问"
        if status == 404:
            return "仓库或资源不存在"
        return f"GitHub API 错误 {status}"

    def _log_http_status_error(self, repo_name: str, exc: httpx.HTTPStatusError) -> None:
        if not self._debug_enabled():
            return
        request = exc.request
        response = exc.response
        logger.error(
            "[github_repo_watch] http status error repo=%s method=%s url=%s status=%s body=%s",
            repo_name,
            request.method if request else "UNKNOWN",
            str(request.url) if request else "UNKNOWN",
            response.status_code if response else "UNKNOWN",
            self._truncate_text(response.text if response else "", 1200),
        )

    def _poll_interval_seconds(self) -> int:
        return min(86400, max(60, self._int("poll_interval_seconds", DEFAULT_POLL_INTERVAL)))

    def _request_timeout_seconds(self) -> int:
        return min(120, max(1, self._int("request_timeout_seconds", DEFAULT_TIMEOUT)))

    def _int(self, key: str, default: int) -> int:
        value = self.config.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _text(self, key: str, default: str) -> str:
        value = self.config.get(key, default)
        if value is None:
            return default
        return str(value)

    def _bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _debug_enabled(self) -> bool:
        if "debug_mode" in self.config:
            return self._bool("debug_mode", False)
        return self._bool("debug_logging_enabled", False)

    def _debug(self, message: str, *args: Any) -> None:
        if self._debug_enabled():
            logger.info("[github_repo_watch] " + message, *args)
