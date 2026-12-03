"""prflow 纯逻辑的单元测试。运行：python3 -m unittest discover -s .github/prflow/tests -v"""
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import agents  # noqa: E402
import lib  # noqa: E402
import release  # noqa: E402
import review  # noqa: E402

DIFF = """\
diff --git a/internal/a.go b/internal/a.go
index 111..222 100644
--- a/internal/a.go
+++ b/internal/a.go
@@ -10,4 +10,5 @@ func A() {
 keep
-old
+new one
+new two
 tail
@@ -40,2 +41,2 @@
 ctx
+added
diff --git a/migrations/0002.sql b/migrations/0002.sql
new file mode 100644
--- /dev/null
+++ b/migrations/0002.sql
@@ -0,0 +1,2 @@
+-- comment
+ALTER TABLE t ADD c INT;
diff --git a/old.sql b/old.sql
deleted file mode 100644
--- a/old.sql
+++ /dev/null
@@ -1,2 +0,0 @@
--- a removed sql comment
-DROP TABLE t;
"""


class MarkerTest(unittest.TestCase):
    def test_roundtrip_survives_comment_terminators(self):
        data = {"kind": "finding", "id": "c1", "reason": "a --> b -- c", "title": "标题 {x}"}
        body = "正文\n\n" + lib.make_marker(data)
        self.assertNotIn("-->", body[:-4])
        self.assertEqual(lib.parse_marker(body), data)

    def test_replace_keeps_visible_text(self):
        body = "**严重** 文本\n\n" + lib.make_marker({"id": "c1", "state": "open"})
        out = lib.replace_marker(body, {"id": "c1", "state": "dismissed"})
        self.assertTrue(out.startswith("**严重** 文本"))
        self.assertEqual(lib.parse_marker(out)["state"], "dismissed")

    def test_no_marker(self):
        self.assertIsNone(lib.parse_marker("plain"))
        self.assertIsNone(lib.parse_marker("<!-- prflow {broken -->"))


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.lines = lib.changed_lines(DIFF)

    def test_modified_file_lines(self):
        self.assertEqual(self.lines["internal/a.go"], {10, 11, 12, 13, 41, 42})

    def test_new_file(self):
        self.assertEqual(self.lines["migrations/0002.sql"], {1, 2})

    def test_deleted_file_is_file_level_only(self):
        self.assertEqual(self.lines["old.sql"], set())

    def test_anchor_inline(self):
        self.assertEqual(lib.anchor({"file": "internal/a.go", "line": 11}, self.lines),
                         {"path": "internal/a.go", "line": 11, "note": ""})

    def test_anchor_falls_back_to_file_level(self):
        got = lib.anchor({"file": "internal/a.go", "line": 300}, self.lines)
        self.assertEqual((got["path"], got["line"]), ("internal/a.go", None))
        self.assertIn("300", got["note"])

    def test_anchor_unknown_file_goes_to_first_changed_file(self):
        got = lib.anchor({"file": "elsewhere.go", "line": 5}, self.lines)
        self.assertEqual((got["path"], got["line"]), ("internal/a.go", None))
        self.assertIn("elsewhere.go:5", got["note"])

    def test_anchor_without_any_file(self):
        self.assertIsNone(lib.anchor({"file": "x", "line": 1}, {})["path"])


class GateTest(unittest.TestCase):
    def f(self, severity, state):
        return {"severity": severity, "state": state}

    def test_open_critical_blocks(self):
        state, text = lib.gate([self.f("critical", "open"), self.f("warning", "open")])
        self.assertEqual(state, "failure")
        self.assertIn("1", text)

    def test_fixed_and_dismissed_do_not_block(self):
        state, text = lib.gate([self.f("critical", "fixed"), self.f("critical", "dismissed"),
                                self.f("warning", "open"), self.f("suggestion", "open")])
        self.assertEqual(state, "success")
        self.assertEqual(text, "严重 0 · 警告 1 · 建议 1 · 已确认误报 1")

    def test_warnings_alone_do_not_block(self):
        self.assertEqual(lib.gate([self.f("warning", "open")])[0], "success")

    def test_empty(self):
        self.assertEqual(lib.gate([]), ("success", "严重 0 · 警告 0 · 建议 0"))


