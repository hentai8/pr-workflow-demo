"""prflow 公共部分：配置、GitHub API、git、diff 解析、问题标记、门禁判定。

只用标准库，GitHub 托管的 runner 上不需要安装任何依赖。
纯逻辑（标记、diff 解析、门禁、误报权限）与网络调用分开，前者有单元测试。
"""
from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import re
import subprocess
import tomllib
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
BOT_LOGIN = "github-actions[bot]"
SEVERITIES = ("critical", "warning", "suggestion")
SEVERITY_LABEL = {"critical": "🔴 严重", "warning": "🟡 警告", "suggestion": "🔵 建议"}
DISMISS_COMMAND = "/false-positive"
WRITE_PERMISSIONS = ("admin", "maintain", "write")

_MARK_RE = re.compile(r"<!-- prflow (\{.*?\}) -->", re.S)


def load_config() -> dict:
    with open(ROOT / "config.toml", "rb") as f:
        return tomllib.load(f)


def status_context(reviewer: str) -> str:
    return f"ai-review/{reviewer}"


# ---------------------------------------------------------------- 标记

def make_marker(data: dict) -> str:
    """把结构化数据藏进评论里。评论正文给人看，标记给门禁看。"""
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    # "--" 会提前结束 HTML 注释，换成等价的 JSON 转义。
    payload = payload.replace("--", "\\u002d\\u002d")
    return "<!-- prflow " + payload + " -->"


def parse_marker(body: str | None) -> dict | None:
    m = _MARK_RE.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def replace_marker(body: str, data: dict) -> str:
    return _MARK_RE.sub(lambda _: make_marker(data), body, count=1)


# ---------------------------------------------------------------- diff

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(diff_text: str) -> dict[str, set[int]]:
    """每个文件在新版本里可以挂行内评论的行号（diff 块里的新增行和上下文行）。

    GitHub 只接受落在 diff 块里的行内评论，其余位置会返回 422。
    整个被删除的文件也在结果里，但行号集合为空：只能挂文件级评论。
    """
    result: dict[str, set[int]] = {}
    path: str | None = None
    old_path: str | None = None
    line_no = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            path, old_path, in_hunk = None, None, False
        elif line.startswith("--- ") and not in_hunk:
            source = line[4:].strip()
            old_path = source[2:] if source.startswith("a/") else None
        elif line.startswith("+++ ") and not in_hunk:
            target = line[4:].strip()
            if target == "/dev/null":
                path = None
                if old_path:
                    result.setdefault(old_path, set())
            else:
                path = target[2:] if target.startswith("b/") else target
                result.setdefault(path, set())
            in_hunk = False
        elif line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m and path is not None:
                line_no = int(m.group(1))
                in_hunk = True
        elif in_hunk and path is not None:
            if line.startswith("+"):
                result[path].add(line_no)
                line_no += 1
            elif line.startswith(" ") or line == "":
                result[path].add(line_no)
                line_no += 1
            elif line.startswith("-") or line.startswith("\\"):
                pass
            else:
                in_hunk = False
    return result


def anchor(finding: dict, lines: dict[str, set[int]]) -> dict:
    """决定一条问题挂在哪里：行内、文件级，或挂到第一个改动文件上并注明原位置。"""
    path, line = finding.get("file", ""), finding.get("line", 0)
    if path in lines:
        if line in lines[path]:
            return {"path": path, "line": line, "note": ""}
        note = f"（位置：第 {line} 行，不在本次 diff 的改动范围内）" if line else ""
        return {"path": path, "line": None, "note": note}
    if not lines:
        return {"path": None, "line": None, "note": ""}
    first = sorted(lines)[0]
    where = f"{path}:{line}" if path else "未指明文件"
    return {"path": first, "line": None, "note": f"（位置：{where}，该文件不在本次改动里）"}


