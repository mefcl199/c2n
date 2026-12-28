#!/usr/bin/env python3
"""Check the latest GitHub Releases for a watchlist and push ntfy.sh alerts.

Uses only the Python standard library. On a first check it records the current
latest tag without notifying. For later checks state is saved only after ntfy
accepts the notification, so a failed notification is retried on the next run.
The watchlist is the source of truth: repositories removed from it stop being
checked and have their saved state cleaned up.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STATE = Path(".release-watcher-state.json")
DEFAULT_WATCHLIST = Path("watchlist.txt")
DEFAULT_NTFY_URL = "https://ntfy.sh"
MAX_MESSAGE_BYTES = 3900  # ntfy's message limit is 4096 bytes
REQUEST_TIMEOUT_SECONDS = 20
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TOPIC_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class WatcherError(Exception):
    """An error with a short message that is safe to print in Actions logs."""


def env_flag(name, default=False):
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def validate_repository(repo, where="仓库名"):
    parts = repo.split("/") if isinstance(repo, str) else []
    if (
        not isinstance(repo, str)
        or not REPO_PATTERN.fullmatch(repo)
        or any(part in {".", ".."} for part in parts)
    ):
        raise WatcherError(
            f"{where}无效：{repo!r}。必须采用 所有者/仓库名 的格式，例如 actions/cache。"
        )
    return repo


def load_watchlist(path):
    """Read one owner/repo per line; ignore blank lines and # comments."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise WatcherError(
            f"无法读取监听列表 {path}：{exc}。请确认文件存在且为 UTF-8 编码。"
        ) from None
    repos = []
    seen = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        entry = raw_line.split("#", 1)[0].strip()
        if not entry:
            continue
        validate_repository(entry, f"监听列表 {path} 第 {line_number} 行")
        canonical = entry.casefold()
        if canonical in seen:
            continue  # GitHub repository names are case-insensitive.
        seen.add(canonical)
        repos.append(entry)
    return repos


def load_state(path):
    if not path.exists():
        return {"version": 1, "releases": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WatcherError(f"无法读取状态文件 {path}: {exc}") from None
    if (
        not isinstance(state, dict)
        or state.get("version") != 1
        or not isinstance(state.get("releases"), dict)
    ):
        raise WatcherError(
            f"状态文件 {path} 格式不正确；请恢复为已提交的版本，不要手工改成任意 JSON。"
        )
    return state


def save_state(path, state):
    """Write atomically so a crash never leaves a half-written state file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def request_json(method, url, headers=None, payload=None):
    request_headers = {"User-Agent": "release-watcher/1.0 (GitHub Actions)"}
    if headers:
        request_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    parsed = urllib.parse.urlsplit(url)
    # On a workstation with a system proxy, never proxy requests to localhost.
    # This keeps local mock servers and self-hosted ntfy instances reachable.
    opener = urllib.request.build_opener()
    if parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # Only log the origin/path, never request headers or credentials.
        parsed = urllib.parse.urlsplit(url)
        detail = exc.read(200).decode("utf-8", errors="replace").strip()
        raise WatcherError(
            f"{method} {parsed.scheme}://{parsed.netloc}{parsed.path} 返回 HTTP {exc.code}：{detail}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        parsed = urllib.parse.urlsplit(url)
        raise WatcherError(
            f"{method} {parsed.scheme}://{parsed.netloc}{parsed.path} 请求失败：{exc}"
        ) from None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WatcherError(f"{method} {url} 的响应不是有效的 JSON。") from None


def fetch_latest_release(repo, include_prereleases=True):
    api_base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    token = os.environ.get("GH_API_TOKEN", "").strip()
    # The automatic GITHUB_TOKEN is scoped to the repository running this
    # workflow. Use it only when the watched repository is that same repo;
    # other public repositories are read anonymously, and private/external
    # repositories use the optional read-only GH_API_TOKEN secret.
    own_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token and own_repo and repo.casefold() == own_repo.casefold():
        token = os.environ.get("OWN_REPO_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # Use the list endpoint instead of /releases/latest: the latter returns
    # 404 for repositories that have only published pre-releases (RC/Beta).
    # The list is newest-created first; pool each page's published releases
    # (drafts excluded) by publication time before choosing one.
    url = f"{api_base}/repos/{repo}/releases?per_page=100"
    try:
        releases = request_json("GET", url, headers=headers)
    except WatcherError as exc:
        raise WatcherError(
            f"无法获取 {repo} 的 Release 列表（{exc}）。"
            "请确认仓库名正确，并检查令牌/API 限额。"
        ) from None
    if not isinstance(releases, list):
        raise WatcherError("GitHub API 返回的 Release 列表格式不正确。")
    candidates = []
    for release in releases:
        if not isinstance(release, dict):
            raise WatcherError("GitHub API 返回的 Release 列表格式不正确。")
        if release.get("draft"):
            continue
        if release.get("prerelease") and not include_prereleases:
            continue
        candidates.append(release)
    if not candidates:
        if include_prereleases:
            raise WatcherError(f"{repo} 中没有找到已发布的 Release（草稿不算）。")
        raise WatcherError(
            f"{repo} 中没有找到已发布的正式 Release（已排除草稿和预发布）。"
            '如想接收 RC/Beta 等预发布版本，请设置 INCLUDE_PRERELEASES: "true"。'
        )

    def published_key(item):
        stamp = item.get("published_at") or item.get("created_at")
        return stamp if isinstance(stamp, str) else ""

    release = max(candidates, key=published_key)
    tag = release.get("tag_name")
    page_url = release.get("html_url")
    if not isinstance(tag, str) or not tag.strip():
        raise WatcherError("GitHub Release 缺少 tag_name。")
    if not isinstance(page_url, str) or urllib.parse.urlsplit(page_url).scheme not in {"http", "https"}:
        raise WatcherError("GitHub Release 缺少有效的 html_url。")
    return release


def clip_utf8(text, max_bytes, suffix):
    """Truncate by UTF-8 byte length without splitting a multibyte character."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore").rstrip() + suffix


