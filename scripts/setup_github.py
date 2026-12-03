#!/usr/bin/env python3
"""把 prflow 需要的 GitHub 设置应用到一个仓库。可以重复运行，已经是目标状态的项不会变。

前提：已安装 gh 并登录（gh auth login），登录账号是这个仓库的管理员；生产分支已经推到远端。
分支规则在私有仓库上需要 GitHub Team 及以上套餐，公开仓库不受限制。

  python3 scripts/setup_github.py --repo OWNER/NAME --members carol \\
      --claude-base-url https://... --claude-model ... \\
      --codex-base-url https://.../v1 --codex-model ...

先加 --dry-run 看它打算做什么。脚本不经手接口密钥：两个密钥用 scripts/set_review_tokens.sh 由你自己填。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[1]
SECRET_STORES = ("actions", "dependabot")
DRY = False


class ApiError(RuntimeError):
    pass


def gh(*args: str, body: dict | None = None, stdin: str | None = None, write: bool = False):
    """调用 gh。write=True 的调用在 --dry-run 下只打印不执行。"""
    if write and DRY:
        shown = f"  <<< {json.dumps(body, ensure_ascii=False)}" if body else ""
        print("   [dry-run] gh " + " ".join(args) + shown)
        return None
    cmd = ["gh", *args] + (["--input", "-"] if body is not None else [])
    data = json.dumps(body) if body is not None else stdin
    proc = subprocess.run(cmd, input=data, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ApiError((proc.stderr or proc.stdout).strip())
    out = proc.stdout.strip()
    try:
        return json.loads(out) if out else None
    except ValueError:
        return out


def exists(path: str) -> bool:
    try:
        gh("api", path)
        return True
    except ApiError as err:
        if "404" in str(err) or "Not Found" in str(err):
            return False
        raise


def step(text: str):
    print(f"→ {text}")


def ensure_branches(repo: str, branches: list[str]):
    prod = branches[-1]
    if not exists(f"repos/{repo}/branches/{prod}"):
        sys.exit(f"远端还没有 {prod} 分支。先把代码推上去：git push -u origin {prod}")
    sha = gh("api", f"repos/{repo}/git/ref/heads/{prod}")["object"]["sha"]
    for branch in branches[:-1]:
        if exists(f"repos/{repo}/branches/{branch}"):
            print(f"   {branch} 已存在")
        else:
            step(f"从 {prod} 创建分支 {branch}")
            gh("api", "-X", "POST", f"repos/{repo}/git/refs", write=True,
               body={"ref": f"refs/heads/{branch}", "sha": sha})


def repo_settings(repo: str, default_branch: str):
    step("仓库设置：只允许 squash 和 merge commit、合并后自动删分支、允许自动合并、默认分支 " + default_branch)
    gh("api", "-X", "PATCH", f"repos/{repo}", write=True, body={
        "default_branch": default_branch,
        "allow_squash_merge": True, "allow_merge_commit": True, "allow_rebase_merge": False,
        "squash_merge_commit_title": "PR_TITLE", "squash_merge_commit_message": "BLANK",
        "delete_branch_on_merge": True, "allow_auto_merge": True})
    step("Actions：令牌默认只读；允许 Actions 创建 PR（发布 PR 机器人需要）")
    try:
        gh("api", "-X", "PUT", f"repos/{repo}/actions/permissions/workflow", write=True,
           body={"default_workflow_permissions": "read", "can_approve_pull_request_reviews": True})
    except ApiError as err:
        print(f"   !! 没能开启（{err}）。\n      组织仓库多半是组织层面关着：Organization settings → Actions → General →"
              " Workflow permissions → Allow GitHub Actions to create and approve pull requests。打开后重跑本脚本。")


def dependency_graph(repo: str):
    step("开启依赖图和依赖告警（Dependabot 的前提，没开的话它不会运行）")
    try:
        gh("api", "-X", "PUT", f"repos/{repo}/vulnerability-alerts", write=True)
    except ApiError as err:
        # 不让它中断后面的步骤：分支规则比 Dependabot 重要。
        print(f"   !! 没能开启（{err}）。\n      其余设置照常继续。之后在仓库设置的安全相关页面里手动打开 Dependency graph，"
              "Dependabot 才会运行。")


def endpoints(repo: str, args):
    """接口地址存成 Secret（公开仓库的日志会自动打码），模型名存成变量。两者都不是密钥。"""
    for name in ("CLAUDE_REVIEW_BASE_URL", "CODEX_REVIEW_BASE_URL"):
        value = getattr(args, name.lower())
        if value is None:
            continue
        for store in SECRET_STORES:
            step(f"Secret {name}（{store}）")
            if DRY:
                print(f"   [dry-run] gh secret set {name} --repo {repo} --app {store}")
            else:
                gh("secret", "set", name, "--repo", repo, "--app", store, stdin=value)
    for name in ("CLAUDE_REVIEW_MODEL", "CODEX_REVIEW_MODEL"):
        value = getattr(args, name.lower())
        if value is None:
            continue
        step(f"仓库变量 {name} = {value}")
        gh("variable", "set", name, "--repo", repo, "--body", value, write=True)


def add_members(repo: str, members: list[str]):
    for user in members:
        step(f"邀请协作者 {user}（写权限）")
        gh("api", "-X", "PUT", f"repos/{repo}/collaborators/{user}", body={"permission": "push"}, write=True)


def apply_rulesets(repo: str):
    current = {r["name"]: r["id"] for r in gh("api", f"repos/{repo}/rulesets") or []}
    for path in sorted((ROOT / ".github" / "rulesets").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["name"] in current:
            step(f"更新分支规则 {data['name']}")
            gh("api", "-X", "PUT", f"repos/{repo}/rulesets/{current[data['name']]}", body=data, write=True)
        else:
            step(f"创建分支规则 {data['name']}")
            gh("api", "-X", "POST", f"repos/{repo}/rulesets", body=data, write=True)


def main() -> int:
    global DRY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--members", default="", help="要邀请为协作者（写权限）的用户名，逗号分隔")
    ap.add_argument("--claude-base-url", dest="claude_review_base_url")
    ap.add_argument("--claude-model", dest="claude_review_model")
    ap.add_argument("--codex-base-url", dest="codex_review_base_url")
    ap.add_argument("--codex-model", dest="codex_review_model")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    DRY = args.dry_run

    try:
        gh("auth", "status")
        me = gh("api", "user")["login"]
        print(f"以 {me} 的身份操作 {args.repo}" + ("（dry-run，不做任何修改）" if DRY else ""))
        branches = tomllib.loads((ROOT / ".github/prflow/config.toml").read_text(encoding="utf-8"))["flow"]["branches"]
        ensure_branches(args.repo, branches)
        repo_settings(args.repo, branches[0])
        dependency_graph(args.repo)
        endpoints(args.repo, args)
        add_members(args.repo, [m.strip() for m in args.members.split(",") if m.strip()])
        # 规则放在最后：前面的步骤里有需要直接创建分支的操作。
        apply_rulesets(args.repo)
    except FileNotFoundError:
        sys.exit("找不到 gh。先安装 GitHub CLI 并运行 gh auth login。")
    except ApiError as err:
        sys.exit(f"失败：{err}")

    print(f"\n还剩一步需要你自己做（接口密钥不经过这个脚本）：\n  scripts/set_review_tokens.sh {args.repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
