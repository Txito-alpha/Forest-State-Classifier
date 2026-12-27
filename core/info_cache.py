# -*- coding: utf-8 -*-
"""
info_cache - ラスタを開いて調べた結果（batch.RasterInfo）を保存して使い回す

数千枚のラスタを 1 枚ずつ開くと、HDD では数分かかる。バンド数や座標参照系は
ファイルが変わらなければ同じなので、サイズと更新日時が前回と同じファイルは
開き直さない。サイズと更新日時はフォルダの一覧からまとめて取るので、
数千枚でも 1 秒かからない。

保存ファイルは消えても壊れてもよい（調べ直すだけ）。読めなかったファイルの
結果は保存せず、毎回開いて確かめる。

License: GPL v2
"""

from __future__ import annotations

import json
import os
from typing import Callable, Dict, List, Optional, Sequence

from osgeo import gdal

from . import batch

_FORMAT = 1
# 保存する件数の上限。超えた分は古いものから捨てる
MAX_ENTRIES = 50000
# GDAL が一緒に読む付属ファイル。変わったら調べ直す
_SIDECARS = (".aux", ".tfw", ".tifw", ".tiffw", ".j2w", ".wld", ".prj")


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def file_stamps(paths: Sequence[str]) -> Dict[str, list]:
    """各ファイル（と付属ファイル）のサイズと更新日時。無いファイルは含めない。"""
    folders: Dict[str, Dict[str, list]] = {}
    out: Dict[str, list] = {}
    for path in paths:
        folder, name = os.path.split(_key(path))
        if folder not in folders:
            entries: Dict[str, list] = {}
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        try:
                            if e.is_file():
                                st = e.stat()
                                entries[os.path.normcase(e.name)] = [
                                    st.st_size, st.st_mtime_ns]
                        except OSError:
                            continue
            except OSError:
                pass
            folders[folder] = entries
        entries = folders[folder]
        if name not in entries:
            continue
        stamp = list(entries[name])
        stem = os.path.splitext(name)[0]
        for extra in [name + ".aux.xml"] + [stem + s for s in _SIDECARS]:
            if extra != name and extra in entries:
                stamp += [extra] + entries[extra]
        out[path] = stamp
    return out


class InfoCache:
    """RasterInfo の保存ファイル。path が空なら保存も読み込みもしない。"""

    def __init__(self, path: str = ""):
        self.path = path
        self._entries: Dict[str, list] = {}
        self._load()

    @staticmethod
    def _header() -> dict:
        # 読める形式は GDAL の版で変わるので、版が違えば使わない
        return {"format": _FORMAT, "gdal": gdal.VersionInfo("RELEASE_NAME")}

    def _load(self) -> None:
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if any(data.get(k) != v for k, v in self._header().items()):
                return
            wkts = data["wkts"]
            entries = {}
            for key, (stamp, bands, names, wkt, bounds, size) in \
                    data["files"].items():
                entries[key] = [stamp, int(bands), [str(n) for n in names],
                                str(wkts[wkt]),
                                tuple(float(v) for v in bounds),
                                tuple(int(v) for v in size)]
            self._entries = entries
        except (OSError, ValueError, KeyError, TypeError, IndexError,
                AttributeError):
            self._entries = {}

    def _save(self) -> None:
        if not self.path:
            return
        wkts: Dict[str, int] = {}
        files = {}
        for key, (stamp, bands, names, wkt, bounds, size) in \
                list(self._entries.items())[-MAX_ENTRIES:]:
            files[key] = [stamp, bands, names,
                          wkts.setdefault(wkt, len(wkts)), bounds, size]
        data = dict(self._header(), wkts=list(wkts), files=files)
        # 途中で止まっても前の内容が残るよう、書き終えてから置き換える
        part = "%s.%d.part" % (self.path, os.getpid())
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(part, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(part, self.path)
        except (OSError, ValueError):
            try:
                os.remove(part)
            except OSError:
                pass

    def lookup(self, paths: Sequence[str],
               stamps: Optional[Dict[str, list]] = None
               ) -> Dict[str, "batch.RasterInfo"]:
        """前回から変わっていないファイルの結果だけを返す（開かない）。"""
        if not self._entries:
            return {}
        stamps = file_stamps(paths) if stamps is None else stamps
        out = {}
        for path in paths:
            entry = self._entries.get(_key(path))
            if entry is None or path not in stamps \
                    or entry[0] != stamps[path]:
                continue
            _stamp, bands, names, wkt, bounds, size = entry
            out[path] = batch.RasterInfo(
                path=path, band_count=bands, band_names=list(names),
                wkt=wkt, bounds=bounds, size=size)
        return out

    def collect(self, paths: Sequence[str],
                tick: Optional[Callable[[], None]] = None
                ) -> List["batch.RasterInfo"]:
        """paths の情報を同じ順で返す。変わったファイルだけ開き、結果を保存する。"""
        # 開いている間に書き換わったら次回調べ直せるよう、開く前の日時を残す
        stamps = file_stamps(paths)
        known = self.lookup(paths, stamps)
        missing = [p for p in paths if p not in known]
        if missing:
            for info in batch.raster_infos(missing, tick=tick):
                known[info.path] = info
                key = _key(info.path)
                self._entries.pop(key, None)
                if info.ok and info.path in stamps:
                    self._entries[key] = [
                        stamps[info.path], info.band_count, info.band_names,
                        info.wkt, info.bounds, info.size]
            self._save()
        return [known[p] for p in paths]
