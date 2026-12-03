#!/usr/bin/env python3
"""对一个 PR 跑一个审查位。

步骤：取 diff → 让审查员（Claude Code 或 Codex）审 → 复查它之前报过的问题
→ 把新问题发成行内评论 → 根据全部问题的状态写门禁状态 ai-review/<审查位>。

门禁结果写在提交状态里，不靠这个任务本身的成败：任务失败只表示“审查没跑完”。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import secrets
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import agents  # noqa: E402
import lib  # noqa: E402

WORKDIR = ".prflow-review"

FOOTER_CRITICAL = ("这一条会拦截合并。改掉后推送，AI 会自动复查。"
                   "如果是误报，请**作者以外的成员**在这条下面回复 `/false-positive 理由`。")
FOOTER_OTHER = "这一条不拦截合并，但需要处理：改掉，或回复理由后点 **Resolve conversation**。"


def build_diff(src: str, base: str, head: str, exclude: list[str], max_bytes: int) -> tuple[str, bool]:
    spec = ["."] + [f":(exclude,glob){p}" for p in exclude]
    diff = lib.git("diff", "--no-color", "-U3", f"{base}...{head}", "--", *spec, cwd=src)
    raw = diff.encode()
    if len(raw) <= max_bytes:
        return diff, False
    return raw[:max_bytes].decode(errors="ignore") + "\n", True


def finding_id(reviewer: str, head: str, f: dict) -> str:
    seed = f"{reviewer}:{head}:{f['file']}:{f['line']}:{f['title']}"
    return reviewer[0] + hashlib.sha1(seed.encode()).hexdigest()[:8]


def normalize(findings: list, limit: int) -> list[dict]:
    """模型输出不可信：补齐字段、收敛取值、按严重程度排序并截到上限。"""
    out = []
    for f in findings if isinstance(findings, list) else []:
        if not isinstance(f, dict) or not str(f.get("title", "")).strip():
            continue
        sev = f.get("severity")
        line = f.get("line")
        out.append({
            "severity": sev if sev in lib.SEVERITIES else "suggestion",
            "file": str(f.get("file", "")).strip().removeprefix("./"),
            "line": line if isinstance(line, int) and line > 0 else 0,
            "title": " ".join(str(f["title"]).split())[:160],
            "detail": str(f.get("detail", "")).strip(),
            "suggestion": str(f.get("suggestion", "")).strip(),
        })
    out.sort(key=lambda f: lib.SEVERITIES.index(f["severity"]))
    return out[:limit]


def render_comment(label: str, f: dict, note: str, marker: dict) -> str:
    parts = [f"**{lib.SEVERITY_LABEL[f['severity']]}**｜{label}：{f['title']}"]
    if note:
        parts.append(note)
    if f["detail"]:
        parts.append(f["detail"])
    if f["suggestion"]:
        parts.append(f"**建议改法**：{f['suggestion']}")
    parts.append(f"<sub>{FOOTER_CRITICAL if f['severity'] == 'critical' else FOOTER_OTHER}</sub>")
    parts.append(lib.make_marker(marker))
    return "\n\n".join(parts)


def post_finding(gh: lib.GitHub, pr: int, head: str, label: str, f: dict, lines: dict, marker: dict):
    where = lib.anchor(f, lines)
    body = render_comment(label, f, where["note"], marker)
    if where["path"] is None:
        # 没有任何可以挂评论的文件（极少见）。退成普通评论，它不进门禁，在日志里留痕。
        print(f"::warning::问题没有可挂的位置，改发普通评论：{f['title']}")
        gh.request("POST", gh.r(f"/issues/{pr}/comments"), {"body": body})
        return
    payload = {"body": body, "commit_id": head, "path": where["path"]}
    if where["line"]:
        try:
            gh.request("POST", gh.r(f"/pulls/{pr}/comments"), {**payload, "line": where["line"], "side": "RIGHT"})
            return
        except lib.GitHubError as err:
            if err.status != 422:
                raise
    gh.request("POST", gh.r(f"/pulls/{pr}/comments"), {**payload, "subject_type": "file"})


def upsert_summary(gh: lib.GitHub, pr: int, reviewer: str, body: str):
    marker = {"kind": "summary", "reviewer": reviewer}
    body = body + "\n\n" + lib.make_marker(marker)
    for c in gh.paginate(gh.r(f"/issues/{pr}/comments")):
        mark = lib.parse_marker(c.get("body"))
        if (c.get("user") or {}).get("login") == lib.BOT_LOGIN and mark == marker:
            gh.request("PATCH", gh.r(f"/issues/comments/{c['id']}"), {"body": body})
            return
    gh.request("POST", gh.r(f"/issues/{pr}/comments"), {"body": body})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reviewer", required=True)
    ap.add_argument("--src", required=True, help="被审查代码的检出目录（PR 的 head）")
    ap.add_argument("--base", required=True, help="目标分支的提交")
    ap.add_argument("--head", required=True, help="PR head 的提交")
    ap.add_argument("--pr", type=int, help="PR 编号。--dry-run 时可以不给")
    ap.add_argument("--dry-run", action="store_true", help="只在本地跑审查并打印结果，不碰 GitHub")
    ap.add_argument("--previous", help="--dry-run 时用的“之前报告过的问题”JSON 文件")
    args = ap.parse_args()

    cfg = lib.load_config()
    if args.reviewer not in cfg["reviewers"]:
        print(f"::error::config.toml 里没有审查位 {args.reviewer}")
        return 2
    reviewer = cfg["reviewers"][args.reviewer]
    label, rv = reviewer["label"], cfg["review"]
    context = lib.status_context(args.reviewer)
    gh = None if args.dry_run else lib.GitHub()
    url = lib.run_url()

    if gh:
        gh.set_status(args.head, context, "pending", "审查中", url)

    diff, truncated = build_diff(args.src, args.base, args.head, rv["exclude"], rv["max_diff_bytes"])
    if not diff.strip():
        print("没有需要审查的改动。")
        if gh:
            gh.set_status(args.head, context, "success", "没有需要审查的改动", url)
        return 0
    lines = lib.changed_lines(diff)

    if gh:
        mine = [f for f in gh.load_findings(args.pr) if f.get("reviewer") == args.reviewer]
    elif args.previous:
        mine = json.loads(pathlib.Path(args.previous).read_text(encoding="utf-8"))
    else:
        mine = []
    known = [{k: f.get(k) for k in ("id", "state", "severity", "file", "line", "title")}
             for f in mine if f.get("state") in ("open", "dismissed")]

    work = pathlib.Path(args.src) / WORKDIR
    work.mkdir(exist_ok=True)
    # 令牌证明审查员确实读到了这份 diff。读不到却回报“没有问题”，等于静默放行，必须拦住。
    token = secrets.token_hex(8)
    (work / "diff.patch").write_text(f"# prflow-token: {token}\n{diff}", encoding="utf-8")
    (work / "previous.json").write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")
    prompt = (lib.ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
    prompt = prompt.replace("@@MAX_FINDINGS@@", str(rv["max_findings"]))
    schema = json.loads((lib.ROOT / "schema" / "review.json").read_text(encoding="utf-8"))

    def read_the_diff(result: dict):
        got = str(result.get("diff_token", ""))
        # 有的模型会把整行连同前缀一起抄回来，所以只要求包含令牌。
        if token not in got:
            raise agents.AgentError(f"审查员没有读到 diff（令牌不符，回传的是 {got[:60]!r}）。"
                                    f"它的说明：{str(result.get('summary'))[:200]}")

    try:
        result = agents.run(reviewer["cli"], prompt, args.src, schema, rv["timeout_seconds"], read_the_diff)
    except agents.AgentError as err:
        print(f"::error::{label} 审查没跑完：{err}")
        if gh:
            gh.set_status(args.head, context, "error", "审查没跑完，请重跑这个检查", url)
        return 1

    new = normalize(result.get("findings"), rv["max_findings"])
    verdicts = {p.get("id"): p for p in result.get("previous") or [] if isinstance(p, dict)}
    fixed = [f for f in mine if f.get("state") == "open" and verdicts.get(f.get("id"), {}).get("status") == "fixed"]
    still = [f for f in mine if f.get("state") == "open" and f not in fixed]
    summary = str(result.get("summary", "")).strip()
    if truncated:
        summary += "\n\n> diff 超过上限，只审查了前面一部分。建议把这个 PR 拆小。"

    if args.dry_run:
        after = ([{**f, "state": "fixed"} for f in fixed] + still
                 + [f for f in mine if f.get("state") == "dismissed"]
                 + [{"severity": f["severity"], "state": "open"} for f in new])
        print(json.dumps({"reviewer": args.reviewer, "summary": summary,
                          "previous_fixed": [f["id"] for f in fixed],
                          "previous_still_present": [f["id"] for f in still],
                          "new": [{**f, "anchor": lib.anchor(f, lines)} for f in new],
                          "gate": lib.gate(after)}, ensure_ascii=False, indent=2))
        return 0

    for f in fixed:
        gh.update_finding(f, state="fixed", fixed_sha=args.head)
        note = str(verdicts[f["id"]].get("note", "")).strip()
        gh.reply(args.pr, f["comment_id"], f"✅ {label} 复查：已修复。{note}")
        gh.resolve_thread(args.pr, f["node_id"])
    for f in new:
        marker = {"kind": "finding", "v": 1, "reviewer": args.reviewer, "id": finding_id(args.reviewer, args.head, f),
                  "severity": f["severity"], "state": "open", "file": f["file"], "line": f["line"],
                  "title": f["title"], "sha": args.head}
        post_finding(gh, args.pr, args.head, label, f, lines, marker)

    state, text = gh.refresh_gate(args.pr, args.head, args.reviewer, url)
    verdict = "⛔ 拦截合并" if state == "failure" else "✅ 不拦截"
    body = (f"### {label} 审查：{verdict}\n\n{summary}\n\n"
            f"- 本次新报告 {len(new)} 条\n"
            f"- 复查之前的问题：已修复 {len(fixed)} 条，仍存在 {len(still)} 条\n"
            f"- 当前状态：{text}\n\n"
            f"<sub>提交 {args.head[:7]}" + (f" · [运行记录]({url})" if url else "") + "</sub>")
    upsert_summary(gh, args.pr, args.reviewer, body)
    step = os.environ.get("GITHUB_STEP_SUMMARY")
    if step:
        with open(step, "a", encoding="utf-8") as fh:
            fh.write(body + "\n")
    print(f"{context}: {state} · {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
