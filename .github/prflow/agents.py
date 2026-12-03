"""让一个审查位出结果：拿回符合 JSON Schema 的 JSON。有三种运行方式，在 config.toml 里按审查位选：

  claude    无交互运行 Claude Code 命令行。它能自己读仓库找上下文，但要来回很多轮，慢。
  codex     无交互运行 Codex 命令行。同上。
  messages  直接调用 Anthropic Messages 兼容接口，一次请求出结果。快；
            它没有读文件的能力，只看得到提示词里附上的 diff 和被改动文件的内容。
            用的是 CLAUDE_REVIEW_* 这一组配置，模型名必填。

两个命令行工具都只给只读能力：能读仓库，不能改文件，不能执行命令。

接口地址、模型、密钥来自环境变量（工作流从仓库的 Secret 和变量注入）：
  CLAUDE_REVIEW_TOKEN   必填。           CODEX_REVIEW_TOKEN   必填。
  CLAUDE_REVIEW_BASE_URL 留空 = 官方接口。 CODEX_REVIEW_BASE_URL 留空 = 官方接口。
  CLAUDE_REVIEW_MODEL    留空 = 工具默认。 CODEX_REVIEW_MODEL    必填。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import urllib.error
import urllib.request

import lib


class AgentError(RuntimeError):
    pass


# 审查工具读的是 PR 里的内容，要当作不可信输入。它的子进程只拿自己那一个接口的密钥：
# GitHub 令牌和另一个审查位的密钥都不传给它。
_NEVER = ("GITHUB_TOKEN", "GH_TOKEN")
_OWN_PREFIX = {"claude": "CLAUDE_REVIEW_", "codex": "CODEX_REVIEW_"}
# 嵌套在另一个 Claude Code 会话里本地试跑时，这些变量会干扰子进程。
_NESTED = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "ANTHROPIC_AUTH_TOKEN")


def child_env(cli: str, environ: dict | None = None) -> dict:
    """审查工具子进程的环境变量：去掉 GitHub 令牌、别的审查位的配置和会干扰嵌套运行的变量。"""
    source = os.environ if environ is None else environ
    others = tuple(prefix for name, prefix in _OWN_PREFIX.items() if name != cli)
    return {k: v for k, v in source.items()
            if k not in _NEVER and k not in _NESTED and not k.startswith(others)}


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise AgentError(f"缺少 {name}。请在仓库的 Actions Secrets / Variables 里配置。")
    return value


def run_claude(prompt: str, cwd: str, schema: dict, timeout: int) -> dict:
    env = child_env("claude")
    env["ANTHROPIC_API_KEY"] = _require("CLAUDE_REVIEW_TOKEN")
    base = os.environ.get("CLAUDE_REVIEW_BASE_URL", "").strip()
    if base:
        env["ANTHROPIC_BASE_URL"] = base
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(schema),
           "--allowedTools", "Read,Grep,Glob", "--no-session-persistence"]
    model = os.environ.get("CLAUDE_REVIEW_MODEL", "").strip()
    if model:
        # 非官方接口往往只提供一个模型，后台用的小模型也要指到它上面，否则请求会 404。
        for key in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL"):
            env[key] = model
        cmd += ["--model", model]
    proc = _run(cmd, cwd, env, timeout)
    try:
        envelope = json.loads(proc.stdout)
    except ValueError:
        raise AgentError(f"Claude Code 输出不是 JSON：{proc.stdout[:300]!r} {proc.stderr[:300]!r}") from None
    if envelope.get("is_error"):
        raise AgentError(f"Claude Code 报错：{str(envelope.get('result'))[:400]}")
    data = envelope.get("structured_output")
    if data is None:
        try:
            data = json.loads(envelope.get("result") or "")
        except ValueError:
            raise AgentError(f"Claude Code 没有返回结构化结果：{str(envelope.get('result'))[:300]}") from None
    return data


def run_codex(prompt: str, cwd: str, schema: dict, timeout: int) -> dict:
    _require("CODEX_REVIEW_TOKEN")
    model = _require("CODEX_REVIEW_MODEL")
    base = os.environ.get("CODEX_REVIEW_BASE_URL", "").strip() or "https://api.openai.com/v1"
    with tempfile.TemporaryDirectory(prefix="prflow-codex-") as home:
        home_path = pathlib.Path(home)
        # 密钥不写进配置文件：env_key 让 Codex 自己从环境变量里读。
        (home_path / "config.toml").write_text(
            'model_provider = "prflow"\n'
            f"model = {json.dumps(model)}\n"
            "disable_response_storage = true\n\n"
            "[model_providers.prflow]\n"
            'name = "prflow"\n'
            f"base_url = {json.dumps(base)}\n"
            'wire_api = "responses"\n'
            'env_key = "CODEX_REVIEW_TOKEN"\n'
            "requires_openai_auth = false\n",
            encoding="utf-8")
        schema_file, out_file = home_path / "schema.json", home_path / "last-message.json"
        schema_file.write_text(json.dumps(schema), encoding="utf-8")
        env = {**child_env("codex"), "CODEX_HOME": home}
        cmd = ["codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
               "--color", "never", "--output-schema", str(schema_file), "-o", str(out_file), prompt]
        proc = _run(cmd, cwd, env, timeout)
        try:
            return json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AgentError(f"Codex 没有返回结构化结果：{proc.stdout[-400:]!r}") from None


def _run(cmd: list[str], cwd: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise AgentError(f"找不到命令 {cmd[0]}，runner 上没有安装。") from None
    except subprocess.TimeoutExpired:
        raise AgentError(f"{cmd[0]} 超过 {timeout} 秒没有结束。") from None
    if proc.returncode != 0:
        raise AgentError(f"{cmd[0]} 退出码 {proc.returncode}：{(proc.stderr or proc.stdout)[-400:]}")
    return proc


# 直接调用接口时，附在提示词后面的内容上限（字符数）。
ATTACH_LIMIT = 300_000
SOURCE_LIMIT = 120_000


def attachments(cwd: str) -> str:
    """没有读文件的工具时，把提示词里提到的文件直接附上。

    包括 .prflow-review/ 下的全部文件，以及 diff 涉及的文件的当前内容（给审查员一点上下文）。
    """
    root = pathlib.Path(cwd).resolve()
    work = root / lib.WORKDIR
    parts = []
    # 只读流程自己写出的那几个文件，而且目录和文件都不能是符号链接。
    if work.is_dir() and not work.is_symlink():
        for name in lib.WORK_FILES:
            p = work / name
            if p.is_file() and not p.is_symlink():
                parts.append(f"===== {lib.WORKDIR}/{name} =====\n{p.read_text(encoding='utf-8', errors='replace')}")
    budget = SOURCE_LIMIT
    diff = work / "diff.patch"
    if parts and diff.is_file() and not diff.is_symlink():
        for line in diff.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.startswith("+++ b/"):
                continue
            rel = line[6:].strip()
            target = (root / rel).resolve()
            # PR 可以提交指向仓库外的符号链接，解析后不在仓库里的一律不读。
            if root not in target.parents or not target.is_file():
                continue
            text = target.read_text(encoding="utf-8", errors="replace")
            if len(text) <= budget:
                budget -= len(text)
                parts.append(f"===== {rel}（当前完整内容）=====\n{text}")
    return "\n\n".join(parts)[:ATTACH_LIMIT]


def _json_from_text(text: str):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def run_messages(prompt: str, cwd: str, schema: dict, timeout: int) -> dict:
    token = _require("CLAUDE_REVIEW_TOKEN")
    model = _require("CLAUDE_REVIEW_MODEL")
    base = (os.environ.get("CLAUDE_REVIEW_BASE_URL", "").strip() or "https://api.anthropic.com").rstrip("/")
    content = (prompt + "\n\n你没有读文件的工具。上面提到的文件，以及这次改动涉及的文件的当前内容，"
               "都附在下面；只根据它们作答。\n\n" + attachments(cwd))
    # 强制调用工具时不能同时开“思考”（官方接口会直接报错）；不关的话，有的模型会把输出额度全花在思考上。
    body = {"model": model, "max_tokens": 16000, "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": content}],
            "tools": [{"name": "report", "description": "提交结果", "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": "report"}}
    req = urllib.request.Request(base + "/v1/messages", data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": token, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as err:
        raise AgentError(f"接口返回 {err.code}：{err.read().decode(errors='replace')[:300]}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        raise AgentError(f"调用接口失败：{err}") from None
    blocks = data.get("content") if isinstance(data, dict) else None
    for block in blocks or []:
        if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
            return block["input"]
    # 有的模型不按要求调用工具，而是把 JSON 直接写在正文里。
    for block in blocks or []:
        found = _json_from_text(block.get("text", "")) if block.get("type") == "text" else None
        if found is not None:
            return found
    raise AgentError(f"模型没有返回结构化结果：{json.dumps(data, ensure_ascii=False)[:300]}")


RUNNERS = {"claude": run_claude, "codex": run_codex, "messages": run_messages}


def run(cli: str, prompt: str, cwd: str, schema: dict, timeout: int, validate=None, attempts: int = 2) -> dict:
    """跑一次，失败再试一次。两次都失败就抛错，由调用方把检查标成“没跑完”。

    validate(result) 用来检查结果是否可信（例如审查员是否真的读到了 diff），不可信时抛 AgentError。
    """
    last: AgentError | None = None
    for i in range(attempts):
        try:
            result = RUNNERS[cli](prompt, cwd, schema, timeout)
            if validate:
                validate(result)
            return result
        except AgentError as err:
            last = err
            print(f"::warning::{cli} 第 {i + 1} 次运行失败：{err}")
    raise last  # type: ignore[misc]
