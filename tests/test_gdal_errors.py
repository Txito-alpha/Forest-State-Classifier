# -*- coding: utf-8 -*-
"""日本語を含む GDAL のエラーが UnicodeDecodeError に化けないことの確認。

GDAL の Python バインディングは、1 回の呼び出しで起きた複数のエラーを
つなげてスレッドごとのエラー領域（既定 500 バイト）へ書き戻すので、
作業スレッドでは 499 バイトで切られ、日本語の途中で切れると
UnicodeDecodeError になる（0.3.2 で修正）。

QGIS の外で `python3 tests/test_gdal_errors.py` として実行できる。
numpy と GDAL の Python バインディングが必要。
"""

import os
import shutil
import sys
import tempfile
import threading

from osgeo import gdal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core import pipeline  # noqa: E402
from core.gdal_errors import describe, widen_error_buffer  # noqa: E402

gdal.UseExceptions()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def in_new_thread(fn):
    """QGIS のタスクと同じく、GDAL を一度も使っていないスレッドで実行する。"""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001  呼び出し元で調べる
            box["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    t.join()
    return box


def broken_vrt(root, pad):
    """元画像が消えた VRT（読むと GDAL のエラーが 2 つつながる）。"""
    d = os.path.join(root, "x" * pad + "林況把握の入力フォルダ" * 7)
    os.makedirs(d, exist_ok=True)
    src = os.path.join(d, "元画像.tif")
    ds = gdal.GetDriverByName("GTiff").Create(src, 8, 8, 4, gdal.GDT_Float32)
    ds.SetGeoTransform((0, 10, 0, 80, 0, -10))
    ds = None
    vrt = os.path.join(d, "モザイク.vrt")
    gdal.BuildVRT(vrt, [src]).FlushCache()
    os.remove(src)
    return vrt


def read_all(vrt):
    ds = gdal.Open(vrt)
    return ds.GetRasterBand(1).ReadAsArray()


def main():
    tmp = tempfile.mkdtemp(prefix="fsc_err_")
    try:
        vrts = [broken_vrt(tmp, pad) for pad in range(3)]

        print("対策なしでは、作業スレッドで UnicodeDecodeError になること:")
        errors = [in_new_thread(lambda v=v: read_all(v)).get("error")
                  for v in vrts]
        names = [type(e).__name__ for e in errors]
        print("   ", names)
        require("UnicodeDecodeError" in names,
                "再現しません（GDAL の版で挙動が違う可能性）")

        print("widen_error_buffer() 後は、本来の GDAL のエラーが届くこと:")

        def widened(v):
            widen_error_buffer()
            return read_all(v)

        for v in vrts:
            exc = in_new_thread(lambda v=v: widened(v)).get("error")
            require(isinstance(exc, RuntimeError),
                    "RuntimeError になりません: %r" % (exc,))
            require("元画像.tif" in str(exc),
                    "メッセージにパスが入っていません: %s" % exc)
        print("   ", str(exc).splitlines()[0][:70], "…")

        print("分類（Runner）を作業スレッドで動かしても化けないこと:")
        for i, v in enumerate(vrts):
            o = pipeline.Options(mode="single", inputs=[v],
                                 out_dir=os.path.join(tmp, "出力%d" % i),
                                 basename="r", n_classes=4,
                                 max_samples=1000)
            exc = in_new_thread(
                lambda o=o: pipeline.Runner(o).run()).get("error")
            require(isinstance(exc, RuntimeError),
                    "RuntimeError になりません: %r" % (exc,))

        print("describe() が UnicodeDecodeError を説明付きの文に直すこと:")
        text = describe(next(e for e in errors
                             if isinstance(e, UnicodeDecodeError)))
        require("途中で" in text and "position" in text, text)

        print("\nすべて通りました。")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
