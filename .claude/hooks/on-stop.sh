#!/bin/bash
# Stop hook: scripts/check.sh が通るまで Claude を止めさせない（最大3回）。
# 終了コード 0=停止してよい、2=失敗（stderr を Claude に見せて続けさせる）。1 は hook の故障扱いなので使わない。
cd "$CLAUDE_PROJECT_DIR" || exit 2
TRIES="${TMPDIR:-/tmp}/forest-state-classifier.check.tries"
LOG="${TMPDIR:-/tmp}/forest-state-classifier.check.log"

if timeout 300 bash scripts/check.sh > "$LOG" 2>&1 < /dev/null; then
  rm -f "$TRIES"; exit 0
fi

echo try >> "$TRIES"
if [ "$(wc -l < "$TRIES")" -gt 3 ]; then
  rm -f "$TRIES"
  echo '{"systemMessage": "scripts/check.sh が3回試しても失敗しています"}'
  exit 0
fi

echo "scripts/check.sh が失敗しました:" >&2
tail -n 80 "$LOG" | tail -c 8000 >&2
echo "チェックが間違っている、または何かに届かない場合は、回避せずに何が妨げているかを説明してください。" >&2
exit 2
