# -*- coding: utf-8 -*-
"""数千件のフォルダ処理で QGIS ごと落ちないこと（0.3.7）。

0.3.6 までは作業スレッドから QgsTask.setDescription() を呼んでいたため、
タスク一覧の画面が説明文を読むのと重なるとヒープが壊れて落ちた。
8000 件の ClassifyTask をタスク一覧を表示したまま動かして確かめる。
落ちるとプロセスごと終わるので、子プロセスで動かして終了コードを見る。

QGIS の Python が必要。`python tests/test_task.py` で実行する。
環境変数 FSC_PLUGIN_DIR で、別の場所にあるプラグインを試せる。
"""

import os
import shutil
import subprocess
import sys
import tempfile

N_FILES = 8000
RUNS = 3
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.abspath(os.environ.get("FSC_PLUGIN_DIR")
                         or os.path.join(HERE, ".."))


def child(tmp):
    import faulthandler
    import importlib.util

    import numpy as np
    from osgeo import gdal
    from qgis.core import QgsApplication
    from qgis.gui import QgsTaskManagerWidget
    from qgis.PyQt.QtCore import QTimer

    faulthandler.enable()
    gdal.UseExceptions()
    app = QgsApplication([], True)
    app.initQgis()

    # フォルダ名にハイフンがあっても読めるよう、名前を付けて読み込む
    spec = importlib.util.spec_from_file_location(
        "fsc", os.path.join(PLUGIN, "__init__.py"),
        submodule_search_locations=[PLUGIN])
    sys.modules["fsc"] = importlib.util.module_from_spec(spec)
    from fsc.core import batch
    from fsc.task import ClassifyTask

    # 実在するのは先頭の数件だけ。残りは進捗の通知を増やすためのもの
    paths = [os.path.join(tmp, "%05d.tif" % i) for i in range(N_FILES)]
    rng = np.random.default_rng(1)
    for p in paths[:10]:
        ds = gdal.GetDriverByName("GTiff").Create(p, 100, 100, 4)
        for b in range(1, 5):
            ds.GetRasterBand(b).WriteRaster(
                0, 0, 100, 100,
                rng.integers(1, 255, 10000, dtype=np.uint8).tobytes())
        ds = None
    batch.check_inputs = lambda p, **_kw: (list(p), [])

    manager = QgsApplication.taskManager()
    widget = QgsTaskManagerWidget(manager)
    widget.show()
    out = os.path.join(tmp, "out")
    task = ClassifyTask(None, out, "r", n_classes=8, mode="each",
                        input_paths=paths, shared_signature=False,
                        write_likelihood=False)
    manager.addTask(task)

    def check():
        done = (len([f for f in os.listdir(out) if f.endswith("_class.tif")])
                if os.path.isdir(out) else 0)
        if done >= 5:
            print("OK", flush=True)
            os._exit(0)

    timer = QTimer()
    timer.timeout.connect(check)
    timer.start(200)
    app.exec()


def main():
    failed = []
    for i in range(RUNS):
        tmp = tempfile.mkdtemp(prefix="fsc_task_")
        try:
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
            res = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "--child", tmp],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=120, check=False)
            text = res.stdout.decode("utf-8", "replace")
            ok = res.returncode == 0 and "OK" in text
            print("%d 回目: %s" % (i + 1, "完走" if ok else
                                 "異常終了（%d）\n%s" % (res.returncode, text)))
            if not ok:
                failed.append(i + 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if failed:
        raise SystemExit("%d 回中 %d 回落ちました" % (RUNS, len(failed)))
    print("すべて通りました。")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--child":
        child(sys.argv[2])
    else:
        main()
