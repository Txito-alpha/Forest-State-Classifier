# -*- coding: utf-8 -*-
"""
gdal_errors - 日本語を含む GDAL のエラーメッセージを正しく受け取る

GDAL の Python バインディング（gdal.UseExceptions()）は、1 回の呼び出しで
起きた複数のエラーを「後のエラー\\nMay be caused by: 前のエラー」と
つなげてから、スレッドごとのエラー領域へ書き戻して例外にする。この
書き戻し（CPLErrorSetState）は、その領域の大きさで文字列を切り詰める。
領域はスレッドごとに既定 500 バイトで、それより長いエラーが一度も
起きていないスレッド（QGIS のタスクやプロセシングの作業スレッド）では
499 バイトで切られる。

切った位置が日本語（UTF-8 で 3 バイト）の途中だと、Python へ渡すときの
デコードに失敗し、本来の GDAL のエラーの代わりに

    UnicodeDecodeError: 'utf-8' codec can't decode byte 0xe5 in
    position 498: unexpected end of data

が出る。パスに日本語のフォルダ名が入っていると起こりやすい。

widen_error_buffer() を GDAL を使うスレッドの最初に呼ぶと、領域が
先に広がるので切り詰めが起きず、本来のエラーメッセージが届く。

License: GPL v2
"""

from __future__ import annotations

from osgeo import gdal

# GDAL がつなげるエラーは 10000 バイト程度で打ち切られるので、それより大きくする
_SIZE = 20000


def widen_error_buffer() -> None:
    """呼び出したスレッドの GDAL エラー領域を広げておく（何度呼んでもよい）。

    長い警告を 1 回だけ黙って出すと、GDAL はその長さに合わせて
    このスレッドの領域を広げ、以後は縮めない。
    """
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        gdal.Error(gdal.CE_Warning, 0, "-" * _SIZE)
    except RuntimeError:
        pass
    finally:
        gdal.PopErrorHandler()
        gdal.ErrorReset()


def describe(exc: BaseException) -> str:
    """例外をユーザー向けの文字列にする。

    widen_error_buffer() を呼べなかった経路で切り詰めが起きた場合も、
    意味の分からない UnicodeDecodeError のままにせず、原因を添える。
    """
    if isinstance(exc, UnicodeDecodeError):
        return ("GDAL がエラーを報告しましたが、メッセージが長すぎて途中で"
                "切れたため読めませんでした（%s）。\n"
                "入力・出力のパスが長い、または日本語を多く含む場合に"
                "起こります。出力先のファイルを QGIS で開いたままに"
                "していないかも確認してください。" % exc)
    if isinstance(exc, RuntimeError):
        return str(exc)
    return "%s: %s" % (type(exc).__name__, exc)
