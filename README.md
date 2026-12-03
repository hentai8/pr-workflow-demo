# PR 工作流演示

这个仓库演示一套给小团队用的 PR 工作流：三条分支都走 PR，每个功能 PR 由两个不同的 AI 模型各审一遍，发布 PR 和变更摘要由机器人准备，人只做决定。业务代码是一个很小的 Go 示例（质押奖励拆分与打款批次），只是用来让流程有东西可跑。

整套流程都在 `.github/` 里，搬到别的仓库时复制这个目录再跑一次设置脚本即可。

## 流程

```mermaid
flowchart LR
  F["feat/* fix/* chore/*"] -- "功能 PR · squash" --> D[develop]
  D -- "发布 PR · 机器人开" --> P[pre-release]
  P -- "发布 PR · 机器人开" --> M[main]
  H["hotfix/*"] -- "热修复 PR" --> M
  M -. "回合并 PR · 机器人开" .-> P
  P -. "回合并 PR · 机器人开" .-> D
```

## 三道门禁

门禁由 GitHub 分支规则强制执行，条件不满足时合并按钮不可用。

| 合并进 | 必须满足 | 谁合并 | 合并方式 |
|---|---|---|---|
| `develop` | `ci/unit-tests`、`ai-review/claude`、`ai-review/codex` 三个状态通过；所有评论对话已解决 | 作者本人 | squash |
| `pre-release` | `ci/unit-tests`、`release/summary` 通过 | 任一成员 | merge commit |
| `main` | `ci/unit-tests`、`release/summary` 通过；发布管理员 1 人 approve | 任一成员 | merge commit |

发布管理员写在 `.github/CODEOWNERS` 里。这个演示仓库没有设置任何绕过，仓库所有者也一样被拦。

AI 意见怎么处理：

- 每条意见都是一段评论对话。改掉，或回复理由后点 Resolve，都算处理。有未解决的对话就不能合并。
- “严重”级额外拦截：只要还有未解决的“严重”问题，对应的 `ai-review/*` 状态就是失败。
- 改掉后推送，审查员会复查自己之前报的问题，确认修复的会自动标记并关闭对话。
- 误报由作者以外、对仓库有写权限的成员确认：在那条意见下回复 `/false-positive 理由`。作者自己回复会被拒绝。记录留在 PR 里，并且会出现在之后的发布摘要中。

## 文件

| 路径 | 作用 |
|---|---|
| `.github/workflows/ci.yml` | 单元测试，写入 `ci/unit-tests` |
| `.github/workflows/ai-review.yml` | 两个审查位各跑一遍，写入 `ai-review/claude`、`ai-review/codex` |
| `.github/workflows/ai-review-recheck.yml` | 处理 `/false-positive`，重算门禁 |
| `.github/workflows/release-pr.yml` | 开或更新发布 PR 和回合并 PR，写变更摘要，写入 `release/summary` |
| `.github/workflows/dependabot-automerge.yml` | Dependabot 的补丁级更新在门禁通过后自动合并 |
| `.github/dependabot.yml` | 每周把依赖更新归成组 |
| `.github/rulesets/*.json` | 三条分支的规则 |
| `.github/CODEOWNERS` | 发布管理员名单，进 `main` 需要其中一人批准 |
| `.github/prflow/` | 流程脚本（Python 标准库，无依赖）、提示词、配置和单元测试 |
| `.github/prflow/config.toml` | 分支名、审查上限、高危路径等。换仓库时主要改这里 |
| `scripts/setup_github.py` | 用 `gh` 把仓库设置、协作者、分支规则一次配好 |
| `scripts/set_review_tokens.sh` | 把两个接口密钥存进仓库 Secrets，密钥只从键盘读入 |
| `CLAUDE.md`、`AGENTS.md` | 写给 Claude Code 和 Codex 的“提 PR”步骤 |

每个审查位怎么运行在 `config.toml` 里选：无交互运行 Claude Code 或 Codex 的命令行工具（能自己读仓库找上下文，只读，但一次要几分钟到十几分钟），或者直接调用 Anthropic Messages 兼容接口（一次请求出结果，约一分钟，只看得到 diff 和被改动文件的内容）。评论里会写明实际出意见的模型名。审查员读的是 PR 里的内容，按不可信输入对待：运行它的那一步里没有 GitHub 令牌，只有它自己那个接口的密钥；评论和门禁状态由前后两个不运行 AI 的步骤来写；它的输出在发布前会滤掉密钥原文。接口的密钥和地址是仓库 Secret，模型名是仓库变量。Secret 要在 Actions 和 Dependabot 两处各存一份，后者供 Dependabot 开的 PR 使用。

| 名称 | 类型 | 说明 |
|---|---|---|
| `CLAUDE_REVIEW_TOKEN`、`CODEX_REVIEW_TOKEN` | Secret | 两个接口的密钥 |
| `CLAUDE_REVIEW_BASE_URL`、`CODEX_REVIEW_BASE_URL` | Secret | 接口地址，不设表示官方接口。它不是密钥，存成 Secret 只是为了不出现在公开的运行日志里 |
| `CLAUDE_REVIEW_MODEL`、`CODEX_REVIEW_MODEL` | 变量 | 模型名。Codex 一侧必填；直接调用接口时 Claude 一侧也必填 |

