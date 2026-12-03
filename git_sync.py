#!/usr/bin/env python3
"""Git synchronization for Scratchpad editor content."""

import base64
import datetime as dt
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None


SYNC_DIR = ".scratchpad-content"
DEFAULT_DAYS = 1
MIN_DAYS = 1
MAX_DAYS = 3650
GIT_TIMEOUT = 30
GIT_NETWORK_TIMEOUT = 120
REMOTE_GIT_COMMANDS = frozenset(("fetch", "pull", "push"))
MAX_PUSH_ATTEMPTS = 3
SYNC_COMMIT_MESSAGE = "scratchpad: sync editor content"
ENCRYPTED_NAME = re.compile(r"v1-([0-9a-f]{32})-[0-9a-f]{64}\.enc")
KEY_SIZE = 32
NONCE_SIZE = 12


class GitSyncError(RuntimeError):
    """Raised when Git synchronization cannot complete."""


class GitSyncValidationError(GitSyncError):
    """Raised when the browser sends invalid synchronization content."""


def validate_title(value):
    if not isinstance(value, str):
        raise ValueError("标题必须是文本")
    title = value.strip()
    if not title:
        raise ValueError("标题不能为空")
    if title in (".", ".."):
        raise ValueError("标题不能是路径名")
    if "/" in title or "\\" in title or "\x00" in title:
        raise ValueError("标题不能包含斜杠")
    if any(ord(char) < 32 or ord(char) == 127 for char in title):
        raise ValueError("标题包含不可用字符")
    return title


def relative_path_for_title(value):
    return os.path.join(SYNC_DIR, validate_title(value) + ".txt")


def title_from_relative_path(path):
    normalized = str(path).replace("\\", "/")
    prefix = SYNC_DIR + "/"
    if not normalized.startswith(prefix) or not normalized.endswith(".txt"):
        raise ValueError("同步目录存在非法文件名")
    return validate_title(normalized[len(prefix):-4])


def normalize_items(items):
    if not isinstance(items, list):
        raise ValueError("items 必须是数组")
    normalized = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("同步内容格式不正确")
        title = validate_title(item.get("title"))
        content = item.get("content", "")
        if not isinstance(content, str):
            raise ValueError("内容必须是文本")
        normalized[title] = content
    return [{"title": title, "content": content} for title, content in normalized.items()]


def parse_days(value):
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    return max(MIN_DAYS, min(MAX_DAYS, days))


