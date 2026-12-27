# -*- coding: utf-8 -*-
"""
gdal_io - osgeo.gdal_array を使わずにラスタを numpy 配列で読み書きする

GDAL の Band.ReadAsArray / WriteArray は、初めて呼ばれたときに
osgeo.gdal_array（numpy の C API に依存する拡張モジュール）を読み込む。
QGIS の Python に別の版の numpy が入っていて gdal_array が numpy と
合わないと、その読み込みは失敗してエラーを「表示」しようとする。
これが QGIS のタスクの作業スレッドで起きると、作業スレッドから画面を
触ることになり、QGIS ごと落ちる（Windows fatal exception:
code 0xc0000374 / access violation）。

ここでは ReadRaster / WriteRaster（バイト列の読み書き。gdal_array を
使わない）と numpy.frombuffer で同じことを行い、gdal_array が
壊れた環境でも分類が動くようにする。読み書きの結果は ReadAsArray /
WriteArray と同じ。

License: GPL v2
"""

from __future__ import annotations

from typing import Optional

import numpy as np
from osgeo import gdal

_NUMPY_TYPES = {
    gdal.GDT_Byte: np.uint8,
    gdal.GDT_UInt16: np.uint16,
    gdal.GDT_Int16: np.int16,
    gdal.GDT_UInt32: np.uint32,
    gdal.GDT_Int32: np.int32,
    gdal.GDT_Float32: np.float32,
    gdal.GDT_Float64: np.float64,
}
# GDAL の版によって無い型
for _name, _dtype in (("GDT_Int8", np.int8), ("GDT_UInt64", np.uint64),
                      ("GDT_Int64", np.int64)):
    if hasattr(gdal, _name):
        _NUMPY_TYPES[getattr(gdal, _name)] = _dtype


def _buffer_type(band) -> int:
    """band の型のまま読み書きする。numpy に無い型（複素数など）は float64。"""
    dt = band.DataType
    return dt if dt in _NUMPY_TYPES else gdal.GDT_Float64


def read_array(band, xoff: int = 0, yoff: int = 0,
               xsize: Optional[int] = None, ysize: Optional[int] = None,
               buf_xsize: Optional[int] = None,
               buf_ysize: Optional[int] = None,
               resample_alg: int = gdal.GRIORA_NearestNeighbour) -> np.ndarray:
    """band.ReadAsArray() と同じ (buf_ysize, buf_xsize) の配列（読み取り専用）。"""
    xsize = band.XSize - xoff if xsize is None else xsize
    ysize = band.YSize - yoff if ysize is None else ysize
    bxs = xsize if buf_xsize is None else buf_xsize
    bys = ysize if buf_ysize is None else buf_ysize
    bt = _buffer_type(band)
    data = band.ReadRaster(xoff, yoff, xsize, ysize, buf_xsize=bxs,
                           buf_ysize=bys, buf_type=bt,
                           resample_alg=resample_alg)
    return np.frombuffer(data, dtype=_NUMPY_TYPES[bt]).reshape(bys, bxs)


def write_array(band, array: np.ndarray, xoff: int = 0, yoff: int = 0) -> None:
    """band.WriteArray(array, xoff, yoff) と同じ。array は 2 次元。"""
    bt = _buffer_type(band)
    a = np.ascontiguousarray(array, dtype=_NUMPY_TYPES[bt])
    if a.ndim != 2:
        raise ValueError("2 次元の配列を渡してください: %s" % (a.shape,))
    rows, cols = a.shape
    band.WriteRaster(xoff, yoff, cols, rows, a.tobytes(), buf_type=bt)


# ---------------------------------------------------------------------------
# 一度に扱う範囲（窓）
# ---------------------------------------------------------------------------
# 1 つの窓の画素数の上限。5 バンドを float64 で持っても約 40MB。
# 画像の幅に比例してメモリを使う「512 行ずつ全幅」だと、幅 3 万画素の
# モザイクで 1 窓あたり 1.7GB になり、QGIS ごと落ちることがあった。
WINDOW_PIXELS = 1 << 20
# 出力の GeoTIFF のタイル（512 x 512）に揃える。タイルの途中で窓を
# 切らないので、圧縮済みのタイルを書き直すことがない。
TILE = 512


def _window_cols(max_pixels: Optional[int], tile: int) -> int:
    if max_pixels is None:
        max_pixels = WINDOW_PIXELS
    return max(tile, (max_pixels // tile) // tile * tile)


def iter_windows(width: int, height: int,
                 max_pixels: Optional[int] = None, tile: int = TILE):
    """画像を (xoff, yoff, xsize, ysize) の窓に分けて返す。

    高さ tile の帯を、幅 tile の倍数で max_pixels 以下になるように
    横に切る。メモリの使用量は画像の大きさに関係なく一定になる。
    """
    cols = _window_cols(max_pixels, tile)
    for y in range(0, height, tile):
        rows = min(tile, height - y)
        for x in range(0, width, cols):
            yield x, y, min(cols, width - x), rows


def count_windows(width: int, height: int,
                  max_pixels: Optional[int] = None, tile: int = TILE) -> int:
    cols = _window_cols(max_pixels, tile)
    return (-(-height // tile)) * (-(-width // cols)) if width and height else 0


# ---------------------------------------------------------------------------
# GDAL 内部の並列処理
# ---------------------------------------------------------------------------
# GDAL 3.10 以降、VRT は複数の元ファイルにまたがる読み込みを既定で全コアの
# スレッドに分けて行う（VRT_NUM_THREADS、既定 ALL_CPUS）。数千枚の COG を
# まとめた VRT を全体にわたって間引き読みすると（標本抽出）、22 コアの PC
# で QGIS ごと落ちた（ntdll.dll のヒープ破損 0xc0000374）。このプラグインの
# 処理中だけ、呼び出したスレッドの設定で 1 スレッドにする。
_SERIAL_OPTIONS = (("VRT_NUM_THREADS", "1"), ("GDAL_NUM_THREADS", "1"))


class serial_gdal:
    """with の間、このスレッドの GDAL 内部の並列処理を止める。

    スレッドごとの設定（SetThreadLocalConfigOption）なので、QGIS の
    地図の描画などほかのスレッドには影響しない。抜けるときに元に戻すので、
    同じスレッドで後から動くほかのタスクにも影響しない。
    """

    def __enter__(self):
        self._saved = []
        for key, value in _SERIAL_OPTIONS:
            self._saved.append((key, gdal.GetThreadLocalConfigOption(key, None)))
            gdal.SetThreadLocalConfigOption(key, value)
        return self

    def __exit__(self, exc_type, exc, tb):
        for key, value in self._saved:
            gdal.SetThreadLocalConfigOption(key, value)
        return False
