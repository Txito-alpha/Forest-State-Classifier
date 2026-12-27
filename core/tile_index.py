# -*- coding: utf-8 -*-
"""
tile_index - 分類結果の図郭 GeoPackage を作る（GDAL のみ、QGIS API 非依存）

1 図郭 = 1 つの <名前>_class.tif。図郭の形は分類ラスタの範囲から作るので、
図郭のシェープファイルは要らない。QGIS で開くと既定スタイル（白の透過 80%、
選択は薄い黄色、図郭名のラベル）が付き、アクションで図郭をクリックすると
Class ファイルを読み込む。Class ファイルは GeoPackage からの相対パスで持つ。

スタイルの中身は tile_index_style.qml（QGIS で保存したもの）にある。

License: GPL v2
"""

from __future__ import annotations

import os
import re
import traceback
from collections import Counter
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()
osr.UseExceptions()

# 置き場所
PLACE_NONE = ""             # 作らない
PLACE_PARENT = "parent"     # Class ファイルのあるフォルダの 1 つ上
PLACE_SAME = "same"         # Class ファイルと同じフォルダ
PLACE_ROOT = "root"         # 出力フォルダに 1 つ
PLACES = (PLACE_NONE, PLACE_PARENT, PLACE_SAME, PLACE_ROOT)

SUFFIX = "_図郭"
NAME_FIELD = "図郭名"
PATH_FIELD = "class_path"
STYLE_TABLE = "layer_styles"
STYLE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "tile_index_style.qml")

# 国土基本図の図郭（例: 11_PD11）。前後に年度などが付いていても取り出す
_TILE = re.compile(r"(?:^|_)(\d{2}_[A-Za-z]{2}\d{2})(?=_|$)")


# ---------------------------------------------------------------------------
# 置き場所と名前
# ---------------------------------------------------------------------------
def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def index_path(class_path: str, out_dir: str, place: str) -> str:
    """class_path の図郭を入れる GeoPackage のパス。

    「1 つ上」でも出力フォルダの外には出さない（出力フォルダ直下の
    Class ファイルは、出力フォルダに置く）。
    """
    if place not in PLACES or place == PLACE_NONE:
        raise ValueError("不明な図郭 GeoPackage の置き場所: %s" % place)
    folder = os.path.dirname(os.path.abspath(class_path))
    if place == PLACE_ROOT:
        folder = os.path.abspath(out_dir)
    elif place == PLACE_PARENT and _key(folder) != _key(out_dir):
        folder = os.path.dirname(folder)
    # ドライブ直下ではフォルダ名が空になる
    name = os.path.basename(folder)
    return os.path.join(folder, (name + SUFFIX if name else "図郭") + ".gpkg")


def plan(class_paths: Sequence[str], out_dir: str,
         place: str) -> Dict[str, List[str]]:
    """GeoPackage ごとに、入れる Class ファイルを振り分ける。"""
    out: Dict[str, List[str]] = {}
    for path in class_paths:
        out.setdefault(index_path(path, out_dir, place), []).append(path)
    return out


def _stem(class_path: str) -> str:
    stem = os.path.splitext(os.path.basename(class_path))[0]
    return stem[:-len("_class")] if stem.lower().endswith("_class") else stem


def tile_names(class_paths: Sequence[str],
               taken: Sequence[str] = ()) -> List[str]:
    """図郭名。ファイル名に図郭番号があればそれ、無ければファイル名。

    年度違いなどで図郭番号が重なるものは、区別できるようファイル名にする。
    """
    stems = [_stem(p) for p in class_paths]
    names = []
    for stem in stems:
        found = _TILE.search(stem)
        names.append(found.group(1) if found else stem)
    count = Counter(names)
    count.update(taken)
    return [s if count[n] > 1 else n for n, s in zip(names, stems)]


# ---------------------------------------------------------------------------
# 範囲と座標参照系
# ---------------------------------------------------------------------------
def _identify(srs) -> Optional[int]:
    """EPSG コード。WKT にコードが無くても、定義が一致すれば返す。"""
    if srs.GetAuthorityName(None) == "EPSG":
        return int(srs.GetAuthorityCode(None))
    try:
        for match, confidence in srs.FindMatches() or []:
            if confidence >= 90 and match.GetAuthorityName(None) == "EPSG":
                return int(match.GetAuthorityCode(None))
    except RuntimeError:
        pass
    return None


