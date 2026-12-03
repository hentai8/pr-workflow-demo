#!/usr/bin/env python3
"""处理 `/false-positive 理由`：把一条 AI 问题确认为误报，并重算门禁。

规则：作者不能驳回自己 PR 上的问题；确认人必须是对仓库有写权限的其他成员；必须写理由。
记录留在 PR 里：原评论的标记改为 dismissed，机器人在下面回复是谁、因为什么解除的。
由 pull_request_review_comment 事件触发，事件内容从 GITHUB_EVENT_PATH 读取。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lib  # noqa: E402


def main() -> int:
    event = json.loads(pathlib.Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    comment, pull = event["comment"], event["pull_request"]
    reason = lib.dismiss_reason(comment.get("body"))
    if reason is None:
        print("不是 /false-positive 命令，跳过。")
        return 0

    gh = lib.GitHub()
    pr, who = pull["number"], comment["user"]["login"]
    parent_id = comment.get("in_reply_to_id")
    finding = next((f for f in gh.load_findings(pr) if f["comment_id"] == parent_id), None) if parent_id else None
    if finding is None:
        gh.reply(pr, parent_id or comment["id"],
                 f"@{who} `/false-positive` 要回复在 AI 报告的那条问题下面才有效。")
        return 0
    if finding.get("state") != "open":
        print(f"问题 {finding.get('id')} 已经是 {finding.get('state')}，不需要处理。")
        return 0

    permission = gh.request("GET", gh.r(f"/collaborators/{who}/permission")).get("permission", "none")
    ok, why = lib.can_dismiss(who, comment["user"].get("type", "User"), pull["user"]["login"], permission)
    if ok and not reason:
        ok, why = False, "需要写明理由：`/false-positive 理由`。"
    if not ok:
        gh.reply(pr, parent_id, f"@{who} 没有解除：{why}")
        print(f"拒绝 {who} 的解除请求：{why}")
        return 0

    gh.update_finding(finding, state="dismissed", dismissed_by=who, reason=reason[:300])
    gh.reply(pr, parent_id, f"已由 @{who} 确认为误报，这一条不再拦截合并。理由：{reason}")
    gh.resolve_thread(pr, finding["node_id"])

    # 状态要写在 PR 当前的 head 上，事件里带的可能已经过时。
    head = gh.request("GET", gh.r(f"/pulls/{pr}"))["head"]["sha"]
    state, text = gh.refresh_gate(pr, head, finding["reviewer"], lib.run_url())
    print(f"{lib.status_context(finding['reviewer'])}: {state} · {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
