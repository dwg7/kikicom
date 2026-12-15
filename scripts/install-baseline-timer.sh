#!/usr/bin/env bash
# 平常時の基準線の指標(毎時)。旗や受信の異常があれば macOS の通知を出す。
# slate の LaunchAgent com.dwg7.kikicom.baseline-index として登録する。
# 仕組みは scripts/install-launch-agent.sh(外付けボリュームの TCC 回避のため
# スクリプトを ~/.local/lib/kikicom/ にコピーして実行)。
#   ./scripts/install-baseline-timer.sh [install|uninstall|status]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:-install}" in
  install)   exec ./scripts/install-launch-agent.sh install baseline-index scripts/baseline-index.py 3600 --alert ;;
  uninstall) exec ./scripts/install-launch-agent.sh uninstall baseline-index scripts/baseline-index.py ;;
  status)    exec ./scripts/install-launch-agent.sh status baseline-index ;;
  *) echo "usage: $0 [install|uninstall|status]" >&2; exit 1 ;;
esac
