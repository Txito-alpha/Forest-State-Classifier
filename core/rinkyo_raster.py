# -*- coding: utf-8 -*-
"""
rinkyo_raster - ラスタ入出力（GDAL のみ、QGIS API 非依存）

バンド合成 → 標本抽出 → クラスタリング → 全画素分類 → ラスタ属性テーブル
までを、外部プロセスを一切起動せずにインプロセスで完結させる。

License: GPL v2
"""

from __future__ import annotations

import os
import shutil
from typing import Callable, List, Optional, Sequence

import numpy as np
from osgeo import gdal, osr

from .categories import color_for
from .gdal_io import count_windows, iter_windows, read_array, write_array
from .rinkyo_core import Signature, classify_array, prepare_signature
from .tif_labels import embed_labels

gdal.UseExceptions()

_TILE_OPTS = [
    "TILED=YES",
    "BLOCKXSIZE=512",
    "BLOCKYSIZE=512",
]

# 切り出し・バンド合成・対数尤度など、分類結果以外の出力に使う
_CREATE_OPTS = _TILE_OPTS + [
    "COMPRESS=DEFLATE",
    "PREDICTOR=2",
    "BIGTIFF=IF_SAFER",
    # NUM_THREADS=ALL_CPUS（圧縮・切り出しの並列化）は 0.3.5 で外した。
    # QGIS のタスクの中で 22 コアぶんのスレッドを GDAL に起動させたところ、
    # 切り出し（gdal.Warp）の最中に QGIS が何も表示せずに落ちた。
    # 時間のかかる最尤法の計算は numpy 側で並列に動くので、ここは
    # 0.3.1 までと同じ 1 スレッドにする。
]

Progress = Optional[Callable[[int, str], None]]


def _class_create_opts() -> List[str]:
    """分類結果（クラス番号）の GeoTIFF の作成オプション。

    クラス番号は隣との差に意味がないので PREDICTOR は使わない（付けると
    大きくなる）。ZSTD は DEFLATE + PREDICTOR=2 より書き込みが約 16 倍速く、
    約 1 割小さい（7500 万画素の分類結果 3 枚で計測）。GDAL が ZSTD を
    持たない環境では DEFLATE の最速の設定にする。
    """
    available = gdal.GetDriverByName("GTiff").GetMetadataItem(
        "DMD_CREATIONOPTIONLIST") or ""
    if "<Value>ZSTD</Value>" in available:
        codec = ["COMPRESS=ZSTD", "ZSTD_LEVEL=3"]
    else:
        codec = ["COMPRESS=DEFLATE", "ZLEVEL=1"]
    return _TILE_OPTS + codec + ["BIGTIFF=IF_SAFER"]

# 書きかけの分類結果に付ける拡張子
PART_SUFFIX = ".part"


def _report(progress: Progress, pct: int, msg: str) -> None:
    if progress:
        progress(int(pct), msg)