## 首次设置

需要 `gh` 已登录，登录账号是这个仓库的管理员。Dependabot 要求仓库开启依赖图（在仓库设置的安全相关页面里，名字是 Dependency graph），没开的话配置文件写得再对它也不会运行。设置脚本会尝试开启，开不了时会提示，不影响其余设置。分支规则在私有仓库上需要 GitHub Team 及以上套餐，公开仓库不受限制。

```bash
git push -u origin main
python3 scripts/setup_github.py --repo OWNER/NAME --dry-run
scripts/set_review_tokens.sh OWNER/NAME
```

`--dry-run` 只打印要做的事。确认后去掉它，并带上成员和接口参数（见脚本的 `--help`）。设置脚本不经手密钥，两个密钥由最后一条命令从键盘读入。

## 演示脚本

1. **功能 PR 被拦截。** 分支 `feat/pro-rata-payout` 给打款加了一个按比例缩放的函数，除数为 0 会崩溃。开 PR 到 `develop`：单元测试通过，但审查员报出“严重”，合并按钮不可用。
2. **作者不能自己驳回。** 作者在那条意见下回复 `/false-positive 调用方保证不为 0`，机器人拒绝。
3. **另一位成员确认误报，或者改掉。** 第二个账号回复同样的命令，拦截解除并留下记录。更常见的做法是修复后推送，审查员复查并自动关闭对话。
4. **处理其余意见后合并。** 逐条 Resolve，三个状态变绿，作者 squash 合并。
5. **发布 PR 自动出现。** 合并后一两分钟，机器人开出“发布：develop → pre-release”，正文是这一批的变更摘要、命中的高危路径、没有靠改代码解决的 AI 意见。用 merge commit 合并。
6. **进生产要管理员批准。** 机器人接着开出“发布：pre-release → main”。没有 CODEOWNERS 里某位发布管理员的 approve 时不能合并。
7. **热修复与回合并。** 从 `main` 拉 `hotfix/*` 开 PR 到 `main`，合并后机器人开出回合并 PR，把修复带回 `pre-release` 和 `develop`。

## 搬到真实仓库

1. 复制 `.github/` 和 `scripts/`，把 `CLAUDE.md` 里的步骤并入目标仓库已有的约定文件。把 `.github/CODEOWNERS` 改成目标仓库的发布管理员。
2. 改 `.github/prflow/config.toml`：分支名、高危路径、不送审的文件。生产分支叫 `master` 的仓库，同时改工作流和规则文件里的分支名。
3. 把 `ci.yml` 里的测试命令换成目标仓库的。
4. 需要紧急绕过的话，在三个规则文件的 `bypass_actors` 里加上管理员，`bypass_mode` 用 `pull_request`：只能在 PR 上绕过，不能直推，GitHub 会留记录。
5. 先确认三条分支内容对齐，再跑设置脚本。规则一生效，直推就会被拒绝。

## 已知限制

- **私有仓库需要付费套餐。** 分支规则在私有仓库上要 GitHub Team 及以上。Free 套餐的私有仓库里，工作流、状态和机器人都能跑，但规则不生效，合并按钮拦不住人。
- **CODEOWNERS 会在每个 PR 上自动请求发布管理员审查。** 进 `develop` 的 PR 并不要求他们批准，这只是一条多余的通知。组织仓库可以改用规则里“指定团队批准”的写法（`required_reviewers`），就不需要这个文件。
- **新建仓库的头几分钟事件可能丢失。** 仓库刚创建时的推送和 PR 不一定触发工作流。遇到 PR 上一个检查都没有，关闭再重新打开一次即可。
- **机器人开的 PR 不会正常触发工作流。** 用 `GITHUB_TOKEN` 开的 PR，其 `pull_request` 工作流会停在“等待批准”。这里的做法是把门禁写成提交状态，由 push 时的运行直接写到提交上，所以发布 PR 不受影响，只是页面上会多一条“工作流等待批准”的提示，可以忽略。想去掉它，需要改用 GitHub App 的令牌。
- **补丁级依赖自动合并之后，发布 PR 不会立刻更新。** 原因同上：机器人完成的合并不触发 push 工作流。下一次人工合并时会一起带上，也可以在 Actions 页面手动运行“发布 PR”。
- **PR 可以修改工作流文件本身。** 流程脚本取自目标分支，PR 改不了当次的判定逻辑；但 `.github/workflows/` 里的工作流定义用的是 PR 里的版本。团队内部仓库默认信任成员，更严的做法是给 `.github/**` 加一条需要管理员批准的规则。
- **AI 判断“已修复”也可能出错。** 两个审查位互相独立，一个看走眼时另一个仍然在，但它不能代替测试。
