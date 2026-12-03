# 协作约定

这个仓库的三条长期分支都禁止直接推送，所有改动走 PR。下面是“提 PR”的标准步骤，人和 AI 都照这个做。

## 当用户说“提 PR”

1. 从 `develop` 拉分支：`feat/<主题>`、`fix/<主题>` 或 `chore/<主题>`。线上热修复从 `main` 拉 `hotfix/<主题>`。
2. 提交前跑 `make test`，不过不提。
3. 推送分支，开 PR 到 `develop`（热修复开到 `main`）。还没写完可以先开 Draft，AI 审查等转成正式 PR 才跑。
4. PR 标题用 `type: summary`，type 取 `feat` / `fix` / `chore` / `docs` / `refactor` / `test`。squash 之后它就是 `develop` 上的那一条提交。
5. PR 描述按模板填四段：做了什么、为什么、怎么验证的、风险。

## PR 开出来之后

- 等三个检查：`ci/unit-tests`、`ai-review/claude`、`ai-review/codex`。
- AI 的每条意见都要处理：改掉，或回复理由后点 Resolve conversation。
- “严重”级会拦截合并。改掉后推送，AI 会自动复查。认为是误报时，请作者以外的成员在那条意见下回复 `/false-positive 理由`，作者自己不能驳回。
- 检查全过、对话全部解决后，作者自己用 **Squash and merge** 合并。

## 不要做的事

- 不要向 `develop`、`pre-release`、`main` 直接推送，也不要为了推送去改分支规则。
- 不要手动开 `develop → pre-release` 或 `pre-release → main` 的 PR，它们由机器人开好并写好摘要。
- 发布 PR 和回合并 PR 用 **Create a merge commit**，不要 squash。
- 接口密钥只放在仓库的 Secrets 里，不要写进任何文件。
