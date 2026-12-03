"""在 runner 上无交互地运行 Claude Code 和 Codex，拿回符合 JSON Schema 的结果。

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


RUNNERS = {"claude": run_claude, "codex": run_codex}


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
