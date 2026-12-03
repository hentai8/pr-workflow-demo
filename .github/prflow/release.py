#!/usr/bin/env python3
"""发布 PR 机器人。

  sync    某条晋升分支有新提交时运行：
          1. 它比下一级多了内容 → 开或更新发布 PR（例如 develop → pre-release），写变更摘要；
          2. 它有上一级没有的内容（热修复之后）→ 开回合并 PR（例如 main → pre-release）。
  hotfix  热修复 PR 打开时运行：它直接进生产分支，没有发布摘要，给它补上对应的状态。

机器人用 GITHUB_TOKEN 开的 PR 不会正常触发 pull_request 工作流，
所以发布 PR 需要的状态（release/summary 等）由这里直接写到提交上。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import agents  # noqa: E402
import lib  # noqa: E402

SUMMARY_CONTEXT = "release/summary"
WORKDIR = ".prflow-review"
_PR_REF = re.compile(r"\(#(\d+)\)\s*$")


def ref(branch: str) -> str:
    return f"origin/{branch}"


def same_tree(src: str, a: str, b: str) -> bool:
    return lib.git("rev-parse", f"{ref(a)}^{{tree}}", cwd=src) == lib.git("rev-parse", f"{ref(b)}^{{tree}}", cwd=src)


def merge_changes_target(src: str, source: str, target: str) -> bool:
    """把 source 合进 target 会不会改变 target 的内容。有冲突也算会。"""
    proc = subprocess.run(["git", "merge-tree", "--write-tree", ref(target), ref(source)],
                          cwd=src, capture_output=True, text=True)
    if proc.returncode != 0:
        return True
    merged = proc.stdout.split()[0]
    return merged != lib.git("rev-parse", f"{ref(target)}^{{tree}}", cwd=src).strip()


def collect(src: str, source: str, target: str, cfg: dict) -> dict:
    """这一批发布的事实：提交、PR 编号、文件、命中的高危路径和关注路径。全部由 git 得出，不经过模型。"""
    log = lib.git("log", "--no-merges", "--format=%H%x09%an%x09%s", f"{ref(target)}..{ref(source)}", cwd=src)
    commits = []
    for row in log.splitlines():
        sha, author, subject = row.split("\t", 2)
        m = _PR_REF.search(subject)
        commits.append({"sha": sha, "author": author, "subject": subject, "pr": int(m.group(1)) if m else None})
    files = []
    for row in lib.git("diff", "--name-status", ref(target), ref(source), cwd=src).splitlines():
        parts = row.split("\t")
        files.append({"status": parts[0][0], "path": parts[-1]})
    paths = [f["path"] for f in files]

    def hits(table: dict) -> dict:
        found = {label: [p for p in paths if lib.match_any(p, pats)] for label, pats in table.items()}
        return {label: ps for label, ps in found.items() if ps}

    rel = cfg.get("release", {})
    return {"source": source, "target": target, "commits": commits, "files": files,
            "high_risk": hits(rel.get("high_risk_paths", {})), "watch": hits(rel.get("watch_paths", {}))}


def ai_dispositions(gh: lib.GitHub, facts: dict) -> list[dict]:
    """这一批 PR 里，没有靠改代码解决的 AI 意见：确认为误报的，和回复理由后关闭的。"""
    out = []
    for pr in sorted({c["pr"] for c in facts["commits"] if c["pr"]}):
        try:
            findings = gh.load_findings(pr)
        except lib.GitHubError as err:
            print(f"::warning::读取 #{pr} 的 AI 意见失败：{err}")
            continue
        for f in findings:
            if f.get("state") == "fixed":
                continue
            out.append({"pr": pr, "reviewer": f.get("reviewer"), "severity": f.get("severity"),
                        "title": f.get("title"), "state": f.get("state"), "url": f.get("url"),
                        "by": f.get("dismissed_by"), "reason": f.get("reason")})
    return out


def render(facts: dict, ai: dict | None, dispositions: list[dict], cfg: dict) -> str:
    source, target = facts["source"], facts["target"]
    out = [f"把 `{source}` 上的这一批改动推进到 `{target}`。这个 PR 由机器人维护，`{source}` 有新内容时会自动更新。", ""]
    out += ["## 这一批改了什么", ""]
    if ai:
        out += [ai["overview"].strip(), ""]
        for ch in ai.get("changes") or []:
            note = f"：{ch['note'].strip()}" if ch.get("note", "").strip() else ""
            out.append(f"- **{ch['title'].strip()}**{note}")
        out.append("")
        if ai.get("attention", "").strip():
            out += ["**上线前留意**：" + ai["attention"].strip(), ""]
    else:
        out += ["> AI 概述生成失败，下面只有由脚本整理的事实。重跑“发布 PR”工作流可以再试一次。", ""]

    out += ["## 高危路径", ""]
    if facts["high_risk"]:
        for label, paths in facts["high_risk"].items():
            shown = "、".join(f"`{p}`" for p in paths[:8]) + (f" 等 {len(paths)} 个文件" if len(paths) > 8 else "")
            out.append(f"- ⚠️ **{label}**：{shown}")
    else:
        out.append("这一批没有碰高危路径。")
    out += ["", "## 配置与迁移", ""]
    if facts["watch"]:
        for label, paths in facts["watch"].items():
            out.append(f"- **{label}**：" + "、".join(f"`{p}`" for p in paths[:8]))
    else:
        out.append("没有配置、迁移或依赖的变化。")

    out += ["", "## 没有靠改代码解决的 AI 意见", ""]
    if dispositions:
        for d in dispositions:
            sev = lib.SEVERITY_LABEL.get(d["severity"], d["severity"])
            if d["state"] == "dismissed":
                how = f"由 @{d['by']} 确认为误报：{d['reason']}"
            elif d["severity"] == "critical":
                how = "合并时仍未解决（只有管理员绕过规则才会出现）"
            else:
                how = "回复理由后关闭，未改代码"
            out.append(f"- {sev}｜#{d['pr']} [{d['title']}]({d['url']}) — {how}")
    else:
        out.append("没有。这一批里 AI 提出的问题都已通过改代码解决，或 AI 没有提出问题。")

    out += ["", f"## 包含的提交（{len(facts['commits'])} 个）", ""]
    for c in facts["commits"][:50]:
        out.append(f"- {c['subject']} — {c['author']}")
    if len(facts["commits"]) > 50:
        out.append(f"- …… 另有 {len(facts['commits']) - 50} 个")
    out += ["", "<sub>合并方式请选 **Create a merge commit**，不要 squash，否则各条分支的历史会分叉。</sub>",
            lib.make_marker({"kind": "release", "source": source, "target": target})]
    return "\n".join(out)


def find_open_pr(gh: lib.GitHub, head: str, base: str) -> dict | None:
    owner = gh.repo.split("/")[0]
    found = gh.request("GET", gh.r("/pulls"), params={"state": "open", "head": f"{owner}:{head}", "base": base})
    return found[0] if found else None


def upsert_pr(gh: lib.GitHub, head: str, base: str, title: str, body: str) -> dict:
    existing = find_open_pr(gh, head, base)
    if existing:
        return gh.request("PATCH", gh.r(f"/pulls/{existing['number']}"), {"title": title, "body": body})
    return gh.request("POST", gh.r("/pulls"), {"title": title, "head": head, "base": base, "body": body})


def release(gh: lib.GitHub | None, src: str, source: str, target: str, cfg: dict) -> None:
    if same_tree(src, source, target):
        print(f"{source} 和 {target} 内容相同，没有可发布的改动。")
        return
    facts = collect(src, source, target, cfg)
    head = lib.git("rev-parse", ref(source), cwd=src).strip()
    url = lib.run_url()
    if gh:
        gh.set_status(head, SUMMARY_CONTEXT, "pending", "正在生成发布摘要", url)

    work = pathlib.Path(src) / WORKDIR
    work.mkdir(exist_ok=True)
    (work / "release.json").write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8")
    limit = cfg["review"]["max_diff_bytes"]
    diff = lib.git("diff", "--no-color", ref(target), ref(source), "--", ".",
                   *[f":(exclude,glob){p}" for p in cfg["review"]["exclude"]], cwd=src)
    (work / "release.diff").write_text(diff.encode()[:limit].decode(errors="ignore"), encoding="utf-8")
    prompt = (lib.ROOT / "prompts" / "summary.md").read_text(encoding="utf-8")
    prompt = prompt.replace("@@SOURCE@@", source).replace("@@TARGET@@", target)
    schema = json.loads((lib.ROOT / "schema" / "summary.json").read_text(encoding="utf-8"))
    # 摘要由第一个审查位的模型来写。
    writer = next(iter(cfg["reviewers"].values()))
    ai = None
    try:
        ai = agents.run(writer["cli"], prompt, src, schema, cfg["review"]["timeout_seconds"])
    except agents.AgentError as err:
        print(f"::error::发布摘要没有生成：{err}")

    dispositions = ai_dispositions(gh, facts) if gh else []
    body = render(facts, ai, dispositions, cfg)
    n = len(facts["commits"])
    title = f"发布：{source} → {target}（{n} 个改动）"
    if not gh:
        print(title + "\n\n" + body)
        return
    pr = upsert_pr(gh, source, target, title, body)
    risky = sum(len(v) for v in facts["high_risk"].values())
    if ai:
        gh.set_status(head, SUMMARY_CONTEXT, "success", f"摘要已生成 · {n} 个改动 · 高危路径 {risky} 处", pr["html_url"])
    else:
        gh.set_status(head, SUMMARY_CONTEXT, "error", "AI 概述生成失败，请重跑“发布 PR”工作流", url)
    print(f"发布 PR：{pr['html_url']}")


def backmerge(gh: lib.GitHub | None, src: str, upper: str, lower: str, cfg: dict) -> None:
    """upper 是更靠近生产的分支。它有 lower 没有的内容时（热修复之后），开 PR 合回去。"""
    if not merge_changes_target(src, upper, lower):
        print(f"{lower} 已经包含 {upper} 的全部内容，不需要回合并。")
        return
    title = f"回合并：{upper} → {lower}"
    body = "\n".join([
        f"`{upper}` 上有 `{lower}` 没有的内容，通常是热修复。把它合回来，否则下一次发布会把这个修复冲掉。",
        "",
        "合并方式请选 **Create a merge commit**，不要 squash。",
        "",
        "这些改动在进入上游分支时已经过检查，这里不再重复 AI 审查。有冲突的话，在本地解决后推到一个新分支再开 PR。",
        lib.make_marker({"kind": "backmerge", "source": upper, "target": lower}),
    ])
    if not gh:
        print(title + "\n\n" + body)
        return
    pr = upsert_pr(gh, upper, lower, title, body)
    head = lib.git("rev-parse", ref(upper), cwd=src).strip()
    note = "回合并：改动已在上游分支检查过"
    first = cfg["flow"]["branches"][0]
    contexts = [lib.status_context(r) for r in cfg["reviewers"]] if lower == first else [SUMMARY_CONTEXT]
    for context in contexts:
        gh.set_status(head, context, "success", note, pr["html_url"])
    print(f"回合并 PR：{pr['html_url']}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=["sync", "hotfix"])
    ap.add_argument("--src", default=".", help="仓库检出目录，需要完整历史和所有晋升分支")
    ap.add_argument("--branch", help="sync：发生推送的分支。默认取 GITHUB_REF_NAME")
    ap.add_argument("--sha", help="hotfix：PR head 的提交")
    ap.add_argument("--dry-run", action="store_true", help="只打印要做的事，不碰 GitHub")
    args = ap.parse_args()
    cfg = lib.load_config()
    gh = None if args.dry_run else lib.GitHub()
    branches = cfg["flow"]["branches"]

    if args.command == "hotfix":
        if gh:
            gh.set_status(args.sha, SUMMARY_CONTEXT, "success", "热修复：说明见 PR 描述", lib.run_url())
        print("已为热修复 PR 写入 release/summary。")
        return 0

    branch = args.branch or os.environ.get("GITHUB_REF_NAME", "")
    if branch not in branches:
        print(f"{branch!r} 不是晋升分支，跳过。")
        return 0
    i = branches.index(branch)
    if i > 0:
        backmerge(gh, args.src, branch, branches[i - 1], cfg)
    if i + 1 < len(branches):
        release(gh, args.src, branch, branches[i + 1], cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