class DismissTest(unittest.TestCase):
    def test_author_cannot_dismiss_own_pr(self):
        ok, why = lib.can_dismiss("Alice", "User", "alice", "admin")
        self.assertFalse(ok)
        self.assertIn("作者", why)

    def test_other_member_with_write_can(self):
        for perm in ("write", "maintain", "admin"):
            self.assertTrue(lib.can_dismiss("bob", "User", "alice", perm)[0])

    def test_read_only_or_bot_cannot(self):
        self.assertFalse(lib.can_dismiss("bob", "User", "alice", "read")[0])
        self.assertFalse(lib.can_dismiss("bot", "Bot", "alice", "write")[0])

    def test_member_can_dismiss_on_bot_authored_pr(self):
        self.assertTrue(lib.can_dismiss("alice", "User", "dependabot[bot]", "write")[0])

    def test_reason_parsing(self):
        self.assertEqual(lib.dismiss_reason("/false-positive 上游已校验"), "上游已校验")
        self.assertEqual(lib.dismiss_reason("  /false-positive\n多行理由 "), "多行理由")
        self.assertEqual(lib.dismiss_reason("/false-positive"), "")
        self.assertIsNone(lib.dismiss_reason("/false-positives x"))
        self.assertIsNone(lib.dismiss_reason("我觉得是 /false-positive"))


class MatchTest(unittest.TestCase):
    def test_patterns(self):
        self.assertTrue(lib.match_any("internal/payout/payout.go", ["internal/payout/**"]))
        self.assertTrue(lib.match_any("internal/payout/sub/x.go", ["internal/payout/**"]))
        self.assertFalse(lib.match_any("internal/payouts.go", ["internal/payout/**"]))
        self.assertTrue(lib.match_any("deploy/app.yaml", ["**/*.yaml"]))
        self.assertTrue(lib.match_any("app.yaml", ["**/*.yaml"]))
        self.assertTrue(lib.match_any("go.mod", ["go.mod"]))
        self.assertFalse(lib.match_any("docs/go.mod.md", ["go.mod"]))


class ChildEnvTest(unittest.TestCase):
    ENV = {"PATH": "/bin", "GITHUB_TOKEN": "t", "GH_TOKEN": "t", "CLAUDECODE": "1",
           "CLAUDE_REVIEW_TOKEN": "a", "CLAUDE_REVIEW_BASE_URL": "u",
           "CODEX_REVIEW_TOKEN": "b", "CODEX_REVIEW_MODEL": "m"}

    def test_reviewer_never_sees_github_token_or_the_other_reviewers_secret(self):
        claude = agents.child_env("claude", self.ENV)
        self.assertEqual(sorted(claude), ["CLAUDE_REVIEW_BASE_URL", "CLAUDE_REVIEW_TOKEN", "PATH"])
        codex = agents.child_env("codex", self.ENV)
        self.assertEqual(sorted(codex), ["CODEX_REVIEW_MODEL", "CODEX_REVIEW_TOKEN", "PATH"])


class RedactTest(unittest.TestCase):
    def test_secrets_are_removed_from_nested_model_output(self):
        out = lib.redact({"summary": "key=sk-secret-1234", "items": [{"t": "x sk-secret-1234 y"}, 3]},
                         ["sk-secret-1234"])
        self.assertEqual(out, {"summary": "key=[已隐去]", "items": [{"t": "x [已隐去] y"}, 3]})

    def test_env_secrets_are_picked_by_name(self):
        env = {"CLAUDE_REVIEW_TOKEN": "sk-secret-1234", "CODEX_REVIEW_BASE_URL": "https://proxy.example",
               "CODEX_REVIEW_MODEL": "some-model-name", "X_TOKEN": "short", "PATH": "/usr/bin:/bin"}
        self.assertEqual(sorted(lib.env_secrets(env)), ["https://proxy.example", "sk-secret-1234"])


