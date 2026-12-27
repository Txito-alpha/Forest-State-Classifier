# -*- coding: utf-8 -*-
"""osgeo.gdal_array が壊れた QGIS 環境でも分類が動き、落ちないことの確認。

QGIS の Python に別の版の numpy が入っていると、osgeo.gdal_array（numpy の
C API に依存する拡張）の読み込みが失敗し、そのたびに sys.excepthook で
エラーを「表示」しようとする。これがタスクの作業スレッドで起きると、
作業スレッドから画面を触ることになって QGIS ごと落ちていた
（Windows fatal exception: code 0xc0000374 / access violation、0.3.3 で修正）。

ここでは gdal_array の読み込みを、その失敗の仕方（excepthook を呼んで
から ImportError）をまねて壊し、
  * 起動時の確認（__init__._check_numpy）がエラー画面を出さずに検出すること
  * 以後 gdal_array の読み込みが二度と試されないこと
  * 分類・小班集計を作業スレッドで動かしても、作業スレッドからの
    読み込みもエラー表示も起きず、最後まで動くこと
を確かめる。

QGIS の外で `python3 tests/test_broken_gdal_array.py` として実行できる。
numpy と GDAL の Python バインディングが必要。別プロセスで実行すること
（gdal_array を壊すため、ほかのテストと同じプロセスでは動かさない）。
"""

import importlib.abc
import importlib.util
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BROKEN = ("osgeo.gdal_array", "osgeo._gdal_array", "_gdal_array")

attempts = []      # gdal_array の読み込みを試したスレッド名
shown = []         # QGIS の excepthook に届いたエラー（スレッド名, 内容）


class BrokenGdalArray(importlib.abc.MetaPathFinder):
    """numpy が合わない gdal_array と同じ壊れ方をする。"""

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in BROKEN:
            return None
        attempts.append(threading.current_thread().name)
        exc = ImportError("numpy.core.multiarray failed to import")
        sys.excepthook(ImportError, exc, None)  # C 拡張の PyErr_Print 相当
        raise exc


def qgis_excepthook(exc_type, exc, tb):
    """QGIS のエラー表示の代わり。作業スレッドから呼ばれたら本物は落ちる。"""
    shown.append((threading.current_thread().name, "%s" % exc))


sys.meta_path.insert(0, BrokenGdalArray())
sys.excepthook = qgis_excepthook

import numpy as np  # noqa: E402
from osgeo import gdal, ogr, osr  # noqa: E402

sys.path.insert(0, ROOT)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def load_plugin_init():
    """プラグインの __init__.py を（qgis 無しで）読み込む。"""
    spec = importlib.util.spec_from_file_location(
        "fsc_plugin_init", os.path.join(ROOT, "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def in_worker(fn):
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001  呼び出し元で調べる
            box["error"] = exc

    t = threading.Thread(target=run, name="worker")
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def write_tile(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rng = np.random.default_rng(0)
    means = [[350, 600, 400, 2500], [400, 750, 450, 6000],
             [600, 500, 400, 250], [1200, 1300, 1500, 2000]]
    ds = gdal.GetDriverByName("GTiff").Create(path, 64, 64, 4,
                                              gdal.GDT_Float32)
    ds.SetGeoTransform((0, 10.0, 0, 640, 0, -10.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6680)
    ds.SetProjection(srs.ExportToWkt())
    for b, name in enumerate(["Blue", "Green", "Red", "NIR"]):
        data = np.zeros((64, 64), dtype=np.float32)
        for r in range(64):
            data[r] = rng.normal(means[(r // 16) % 4][b], 40, 64)
        band = ds.GetRasterBand(b + 1)
        band.WriteRaster(0, 0, 64, 64, data.tobytes(),
                         buf_type=gdal.GDT_Float32)
        band.SetDescription(name)
    ds = None


def make_polygon(path):
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6680)
    lyr = ds.CreateLayer("p", srs, ogr.wkbPolygon)
    lyr.CreateField(ogr.FieldDefn("小班名", ogr.OFTString))
    f = ogr.Feature(lyr.GetLayerDefn())
    f.SetField("小班名", "1")
    f.SetGeometry(ogr.CreateGeometryFromWkt(
        "POLYGON((0 0,640 0,640 640,0 640,0 0))"))
    lyr.CreateFeature(f)
    ds = None


def main():
    print("起動時の確認が、エラー画面を出さずに壊れた gdal_array を検出すること:")
    problem = load_plugin_init()._check_numpy()
    require(problem and "gdal_array" in problem, "検出できません: %r" % problem)
    require(not shown, "QGIS のエラー表示が出ました: %s" % shown)
    require(sys.modules.get("osgeo.gdal_array", "x") is None,
            "以後の読み込みを止めていません")
    print("   ", problem.splitlines()[0])

    del attempts[:]
    from core import pipeline  # noqa: E402  gdal.UseExceptions() が走る
    from core.zonal import zonal_class_counts  # noqa: E402
    require(not attempts and not shown,
            "モジュールの読み込みで gdal_array を読み直しました")

    tmp = tempfile.mkdtemp(prefix="fsc_brk_")
    try:
        src = os.path.join(tmp, "入力", "s2.tif")
        write_tile(src)

        print("分類を作業スレッドで動かしても、読み込み・エラー表示が起きないこと:")
        o = pipeline.Options(mode="single", inputs=[src],
                             out_dir=os.path.join(tmp, "出力"), basename="r",
                             n_classes=4, max_samples=4000, min_class_size=5,
                             max_iterations=20, write_likelihood=True,
                             existing=pipeline.EXISTING_OVERWRITE)
        outcome = in_worker(lambda: pipeline.Runner(o).run())
        res = outcome.results[0]
        require(os.path.isfile(res.result_path), "分類結果がありません")
        require(not attempts, "作業スレッドで読み込みを試しました: %s" % attempts)
        require(not shown, "作業スレッドでエラー表示が出ました: %s" % shown)
        ds = gdal.Open(res.result_path)
        band = ds.GetRasterBand(1)
        values = np.frombuffer(band.ReadRaster(), dtype=np.uint8)
        require(set(np.unique(values)) <= set(range(1, 5)),
                "分類値が範囲外です: %s" % np.unique(values))
        ds = None

        print("小班集計を作業スレッドで動かしても同様であること:")
        poly = os.path.join(tmp, "poly.gpkg")
        make_polygon(poly)
        result = in_worker(lambda: zonal_class_counts(
            res.result_path, poly, key_fields=("小班名",)))
        require(int(np.asarray(result["counts"]).sum()) == 64 * 64, "集計結果の画素数が違います")
        require(not attempts and not shown, "集計で読み込み・表示が起きました")

        print("（参考）従来の ReadAsArray は、表示なしの ImportError で止まること:")
        ds = gdal.Open(res.result_path)
        try:
            in_worker(lambda: ds.GetRasterBand(1).ReadAsArray())
            raise AssertionError("ReadAsArray が動いてしまいました")
        except ImportError as exc:
            print("   ", exc)
        ds = None
        require(not attempts and not shown, "読み込みを再試行しました")

        print("\nすべて通りました。")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    # sys.excepthook を差し替えているので、失敗はここで表示する
    try:
        main()
    except BaseException:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        sys.exit(1)
