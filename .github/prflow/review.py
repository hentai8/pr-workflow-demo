#!/usr/bin/env python3
"""对一个 PR 跑一个审查位。分三步，由工作流里三个不同的步骤调用：

  prepare  （有 GitHub 令牌）把状态标成进行中，取回这个审查位之前报过的问题。
  run      （没有 GitHub 令牌）取 diff，让审查员（Claude Code 或 Codex）审，把结果写成文件。
  publish  （有 GitHub 令牌）读结果文件：复查旧问题、把新问题发成行内评论、写门禁状态。

为什么要分步：审查员读的是 PR 里的内容，要当作不可信输入。让它运行的那一步里
没有任何 GitHub 令牌，它就没有东西可以泄露，也没有办法伪造门禁状态。

不带步骤名、加 --dry-run 是本地试跑：只跑审查并打印结果，不碰 GitHub。
门禁结果写在提交状态里，不靠任务本身的成败：任务失败只表示“审查没跑完”。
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


PHASES = ("prepare", "run", "publish")

def known_findings(mine: list[dict]) -> list[dict]:
    """给审查员看的“之前报过的问题”：仍未解决的要它复查，已确认误报的要它别再报。"""
    return [{k: f.get(k) for k in ("id", "state", "severity", "file", "line", "title")}
            for f in mine if f.get("state") in ("open", "dismissed")]


def phase_prepare(gh: lib.GitHub, args) -> list[dict]:
    gh.set_status(args.head, lib.status_context(args.reviewer), "pending", "审查中", lib.run_url())
    return known_findings([f for f in gh.load_findings(args.pr) if f.get("reviewer") == args.reviewer])


def phase_run(args, cfg: dict, known: list[dict]) -> dict:
    """跑审查员，返回可以直接存成文件的结果。这一步不需要、也不应该有 GitHub 令牌。"""
    reviewer, rv = cfg["reviewers"][args.reviewer], cfg["review"]
    diff, truncated = build_diff(args.src, args.base, args.head, rv["exclude"], rv["max_diff_bytes"])
    if not diff.strip():
        return {"ok": True, "empty": True}

    try:
        work = lib.workdir(args.src)
    except lib.UnsafeWorkdir as err:
        return {"ok": False, "error": str(err)}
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
        raw = agents.run(reviewer["cli"], prompt, args.src, schema, rv["timeout_seconds"], read_the_diff)
    except agents.AgentError as err:
        return {"ok": False, "error": lib.redact(str(err), lib.env_secrets())}

    open_ids = {f["id"] for f in known if f.get("state") == "open"}
    verdicts = {p["id"]: {"status": p.get("status"), "note": str(p.get("note", "")).strip()}
                for p in raw.get("previous") or [] if isinstance(p, dict) and p.get("id") in open_ids}
    result = {"ok": True, "empty": False, "truncated": truncated,
              "model": os.environ.get(f"{args.reviewer.upper()}_REVIEW_MODEL", "").strip(),
              "summary": str(raw.get("summary", "")).strip(),
              "findings": normalize(raw.get("findings"), rv["max_findings"]),
              "verdicts": verdicts,
              "lines": {path: sorted(nums) for path, nums in lib.changed_lines(diff).items()}}
    return lib.redact(result, lib.env_secrets())


def phase_publish(gh: lib.GitHub, args, cfg: dict, result: dict | None) -> int:
    label = cfg["reviewers"][args.reviewer]["label"]
    context, url = lib.status_context(args.reviewer), lib.run_url()
    if not result or not result.get("ok"):
        print(f"::error::{label} 审查没跑完：{(result or {}).get('error', '没有拿到审查结果')}")
        gh.set_status(args.head, context, "error", "审查没跑完，请重跑这个检查", url)
        return 1
    if result.get("empty"):
        print("没有需要审查的改动。")
        gh.set_status(args.head, context, "success", "没有需要审查的改动", url)
        return 0

    mine = [f for f in gh.load_findings(args.pr) if f.get("reviewer") == args.reviewer]
    verdicts = result["verdicts"]
    fixed = [f for f in mine if f.get("state") == "open" and verdicts.get(f.get("id"), {}).get("status") == "fixed"]
    still = [f for f in mine if f.get("state") == "open" and f not in fixed]
    lines = {path: set(nums) for path, nums in result["lines"].items()}
    new = result["findings"]
    if result.get("model"):
        # 评论里写明实际出意见的模型，接口换了模型也不会张冠李戴。
        label = f"{label}（{result['model']}）"

    for f in fixed:
        gh.update_finding(f, state="fixed", fixed_sha=args.head)
        gh.reply(args.pr, f["comment_id"], f"✅ {label} 复查：已修复。{verdicts[f['id']]['note']}")
        gh.resolve_thread(args.pr, f["node_id"])
    for f in new:
        marker = {"kind": "finding", "v": 1, "reviewer": args.reviewer, "id": finding_id(args.reviewer, args.head, f),
                  "severity": f["severity"], "state": "open", "file": f["file"], "line": f["line"],
                  "title": f["title"], "sha": args.head}
        post_finding(gh, args.pr, args.head, label, f, lines, marker)

    state, text = gh.refresh_gate(args.pr, args.head, args.reviewer, url)
    summary = result["summary"]
    if result.get("truncated"):
        summary += "\n\n> diff 超过上限，只审查了前面一部分。建议把这个 PR 拆小。"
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


def _load(path: pathlib.Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", nargs="?", choices=PHASES, help="不给时必须加 --dry-run")
    ap.add_argument("--reviewer", required=True)
    ap.add_argument("--head", required=True, help="PR head 的提交")
    ap.add_argument("--src", help="被审查代码的检出目录（PR 的 head）。run 需要")
    ap.add_argument("--base", help="目标分支的提交。run 需要")
    ap.add_argument("--pr", type=int, help="PR 编号。prepare 和 publish 需要")
    ap.add_argument("--work", help="三个步骤之间传文件的目录")
    ap.add_argument("--dry-run", action="store_true", help="本地试跑：只跑审查并打印结果，不碰 GitHub")
    ap.add_argument("--previous", help="--dry-run 时用的“之前报告过的问题”JSON 文件")
    args = ap.parse_args()

    cfg = lib.load_config()
    if args.reviewer not in cfg["reviewers"]:
        print(f"::error::config.toml 里没有审查位 {args.reviewer}")
        return 2
    work = pathlib.Path(args.work) if args.work else None
    if args.phase and work is None:
        ap.error("分步运行需要 --work")
    if work:
        work.mkdir(parents=True, exist_ok=True)

    if args.phase == "prepare":
        known = phase_prepare(lib.GitHub(), args)
        (work / "known.json").write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
        return 0
    if args.phase == "run":
        result = phase_run(args, cfg, _load(work / "known.json") or [])
        (work / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        if not result["ok"]:
            print(f"::error::审查没跑完：{result['error']}")
        return 0 if result["ok"] else 1
    if args.phase == "publish":
        return phase_publish(lib.GitHub(), args, cfg, _load(work / "result.json"))

    if not args.dry_run:
        ap.error("要么给出步骤名（prepare / run / publish），要么加 --dry-run")
    known = _load(pathlib.Path(args.previous)) if args.previous else []
    result = phase_run(args, cfg, known or [])
    if result.get("ok") and not result.get("empty"):
        lines = {path: set(nums) for path, nums in result.pop("lines").items()}
        after = [{**f, "state": "fixed"} if result["verdicts"].get(f["id"], {}).get("status") == "fixed" else f
                 for f in known or []] + [{"severity": f["severity"], "state": "open"} for f in result["findings"]]
        result["findings"] = [{**f, "anchor": lib.anchor(f, lines)} for f in result["findings"]]
        result["gate"] = lib.gate(after)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