class NormalizeTest(unittest.TestCase):
    def test_untrusted_output_is_cleaned_sorted_and_capped(self):
        raw = [
            {"severity": "suggestion", "file": "./a.go", "line": 3, "title": "s", "detail": "", "suggestion": ""},
            {"severity": "bogus", "file": "a.go", "line": -1, "title": "  w  w ", "detail": "d"},
            {"severity": "critical", "file": "a.go", "line": 9, "title": "c", "detail": "", "suggestion": "x"},
            {"severity": "critical", "file": "a.go", "line": 1, "title": "   "},
            "not a dict",
        ]
        out = review.normalize(raw, 2)
        self.assertEqual([f["severity"] for f in out], ["critical", "suggestion"])
        self.assertEqual(out[1]["file"], "a.go")
        self.assertEqual(review.normalize(None, 5), [])
        cleaned = review.normalize(raw, 9)[-1]
        self.assertEqual((cleaned["severity"], cleaned["line"], cleaned["title"]), ("suggestion", 0, "w w"))


class ReleaseGitTest(unittest.TestCase):
    """用一个临时仓库走一遍：功能合并 → 发布 → 热修复 → 回合并。"""

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True, text=True).stdout

    def commit(self, name, text, message):
        (pathlib.Path(self.work) / name).parent.mkdir(parents=True, exist_ok=True)
        (pathlib.Path(self.work) / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def publish(self):
        self.git("push", "-q", "origin", "--all")
        self.git("fetch", "-q", "origin")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(root / "origin.git")], check=True)
        self.work = str(root / "work")
        subprocess.run(["git", "init", "-q", "-b", "main", self.work], check=True)
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("remote", "add", "origin", str(root / "origin.git"))
        self.commit("README.md", "v1\n", "chore: init")
        self.git("branch", "pre-release")
        self.git("branch", "develop")
        self.publish()
        self.cfg = {"release": {"high_risk_paths": {"打款": ["internal/payout/**"]},
                                "watch_paths": {"迁移": ["migrations/**"]}}}

    def tearDown(self):
        self.tmp.cleanup()

    def test_release_then_hotfix_then_backmerge(self):
        self.assertTrue(release.same_tree(self.work, "develop", "pre-release"))

        self.git("checkout", "-q", "develop")
        self.commit("internal/payout/p.go", "package payout\n", "feat: batch payout (#12)")
        self.commit("migrations/0002.sql", "ALTER TABLE t ADD c INT;\n", "feat: add column (#13)")
        self.publish()
        self.assertFalse(release.same_tree(self.work, "develop", "pre-release"))
        facts = release.collect(self.work, "develop", "pre-release", self.cfg)
        self.assertEqual([c["pr"] for c in facts["commits"]], [13, 12])
        self.assertEqual(facts["high_risk"], {"打款": ["internal/payout/p.go"]})
        self.assertEqual(facts["watch"], {"迁移": ["migrations/0002.sql"]})

        # 发布 PR 用 merge commit 合并：develop → pre-release → main。
        for target, source in (("pre-release", "develop"), ("main", "pre-release")):
            self.git("checkout", "-q", target)
            self.git("merge", "-q", "--no-ff", source, "-m", f"Merge {source}")
        self.publish()
        self.assertTrue(release.same_tree(self.work, "develop", "pre-release"))
        self.assertTrue(release.same_tree(self.work, "pre-release", "main"))
        self.assertEqual(release.make_plan(self.work, "pre-release", lib.load_config()),
                         {"branch": "pre-release", "backmerge": None, "release": None})
        # 正常发布之后不应该出现回合并。
        self.assertFalse(release.merge_changes_target(self.work, "main", "pre-release"))
        self.assertFalse(release.merge_changes_target(self.work, "pre-release", "develop"))

        # 热修复直接进 main。
        self.git("checkout", "-q", "-b", "hotfix/fee", "main")
        self.commit("README.md", "v1 hotfix\n", "fix: fee rounding")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "hotfix/fee", "-m", "Merge hotfix")
        self.publish()
        self.assertTrue(release.merge_changes_target(self.work, "main", "pre-release"))
        plan = release.make_plan(self.work, "main", lib.load_config())
        self.assertEqual((plan["backmerge"]["upper"], plan["backmerge"]["lower"]), ("main", "pre-release"))
        self.assertIsNone(plan["release"])
        self.assertIn("回合并：main → pre-release", release.backmerge_text(plan["backmerge"])[0])

        # 回合并 main → pre-release → develop 之后，一切归位，也不会再触发新的发布。
        for target, source in (("pre-release", "main"), ("develop", "pre-release")):
            self.git("checkout", "-q", target)
            self.git("merge", "-q", "--no-ff", source, "-m", f"Merge {source}")
        self.publish()
        self.assertFalse(release.merge_changes_target(self.work, "main", "pre-release"))
        self.assertFalse(release.merge_changes_target(self.work, "pre-release", "develop"))
        self.assertTrue(release.same_tree(self.work, "develop", "pre-release"))
        self.assertTrue(release.same_tree(self.work, "pre-release", "main"))

    def test_render_lists_facts_without_ai(self):
        facts = {"source": "develop", "target": "pre-release", "files": [],
                 "commits": [{"sha": "a", "author": "x", "subject": "feat: y (#3)", "pr": 3}],
                 "high_risk": {"打款": ["internal/payout/p.go"]}, "watch": {}}
        dispositions = [{"pr": 3, "reviewer": "claude", "severity": "critical", "title": "除零", "state": "dismissed",
                         "url": "u", "by": "bob", "reason": "上游已校验"}]
        body = release.render(facts, None, dispositions, self.cfg)
        for needle in ("internal/payout/p.go", "由 @bob 确认为误报：上游已校验", "AI 概述生成失败", "feat: y (#3)"):
            self.assertIn(needle, body)
        self.assertEqual(lib.parse_marker(body)["kind"], "release")


