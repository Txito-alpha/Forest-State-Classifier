# Forest State Classifier

QGIS プラグイン（Sentinel-2 の教師なし分類による林況把握）。GitHub: Txito-alpha/Forest-State-Classifier

## 確認
- `bash scripts/check.sh` で構文・metadata・テストをまとめて確認する。Stop hook も同じものを実行する。
- QGIS 同梱の Python が必要なテスト（GDAL / Qt）は、環境変数 QGIS_PYTHON（python.exe）と QGIS_ROOT（QGIS のインストール先。qgis モジュールを使うテスト用）を指定したときだけ動く。無ければ SKIP になる。SKIP は検証していないという意味なので、GDAL を触る変更では QGIS_PYTHON を設定して実行すること。
- `tests/test_core.py` は numpy だけで動く。

## コードから読み取れない注意
- ユーザーのパスには日本語が多い。GDAL のエラーは作業スレッドで 499 バイトに切り詰められ、文字の途中で切れて UnicodeDecodeError になる（0.3.2 で対処済み）。GDAL を使う処理の先頭で `core/gdal_errors.py` のエラー領域拡張を呼ぶこと。
- 意味づけ（クラス名・色・シグネチャ）は分類 TIF 本体に埋め込む。TIF を壊すと利用者の成果物が失われるため、既存ファイルの上書きは「スキップ・上書き・別名保存」の選択に従う。
- リリース時は `metadata.txt` の version を上げ、同じ版を changelog の先頭に書く（check.sh が照合する）。
- QGIS 3.28 以上で動くこと。新しい QGIS にしかない API は使わない。
- UI 文字列は `self.tr()` で包む。
