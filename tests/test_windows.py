# -*- coding: utf-8 -*-
"""窓ごとの処理（0.3.4）の確認: 結果が変わらず、メモリが画像の幅によらないこと。

0.3.3 までは「512 行 x 全幅」ずつ処理していたため、メモリの使用量が
画像の幅に比例した（幅 3 万画素のモザイクで numpy だけで約 1.7GB）。
0.3.4 からは 512 行 x 最大約 100 万画素の窓ごとに処理する。

QGIS の外で `python3 tests/test_windows.py` として実行できる。
numpy と GDAL の Python バインディングが必要。
"""

import os
import shutil
import sys
import tempfile
import tracemalloc

import numpy as np
from osgeo import gdal, ogr, osr

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core import gdal_io, pipeline  # noqa: E402
from core import rinkyo_core as rc  # noqa: E402
from core import rinkyo_raster as rr  # noqa: E402
from core.zonal import zonal_class_counts  # noqa: E402

gdal.UseExceptions()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_image(path, w, h, seed=0):
    """4 種類の地物 + NDVI。左端と一部の矩形は NoData（0）。"""
    rng = np.random.default_rng(seed)
    means = np.array([[350, 600, 400, 2500], [400, 750, 450, 6000],
                      [600, 500, 400, 250], [1200, 1300, 1500, 2000]], float)
    ds = gdal.GetDriverByName("GTiff").Create(
        path, w, h, 5, gdal.GDT_Float32, ["TILED=YES"])
    ds.SetGeoTransform((0, 10.0, 0, h * 10.0, 0, -10.0))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6680)
    ds.SetProjection(srs.ExportToWkt())
    for y in range(0, h, 256):
        rows = min(256, h - y)
        lab = (np.add.outer(np.arange(y, y + rows) // 23,
                            np.arange(w) // 31)) % 4
        v = means[lab] + rng.normal(0, 40, (rows, w, 4))
        v[:, :17] = 0
        if y == 0:
            v[:40, 300:420] = 0
        ndvi = (v[..., 3] - v[..., 2]) / np.maximum(v[..., 3] + v[..., 2], 1)
        for b in range(4):
            gdal_io.write_array(ds.GetRasterBand(b + 1),
                                v[..., b].astype(np.float32), 0, y)
        gdal_io.write_array(ds.GetRasterBand(5), ndvi.astype(np.float32), 0, y)
    for b, nm in enumerate(["Blue", "Green", "Red", "NIR", "NDVI"]):
        ds.GetRasterBand(b + 1).SetDescription(nm)
    ds = None


def read(path):
    ds = gdal.Open(path)
    band = ds.GetRasterBand(1)
    return gdal_io.read_array(band).copy()


def make_polygons(path, w, h):
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(6680)
    lyr = ds.CreateLayer("p", srs, ogr.wkbPolygon)
    lyr.CreateField(ogr.FieldDefn("小班名", ogr.OFTString))
    for i, (x0, x1) in enumerate([(0, w * 4), (w * 4, w * 10)]):
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetField("小班名", str(i + 1))
        f.SetGeometry(ogr.CreateGeometryFromWkt(
            "POLYGON((%d 0,%d 0,%d %d,%d %d,%d 0))"
            % (x0, x1, x1, h * 10, x0, h * 10, x0)))
        lyr.CreateFeature(f)
    ds = None


def main():
    tmp = tempfile.mkdtemp(prefix="fsc_win_")
    saved = gdal_io.WINDOW_PIXELS
    try:
        print("窓の分け方が画像をちょうど覆うこと:")
        for w, h in [(10980, 10980), (32940, 2048), (1, 1), (513, 1025),
                     (2049, 512)]:
            wins = list(gdal_io.iter_windows(w, h))
            require(sum(c * r for _x, _y, c, r in wins) == w * h,
                    "覆い方が違います: %d x %d" % (w, h))
            require(len(wins) == gdal_io.count_windows(w, h), "個数が違います")
            require(all(x % 512 == 0 and y % 512 == 0 for x, y, _c, _r in wins),
                    "窓がタイルの境界に揃っていません")
            require(max(c * r for _x, _y, c, r in wins)
                    <= gdal_io.WINDOW_PIXELS, "窓が大きすぎます")

        w, h = 1300, 700
        src = os.path.join(tmp, "入力.tif")
        write_image(src, w, h)

        def classify(out, window_pixels):
            gdal_io.WINDOW_PIXELS = window_pixels
            o = pipeline.Options(mode="single", inputs=[src],
                                 out_dir=os.path.join(tmp, out), basename="r",
                                 n_classes=8, max_samples=20000,
                                 min_class_size=5, write_likelihood=True,
                                 existing=pipeline.EXISTING_OVERWRITE)
            return pipeline.Runner(o).run().results[0]

        print("窓を小さくしても（端の半端な窓を含め）分類結果が同じこと:")
        big = classify("big", 1 << 24)      # 1 窓
        small = classify("small", 1)        # 512 x 512 の窓 6 個
        require(np.array_equal(read(big.result_path),
                               read(small.result_path)), "分類結果が違います")
        require(np.array_equal(read(big.likelihood_path),
                               read(small.likelihood_path), equal_nan=True),
                "対数尤度が違います")
        cls = read(big.result_path)
        require((cls[:, :17] == 0).all() and (cls[:40, 300:420] == 0).all(),
                "NoData が未分類（0）になっていません")
        require((cls[:, 17:] > 0).sum() > 0, "分類されていません")

        print("小班集計も窓の大きさによらず同じこと:")
        poly = os.path.join(tmp, "poly.gpkg")
        make_polygons(poly, w, h)
        gdal_io.WINDOW_PIXELS = 1 << 24
        a = zonal_class_counts(big.result_path, poly, key_fields=("小班名",))
        gdal_io.WINDOW_PIXELS = 1
        b = zonal_class_counts(big.result_path, poly, key_fields=("小班名",))
        require(np.array_equal(a["counts"], b["counts"]), "集計が違います")
        require(int(np.asarray(a["counts"]).sum()) == w * h,
                "集計の画素数が違います")
        gdal_io.WINDOW_PIXELS = saved

        print("足跡ファイル（_run.log）に各段階とメモリが残ること:")
        log = open(pipeline.run_log_path(pipeline.Options(
            out_dir=os.path.join(tmp, "big"), basename="r")),
            encoding="utf-8").read()
        for word in ("分類を開始", "標本抽出を開始", "クラスタリングを開始",
                     "分類中", "分類処理が完了", "使用 "):
            require(word in log, "足跡に「%s」がありません" % word)

        print("幅の広い画像でも、分類中の numpy のメモリが増えないこと:")
        wide = os.path.join(tmp, "wide.tif")
        write_image(wide, 24000, 512, seed=1)
        sig = rc.Signature.from_json(big.signature.to_json())
        tracemalloc.start()
        rr.classify_raster(wide, sig, os.path.join(tmp, "wide_class.tif"),
                           likelihood_path=os.path.join(tmp, "wide_lik.tif"))
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        # 全幅 512 行ずつなら stack だけで 24000*512*5*8 = 470MB（複製で倍）
        print("    最大 %d MB" % (peak // 2 ** 20))
        require(peak < 200 * 2 ** 20, "メモリを使いすぎます: %d MB"
                % (peak // 2 ** 20))

        print("分類中は GDAL 内部の並列処理を止め、終わったら元に戻すこと:")
        seen = set()
        o = pipeline.Options(mode="single", inputs=[src],
                             out_dir=os.path.join(tmp, "serial"), basename="r",
                             n_classes=8, max_samples=20000, min_class_size=5,
                             existing=pipeline.EXISTING_OVERWRITE)
        pipeline.Runner(o, progress=lambda pct, msg: seen.add(
            (gdal.GetConfigOption("VRT_NUM_THREADS"),
             gdal.GetConfigOption("GDAL_NUM_THREADS")))).run()
        require(seen == {("1", "1")}, "並列処理を止めていません: %s" % seen)
        require(gdal.GetConfigOption("VRT_NUM_THREADS") is None,
                "設定を元に戻していません")

        print("\nすべて通りました。")
    finally:
        gdal_io.WINDOW_PIXELS = saved
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
