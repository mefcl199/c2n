#!/usr/bin/env python3
"""Delete old GitHub Actions runs in one repository, keeping recent ones.

Uses only the Python standard library. Only completed runs beyond the newest
--keep are deleted; queued, waiting and in-progress runs are never touched.
--dry-run lists what would be deleted without changing anything.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_KEEP = 5
DEFAULT_API_URL = "https://api.github.com"
PAGE_SIZE = 100
MAX_PAGES = 100
REQUEST_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class CleanupError(Exception):
    """A short error safe to print in Actions logs (never includes a token)."""


class APIError(CleanupError):
    def __init__(self, method, path, status, detail):
        self.status = status
        message = f"{method} {path} 返回 HTTP {status}"
        if detail:
            message += f"：{detail}"
        super().__init__(message)


def env_flag(name, default=False):
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def non_negative_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("必须是非负整数") from None
    if number < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return number


def validate_repository(repo):
    parts = repo.split("/") if isinstance(repo, str) else []
    if (
        not isinstance(repo, str)
        or not REPO_PATTERN.fullmatch(repo)
        or any(part in {".", ".."} for part in parts)
    ):
        raise CleanupError(
            f"仓库名无效：{repo!r}。应为 所有者/仓库名，并设置 GITHUB_REPOSITORY 或传入 --repo。"
        )
    return repo


class GitHubClient:
    def __init__(
        self,
        token,
        api_url=DEFAULT_API_URL,
        timeout=REQUEST_TIMEOUT_SECONDS,
        retry_delay=RETRY_DELAY_SECONDS,
    ):
        token = (token or "").strip()
        if not token:
            raise CleanupError(
                "缺少 GitHub 令牌：请设置 GITHUB_TOKEN（或 GH_CLEANUP_TOKEN）。"
            )
        if any(char in token for char in "\r\n"):
            raise CleanupError("GitHub 令牌格式无效。")
        self._token = token
        self.api_url = (api_url or DEFAULT_API_URL).rstrip("/")
        self.timeout = timeout
        self.retry_delay = retry_delay

    def request(self, method, path, params=None):
        url = self.api_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "actions-run-cleanup",
        }
        for attempt in range(1, MAX_ATTEMPTS + 1):
            request = urllib.request.Request(
                url, method=method, headers=headers
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout
                ) as response:
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read(1024).decode("utf-8", errors="replace").strip()
                finally:
                    exc.close()
                if exc.code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS:
                    if self.retry_delay > 0:
                        time.sleep(self.retry_delay * (2 ** (attempt - 1)))
                    continue
                raise APIError(method, path, exc.code, detail) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < MAX_ATTEMPTS:
                    if self.retry_delay > 0:
                        time.sleep(self.retry_delay * (2 ** (attempt - 1)))
                    continue
                reason = getattr(exc, "reason", exc)
                raise CleanupError(f"{method} {path} 请求失败：{reason}") from None
            if not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise CleanupError(f"{method} {path} 返回了无法解析的响应。") from None
        raise CleanupError(f"{method} {path} 重试后仍未成功。")


def list_runs(client, repo):
    """Fetch every workflow run of this repository, newest API pages first."""
    runs = []
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        data = client.request(
            "GET",
            f"/repos/{repo}/actions/runs",
            {"per_page": PAGE_SIZE, "page": page},
        )
        if not isinstance(data, dict) or not isinstance(
            data.get("workflow_runs"), list
        ):
            raise CleanupError("GitHub API 返回的运行记录格式不正确。")
        items = data["workflow_runs"]
        for item in items:
            if (
                not isinstance(item, dict)
                or type(item.get("id")) is not int
                or item["id"] <= 0
            ):
                raise CleanupError("GitHub API 返回的运行记录缺少有效的 id。")
            if item["id"] not in seen:
                seen.add(item["id"])
                runs.append(item)
        total = data.get("total_count")
        if len(items) < PAGE_SIZE:
            return runs
        if type(total) is int and len(runs) >= total:
            return runs
    raise CleanupError(
        f"仓库的运行记录超过 {MAX_PAGES * PAGE_SIZE} 条，已停止以避免只清理一部分。"
    )


def plan_cleanup(runs, keep):
    """Return (kept completed runs newest first, old completed runs oldest first, active count)."""
    completed = [run for run in runs if run.get("status") == "completed"]
    active_count = len(runs) - len(completed)
    completed.sort(
        key=lambda run: (str(run.get("created_at") or ""), run["id"]), reverse=True
    )
    to_delete = list(reversed(completed[keep:]))
    return completed[:keep], to_delete, active_count


def describe(run):
    return (
        f"#{run['id']} | {run.get('name') or '未知工作流'} | "
        f"{run.get('event') or '未知事件'} | {run.get('conclusion') or '无结果'} | "
        f"{run.get('created_at') or '未知时间'}"
    )


def run_cleanup(client, repo, keep=DEFAULT_KEEP, dry_run=False, out=None):
    out = sys.stdout if out is None else out
    runs = list_runs(client, repo)
    kept, to_delete, active_count = plan_cleanup(runs, keep)
    completed_count = len(kept) + len(to_delete)
    print(
        f"读取到 {len(runs)} 条 Actions 运行记录：已结束 {completed_count} 条，"
        f"尚未结束 {active_count} 条。",
        file=out,
    )
    print(
        f"保留最近 {keep} 条已结束记录（实际保留 {len(kept)} 条），"
        f"计划删除 {len(to_delete)} 条。",
        file=out,
    )
    if not to_delete:
        print("没有需要删除的运行记录。", file=out)
        return 0
    if dry_run:
        for run in to_delete:
            print(f"[预览] 将删除 {describe(run)}", file=out)
        print(
            f"预览完成：计划删除 {len(to_delete)} 条；未删除任何记录，未改变任何状态。",
            file=out,
        )
        return 0

    removed = 0
    failed = 0
    for run in to_delete:
        run_id = run["id"]
        try:
            client.request("DELETE", f"/repos/{repo}/actions/runs/{run_id}")
        except APIError as exc:
            if exc.status == 404:
                print(f"已不存在（可能已被其他任务清理）：{describe(run)}", file=out)
                removed += 1
                continue
            failed += 1
            print(f"错误：无法删除 {describe(run)}：{exc}", file=sys.stderr)
        except CleanupError as exc:
            failed += 1
            print(f"错误：无法删除 {describe(run)}：{exc}", file=sys.stderr)
        else:
            removed += 1
            print(f"已删除 {describe(run)}", file=out)
    print(
        f"清理完成：已移除 {removed} 条，失败 {failed} 条；"
        f"保留最近 {min(keep, len(kept))} 条已结束记录，跳过 {active_count} 条尚未结束的记录。",
        file=out,
    )
    if failed:
        print(
            f"有 {failed} 条运行记录删除失败；其余能删除的已处理，失败的记录将在下次清理时重试。",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="删除本仓库较早的已结束 GitHub Actions 运行记录，保留最近的记录。"
    )
    parser.add_argument(
        "--keep",
        type=non_negative_int,
        default=None,
        help="保留最近多少条已结束记录（默认读取 KEEP_RUNS，未设置时为 5）。",
    )
    parser.add_argument(
        "--repo", default=None, help="所有者/仓库名，默认读取 GITHUB_REPOSITORY。"
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="GitHub API 地址，默认读取 GITHUB_API_URL 或 https://api.github.com。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=env_flag("DRY_RUN"),
        help="只列出将删除的记录，不实际删除（默认读取 DRY_RUN）。",
    )
    args = parser.parse_args(argv)
    try:
        if args.keep is None:
            try:
                keep = non_negative_int(os.environ.get("KEEP_RUNS", "").strip() or DEFAULT_KEEP)
            except argparse.ArgumentTypeError:
                raise CleanupError(f"KEEP_RUNS 无效：{os.environ.get('KEEP_RUNS')!r}，必须是非负整数。") from None
        else:
            keep = args.keep
        repo = validate_repository(
            args.repo if args.repo is not None else os.environ.get("GITHUB_REPOSITORY", "").strip()
        )
        token = os.environ.get("GH_CLEANUP_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "")
        client = GitHubClient(
            token,
            api_url=args.api_url
            or os.environ.get("GITHUB_API_URL", "").strip()
            or DEFAULT_API_URL,
        )
        return run_cleanup(client, repo, keep=keep, dry_run=args.dry_run)
    except CleanupError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
