# -*- coding: utf-8 -*-
"""図郭 GeoPackage（core.tile_index）の動作確認。

`python3 tests/test_tile_index.py` で実行できる。numpy と GDAL が必要。
"""

import os
import shutil
import sys
import tempfile

from osgeo import gdal, ogr, osr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))

from core import pipeline  # noqa: E402
from core import tile_index as ti  # noqa: E402
from test_batch import base_opts, require, run, write_tile  # noqa: E402

gdal.UseExceptions()


def raster(path, x0, y0, epsg):
    """4000 x 3000 m の図郭 1 枚分。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ds = gdal.GetDriverByName("GTiff").Create(path, 4, 3, 1)
    ds.SetGeoTransform((x0, 1000, 0, y0, 0, -1000))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds.SetProjection(srs.ExportToWkt())
    ds = None
    return path


def read(gpkg):
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR)
    out = {}
    for i in range(ds.GetLayerCount()):
        layer = ds.GetLayer(i)
        if layer.GetName() != "layer_styles":
            out[layer.GetName()] = {
                f["class_path"]: (f["図郭名"], f.GetGeometryRef().GetEnvelope())
                for f in layer}
    styles = {f["f_table_name"]: (f["useAsDefault"], f["styleQML"])
              for f in ds.GetLayerByName("layer_styles")}
    return out, styles


def test_place(out):
    a = os.path.join(out, "計画区A", "11_PD", "11_PD11_class.tif")
    top = os.path.join(out, "x_class.tif")
    name = os.path.basename(out) + "_図郭.gpkg"

    def rel(path, place):
        return os.path.relpath(ti.index_path(path, out, place),
                               out).replace(os.sep, "/")
    require(rel(a, "parent") == "計画区A/計画区A_図郭.gpkg", "1つ上が違います")
    require(rel(a, "same") == "計画区A/11_PD/11_PD_図郭.gpkg", "同じが違います")
    require(rel(a, "root") == name, "出力フォルダが違います")
    require(rel(top, "parent") == name, "出力フォルダの外に出ています")


def test_names():
    require(ti.tile_names(["11_PD11_2025_JGD_class.tif", "r_12_HE68_class.tif",
                           "scene_A_class.tif"])
            == ["11_PD11", "12_HE68", "scene_A"], "図郭名が違います")
    require(ti.tile_names(["11_PD11_2024_class.tif", "11_PD11_2025_class.tif"])
            == ["11_PD11_2024", "11_PD11_2025"], "重複を区別していません")
    require(ti.tile_names(["11_PD11_2026_class.tif"], ["11_PD11"])
            == ["11_PD11_2026"], "既存との重複を区別していません")


def test_write(out):
    area = os.path.join(out, "計画区B")
    a = raster(os.path.join(area, "11_PD", "11_PD11_class.tif"),
               -36000, -153000, 6679)
    b = raster(os.path.join(area, "12_HE", "12_HE68_class.tif"),
               32000, 72000, 6680)
    c = raster(os.path.join(area, "11_PD", "11_PD12_class.tif"),
               -32000, -153000, 6679)
    gpkg = ti.index_path(a, out, "parent")
    require(ti.write(gpkg, [a, b]) == (gpkg, 2), "件数が違います")
    layers, styles = read(gpkg)
    require(sorted(layers) == ["図郭_11系", "図郭_12系"], "レイヤが違います")
    require(layers["図郭_11系"] == {"11_PD/11_PD11_class.tif": (
        "11_PD11", (-36000, -32000, -156000, -153000))}, "図郭が違います")
    require(sorted(styles) == sorted(layers)
            and all(d == 1 and "Classファイルを読み込む" in q
                    and 'scaleMax="100000"' in q and 'scaleVisibility="1"' in q
                    for d, q in styles.values()), "スタイルが違います")

    # 既存の内容（利用者が直した図郭名など）を残して、足りない分だけ足す
    ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_UPDATE)
    layer = ds.GetLayerByName("図郭_11系")
    f = layer.GetNextFeature()
    f["図郭名"] = "手直し"
    layer.SetFeature(f)
    f = layer = ds = None
    require(ti.write(gpkg, [a, b, c], "skip")[1] == 1, "追加件数が違います")
    raster(a, -40000, -153000, 6679)
    for existing, xmin in (("skip", -36000), ("overwrite", -40000)):
        require(ti.write(gpkg, [a], existing)[1] == 0, "二重に載りました")
        layers, styles = read(gpkg)
        name, box = layers["図郭_11系"]["11_PD/11_PD11_class.tif"]
        require(name == "手直し" and box[0] == xmin, "既存の扱いが違います")
        require(len(layers["図郭_11系"]) == 2 and len(layers["図郭_12系"]) == 1
                and len(styles) == 2, "ほかの図郭が変わりました")
    other, _ = ti.write(gpkg, [c], "rename")
    require(other.endswith("計画区B_図郭_2.gpkg")
            and len(read(other)[0]["図郭_11系"]) == 1, "別名が違います")

    # 途中で止めても、前の内容が残り、書きかけは残らない
    def stop():
        raise KeyboardInterrupt
    fresh = os.path.join(area, "止める_図郭.gpkg")
    for target in (gpkg, fresh):
        try:
            ti.write(target, [a, b, c], "overwrite", check=stop)
        except KeyboardInterrupt:
            pass
        else:
            raise RuntimeError("中止が伝わっていません")
    require(sum(map(len, read(gpkg)[0].values())) == 3, "中止で内容が変わりました")
    require(not [n for n in os.listdir(area) if "止める" in n],
            "書きかけが残っています")


def test_pipeline(tmp):
    root = os.path.join(tmp, "入力")
    srcs = [os.path.join(root, "計画区C", "12_AA", "12_AA0%d_2025.tif" % i)
            for i in (1, 2)]
    for i, p in enumerate(srcs):
        write_tile(p, 640 * i, 640, seed=i)
    out = os.path.join(tmp, "分類")
    opts = dict(mode="each", input_root=root, out_dir=out, basename="")
    require(not run(base_opts(inputs=srcs[:1], **opts)).tile_indexes,
            "既定で作られています")
    # スキップした既存の結果も載る。全件スキップでも作れる
    opts.update(existing=pipeline.EXISTING_SKIP, tile_index="parent")
    gpkg = os.path.join(out, "計画区C", "計画区C_図郭.gpkg")
    res = run(base_opts(inputs=srcs[:1], **opts))
    require(not res.results and res.tile_indexes == [gpkg], "全件スキップ")
    res = run(base_opts(inputs=srcs, workers=2, **opts))
    require(len(res.results) == 1, "分類の件数が違います")
    layers, _ = read(gpkg)
    require(sorted(layers["図郭_12系"]) == [
        "12_AA/12_AA01_2025_class.tif", "12_AA/12_AA02_2025_class.tif"],
        "図郭が揃っていません: %s" % layers)

    # GeoPackage が書けなくても、分類結果は残る
    os.remove(gpkg)
    with open(gpkg, "w", encoding="utf-8") as fh:
        fh.write("壊れたファイル")
    os.remove(res.results[0].result_path)
    res = run(base_opts(inputs=srcs, **opts))
    require(len(res.results) == 1 and len(res.failures) == 1,
            "失敗の扱いが違います")
    with open(gpkg, encoding="utf-8") as fh:
        require(fh.read() == "壊れたファイル", "元のファイルが変わりました")


def main():
    ogr.UseExceptions()
    tmp = tempfile.mkdtemp(prefix="fsc_index_")
    try:
        out = os.path.join(tmp, "出力 フォルダ")
        test_place(out)
        test_names()
        test_write(out)
        test_pipeline(tmp)
        print("\nすべて通りました。")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
