# -*- coding: utf-8 -*-
"""ラスタの情報の保存と使い回し（core.info_cache）の動作確認。

QGIS の外で `python3 tests/test_info_cache.py` として実行できる。
numpy と GDAL の Python バインディングが必要。
"""

import os
import shutil
import sys
import tempfile

import numpy as np
from osgeo import gdal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from core import batch, info_cache, pipeline  # noqa: E402
from test_batch import base_opts, make_tree, require, write_tile  # noqa: E402


def main():
    tmp = tempfile.mkdtemp(prefix="fsc_info_")
    original = batch.raster_info
    opened = []

    def counted(path):
        opened.append(path)
        return original(path)

    def collect(paths):
        del opened[:]
        return info_cache.InfoCache(store).collect(paths)

    try:
        root = os.path.join(tmp, "入力 フォルダ")
        store = os.path.join(tmp, "保存", "raster_info.json")
        make_tree(root)
        broken = os.path.join(root, "a", "broken.tif")
        with open(broken, "w") as fh:
            fh.write("not a tiff")
        found = batch.find_rasters(root)
        want = [original(p) for p in found]
        batch.raster_info = counted

        print("初回は全部開き、1 枚ずつ開いた結果と同じになること:")
        require(collect(found) == want, "結果が違います")
        require(sorted(opened) == sorted(found), "開いた枚数が違います")

        print("2 回目は、読めないファイルだけ開くこと:")
        require(collect(found) == want, "保存した結果が違います")
        require(opened == [broken], "開き直しています: %s" % opened)

        print("変わったファイルと増えたファイルだけ開くこと:")
        changed = os.path.join(root, "a", "tile_1.tif")
        write_tile(changed, 0, 640, size=32, seed=9, bands=3)
        added = os.path.join(root, "b", "new.tif")
        write_tile(added, 0, 0, seed=8)
        found2 = batch.find_rasters(root)
        infos = collect(found2)
        require(set(opened) == {broken, changed, added},
                "開いたファイルが違います: %s" % opened)
        require(infos == [original(p) for p in found2], "結果が古いままです")

        print("付属ファイル（.aux.xml）が増えたら調べ直すこと:")
        with open(added + ".aux.xml", "w") as fh:
            fh.write("<PAMDataset></PAMDataset>")
        collect(found2)
        require(set(opened) == {broken, added}, "調べ直していません")

        print("消えたファイルに保存した結果を返さないこと:")
        os.remove(added)
        require(added not in info_cache.InfoCache(store).lookup(found2),
                "消えたファイルの結果を返しています")

        print("保存ファイルが壊れていても調べ直せること:")
        for text in ("{", "[]", '{"format": 1}', ""):
            with open(store, "w") as fh:
                fh.write(text)
            require(len(collect(found)) == len(found), "件数が違います")
            require(len(opened) == len(found), "壊れた内容を使っています")

        print("分類で開き直さず、使わない場合と結果が一致すること:")
        for mode in ("each", "mosaic"):
            outs = []
            for name, path in (("plain", ""), ("cached", store)):
                del opened[:]
                out = pipeline.Runner(base_opts(
                    mode=mode, inputs=found, input_root=root, basename="r",
                    out_dir=os.path.join(tmp, mode + name), run_log=False,
                    info_cache=path)).run()
                require(sorted(opened) == sorted([broken] if path else found),
                        "%s: 開いたファイルが違います: %s" % (name, opened))
                outs.append(out)
            a, b = outs
            require(a.skipped == b.skipped, "除外したファイルが違います")
            require(len(a.results) == len(b.results) > 0, "件数が違います")
            for x, y in zip(a.results, b.results):
                for p, q in ((x.result_path, y.result_path),
                             (x.likelihood_path, y.likelihood_path)):
                    p = gdal.Open(p).ReadAsArray()
                    q = gdal.Open(q).ReadAsArray()
                    # 対数尤度は、モザイクの穴（NoData）が NaN になる
                    nan = p.dtype.kind == "f"
                    print("    %s %s: NaN %d 画素" % (
                        mode, p.dtype, np.isnan(p).sum() if nan else 0))
                    require(np.array_equal(p, q, equal_nan=nan),
                            "画素が一致しません")
        print("すべて通りました。")
    finally:
        batch.raster_info = original
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