# ---------------------------------------------------------------------------
# 1. バンド合成（[ラスタ]-[その他]-[結合(gdal_merge)] の置き換え）
# ---------------------------------------------------------------------------
def stack_bands(band_paths: Sequence[str], out_path: str,
                add_ndvi: bool = True, red_index: int = 2, nir_index: int = 3,
                nodata: float = 0.0, progress: Progress = None) -> str:
    """B2/B3/B4/B8 の jp2 を 1 本の GTiff に束ね、必要なら NDVI を足す。

    gdal_merge.py をサブプロセスで呼ぶ QGIS の GDAL アルゴリズムと違い、
    パスに日本語や空白が入っても壊れない。
    """
    if len(band_paths) < 2:
        raise ValueError("バンドは2つ以上指定してください")

    first = gdal.Open(band_paths[0], gdal.GA_ReadOnly)
    w, h = first.RasterXSize, first.RasterYSize
    gt, proj = first.GetGeoTransform(), first.GetProjection()

    n_out = len(band_paths) + (1 if add_ndvi else 0)
    drv = gdal.GetDriverByName("GTiff")
    dst = drv.Create(out_path, w, h, n_out, gdal.GDT_Float32, _CREATE_OPTS)
    dst.SetGeoTransform(gt)
    dst.SetProjection(proj)

    srcs = []
    for i, p in enumerate(band_paths):
        ds = gdal.Open(p, gdal.GA_ReadOnly)
        if ds.RasterXSize != w or ds.RasterYSize != h:
            raise ValueError("バンド %s のサイズが1本目と一致しません（解像度を"
                             "揃えてから合成してください）" % p)
        srcs.append(ds)

    n_win = count_windows(w, h) or 1
    for wi, (x, y, cols, rows) in enumerate(iter_windows(w, h)):
        arrs = []
        for i, ds in enumerate(srcs):
            a = read_array(ds.GetRasterBand(1), x, y, cols, rows).astype(np.float32)
            arrs.append(a)
            write_array(dst.GetRasterBand(i + 1), a, x, y)
        if add_ndvi:
            red = arrs[red_index]
            nir = arrs[nir_index]
            den = nir + red
            ndvi = np.where(den != 0, (nir - red) / np.where(den == 0, 1, den), 0)
            write_array(dst.GetRasterBand(n_out), ndvi.astype(np.float32), x, y)
        _report(progress, (wi + 1) * 100 // n_win, "バンド合成中…")

    names = ["Blue", "Green", "Red", "NIR"][:len(band_paths)]
    while len(names) < len(band_paths):
        names.append("band%d" % (len(names) + 1))
    if add_ndvi:
        names.append("NDVI")
    for i, nm in enumerate(names):
        b = dst.GetRasterBand(i + 1)
        b.SetDescription(nm)
        if i < len(band_paths):
            b.SetNoDataValue(nodata)

    dst.FlushCache()
    dst = None
    return out_path


# ---------------------------------------------------------------------------
# 2. 標本抽出
# ---------------------------------------------------------------------------
def sample_raster(path: str, max_samples: int = 100000,
                  bands: Optional[Sequence[int]] = None,
                  nodata: Optional[float] = 0.0,
                  progress: Progress = None):
    """規則的な間引きで標本画素を取り出す。

    乱数を使わず等間隔で抜くので、同じ画像からは必ず同じ標本になる。
    「実行するたび結果が変わる」問題をここで断つ。
    """
    ds = gdal.Open(path, gdal.GA_ReadOnly)
    w, h = ds.RasterXSize, ds.RasterYSize
    if bands is None:
        bands = list(range(1, ds.RasterCount + 1))

    step = max(1, int(np.sqrt(float(w) * h / max(max_samples, 1))))
    xs = np.arange(0, w, step)
    ys = np.arange(0, h, step)

    cols = []
    for k, b in enumerate(bands):
        band = ds.GetRasterBand(b)
        buf = read_array(
            band, 0, 0, w, h, buf_xsize=len(xs), buf_ysize=len(ys),
            resample_alg=gdal.GRIORA_NearestNeighbour,
        ).astype(np.float64).ravel()
        cols.append(buf)
        _report(progress, (k + 1) * 100 // len(bands), "標本抽出中…")

    x = np.column_stack(cols)
    mask = np.isfinite(x).all(axis=1)
    if nodata is not None:
        mask &= ~(x == nodata).all(axis=1)
    names = [ds.GetRasterBand(b).GetDescription() or "band%d" % b
             for b in bands]
    ds = None
    return x[mask], names


# ---------------------------------------------------------------------------
# 3. 全画素分類（i.maxlik + r.out.gdal の置き換え）
# ---------------------------------------------------------------------------
def classify_raster(src_path: str, sig: Signature, out_path: str,
                    bands: Optional[Sequence[int]] = None,
                    nodata: Optional[float] = 0.0,
                    likelihood_path: Optional[str] = None,
                    progress: Progress = None,
                    is_canceled: Optional[Callable[[], bool]] = None) -> str:
    """シグネチャを使って画像全体を最尤法で分類する。

    likelihood_path を指定すると、採用クラスの対数尤度も出力する。
    値が低い画素は「どのクラスにも似ていない」＝要目視確認の場所になる。

    書き終わるまでは <出力名>.part に書き、完成してから本来の名前にする。
    途中で止まっても、不完全な TIF が「既存の出力」として残らず、
    上書きの場合も元の結果が失われない。
    """
    part = out_path + PART_SUFFIX
    lik_part = likelihood_path + PART_SUFFIX if likelihood_path else None
    parts = [p for p in (part, lik_part) if p]
    try:
        _classify_to(src_path, sig, part, bands, nodata, lik_part,
                     progress, is_canceled)
        # 分類結果の有無で「処理済み」を判断するので、分類結果は最後に置く
        if likelihood_path:
            _publish(lik_part, likelihood_path)
        _publish(part, out_path)
    except BaseException:
        for p in parts:
            _remove_quietly(p)
            _remove_quietly(p + ".aux.xml")
        raise
    return out_path


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _publish(part: str, final: str) -> None:
    """書き終えた part を final に置き換える（.aux.xml も揃える）。"""
    for suffix in (".aux.xml", ""):
        src, dst = part + suffix, final + suffix
        if not os.path.exists(src):
            # 前回の結果の .aux.xml が残ると、古い凡例で表示されてしまう
            if os.path.exists(dst):
                os.remove(dst)
            continue
        try:
            os.replace(src, dst)
        except PermissionError:
            # Windows では、QGIS で開いているファイルは置き換えられない。
            # 中身の書き写しはできるので、そちらで上書きする
            shutil.copyfile(src, dst)
            _remove_quietly(src)


def _classify_to(src_path, sig, out_path, bands, nodata, likelihood_path,
                 progress, is_canceled) -> None:
    """classify_raster の本体。out_path へ直接書く。"""
    src = gdal.Open(src_path, gdal.GA_ReadOnly)
    w, h = src.RasterXSize, src.RasterYSize
    if bands is None:
        bands = list(range(1, src.RasterCount + 1))
    if len(bands) != sig.n_bands:
        raise ValueError("画像のバンド数(%d)とシグネチャのバンド数(%d)が"
                         "一致しません" % (len(bands), sig.n_bands))

    drv = gdal.GetDriverByName("GTiff")
    dst = lik = None
    try:
        dst = drv.Create(out_path, w, h, 1, gdal.GDT_Byte,
                         _class_create_opts())
        dst.SetGeoTransform(src.GetGeoTransform())
        dst.SetProjection(src.GetProjection())
        dst.GetRasterBand(1).SetNoDataValue(0)
        # カラーテーブル (PhotometricInterpretation=Palette) は、GTiff の場合
        # 画素を書き込み始めた後には設定できない (GDAL/libtiff の制約)。
        # そのため RAT/カラーテーブルの適用はここで先に済ませる。
        write_rat(dst, sig)

        if likelihood_path:
            lik = drv.Create(likelihood_path, w, h, 1, gdal.GDT_Float32,
                             _CREATE_OPTS)
            lik.SetGeoTransform(src.GetGeoTransform())
            lik.SetProjection(src.GetProjection())

        prepared = prepare_signature(sig)
        # 画像の幅によらずメモリを一定にするため、512 行 x 最大約 100 万画素の
        # 窓ごとに処理する（幅 3 万画素のモザイクでも 1 窓 40MB 程度）
        n_win = count_windows(w, h) or 1
        srcb = [src.GetRasterBand(b) for b in bands]
        for wi, (x, y, cols, rows) in enumerate(iter_windows(w, h)):
            if is_canceled and is_canceled():
                raise RuntimeError("処理が中止されました")
            n = rows * cols
            stack = np.empty((n, len(bands)), dtype=np.float64)
            for k, band in enumerate(srcb):
                # 代入で float64 に変換される（一時的な複製を作らない）
                stack[:, k] = read_array(band, x, y, cols, rows).ravel()

            valid = np.isfinite(stack).all(axis=1)
            if nodata is not None:
                valid &= ~(stack == nodata).all(axis=1)

            out = np.zeros(n, dtype=np.uint8)
            best = np.full(n, np.nan, dtype=np.float32)
            if valid.all():
                out[:], best[:] = classify_array(stack, sig, prepared)
            elif valid.any():
                c, b_ = classify_array(stack[valid], sig, prepared)
                out[valid] = c
                best[valid] = b_
            del stack
            write_array(dst.GetRasterBand(1), out.reshape(rows, cols), x, y)
            if lik is not None:
                write_array(lik.GetRasterBand(1), best.reshape(rows, cols), x, y)
            _report(progress, (wi + 1) * 100 // n_win,
                    "分類中… %d / %d" % (wi + 1, n_win))

        dst.FlushCache()
        if lik is not None:
            lik.FlushCache()
    finally:
        # 失敗したときも必ず閉じる（開いたままだと書きかけを消せない）
        dst = lik = src = None


# ---------------------------------------------------------------------------
# 4. ラスタ属性テーブル
# ---------------------------------------------------------------------------
def write_rat(dataset, sig: Signature, labels: Optional[List[str]] = None,
              colors: Optional[List[str]] = None) -> None:
    """GDAL のラスタ属性テーブルとカラーテーブルを書き込み、
    クラス名とシグネチャを TIF 本体のメタデータにも埋め込む。

    QGIS 3.30 以降はこの RAT をそのまま読んで凡例に反映してくれるので、
    「シンボロジで50クラスに手作業で色とラベルを入れる」工程が消える。
    """
    labels = labels or sig.labels
    colors = colors or sig.colors

    rat = gdal.RasterAttributeTable()
    rat.CreateColumn("Value", gdal.GFT_Integer, gdal.GFU_MinMax)
    rat.CreateColumn("Count", gdal.GFT_Integer, gdal.GFU_PixelCount)
    rat.CreateColumn("Class", gdal.GFT_String, gdal.GFU_Name)
    for u, nm in ((gdal.GFU_Red, "R"), (gdal.GFU_Green, "G"),
                  (gdal.GFU_Blue, "B"), (gdal.GFU_Alpha, "A")):
        rat.CreateColumn(nm, gdal.GFT_Integer, u)

    ct = gdal.ColorTable()
    ct.SetColorEntry(0, (0, 0, 0, 0))
    rat.SetRowCount(sig.n_classes + 1)
    rat.SetValueAsInt(0, 0, 0)
    rat.SetValueAsInt(0, 1, 0)
    rat.SetValueAsString(0, 2, "未分類")
    for c in range(3, 7):
        rat.SetValueAsInt(0, c, 0)

    for i in range(sig.n_classes):
        label = labels[i] if i < len(labels) else ""
        col = colors[i] if i < len(colors) else ""
        # 色が未設定でもグレー一色にはせず、ラベルまたはクラス番号から決める
        r, g, b = _hex_to_rgb(col or color_for(label, i))
        row = i + 1
        rat.SetValueAsInt(row, 0, i + 1)
        rat.SetValueAsInt(row, 1, int(sig.counts[i]))
        rat.SetValueAsString(row, 2, label or "class %d" % (i + 1))
        rat.SetValueAsInt(row, 3, r)
        rat.SetValueAsInt(row, 4, g)
        rat.SetValueAsInt(row, 5, b)
        rat.SetValueAsInt(row, 6, 255)
        ct.SetColorEntry(i + 1, (r, g, b, 255))

    band = dataset.GetRasterBand(1)
    # GeoTIFF はタグを書き直すたびにファイル末尾へ追記するので、
    # RAT・色が変わっていなければ書き直さない。GDAL 3.13 では中身が同じでも
    # SetDefaultRAT を呼ぶたびに TIF が約 6 KB ずつ大きくなる
    if not _same_rat(band.GetDefaultRAT(), rat):
        band.SetDefaultRAT(rat)
    if not _same_color_table(band.GetRasterColorTable(), ct):
        band.SetRasterColorTable(ct)
    if band.GetRasterColorInterpretation() != gdal.GCI_PaletteIndex:
        band.SetRasterColorInterpretation(gdal.GCI_PaletteIndex)
    # RAT は GeoTIFF では .aux.xml 側に入るので、クラス名とシグネチャは
    # TIF 本体にも埋め込んでおく（TIF 単体で意味づけを持ち運べるように）
    embed_labels(dataset, sig, labels, colors)


def _same_rat(a, b) -> bool:
    """ラスタ属性テーブルの内容が同じか（a が無ければ False）。

    .aux.xml が無い・古い場合は a が None や別の内容になるので、
    その場合は False を返して書き直す（修復の動作を保つ）。
    """
    if a is None:
        return False
    rows, cols = b.GetRowCount(), b.GetColumnCount()
    if a.GetRowCount() != rows or a.GetColumnCount() != cols:
        return False
    for c in range(cols):
        if (a.GetNameOfCol(c) != b.GetNameOfCol(c)
                or a.GetTypeOfCol(c) != b.GetTypeOfCol(c)
                or a.GetUsageOfCol(c) != b.GetUsageOfCol(c)):
            return False
        for r in range(rows):
            if b.GetTypeOfCol(c) == gdal.GFT_String:
                if a.GetValueAsString(r, c) != b.GetValueAsString(r, c):
                    return False
            elif a.GetValueAsInt(r, c) != b.GetValueAsInt(r, c):
                return False
    return True


def _same_color_table(a, b) -> bool:
    """カラーテーブルの内容が同じか（a が無ければ False）。

    GeoTIFF のカラーマップは 256 色ぶん保存されるので、b に無い色は
    (0,0,0,*) として比べる。
    """
    if a is None:
        return False
    for i in range(max(a.GetCount(), b.GetCount())):
        ca = a.GetColorEntry(i)[:3] if i < a.GetCount() else (0, 0, 0)
        cb = b.GetColorEntry(i)[:3] if i < b.GetCount() else (0, 0, 0)
        if ca != cb:
            return False
    return True


def _hex_to_rgb(text: str):
    text = (text or "").lstrip("#")
    if len(text) == 6:
        try:
            return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
        except ValueError:
            pass
    return (200, 200, 200)


# ---------------------------------------------------------------------------
# 5. クリップ（[マスクレイヤで切り抜く] の置き換え）
# ---------------------------------------------------------------------------
def clip_by_extent(src_path: str, out_path: str,
                   extent: "tuple[float, float, float, float]",
                   nodata: float = 0.0) -> str:
    """バウンディングボックスで切り抜く。extent は (xmin, ymin, xmax, ymax)。

    入力ラスタと同じ座標参照系で指定すること（呼び出し側で変換しておく）。
    VRT など巨大な入力を、処理前に軽く軽量化する用途を想定している。
    """
    xmin, ymin, xmax, ymax = extent
    if not (xmax > xmin and ymax > ymin):
        raise ValueError("指定された範囲が不正です: %r" % (extent,))
    opts = gdal.WarpOptions(
        format="GTiff",
        outputBounds=(xmin, ymin, xmax, ymax),
        dstNodata=nodata,
        creationOptions=_CREATE_OPTS,
        targetAlignedPixels=False,
    )
    gdal.Warp(out_path, src_path, options=opts)
    return out_path


def clip_by_mask(src_path: str, mask_path: str, out_path: str,
                 nodata: float = 0.0, where: Optional[str] = None) -> str:
    """ポリゴンで切り抜く。gdal.Warp をライブラリとして直接呼ぶ。"""
    opts = gdal.WarpOptions(
        format="GTiff",
        cutlineDSName=mask_path,
        cutlineWhere=where,
        cropToCutline=True,
        dstNodata=nodata,
        creationOptions=_CREATE_OPTS,
        targetAlignedPixels=False,
    )
    gdal.Warp(out_path, src_path, options=opts)
    return out_path


def epsg_of(path: str) -> Optional[int]:
    ds = gdal.Open(path, gdal.GA_ReadOnly)
    wkt = ds.GetProjection()
    ds = None
    if not wkt:
        return None
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    code = srs.GetAuthorityCode(None)
    return int(code) if code else None