def _layer_name(code: Optional[int]) -> str:
    if code is None:
        return "図郭"
    if 6669 <= code <= 6687:    # JGD2011 平面直角座標系
        return "図郭_%d系" % (code - 6668)
    return "図郭_EPSG%d" % code


class _CrsCache:
    """WKT ごとの (レイヤ名, 座標参照系)。照合は遅いので 1 回だけ行う。"""

    def __init__(self):
        self._by_wkt: Dict[str, Tuple[str, object]] = {}
        self._unknown: List[str] = []

    def get(self, wkt: str):
        if wkt not in self._by_wkt:
            self._by_wkt[wkt] = self._resolve(wkt)
        return self._by_wkt[wkt]

    def _resolve(self, wkt: str):
        if not wkt:
            return "図郭_座標系なし", None
        srs = osr.SpatialReference()
        srs.ImportFromWkt(wkt)
        code = _identify(srs)
        if code is not None:
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(code)
            name = _layer_name(code)
        else:
            # コードの分からない座標系どうしを 1 つのレイヤに混ぜない
            self._unknown.append(wkt)
            n = len(self._unknown)
            name = _layer_name(None) + ("_%d" % n if n > 1 else "")
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return name, srs


def _footprint(path: str):
    """ラスタの四隅を結んだポリゴンと、座標参照系の WKT。"""
    ds = gdal.Open(path, gdal.GA_ReadOnly)
    w, h = ds.RasterXSize, ds.RasterYSize
    gt = ds.GetGeoTransform()
    wkt = ds.GetProjection() or ""
    ds = None
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for px, py in ((0, h), (0, 0), (w, 0), (w, h), (0, h)):
        ring.AddPoint_2D(gt[0] + px * gt[1] + py * gt[2],
                         gt[3] + px * gt[4] + py * gt[5])
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    return poly, wkt


# ---------------------------------------------------------------------------
# 書き出し
# ---------------------------------------------------------------------------
def _relative(class_path: str, gpkg: str) -> str:
    return os.path.relpath(os.path.abspath(class_path),
                           os.path.dirname(gpkg)).replace(os.sep, "/")


def _create_layer(ds, name: str, srs):
    layer = ds.CreateLayer(name, srs, ogr.wkbPolygon,
                           options=["GEOMETRY_NAME=geom", "FID=fid"])
    for field in (NAME_FIELD, PATH_FIELD):
        layer.CreateField(ogr.FieldDefn(field, ogr.OFTString))
    return layer


def _create_style_table(ds):
    """QGIS が「データソースのデータベースに保存」で作る表と同じ形。"""
    table = ds.CreateLayer(STYLE_TABLE, None, ogr.wkbNone, options=["FID=id"])
    for name, width in (("f_table_catalog", 256), ("f_table_schema", 256),
                        ("f_table_name", 256), ("f_geometry_column", 256),
                        ("styleName", 30), ("styleQML", 0), ("styleSLD", 0)):
        field = ogr.FieldDefn(name, ogr.OFTString)
        field.SetWidth(width)
        table.CreateField(field)
    field = ogr.FieldDefn("useAsDefault", ogr.OFTInteger)
    field.SetSubType(ogr.OFSTBoolean)
    table.CreateField(field)
    for name, width in (("description", 0), ("owner", 30), ("ui", 30)):
        field = ogr.FieldDefn(name, ogr.OFTString)
        field.SetWidth(width)
        table.CreateField(field)
    field = ogr.FieldDefn("update_time", ogr.OFTDateTime)
    field.SetDefault("CURRENT_TIMESTAMP")
    table.CreateField(field)
    return table


def _add_style(ds, layer_name: str) -> None:
    table = ds.GetLayerByName(STYLE_TABLE) or _create_style_table(ds)
    with open(STYLE_FILE, encoding="utf-8") as fh:
        qml = fh.read()
    feature = ogr.Feature(table.GetLayerDefn())
    for name, value in (("f_table_catalog", ""), ("f_table_schema", ""),
                        ("f_table_name", layer_name),
                        ("f_geometry_column", "geom"), ("styleName", "図郭"),
                        ("styleQML", qml), ("styleSLD", ""),
                        ("useAsDefault", 1),
                        ("description", "図郭（白・透過80%）"), ("owner", "")):
        feature.SetField(name, value)
    table.CreateFeature(feature)