def build_notification(repo, release):
    tag = release["tag_name"].strip()
    name = release.get("name")
    name = name.strip() if isinstance(name, str) else ""
    body = release.get("body")
    notes = body.strip() if isinstance(body, str) else ""
    url = release["html_url"].strip()

    heading = f"{repo} 发布了新版本 {tag}"
    details = []
    if name and name != tag:
        details.append(name)
    if release.get("prerelease") is True:
        details.append("预发布")
    if details:
        heading += f"（{'，'.join(details)}）"
    if notes:
        text = f"{heading}\n发布页面：{url}\n\n{notes}"
    else:
        text = f"{heading}\n发布页面：{url}\n\n（该版本没有填写发布说明）"
    message = clip_utf8(text, MAX_MESSAGE_BYTES, "\n…\n（发布说明过长已截断，请点击通知查看全文）")
    title = clip_utf8(f"发现新版本：{repo} {tag}", 180, "…")
    return title, message


def send_ntfy(repo, release):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not TOPIC_PATTERN.fullmatch(topic):
        raise WatcherError(
            "NTFY_TOPIC 缺失或格式错误：只能包含字母、数字、下划线、短横线，长度 1–64。"
            "请在仓库 Secrets 中设置 NTFY_TOPIC。"
        )
    base = os.environ.get("NTFY_URL", DEFAULT_NTFY_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise WatcherError("NTFY_URL 必须是有效的 http(s) 地址。")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise WatcherError("为避免令牌明文传输，非本机 NTFY_URL 必须使用 https://。")

    title, message = build_notification(repo, release)
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "click": release["html_url"].strip(),
    }
    headers = {"Accept": "application/json"}
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = request_json("POST", base + "/", headers=headers, payload=payload)
    if not isinstance(response, dict):
        raise WatcherError("ntfy 返回了非预期的响应。")
    return title, message


