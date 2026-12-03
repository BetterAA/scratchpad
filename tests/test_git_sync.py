import datetime as dt
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from git_sync import (
    GitRepository,
    GitSyncError,
    normalize_items,
    parse_days,
    recent_cutoff,
    relative_path_for_title,
    validate_title,
)


def run_git(cwd, *args, env=None):
    return subprocess.run(
        ["git"] + list(args), cwd=cwd, check=True,
        capture_output=True, text=True, env=env,
    )


class GitSyncHelpersTest(unittest.TestCase):
    def test_validate_title_rejects_paths_and_keeps_unicode(self):
        self.assertEqual(validate_title("  工作记录  "), "工作记录")
        self.assertEqual(relative_path_for_title("工作记录"), ".scratchpad-content/工作记录.txt")
        with self.assertRaises(ValueError):
            validate_title("../outside")
        with self.assertRaises(ValueError):
            validate_title("bad/name")

    def test_normalize_items_uses_the_last_duplicate(self):
        self.assertEqual(
            normalize_items([
                {"title": "同名", "content": "old"},
                {"title": "同名", "content": "new"},
            ]),
            [{"title": "同名", "content": "new"}],
        )

    def test_parse_days_and_cutoff(self):
        self.assertEqual(parse_days(None), 1)
        self.assertEqual(parse_days(0), 1)
        self.assertEqual(parse_days(4000), 3650)
        now = dt.datetime(2026, 11, 23, 12, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(
            recent_cutoff(2, now),
            dt.datetime(2026, 11, 21, 12, 0, tzinfo=dt.timezone.utc),
        )


class GitRepositoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.temp.name, "work")
        self.remote = os.path.join(self.temp.name, "remote.git")
        self.key_path = Path(self.temp.name, "private", "git-sync.key")
        os.makedirs(self.root)
        run_git(self.temp.name, "init", "--bare", self.remote)
        run_git(self.root, "init")
        run_git(self.root, "config", "user.email", "test@example.com")
        run_git(self.root, "config", "user.name", "Git Sync Test")
        run_git(self.root, "branch", "-M", "main")
        run_git(self.root, "remote", "add", "origin", self.remote)
        with open(os.path.join(self.root, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("test\n")
        run_git(self.root, "add", "README.md")
        run_git(self.root, "commit", "-m", "initial")
        run_git(self.root, "push", "origin", "main")

    def tearDown(self):
        self.temp.cleanup()

    def clone_remote(self):
        other = os.path.join(self.temp.name, "other")
        run_git(self.temp.name, "clone", "--branch", "main", self.remote, other)
        run_git(other, "config", "user.email", "other@example.com")
        run_git(other, "config", "user.name", "Other Editor")
        return other

    def repository(self, root=None, **kwargs):
        return GitRepository(root or self.root, key_path=self.key_path, **kwargs)

    def remote_content(self, title):
        return next(item["content"] for item in self.repository(self.remote)._read_items("main", 3650)
                    if item["title"] == title)

    def remote_paths(self):
        return run_git(self.remote, "ls-tree", "-r", "--name-only", "main", "--",
                       ".scratchpad-content").stdout.splitlines()

    def commit_legacy_note(self, title, content):
        path = relative_path_for_title(title)
        note = Path(self.root, path)
        note.parent.mkdir(exist_ok=True)
        note.write_text(content, encoding="utf-8")
        run_git(self.root, "add", "--", path)
        run_git(self.root, "commit", "-m", "legacy note", "--", path)
        return path

    def test_push_encrypts_title_and_text_and_reuses_the_anonymous_path(self):
        repo = self.repository()
        title, content = "私密标题", "只在本机还原的正文\r\n🐾"
        repo.push([{"title": title, "content": content}])
        paths = self.remote_paths()
        self.assertEqual(len(paths), 1)
        self.assertTrue(paths[0].endswith(".enc"))
        self.assertNotIn(title, paths[0])
        blob = run_git(self.remote, "show", "main:" + paths[0]).stdout
        self.assertNotIn(title, blob)
        self.assertNotIn(content.splitlines()[0], blob)
        self.assertEqual(self.key_path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.key_path.name, run_git(self.root, "ls-files").stdout)

        other = self.repository(self.clone_remote())
        self.assertEqual(other.pull()["items"][0]["title"], title)
        self.assertEqual(other.pull()["items"][0]["content"], content)
        other.push([{"title": title, "content": "updated"}])
        self.assertEqual(self.remote_paths(), paths)
        self.assertEqual(self.remote_content(title), "updated")

    def test_pushing_a_legacy_title_replaces_only_that_plaintext_file(self):
        old_path = self.commit_legacy_note("legacy", "old")
        other_path = self.commit_legacy_note("another", "keep me")
        run_git(self.root, "push", "origin", "main")
        repo = self.repository()
        self.assertEqual({item["title"] for item in repo.pull()["items"]}, {"legacy", "another"})
        self.assertFalse(self.key_path.exists())

        repo.push([{"title": "legacy", "content": "replacement"}])

        self.assertNotIn(old_path, self.remote_paths())
        self.assertIn(other_path, self.remote_paths())
        self.assertEqual(self.remote_content("legacy"), "replacement")
        self.assertEqual(self.remote_content("another"), "keep me")

    def test_pending_plaintext_commits_are_not_uploaded_in_history(self):
        self.commit_legacy_note("pending", "private data from an older version")
        old_remote = run_git(self.remote, "rev-parse", "main").stdout

        with self.assertRaisesRegex(GitSyncError, "未推送的明文"):
            self.repository().push([{"title": "pending", "content": "replacement"}])

        self.assertEqual(run_git(self.remote, "rev-parse", "main").stdout, old_remote)

    def test_push_does_not_restore_plaintext_history_removed_from_remote(self):
        initial = run_git(self.remote, "rev-parse", "main").stdout.strip()
        self.commit_legacy_note("legacy", "previously published plaintext")
        run_git(self.root, "push", "origin", "main")
        repo = self.repository()
        items = [{"title": "legacy", "content": "encrypted replacement"}]
        repo.push(items)
        previous = run_git(self.remote, "rev-parse", "main").stdout.strip()
        run_git(self.remote, "update-ref", "refs/heads/main", initial, previous)

        with self.assertRaisesRegex(GitSyncError, "未推送的明文"):
            repo.push(items)

        self.assertEqual(run_git(self.remote, "rev-parse", "main").stdout.strip(), initial)

    def test_push_rechecks_plaintext_history_if_remote_rewinds_after_fetch(self):
        initial = run_git(self.remote, "rev-parse", "main").stdout.strip()
        self.commit_legacy_note("legacy", "previously published plaintext")
        run_git(self.root, "push", "origin", "main")
        repo = self.repository()
        repo.push([{"title": "legacy", "content": "encrypted replacement"}])
        previous = run_git(self.remote, "rev-parse", "main").stdout.strip()
        real_run = repo._run

        def rewind_before_push(args, **kwargs):
            if args[0] == "push":
                run_git(self.remote, "update-ref", "refs/heads/main", initial, previous)
            return real_run(args, **kwargs)

        with mock.patch.object(repo, "_run", side_effect=rewind_before_push):
            with self.assertRaisesRegex(GitSyncError, "未推送的明文"):
                repo.push([{"title": "legacy", "content": "another encrypted version"}])

        self.assertEqual(run_git(self.remote, "rev-parse", "main").stdout.strip(), initial)

    def test_missing_or_wrong_key_does_not_silently_start_another_vault(self):
        self.repository().push([{"title": "note", "content": "private"}])
        self.key_path.unlink()
        with self.assertRaisesRegex(GitSyncError, "密钥"):
            self.repository().pull()
        with self.assertRaisesRegex(GitSyncError, "密钥"):
            self.repository().push([{"title": "note", "content": "replace"}])
        self.assertFalse(self.key_path.exists())

        self.key_path.touch(mode=0o600)
        self.key_path.write_bytes(os.urandom(32))
        with self.assertRaisesRegex(GitSyncError, "密钥"):
            self.repository().pull()
        self.assertEqual(len(self.remote_paths()), 1)

    def test_pull_rejects_modified_ciphertext(self):
        repo = self.repository()
        repo.push([{"title": "note", "content": "private"}])
        path = self.remote_paths()[0]
        file = Path(self.root, path)
        value = file.read_text(encoding="ascii")
        index = len(value) // 2
        file.write_text(value[:index] + ("A" if value[index] != "A" else "B") + value[index+1:],
                        encoding="ascii")
        run_git(self.root, "add", "--", path)
        run_git(self.root, "commit", "-m", "change encrypted blob")
        run_git(self.root, "push", "origin", "main")

        with self.assertRaisesRegex(GitSyncError, "密文"):
            repo.pull()

    def test_push_overwrites_same_title_and_pull_returns_recent_content(self):
        repo = self.repository()
        repo.push([{"title": "工作记录", "content": "first"}])
        repo.push([{"title": "工作记录", "content": "latest"}])
        self.assertEqual(self.remote_content("工作记录"), "latest")
        pulled = repo.pull(1)
        self.assertEqual(pulled["items"][0]["content"], "latest")

    def test_push_rejects_invalid_item_before_writing(self):
        repo = self.repository()
        with self.assertRaises(GitSyncError):
            repo.push([{"title": "bad/name", "content": "unsafe"}])
        self.assertFalse(os.path.exists(os.path.join(self.root, ".scratchpad-content")))

    def test_remote_git_commands_allow_slow_credentials_and_network(self):
        completed = subprocess.CompletedProcess([], 0, "", "")
        for args, expected_timeout in (
            (["push", "origin", "main"], 120),
            (["pull", "--ff-only", "origin", "main"], 120),
            (["fetch", "origin"], 120),
            (["rev-parse", "HEAD"], 30),
            (["rev-parse", "--verify", "pull"], 30),
        ):
            with self.subTest(args=args):
                with mock.patch("git_sync.subprocess.run", return_value=completed) as run:
                    self.repository()._run(args)
                self.assertEqual(run.call_args[1]["timeout"], expected_timeout)

    def test_timeout_messages_distinguish_remote_and_local_commands(self):
        for command in ("push", "pull", "fetch", "log"):
            with self.subTest(command=command):
                error = subprocess.TimeoutExpired(["git", command], 120)
                with mock.patch("git_sync.subprocess.run", side_effect=error):
                    with self.assertRaises(GitSyncError) as raised:
                        self.repository(timeout=120)._run([command])
                message = str(raised.exception)
                if command == "log":
                    self.assertEqual(message, "Git 操作超时")
                else:
                    self.assertIn("Git 远端操作超时（120 秒）", message)
                    self.assertIn("网络或 Git 登录状态", message)

    def test_retry_push_uploads_local_commit_after_a_network_timeout(self):
        repo = self.repository()
        items = [{"title": "工作记录", "content": "saved before timeout"}]
        original_run = subprocess.run

        def timeout_on_push(command, **kwargs):
            if command[1] == "push":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return original_run(command, **kwargs)

        with mock.patch("git_sync.subprocess.run", side_effect=timeout_on_push):
            with self.assertRaises(GitSyncError):
                repo.push(items)

        local_commit = run_git(self.root, "rev-parse", "HEAD").stdout
        self.assertNotEqual(
            run_git(self.remote, "rev-parse", "main").stdout, local_commit,
        )
        repo.push(items)
        self.assertEqual(
            run_git(self.remote, "rev-parse", "main").stdout, local_commit,
        )
        self.assertEqual(self.remote_content("工作记录"), items[0]["content"])

    def test_push_retries_pending_commit_when_content_unchanged(self):
        repo = self.repository()
        repo.push([{"title": "笔记", "content": "v1"}])

        # 模拟推送失败：远端暂时不可用，提交只保存在本地
        broken = os.path.join(self.temp.name, "broken.git")
        os.rename(self.remote, broken)
        with self.assertRaises(GitSyncError):
            repo.push([{"title": "笔记", "content": "v2"}])
        os.rename(broken, self.remote)

        # 内容无新变化时重试，应把滞留的本地提交补推到远端
        result = repo.push([{"title": "笔记", "content": "v2"}])
        self.assertFalse(result["changed"])
        self.assertEqual(result["pushed"], 1)
        self.assertEqual(self.remote_content("笔记"), "v2")

    def test_push_without_changes_and_without_pending_commits(self):
        repo = self.repository()
        repo.push([{"title": "笔记", "content": "v1"}])
        result = repo.push([{"title": "笔记", "content": "v1"}])
        self.assertEqual(
            result, {"changed": False, "count": 0, "commit": "", "pushed": 0}
        )

    def test_push_preserves_remote_updates_when_branches_diverge(self):
        other = self.clone_remote()
        with open(os.path.join(other, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("remote documentation\n")
        run_git(other, "add", "README.md")
        run_git(other, "commit", "-m", "remote documentation")
        self.repository(other).push([{"title": "远端笔记", "content": "keep remote"}])
        remote_commit = run_git(self.remote, "rev-parse", "main").stdout.strip()

        result = self.repository().push([{"title": "本地笔记", "content": "keep local"}])

        self.assertTrue(result["changed"])
        self.assertEqual(self.remote_content("本地笔记"), "keep local")
        self.assertEqual(self.remote_content("远端笔记"), "keep remote")
        self.assertEqual(run_git(self.remote, "show", "main:README.md").stdout, "remote documentation\n")
        run_git(self.root, "merge-base", "--is-ancestor", remote_commit, "HEAD")

    def test_push_uses_submitted_content_for_a_conflicting_title(self):
        repo = self.repository()
        repo.push([{"title": "工作记录", "content": "initial\n"}])
        other = self.clone_remote()
        self.repository(other).push([
            {"title": "工作记录", "content": "remote edit\n"},
            {"title": "远端新增", "content": "preserve"},
        ])

        repo.push([{"title": "工作记录", "content": "local edit\n"}])

        self.assertEqual(self.remote_content("工作记录"), "local edit\n")
        self.assertEqual(self.remote_content("远端新增"), "preserve")
        self.assertEqual(run_git(self.root, "ls-files", "-u").stdout, "")

    def test_same_title_overwrite_does_not_combine_nonconflicting_edits(self):
        repo = self.repository()
        seed = "first\nsecond\nthird\nfourth\nfifth\n"
        repo.push([{"title": "工作记录", "content": seed}])
        other = self.clone_remote()
        self.repository(other).push([
            {"title": "工作记录", "content": seed.replace("first", "remote first")},
        ])
        local_content = seed.replace("fifth", "local fifth")

        repo.push([{"title": "工作记录", "content": local_content}])

        self.assertEqual(self.remote_content("工作记录"), local_content)

    def test_push_retries_if_remote_advances_again_during_sync(self):
        repo = self.repository()
        other = self.clone_remote()
        other_repo = self.repository(other)
        other_repo.push([{"title": "远端笔记", "content": "first remote edit"}])
        real_run = repo._run
        push_attempts = []

        def advance_remote_on_retry(args, **kwargs):
            if args[0] == "push":
                push_attempts.append(args)
                if len(push_attempts) == 1:
                    other_repo.push([{"title": "远端笔记", "content": "second remote edit"}])
            return real_run(args, **kwargs)

        with mock.patch.object(repo, "_run", side_effect=advance_remote_on_retry):
            repo.push([{"title": "本地笔记", "content": "local edit"}])

        self.assertEqual(len(push_attempts), 2)
        self.assertEqual(self.remote_content("远端笔记"), "second remote edit")
        self.assertEqual(self.remote_content("本地笔记"), "local edit")

    def test_conflict_outside_submitted_titles_aborts_and_keeps_both_versions(self):
        other = self.clone_remote()
        for root, content in ((self.root, "local code\n"), (other, "remote code\n")):
            with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as handle:
                handle.write(content)
            run_git(root, "add", "README.md")
            run_git(root, "commit", "-m", "edit documentation")
        run_git(other, "push", "origin", "main")

        with self.assertRaisesRegex(GitSyncError, "README.md"):
            self.repository().push([{"title": "本地笔记", "content": "saved locally"}])

        self.assertEqual(run_git(self.root, "show", "HEAD:README.md").stdout, "local code\n")
        self.assertEqual(run_git(self.remote, "show", "main:README.md").stdout, "remote code\n")
        self.assertEqual(self.repository()._read_items("HEAD", 1)[0]["content"], "saved locally")
        self.assertEqual(run_git(self.root, "status", "--porcelain", "--untracked-files=no").stdout, "")
        self.assertNotEqual(subprocess.run(
            ["git", "rev-parse", "--verify", "MERGE_HEAD"], cwd=self.root,
            capture_output=True, text=True,
        ).returncode, 0)

    def test_remote_sync_preserves_unrelated_staged_changes(self):
        other = self.clone_remote()
        self.repository(other).push([{"title": "远端笔记", "content": "remote edit"}])
        with open(os.path.join(self.root, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("uncommitted code\n")
        run_git(self.root, "add", "README.md")

        with self.assertRaisesRegex(GitSyncError, "未提交"):
            self.repository().push([{"title": "本地笔记", "content": "local edit"}])

        self.assertEqual(run_git(self.root, "show", ":README.md").stdout, "uncommitted code\n")
        self.assertEqual(run_git(self.root, "show", "HEAD:README.md").stdout, "test\n")
        self.assertEqual(self.remote_content("远端笔记"), "remote edit")

    def test_git_error_keeps_the_cause_before_trailing_hints(self):
        result = subprocess.CompletedProcess(
            ["git", "push"], 1, "",
            "fatal: Authentication failed\nhint: See git help for details.\n",
        )
        with mock.patch("git_sync.subprocess.run", return_value=result):
            with self.assertRaisesRegex(GitSyncError, "Authentication failed"):
                self.repository()._run(["push", "origin", "main"])

    def test_remote_rename_does_not_change_another_title(self):
        repo = self.repository()
        self.commit_legacy_note("原标题", "original remote text\n")
        run_git(self.root, "push", "origin", "main")
        other = self.clone_remote()
        run_git(other, "mv", relative_path_for_title("原标题"), relative_path_for_title("新标题"))
        run_git(other, "commit", "-m", "rename a title")
        run_git(other, "push", "origin", "main")

        repo.push([{"title": "原标题", "content": "local replacement\n"}])

        self.assertEqual(self.remote_content("原标题"), "local replacement\n")
        self.assertEqual(self.remote_content("新标题"), "original remote text\n")

    def test_remote_symlink_is_replaced_without_overwriting_its_target(self):
        repo = self.repository()
        items = [{"title": "工作记录", "content": "local note\n"}]
        repo.push(items)
        other = self.clone_remote()
        encrypted_path = self.remote_paths()[0]
        note = os.path.join(other, encrypted_path)
        os.unlink(note)
        os.symlink("../README.md", note)
        run_git(other, "add", "--", encrypted_path)
        run_git(other, "commit", "-m", "replace note with symlink")
        run_git(other, "push", "origin", "main")

        repo.push(items)

        self.assertEqual(self.remote_content("工作记录"), "local note\n")
        self.assertEqual(run_git(self.remote, "show", "main:README.md").stdout, "test\n")
        self.assertEqual(run_git(self.root, "show", "HEAD:README.md").stdout, "test\n")
        self.assertFalse(os.path.islink(os.path.join(self.root, encrypted_path)))

    def test_symlinked_sync_directory_is_rejected_before_writing(self):
        outside = os.path.join(self.temp.name, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.root, ".scratchpad-content"))

        with self.assertRaisesRegex(GitSyncError, "符号链接"):
            self.repository().push([{"title": "笔记", "content": "must stay local"}])

        self.assertEqual(os.listdir(outside), [])

    def test_failed_merge_cleanup_keeps_both_errors_and_recovery_instructions(self):
        other = self.clone_remote()
        with open(os.path.join(other, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("remote documentation\n")
        run_git(other, "add", "README.md")
        run_git(other, "commit", "-m", "update documentation")
        run_git(other, "push", "origin", "main")
        hook = os.path.join(self.root, ".git", "hooks", "pre-commit")
        with open(hook, "w", encoding="utf-8") as handle:
            handle.write(
                '#!/bin/sh\n'
                'if git rev-parse --verify -q MERGE_HEAD >/dev/null; then\n'
                '  echo "hook edited file" > README.md\n'
                '  echo "original hook failure" >&2\n'
                '  exit 1\n'
                'fi\n'
            )
        os.chmod(hook, 0o755)

        with self.assertRaises(GitSyncError) as raised:
            self.repository().push([{"title": "本地笔记", "content": "saved note"}])

        message = str(raised.exception)
        self.assertIn("original hook failure", message)
        self.assertIn("撤销合并", message)
        self.assertIn("未完成的合并", message)
        self.assertNotIn("再次推送可继续补发", message)
        self.assertEqual(self.repository()._read_items("HEAD", 1)[0]["content"], "saved note")
        with open(os.path.join(self.root, "README.md"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hook edited file\n")


if __name__ == "__main__":
    unittest.main()