def _fill(ds, gpkg: str, class_paths: Sequence[str],
          crs: _CrsCache, check: Callable[[], None],
          refresh: bool = False) -> int:
    """ds に無い図郭を足し、足した件数を返す。

    refresh=True なら、既に載っている図郭の形も今の範囲に直す。
    """
    groups: Dict[str, Tuple[object, list]] = {}
    for path in class_paths:
        check()
        poly, wkt = _footprint(path)
        name, srs = crs.get(wkt)
        groups.setdefault(name, (srs, []))[1].append((path, poly))

    added = 0
    for layer_name in sorted(groups):
        srs, items = groups[layer_name]
        layer = ds.GetLayerByName(layer_name)
        is_new = layer is None
        if is_new:
            layer = _create_layer(ds, layer_name, srs)
        defn = layer.GetLayerDefn()
        if min(defn.GetFieldIndex(NAME_FIELD),
               defn.GetFieldIndex(PATH_FIELD)) < 0:
            raise RuntimeError("レイヤ「%s」に %s・%s の列がありません"
                               % (layer_name, NAME_FIELD, PATH_FIELD))
        known, names = {}, []
        for feature in layer:
            known[os.path.normcase(feature.GetField(PATH_FIELD) or "")] = (
                feature.GetFID())
            names.append(feature.GetField(NAME_FIELD) or "")
        layer.ResetReading()
        fresh = []
        for path, poly in items:
            fid = known.get(os.path.normcase(_relative(path, gpkg)))
            if fid is None:
                fresh.append((path, poly))
            elif refresh:
                feature = layer.GetFeature(fid)
                feature.SetGeometry(poly)
                layer.SetFeature(feature)
        items = fresh
        labels = tile_names([p for p, _ in items], names)
        for (path, poly), label in sorted(zip(items, labels),
                                          key=lambda x: x[1]):
            feature = ogr.Feature(defn)
            feature.SetField(NAME_FIELD, label)
            feature.SetField(PATH_FIELD, _relative(path, gpkg))
            feature.SetGeometry(poly)
            layer.CreateFeature(feature)
            added += 1
        if is_new:
            _add_style(ds, layer_name)
    return added


def _free_name(gpkg: str) -> str:
    base, n = gpkg[:-len(".gpkg")], 2
    while os.path.exists("%s_%d.gpkg" % (base, n)):
        n += 1
    return "%s_%d.gpkg" % (base, n)


def write(gpkg: str, class_paths: Sequence[str], existing: str = "skip",
          check: Callable[[], None] = lambda: None) -> Tuple[str, int]:
    """図郭 GeoPackage を書き、(書いたパス, 足した件数) を返す。

    existing は同名の GeoPackage があるときの扱い（分類結果と同じ選択肢）。
    - skip: 中身とスタイルを残し、載っていない図郭だけを足す
    - overwrite: 同じく足し、載っている図郭の形も今の範囲に直す。
      一部のファイルだけ流し直したときに、ほかの図郭を消さないため
    - rename: _2 を付けた別のファイルにする
    check は 1 件ごとに呼ばれる。中止するときは例外を投げる。
    """
    crs = _CrsCache()
    if os.path.exists(gpkg):
        if existing != "rename":
            ds = gdal.OpenEx(gpkg, gdal.OF_VECTOR | gdal.OF_UPDATE)
            ds.StartTransaction()
            try:
                added = _fill(ds, gpkg, class_paths, crs, check,
                              refresh=existing == "overwrite")
            except BaseException as exc:
                _release(exc)
                ds.RollbackTransaction()
                ds = None
                raise
            ds.CommitTransaction()
            ds = None
            return gpkg, added
        gpkg = _free_name(gpkg)

    # 完成してから本来の名前にする。途中で止まっても書きかけを残さない
    part = gpkg[:-len(".gpkg")] + ".part.gpkg"
    _remove(part)
    ds = None
    try:
        ds = gdal.GetDriverByName("GPKG").Create(part, 0, 0, 0,
                                                 gdal.GDT_Unknown)
        ds.StartTransaction()
        added = _fill(ds, gpkg, class_paths, crs, check)
        ds.CommitTransaction()
        ds = None
        os.replace(part, gpkg)
    except BaseException as exc:
        _release(exc)
        ds = None
        _remove(part)
        raise
    return gpkg, added


def _release(exc: BaseException) -> None:
    """例外が握っている変数を手放す。残るとファイルが開いたままになる。"""
    traceback.clear_frames(exc.__traceback__)


def _remove(path: str) -> None:
    for name in (path, path + "-journal", path + "-wal", path + "-shm"):
        try:
            os.remove(name)
        except OSError:
            pass