class MessagesRunnerTest(unittest.TestCase):
    """直接调用接口的运行方式。用本机起的假接口代替真实服务。"""

    def setUp(self):
        test = self
        test.seen = []
        test.reply = {"content": [{"type": "tool_use", "name": "report", "input": {"ok": 1}}]}
        test.status = 200

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                test.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                raw = json.dumps(test.reply).encode()
                self.send_response(test.status)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        (root / ".prflow-review").mkdir()
        (root / ".prflow-review" / "diff.patch").write_text(
            "# prflow-token: abc\n--- a/a.go\n+++ b/a.go\n@@ -1 +1 @@\n-x\n+y\n--- a/leak\n+++ b/leak\n")
        (root / "a.go").write_text("package a // 完整文件\n")
        (root / "leak").symlink_to("/etc/hostname")
        self.env = {"CLAUDE_REVIEW_TOKEN": "sk-test-0001", "CLAUDE_REVIEW_MODEL": "some-model",
                    "CLAUDE_REVIEW_BASE_URL": f"http://127.0.0.1:{self.server.server_port}/anthropic/"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self):
        with mock.patch.dict(os.environ, self.env):
            return agents.run_messages("提示词", self.tmp.name, {"type": "object"}, 10)

    def test_one_request_with_the_diff_and_changed_files_attached(self):
        self.assertEqual(self.call(), {"ok": 1})
        path, headers, body = self.seen[0]
        self.assertEqual(path, "/anthropic/v1/messages")
        self.assertEqual(headers["x-api-key"], "sk-test-0001")
        self.assertEqual((body["model"], body["tool_choice"]), ("some-model", {"type": "tool", "name": "report"}))
        text = body["messages"][0]["content"]
        for needle in ("提示词", "# prflow-token: abc", "package a // 完整文件"):
            self.assertIn(needle, text)
        # 指向仓库外的符号链接不读。
        self.assertNotIn("leak（当前完整内容）", text)

    def test_symlinked_workdir_is_never_read(self):
        root = pathlib.Path(self.tmp.name)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        pathlib.Path(outside.name, "diff.patch").write_text("仓库外的内容\n+++ b/a.go\n")
        for p in (root / ".prflow-review").iterdir():
            p.unlink()
        (root / ".prflow-review").rmdir()
        (root / ".prflow-review").symlink_to(outside.name)
        self.assertEqual(agents.attachments(self.tmp.name), "")
        with self.assertRaises(lib.UnsafeWorkdir):
            lib.workdir(self.tmp.name)

    def test_json_written_as_text_is_accepted(self):
        self.reply = {"content": [{"type": "text", "text": "```json\n{\"ok\": 2}\n```"}]}
        self.assertEqual(self.call(), {"ok": 2})

    def test_failures_raise(self):
        self.reply = {"content": [{"type": "text", "text": "没有按要求输出"}]}
        with self.assertRaises(agents.AgentError):
            self.call()
        self.status, self.reply = 401, {"error": "bad key"}
        with self.assertRaisesRegex(agents.AgentError, "401"):
            self.call()
        del self.env["CLAUDE_REVIEW_MODEL"]
        with self.assertRaisesRegex(agents.AgentError, "CLAUDE_REVIEW_MODEL"):
            self.call()


