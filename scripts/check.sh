#!/bin/bash
# 受け入れチェック。0=合格、1=不合格。
# 必要なライブラリが無いテストは SKIP と表示する（失敗にはしない）。
# QGIS 同梱の Python を使うときは、環境変数 QGIS_PYTHON に python.exe のパス、QGIS_ROOT に QGIS のインストール先を入れる。
set -u
cd "$(dirname "$0")/.." || exit 1

# Windows の Python は出力を cp932 にするため、日本語が文字化けして原因が読めなくなる。UTF-8 に固定する。
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8

# QGIS の標準インストールの Python を使うとき（例: C:\Program Files\QGIS 3.44.15）、
# QGIS_ROOT にその場所を入れると qgis モジュールと DLL の場所を自動で通す。
if [ -n "${QGIS_ROOT:-}" ]; then
  qw="$QGIS_ROOT"; qu="$QGIS_ROOT"
  if command -v cygpath >/dev/null 2>&1; then qw=$(cygpath -w "$QGIS_ROOT"); qu=$(cygpath -u "$QGIS_ROOT"); fi
  export PYTHONPATH="${qw}\\apps\\qgis-ltr\\python${PYTHONPATH:+;$PYTHONPATH}"
  export PATH="$qu/bin:$qu/apps/qgis-ltr/bin:$qu/apps/Qt5/bin:$PATH"
  export QT_PLUGIN_PATH="${qw}\\apps\\Qt5\\plugins;${qw}\\apps\\qgis-ltr\\qtplugins"
  export QGIS_PREFIX_PATH="${qw}\\apps\\qgis-ltr"
fi

PY=""
for c in "${QGIS_PYTHON:-}" python3 python; do
  [ -n "$c" ] || continue
  if "$c" -c "import sys" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "FAIL: python が見つかりません（QGIS_PYTHON に python.exe のパスを設定できます）"
  exit 1
fi

fail=0
has() { "$PY" -c "import $1" >/dev/null 2>&1; }
run() {
  local name="$1"; shift
  local out
  if out=$("$@" 2>&1 </dev/null); then
    echo "PASS: $name"
  else
    echo "FAIL: $name"; echo "$out" | tail -n 40; fail=1
  fi
}
skip() { echo "SKIP: $1（$2 が無い）"; }

# 1. 構文
run "構文チェック" "$PY" -m compileall -q __init__.py plugin.py task.py core gui processing_provider tests

# 2. リリース前の整合: metadata.txt の version が changelog に載っている
ver=$(grep -m1 '^version=' metadata.txt | cut -d= -f2 | tr -d '\r ')
if [ -n "$ver" ] && tr -d '\r' < metadata.txt | grep -qE "^(changelog=|[[:space:]]+)${ver//./\\.}[[:space:]]*$"; then
  echo "PASS: metadata の version($ver) が changelog にある"
else
  echo "FAIL: metadata.txt の version($ver) が changelog に見つからない"; fail=1
fi

# 3. テスト（numpy のみ → numpy+GDAL → Qt）
if has numpy; then
  run "test_core" "$PY" tests/test_core.py
else
  skip "test_core" numpy
fi
if has numpy && has osgeo; then
  for t in test_batch test_tif_labels test_gdal_errors; do
    run "$t" "$PY" "tests/$t.py"
  done
else
  skip "GDAL を使うテスト" "numpy / osgeo"
fi
if has numpy && has osgeo && has qgis.PyQt.QtWidgets; then
  run "test_label_dialog" env QT_QPA_PLATFORM=offscreen "$PY" tests/test_label_dialog.py
else
  skip "test_label_dialog" "qgis.PyQt"
fi

[ "$fail" -eq 0 ] && echo "ALL OK" || echo "CHECK FAILED"
exit "$fail"