def _as_utc(value):
    if value is None:
        value = dt.datetime.now(dt.timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def recent_cutoff(days, now=None):
    return _as_utc(now) - dt.timedelta(days=parse_days(days))


def _parse_commit_time(value):
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _as_utc(dt.datetime.fromisoformat(text))
    except ValueError as exc:
        raise GitSyncError("Git 提交时间格式不正确") from exc


def _git_error_detail(result):
    return "\n".join(
        output.strip() for output in (result.stderr, result.stdout) if output.strip()
    ) or "Git 操作失败"


def _default_key_path():
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Scratchpad" / "git-sync.key"
    return Path.home() / ".config" / "scratchpad" / "git-sync.key"


class _NoteCipher:
    def __init__(self, key):
        self.key_id = self._derive(key, b"key-id")[:16].hex()
        self.name_key = self._derive(key, b"filename")
        self.aes = AESGCM(self._derive(key, b"content"))

    @staticmethod
    def _derive(key, purpose):
        return hmac.digest(key, b"scratchpad/git-sync/v1/" + purpose, "sha256")

    def path(self, title):
        digest = hmac.digest(self.name_key, title.encode("utf-8"), "sha256").hex()
        return "{}/v1-{}-{}.enc".format(SYNC_DIR, self.key_id, digest)

    def check_paths(self, paths):
        for path in paths:
            if not path.endswith(".enc"):
                continue
            name = ENCRYPTED_NAME.fullmatch(os.path.basename(path))
            if not name:
                raise GitSyncError("发现无法识别的 Git 密文文件名")
            if name[1] != self.key_id:
                raise GitSyncError("本机 Git 同步密钥与仓库不匹配，请恢复原密钥后重试")

    def encrypt(self, path, item):
        nonce = os.urandom(NONCE_SIZE)
        plaintext = json.dumps(item, separators=(",", ":")).encode("utf-8")
        sealed = self.aes.encrypt(nonce, plaintext, path.encode("ascii"))
        return base64.b64encode(nonce + sealed).decode("ascii") + "\n"

    def decrypt(self, path, value):
        try:
            sealed = base64.b64decode(value.strip(), validate=True)
            plaintext = self.aes.decrypt(sealed[:NONCE_SIZE], sealed[NONCE_SIZE:], path.encode("ascii"))
            items = normalize_items([json.loads(plaintext)])
            item = items[0]
            if self.path(item["title"]) != path:
                raise ValueError("Title does not match encrypted path")
        except (ValueError, InvalidTag) as exc:
            raise GitSyncError("Git 密文损坏、被修改或无法解密") from exc
        return item


class GitRepository:
    def __init__(self, root, now=None, timeout=GIT_TIMEOUT, key_path=None):
        self.root = os.path.abspath(root)
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.timeout = timeout
        self.key_path = Path(key_path).expanduser() if key_path is not None else _default_key_path()
        self._lock = threading.Lock()

    def _run(self, args, check=True):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["LC_ALL"] = "C"
        is_remote = bool(args) and str(args[0]) in REMOTE_GIT_COMMANDS
        timeout = GIT_NETWORK_TIMEOUT if is_remote else self.timeout
        try:
            result = subprocess.run(
                ["git"] + [str(arg) for arg in args],
                cwd=self.root,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise GitSyncError("找不到 Git 命令") from exc
        except subprocess.TimeoutExpired as exc:
            if is_remote:
                raise GitSyncError(
                    "Git 远端操作超时（{} 秒），请检查网络或 Git 登录状态".format(timeout)
                ) from exc
            raise GitSyncError("Git 操作超时") from exc

        if check and result.returncode != 0:
            raise GitSyncError(_git_error_detail(result))
        return result

    def status(self):
        try:
            branch = self._run(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        except GitSyncError as exc:
            raise GitSyncError("当前目录不是可用的 Git 仓库") from exc
        if not branch or branch == "HEAD":
            raise GitSyncError("当前 Git 仓库处于 detached HEAD")
        try:
            remote = self._run(["remote", "get-url", "origin"]).stdout.strip()
        except GitSyncError as exc:
            raise GitSyncError("当前仓库没有配置 origin 远端") from exc
        if not remote:
            raise GitSyncError("当前仓库没有配置 origin 远端")
        return {"branch": branch, "remote": remote}

    def _ahead_count(self, branch):
        """Return how many local commits are not on origin yet."""
        try:
            result = self._run([
                "rev-list", "--count", "origin/{0}..{0}".format(branch)
            ])
        except GitSyncError:
            return 0
        try:
            return int(result.stdout.strip() or "0")
        except ValueError:
            return 0

    def _merge_in_progress(self):
        return self._run([
            "rev-parse", "--verify", "--quiet", "MERGE_HEAD"
        ], check=False).returncode == 0

    def _read_key(self):
        root = os.path.realpath(self.root)
        if os.path.commonpath([root, os.path.realpath(self.key_path)]) == root:
            raise GitSyncError("Git 同步密钥必须保存在仓库之外")
        try:
            fd = os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                metadata = os.fstat(handle.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                    raise GitSyncError("Git 同步密钥必须是仅当前用户可读写的普通文件")
                key = handle.read(KEY_SIZE + 1)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise GitSyncError("无法读取本机 Git 同步密钥") from exc
        if len(key) != KEY_SIZE:
            raise GitSyncError("本机 Git 同步密钥格式不正确，请恢复原密钥后重试")
        return key

    def _create_key(self):
        try:
            self.key_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.key_path.parent) as handle:
                handle.write(os.urandom(KEY_SIZE))
                handle.flush()
                os.fsync(handle.fileno())
                try:
                    os.link(handle.name, self.key_path)
                except FileExistsError:
                    pass
        except OSError as exc:
            raise GitSyncError("无法保存本机 Git 同步密钥") from exc
        key = self._read_key()
        if key is None:
            raise GitSyncError("无法读取新建的 Git 同步密钥")
        return key

    def _cipher(self, paths, key, create=False):
        has_encrypted = any(path.endswith(".enc") for path in paths)
        if not has_encrypted and not create:
            return None
        if AESGCM is None:
            raise GitSyncError("缺少 Git 加密组件，请用启动器重新打开编辑器，或安装 cryptography")
        if key is None:
            if has_encrypted:
                raise GitSyncError("缺少本机 Git 同步密钥，请恢复原密钥后重试")
            key = self._create_key()
        cipher = _NoteCipher(key)
        cipher.check_paths(paths)
        return cipher

    def _note_tree(self, revision):
        if not revision:
            return {}
        result = self._run(["ls-tree", "-r", "-z", revision, "--", SYNC_DIR])
        files = {}
        for entry in filter(None, result.stdout.split("\0")):
            metadata, path = entry.split("\t", 1)
            mode, kind, oid = metadata.split()
            if kind == "blob" and os.path.dirname(path) == SYNC_DIR and path.endswith((".txt", ".enc")):
                files[path] = (mode, oid)
        return files

    def _fetch_branch(self, branch, allow_missing=False):
        ref = "refs/heads/" + branch
        result = self._run(["fetch", "--no-tags", "origin", ref], check=False)
        if result.returncode:
            if allow_missing and "couldn't find remote ref " + ref in result.stderr:
                return None
            raise GitSyncError(_git_error_detail(result))
        return self._run(["rev-parse", "--verify", "FETCH_HEAD"]).stdout.strip()

    def _reject_unpublished_plaintext(self, remote_commit, local_commit="HEAD"):
        revisions = [local_commit] + (["^" + remote_commit] if remote_commit else [])
        result = self._run([
            "log", "--full-history", "-c", "--no-renames", "--name-only", "--format=",
            "--diff-filter=AMT", "-z",
        ] + revisions + ["--", SYNC_DIR])
        if any(path.endswith(".txt") for path in result.stdout.split("\0")):
            raise GitSyncError("发现未推送的明文草稿提交，请先处理这些本地提交再重试；没有上传明文")

    def _prepare_items(self, items, files, cipher):
        prepared = {}
        for item in items:
            title = item["title"]
            path = cipher.path(title)
            if path in files and files[path][0] in ("100644", "100755"):
                value = self._run(["cat-file", "blob", files[path][1]]).stdout
                try:
                    if cipher.decrypt(path, value) == item:
                        prepared[path] = value
                        continue
                except GitSyncError:
                    pass
            prepared[path] = cipher.encrypt(path, item)
        return prepared

    def _write_items(self, prepared, legacy_paths, merging=False):
        sync_directory = os.path.join(self.root, SYNC_DIR)
        if os.path.islink(sync_directory):
            raise GitSyncError("同步目录不能是符号链接")
        tracked = self._run([
            "--literal-pathspecs", "ls-files", "-z", "--",
        ] + sorted(legacy_paths)).stdout.split("\0")
        deletions = sorted(set(tracked) & legacy_paths)
        try:
            os.makedirs(sync_directory, exist_ok=True)
            for relative_path, content in prepared.items():
                absolute_path = os.path.join(self.root, relative_path)
                temporary_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="ascii", newline="", delete=False,
                        dir=sync_directory, prefix=".scratchpad-write-",
                    ) as handle:
                        temporary_path = handle.name
                        handle.write(content)
                    # 替换目录项，避免跟随同标题的符号链接或修改硬链接目标。
                    os.replace(temporary_path, absolute_path)
                finally:
                    if temporary_path and os.path.exists(temporary_path):
                        os.unlink(temporary_path)
        except (OSError, ValueError) as exc:
            raise GitSyncError("无法写入同步内容：{}".format(exc)) from exc
        if deletions:
            self._run(["--literal-pathspecs", "rm"] + (["-f"] if merging else []) + ["--"] + deletions)
        return list(prepared) + deletions

    def _sync_remote(self, remote_commit, prepared, legacy_paths):
        if self._run(["status", "--porcelain", "--untracked-files=no"]).stdout.strip():
            raise GitSyncError("本地还有未提交的其他改动，请先保存这些改动后重试")
        paths = set(prepared) | legacy_paths
        try:
            # 标题按文件路径识别；resolve 不会把旧标题的改动传播到重命名后的其他标题。
            result = self._run([
                "merge", "--strategy=resolve", "--no-ff", "--no-commit",
                "--no-edit", remote_commit
            ], check=False)
            if not self._merge_in_progress():
                if result.returncode:
                    raise GitSyncError(_git_error_detail(result))
                return
            conflicts = set(filter(None, self._run([
                "diff", "--name-only", "--diff-filter=U", "-z"
            ]).stdout.split("\0")))
            outside_titles = sorted(conflicts - paths)
            if outside_titles:
                raise GitSyncError(
                    "远端更新与本地其他文件冲突，请先处理这些文件后重试：{}".format(
                        "、".join(outside_titles)
                    )
                )
            self._write_items(prepared, legacy_paths, merging=True)
            self._run(["add", "--"] + list(prepared))
            self._run(["commit", "--no-edit"])
        except GitSyncError as exc:
            if self._merge_in_progress():
                try:
                    self._run(["merge", "--abort"])
                except GitSyncError as cleanup_error:
                    raise GitSyncError(
                        "自动合并失败：{}\n撤销合并也失败：{}\n"
                        "本地改动已保留，仓库仍有未完成的合并，"
                        "请先检查并处理合并状态后重试。".format(exc, cleanup_error)
                    ) from exc
            raise

    def _is_ancestor(self, ancestor, commit):
        result = self._run(["merge-base", "--is-ancestor", ancestor, commit], check=False)
        if result.returncode not in (0, 1):
            raise GitSyncError(_git_error_detail(result))
        return result.returncode == 0

    def _push_branch(self, branch, prepared, legacy_paths, cipher, remote_commit):
        synced = False
        destination = "refs/heads/" + branch
        for attempt in range(MAX_PUSH_ATTEMPTS):
            cipher.check_paths(self._note_tree(remote_commit))
            local_commit = self._run(["rev-parse", "--verify", destination]).stdout.strip()
            self._reject_unpublished_plaintext(remote_commit, local_commit)
            if remote_commit and not self._is_ancestor(remote_commit, local_commit):
                self._sync_remote(remote_commit, prepared, legacy_paths)
                local_commit = self._run(["rev-parse", "--verify", destination]).stdout.strip()
                if not self._is_ancestor(remote_commit, local_commit):
                    raise GitSyncError("本地分支已变化，请重试推送")
                self._reject_unpublished_plaintext(remote_commit, local_commit)
                synced = True
            # 只允许快进，且远端必须仍指向刚检查过的提交。
            lease = "--force-with-lease={}:{}".format(destination, remote_commit or "")
            result = self._run([
                "push", "--porcelain", "--no-follow-tags", lease, "origin", local_commit + ":" + destination,
            ], check=False)
            if result.returncode == 0:
                return synced
            detail = _git_error_detail(result)
            if not any(reason in detail for reason in ("(stale info)", "(non-fast-forward)", "(fetch first)")):
                raise GitSyncError(detail)
            if attempt < MAX_PUSH_ATTEMPTS - 1:
                remote_commit = self._fetch_branch(branch, allow_missing=True)
        raise GitSyncError("远端在推送期间持续更新，请稍后重试")

    def push(self, items):
        with self._lock:
            return self._push(items)

    def _push(self, items):
        try:
            normalized = normalize_items(items)
        except ValueError as exc:
            raise GitSyncValidationError(str(exc)) from exc
        if not normalized:
            raise GitSyncError("没有可推送的内容")

        repository = self.status()
        branch = repository["branch"]
        if self._merge_in_progress():
            raise GitSyncError("仓库有尚未完成的合并，请先完成或取消合并后重试")
        head_files = self._note_tree("HEAD")
        key = self._read_key()
        fetch_error = None
        try:
            remote_commit = self._fetch_branch(branch, allow_missing=True)
        except GitSyncError as exc:
            if key is None:
                raise
            fetch_error = exc
            tracking = self._run([
                "rev-parse", "--verify", "--quiet", "refs/remotes/origin/" + branch,
            ], check=False)
            remote_commit = tracking.stdout.strip() if tracking.returncode == 0 else None
        self._reject_unpublished_plaintext(remote_commit)
        cipher = self._cipher(set(head_files) | set(self._note_tree(remote_commit)), key, create=True)
        prepared = self._prepare_items(normalized, head_files, cipher)
        legacy_paths = {relative_path_for_title(item["title"]) for item in normalized}
        paths = self._write_items(prepared, legacy_paths)

        changed = self._run(["--literal-pathspecs", "status", "--porcelain", "--"] + paths).stdout.strip()
        ahead = self._ahead_count(branch)
        if changed:
            self._run(["add", "--"] + list(prepared))
            self._run([
                "--literal-pathspecs", "commit", "--only", "-m", SYNC_COMMIT_MESSAGE, "--"
            ] + paths)
        try:
            if fetch_error is not None:
                raise fetch_error
            # 内容无变化也要补推上次失败滞留的本地提交。
            synced = self._push_branch(branch, prepared, legacy_paths, cipher, remote_commit)
        except GitSyncError as exc:
            raise GitSyncError("提交已保存在本地，但推送远端失败：{}".format(exc)) from exc
        changed = bool(changed or synced)
        commit = self._run(["rev-parse", "--short", "HEAD"]).stdout.strip()
        if not changed:
            return {
                "changed": False, "count": 0,
                "commit": commit if ahead else "", "pushed": ahead,
            }
        return {"changed": True, "count": len(prepared), "commit": commit, "pushed": 0}

    def pull(self, days=DEFAULT_DAYS):
        with self._lock:
            return self._pull(days)

    def _pull(self, days=DEFAULT_DAYS):
        repository = self.status()
        normalized_days = parse_days(days)
        remote_commit = self._fetch_branch(repository["branch"], allow_missing=True)
        return {"days": normalized_days, "items": self._read_items(remote_commit, normalized_days)}

    def _read_items(self, revision, days):
        files = self._note_tree(revision)
        cipher = self._cipher(files, self._read_key()) if any(path.endswith(".enc") for path in files) else None
        cutoff = recent_cutoff(days, self.now())
        items = {}
        for path, (mode, oid) in files.items():
            encrypted = path.endswith(".enc")
            if not encrypted and mode not in ("100644", "100755"):
                continue
            committed_at = self._run([
                "--literal-pathspecs", "log", "-1", "--format=%cI", revision, "--", path,
            ]).stdout.strip()
            if not committed_at or _parse_commit_time(committed_at) < cutoff:
                continue
            if encrypted and mode not in ("100644", "100755"):
                raise GitSyncError("Git 密文不是普通文件")
            value = self._run(["cat-file", "blob", oid]).stdout
            if encrypted:
                item = cipher.decrypt(path, value)
            else:
                try:
                    item = {"title": title_from_relative_path(path), "content": value}
                except ValueError as exc:
                    raise GitSyncError(str(exc)) from exc
                if item["title"] in items:
                    continue
            items[item["title"]] = {**item, "committedAt": committed_at}
        return list(items.values())