def match_any(path: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatchcase(path, pat):
            return True
        # fnmatch 的 * 会跨目录，但 "dir/**" 不匹配 "dir" 下一层以外的写法差异，这里补上前缀匹配。
        if pat.endswith("/**") and path.startswith(pat[:-2]):
            return True
        if pat.startswith("**/") and fnmatch.fnmatchcase(path, pat[3:]):
            return True
    return False


# ---------------------------------------------------------------- 门禁

def gate(findings: list[dict]) -> tuple[str, str]:
    """一个审查员的门禁结果。findings 是该审查员在这个 PR 上全部问题的标记。

    规则：还有状态为 open 的“严重”问题就拦截。fixed（已修复）和 dismissed（已确认误报）不拦截。
    “警告”“建议”不在这里拦，它们由“所有评论必须解决”这条分支规则管。
    """
    live = [f for f in findings if f.get("state") != "fixed"]
    blocking = [f for f in live if f.get("severity") == "critical" and f.get("state") == "open"]
    if blocking:
        return "failure", f"{len(blocking)} 个“严重”问题未解决"
    counts = {s: sum(1 for f in live if f.get("severity") == s and f.get("state") == "open") for s in SEVERITIES}
    dismissed = sum(1 for f in findings if f.get("state") == "dismissed")
    text = f"严重 0 · 警告 {counts['warning']} · 建议 {counts['suggestion']}"
    if dismissed:
        text += f" · 已确认误报 {dismissed}"
    return "success", text


def can_dismiss(commenter: str, commenter_type: str, pr_author: str, permission: str) -> tuple[bool, str]:
    """谁可以把一条问题确认为误报：作者以外、对仓库有写权限的成员。"""
    if commenter_type == "Bot":
        return False, "机器人不能确认误报。"
    if commenter.lower() == pr_author.lower():
        return False, "作者不能驳回自己 PR 上的问题。请另一位成员确认后回复 `/false-positive 理由`。"
    if permission not in WRITE_PERMISSIONS:
        return False, "确认误报需要对仓库有写权限。"
    return True, ""


def dismiss_reason(body: str) -> str | None:
    """从 `/false-positive 理由` 里取出理由。不是这条命令返回 None，没写理由返回空串。"""
    text = (body or "").strip()
    if not text.startswith(DISMISS_COMMAND):
        return None
    rest = text[len(DISMISS_COMMAND):]
    if rest and not rest[0].isspace():
        return None
    return rest.strip()


# ---------------------------------------------------------------- 中间文件目录

WORKDIR = ".prflow-review"
# 流程自己往这个目录里写的文件。附给模型时只认这几个名字。
WORK_FILES = ("diff.patch", "previous.json", "release.json", "release.diff")


class UnsafeWorkdir(RuntimeError):
    pass


def workdir(src: str | os.PathLike) -> pathlib.Path:
    """被审查代码目录下放中间文件的地方。

    这个目录在被检出的 PR 代码里，PR 可以把同名路径提交成指向仓库外的符号链接，
    让流程把文件写到别处、再把别处的文件读回来发给模型。所以它必须是一个真实目录。
    """
    work = pathlib.Path(src) / WORKDIR
    if work.is_symlink() or (work.exists() and not work.is_dir()):
        raise UnsafeWorkdir(f"{WORKDIR} 在这个 PR 里不是普通目录（可能是符号链接），拒绝运行。")
    work.mkdir(exist_ok=True)
    for name in WORK_FILES:
        if (work / name).is_symlink():
            raise UnsafeWorkdir(f"{WORKDIR}/{name} 是符号链接，拒绝运行。")
    return work


# ---------------------------------------------------------------- 密钥不外泄

SECRET_SUFFIXES = ("_TOKEN", "_API_KEY", "_BASE_URL")


def env_secrets(environ: dict | None = None) -> list[str]:
    """当前步骤环境变量里的密钥原文（按变量名后缀判断）。"""
    source = os.environ if environ is None else environ
    return [v for k, v in source.items() if k.endswith(SECRET_SUFFIXES) and len(v) >= 8]


def redact(value, hidden: list[str]):
    """把模型输出里出现的密钥原文换掉。

    模型的输出会发成评论或 PR 正文，不能让被注入的提示词把密钥带出去。
    """
    if isinstance(value, str):
        for secret in hidden:
            value = value.replace(secret, "[已隐去]")
        return value
    if isinstance(value, list):
        return [redact(v, hidden) for v in value]
    if isinstance(value, dict):
        return {k: redact(v, hidden) for k, v in value.items()}
    return value


# ---------------------------------------------------------------- git

def git(*args: str, cwd: str | os.PathLike | None = None, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return proc.stdout


# ---------------------------------------------------------------- GitHub API

class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class GitHub:
    def __init__(self, repo: str | None = None, token: str | None = None):
        self.repo = repo or os.environ["GITHUB_REPOSITORY"]
        self.token = token or os.environ["GITHUB_TOKEN"]
        self.api = os.environ.get("GITHUB_API_URL", "https://api.github.com")

    def request(self, method: str, path: str, body: dict | None = None, params: dict | None = None):
        url = path if path.startswith("http") else self.api + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as err:
            raise GitHubError(err.code, err.read().decode(errors="replace")[:500]) from None
        return json.loads(raw) if raw else None

    def paginate(self, path: str, params: dict | None = None) -> list:
        items, page = [], 1
        while True:
            chunk = self.request("GET", path, params={**(params or {}), "per_page": 100, "page": page})
            items.extend(chunk)
            if len(chunk) < 100:
                return items
            page += 1

    def graphql(self, query: str, variables: dict):
        data = self.request("POST", "/graphql", {"query": query, "variables": variables})
        if data.get("errors"):
            raise GitHubError(200, json.dumps(data["errors"], ensure_ascii=False)[:500])
        return data["data"]

    def r(self, suffix: str) -> str:
        return f"/repos/{self.repo}{suffix}"

    def set_status(self, sha: str, context: str, state: str, description: str, target_url: str | None = None):
        body = {"state": state, "context": context, "description": description[:140]}
        if target_url:
            body["target_url"] = target_url
        self.request("POST", self.r(f"/statuses/{sha}"), body)

    def load_findings(self, pr: int) -> list[dict]:
        """这个 PR 上由机器人发出、带问题标记的行内评论。别人贴的同形标记不算数。"""
        out = []
        for c in self.paginate(self.r(f"/pulls/{pr}/comments")):
            if c.get("in_reply_to_id") or (c.get("user") or {}).get("login") != BOT_LOGIN:
                continue
            mark = parse_marker(c.get("body"))
            if mark and mark.get("kind") == "finding":
                out.append({"comment_id": c["id"], "node_id": c["node_id"], "body": c["body"],
                            "path": c.get("path"), "url": c.get("html_url"), **mark})
        return out

    def update_finding(self, finding: dict, **changes):
        mark = {k: v for k, v in finding.items() if k not in ("comment_id", "node_id", "body", "path", "url")}
        mark.update(changes)
        body = replace_marker(finding["body"], mark)
        self.request("PATCH", self.r(f"/pulls/comments/{finding['comment_id']}"), {"body": body})
        finding.update(changes)
        finding["body"] = body

    def reply(self, pr: int, comment_id: int, body: str):
        self.request("POST", self.r(f"/pulls/{pr}/comments/{comment_id}/replies"), {"body": body})

    def resolve_thread(self, pr: int, comment_node_id: str) -> bool:
        """把评论所在的对话标为已解决。尽力而为：令牌权限不够时返回 False，由人来点。"""
        owner, name = self.repo.split("/")
        try:
            data = self.graphql(
                "query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){"
                "reviewThreads(first:100){nodes{id isResolved comments(first:1){nodes{id}}}}}}}",
                {"o": owner, "n": name, "p": pr})
            for t in data["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
                first = t["comments"]["nodes"]
                if first and first[0]["id"] == comment_node_id:
                    if not t["isResolved"]:
                        self.graphql("mutation($t:ID!){resolveReviewThread(input:{threadId:$t}){thread{id}}}",
                                     {"t": t["id"]})
                    return True
        except GitHubError as err:
            print(f"::notice::没能自动把对话标为已解决（{err}），需要人来点 Resolve。")
        return False

    def refresh_gate(self, pr: int, sha: str, reviewer: str, target_url: str | None = None) -> tuple[str, str]:
        mine = [f for f in self.load_findings(pr) if f.get("reviewer") == reviewer]
        state, text = gate(mine)
        self.set_status(sha, status_context(reviewer), state, text, target_url)
        return state, text


def run_url() -> str | None:
    server, repo, run = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{server}/{repo}/actions/runs/{run}" if server and repo and run else None
