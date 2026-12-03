#!/usr/bin/env bash
# 把两个审查接口的密钥存进仓库的 Secrets（Actions 和 Dependabot 各一份）。
# 密钥只从键盘读入，不回显，不写文件，也不出现在命令行参数里。
#
#   scripts/set_review_tokens.sh OWNER/NAME
set -euo pipefail

repo="${1:?用法：scripts/set_review_tokens.sh OWNER/NAME}"

for name in CLAUDE_REVIEW_TOKEN CODEX_REVIEW_TOKEN; do
  read -r -s -p "粘贴 ${name} 后回车：" token
  echo
  if [ -z "$token" ]; then
    echo "没有输入，跳过 ${name}"
    continue
  fi
  for store in actions dependabot; do
    printf '%s' "$token" | gh secret set "$name" --repo "$repo" --app "$store"
  done
  unset token
done
echo "完成。可以用 gh secret list --repo $repo 查看（只显示名称）。"
