# -*- coding: utf-8 -*-
"""
worker - 同時処理の子プロセス（core.parallel が起動する。直接は使わない）

標準入力で 1 行 1 件の JSON を受け取り、結果を標準出力へ JSON で返す。
最初の行は初期設定、以降は 1 件ずつの仕事。標準入力が閉じたら終わる。

License: GPL v2
"""

from __future__ import annotations

import faulthandler
import json
import os
import sys
import time


def main() -> None:
    # 返事の通り道を確保し、ライブラリの print や警告は標準エラーへ逃がす
    reply = os.fdopen(os.dup(1), "w", encoding="ascii")
    os.dup2(2, 1)
    faulthandler.enable()

    def send(**msg):
        reply.write(json.dumps(msg) + "\n")
        reply.flush()

    init = json.loads(sys.stdin.readline())
    # 親（QGIS）と同じ numpy / GDAL を読み込む
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path[:] = [root] + init["sys_path"]

    from core import batch, pipeline
    from core import rinkyo_core as rc
    from core.gdal_errors import describe, widen_error_buffer
    from core.gdal_io import serial_gdal

    widen_error_buffer()
    opts = pipeline.Options(**init["options"])
    shared = (rc.Signature.from_json(init["signature"])
              if init["signature"] else None)
    send(type="ready")

    for line in iter(sys.stdin.readline, ""):
        task = json.loads(line)
        last = [0.0]

        def progress(pct, _msg):
            now = time.monotonic()
            if now - last[0] >= 0.5:
                last[0] = now
                send(type="progress", pct=pct)

        runner = pipeline.Runner(
            opts, progress=progress,
            log=lambda text: send(type="log", msg=text))
        job = batch.Job(*task["job"])
        try:
            with serial_gdal():
                res = runner._process(job, task["path"], shared,
                                      0.0, 100.0, False, 0, 1)
            send(type="done", signature=(None if shared is not None
                                         else res.signature.to_json()))
        except (RuntimeError, OSError, ValueError, MemoryError) as exc:
            send(type="error", error=describe(exc))


if __name__ == "__main__":
    main()