def check_repository(repo, state, state_path, *, include_prereleases, dry_run=False):
    """Check one repository, updating and saving shared state after progress."""
    releases_state = state["releases"]
    canonical = repo.casefold()
    matches = [
        (key, value)
        for key, value in releases_state.items()
        if key.casefold() == canonical
    ]
    if len(matches) > 1:
        raise WatcherError(
            f"状态文件中 {repo} 有多条重复记录，请恢复为只有一条的状态文件。"
        )
    previous_key, previous = matches[0] if matches else (None, None)
    release = fetch_latest_release(repo, include_prereleases=include_prereleases)
    tag = release["tag_name"].strip()

    if previous is None:
        if not dry_run:
            releases_state[canonical] = {
                "tag": tag,
                "url": release["html_url"].strip(),
                "notified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            try:
                save_state(state_path, state)
            except OSError:
                releases_state.pop(canonical, None)
                if previous_key is not None:
                    releases_state[previous_key] = previous
                raise
        print(f"首次检查 {repo}：记录当前最新版本 {tag} 作为起点，不发送通知。")
        return

    if not isinstance(previous, dict) or not isinstance(previous.get("tag"), str):
        raise WatcherError(f"状态文件中 {repo} 的记录格式不正确，请恢复已提交的状态文件。")
    old_tag = previous["tag"]
    if old_tag == tag:
        print(f"{repo} 没有新版本（当前最新 {tag}）。")
        return

    if dry_run:
        title, message = build_notification(repo, release)
        print(f"[dry-run] {repo}: {old_tag} -> {tag}；不发送通知，也不写入状态。")
        print(f"[dry-run] 通知标题：{title}")
        print("[dry-run] 通知内容：\n" + message)
        return

    title, _ = send_ntfy(repo, release)
    updated = dict(previous)
    updated.update(
        {
            "tag": tag,
            "url": release["html_url"].strip(),
            "notified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    if previous_key != canonical:
        del releases_state[previous_key]
    releases_state[canonical] = updated
    try:
        save_state(state_path, state)
    except OSError:
        releases_state.pop(canonical, None)
        if previous_key is not None:
            releases_state[previous_key] = previous
        raise
    print(f"已通过 ntfy 推送 {repo} 的新版本 {tag}（上一版本 {old_tag}），并保存状态。")


def check_repositories(repos, state_path, dry_run=False, prune=True):
    """Check every listed repository independently and return a process code."""
    repos = [validate_repository(repo) for repo in repos]
    state = load_state(state_path)
    releases_state = state["releases"]
    active = {repo.casefold() for repo in repos}
    stale = (
        sorted(key for key in releases_state if key.casefold() not in active)
        if prune
        else []
    )
    if stale:
        if dry_run:
            print(
                "[dry-run] 以下仓库不在监听列表中，正式运行时会清理其记录："
                + "、".join(stale)
                + "。"
            )
        else:
            for key in stale:
                del releases_state[key]
            save_state(state_path, state)
            print("已停止监听并清理记录：" + "、".join(stale) + "。")

    if not repos:
        prefix = "[dry-run] " if dry_run else ""
        print(prefix + "监听列表为空，没有要检查的仓库。")
        return 0

    include_prereleases = env_flag("INCLUDE_PRERELEASES", default=True)
    failures = []
    for repo in repos:
        try:
            check_repository(
                repo,
                state,
                state_path,
                include_prereleases=include_prereleases,
                dry_run=dry_run,
            )
        except (WatcherError, OSError) as exc:
            failures.append(repo)
            print(f"错误：[{repo}] {exc}", file=sys.stderr)

    if failures:
        succeeded = len(repos) - len(failures)
        print(
            f"本次共检查 {len(repos)} 个仓库：{succeeded} 个成功，{len(failures)} 个失败"
            f"（{'、'.join(failures)}）。失败的项目保留原状态，下次运行会重试。",
            file=sys.stderr,
        )
        return 1
    print(f"本次共检查 {len(repos)} 个仓库，全部成功。")
    return 0


def check(repo, state_path, dry_run=False):
    """Single-repository convenience wrapper; still uses the shared state format."""
    return check_repositories([repo], state_path, dry_run=dry_run, prune=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description="按仓库列表检查 GitHub Release 并通过 ntfy 推送更新。")
    parser.add_argument(
        "--watchlist",
        type=Path,
        default=DEFAULT_WATCHLIST,
        help="仓库列表文件，每行一个 owner/repo（默认 watchlist.txt）",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="只检查指定的单个仓库，覆盖本次的监听列表（临时调试用，不修改列表文件）",
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE, help="记录已通知版本的状态文件")
    parser.add_argument("--dry-run", action="store_true", default=env_flag("DRY_RUN"), help="只检查，不发通知、不写状态")
    args = parser.parse_args(argv)
    try:
        if args.repo is not None:
            repos = [validate_repository(args.repo.strip(), "参数 --repo ")]
        else:
            repos = load_watchlist(args.watchlist)
        return check_repositories(
            repos,
            args.state,
            dry_run=args.dry_run,
            prune=args.repo is None,
        )
    except WatcherError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：读写文件失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