class PhaseRunTest(unittest.TestCase):
    """“审查”这一步：不碰 GitHub，只产出结果文件。用假的审查员代替真实的命令行工具。"""

    SECRET = "sk-test-secret-0001"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        run = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True).stdout
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "t")
        pathlib.Path(self.repo, "a.go").write_text("package a\n\nfunc A() int { return 1 }\n")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        self.base = run("rev-parse", "HEAD").strip()
        pathlib.Path(self.repo, "a.go").write_text("package a\n\nfunc A() int { return 2 }\n")
        run("commit", "-q", "-am", "head")
        self.head = run("rev-parse", "HEAD").strip()
        self.cfg = lib.load_config()
        self.known = [{"id": "c1", "state": "open", "severity": "critical", "file": "a.go", "line": 3, "title": "t"},
                      {"id": "d1", "state": "dismissed", "severity": "warning", "file": "a.go", "line": 3, "title": "u"}]

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, head=None):
        return types.SimpleNamespace(reviewer="claude", src=self.repo, base=self.base, head=head or self.head)

    def reviewer(self, echo_token=True):
        def fake(prompt, cwd, schema, timeout):
            first = pathlib.Path(cwd, ".prflow-review", "diff.patch").read_text().splitlines()[0]
            token = first.split(": ", 1)[1] if echo_token else "wrong"
            return {"diff_token": first if echo_token else token, "summary": f"泄露测试 {self.SECRET}",
                    "previous": [{"id": "c1", "status": "fixed", "note": "已加校验"},
                                 {"id": "d1", "status": "fixed", "note": ""},
                                 {"id": "made-up", "status": "fixed", "note": ""}],
                    "findings": [{"severity": "warning", "file": "a.go", "line": 3,
                                  "title": f"带密钥 {self.SECRET}", "detail": "d", "suggestion": ""}]}
        return fake

    def run_phase(self, fake, head=None):
        with mock.patch.dict(agents.RUNNERS, {self.cfg["reviewers"]["claude"]["cli"]: fake}), \
                mock.patch.dict(os.environ, {"CLAUDE_REVIEW_TOKEN": self.SECRET}):
            return review.phase_run(self.args(head), self.cfg, self.known)

    def test_result_is_complete_and_carries_no_secret(self):
        result = self.run_phase(self.reviewer())
        self.assertTrue(result["ok"])
        self.assertNotIn(self.SECRET, json.dumps(result, ensure_ascii=False))
        self.assertEqual(result["lines"], {"a.go": [1, 2, 3]})
        self.assertEqual(result["findings"][0]["title"], "带密钥 [已隐去]")
        # 只认仍未解决的旧问题：已确认误报的和模型编出来的编号都不算。
        self.assertEqual(result["verdicts"], {"c1": {"status": "fixed", "note": "已加校验"}})

    def test_reviewer_that_did_not_read_the_diff_fails_closed(self):
        result = self.run_phase(self.reviewer(echo_token=False))
        self.assertFalse(result["ok"])
        self.assertIn("没有读到 diff", result["error"])

    def test_no_changes(self):
        self.assertEqual(self.run_phase(self.reviewer(), head=self.base), {"ok": True, "empty": True})

    def test_symlinked_workdir_fails_closed(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        pathlib.Path(self.repo, ".prflow-review").symlink_to(outside.name)
        result = self.run_phase(self.reviewer())
        self.assertFalse(result["ok"])
        self.assertIn("拒绝运行", result["error"])
        self.assertEqual(os.listdir(outside.name), [])


if __name__ == "__main__":
    unittest.main()
