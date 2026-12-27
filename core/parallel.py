# -*- coding: utf-8 -*-
"""
parallel - ファイルごとの分類を、複数の子プロセスで同時に進める

QGIS の中でスレッドを増やすと GDAL で落ちた実績があるので、QGIS 同梱の
Python を別プロセスとして起動する。子が落ちても QGIS は巻き込まれず、
そのファイルが「失敗」になるだけで残りは続く。

License: GPL v2
"""

from __future__ import annotations

import collections
import dataclasses
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

from . import rinkyo_core as rc
from . import rinkyo_raster as rr
from .runlog import total_memory

MAX_WORKERS = 8
# 子プロセスの準備（numpy と GDAL の読み込み）を待つ上限（秒）
READY_TIMEOUT = 120.0
_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "worker.py")


def default_workers() -> int:
    """既定の同時処理数。コアの半分まで、メモリ 4GB につき 1 つ、最大 4。"""
    cores = (os.cpu_count() or 2) // 2
    memory = total_memory()
    by_memory = int(memory // (4 << 30)) if memory else 2
    return max(1, min(4, cores, by_memory))


def find_python():
    """子プロセスに使う Python。QGIS では sys.executable が QGIS 本体になる。"""
    name = os.path.basename(sys.executable or "").lower()
    if name.startswith("python"):
        return sys.executable
    for parts in (("python.exe",), ("python3.exe",), ("bin", "python3")):
        path = os.path.join(sys.exec_prefix, *parts)
        if os.path.isfile(path):
            return path
    return None


def _child_env():
    env = dict(os.environ)
    # 並列はプロセスで行うので、子の中の計算は 1 スレッドにする
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
               MKL_NUM_THREADS="1")
    # 既定は物理メモリの 5%。子の数だけ掛け算になるので抑える
    env["GDAL_CACHEMAX"] = "256"
    return env


class _Worker:
    def __init__(self, python, init, events):
        flags = 0
        if os.name == "nt":
            # 黒い窓を出さず、画面の操作を妨げない優先度で動かす
            flags = (subprocess.CREATE_NO_WINDOW
                     | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        self.errors = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [python, "-u", _WORKER], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self.errors, env=_child_env(),
            cwd=tempfile.gettempdir(), creationflags=flags)
        self.ready = False
        self.started = time.monotonic()
        self.item = None      # 処理中の (番号, job, path)
        self.fraction = 0.0
        self.send(init)
        self._reader = threading.Thread(target=self._read, args=(events,),
                                        daemon=True)
        self._reader.start()

    def _read(self, events):
        for line in self.proc.stdout:
            try:
                events.put((self, json.loads(line)))
            except ValueError:
                continue
        events.put((self, None))

    def send(self, msg):
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode("ascii"))
            self.proc.stdin.flush()
        except OSError:
            pass  # 落ちた場合は _read の終端で扱う

    def last_error(self) -> str:
        try:
            self.errors.seek(0)
            text = self.errors.read().decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            text = ""
        return "終了コード %s %s" % (self.proc.wait(), text[-600:])

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.item is None and self.ready:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        else:
            self.proc.kill()
        self.proc.wait()
        self._reader.join(timeout=10)
        self.proc.stdout.close()
        self.errors.close()


def _remove_parts(job):
    """途中で止めた子が残した書きかけを消す。"""
    for kind in ("_class.tif", "_loglik.tif"):
        part = os.path.join(job.out_dir, job.basename + kind + rr.PART_SUFFIX)
        rr._remove_quietly(part)
        rr._remove_quietly(part + ".aux.xml")


def run(runner, stacks, shared, base: float, span: float):
    """stacks [(job, path), ...] を同時に処理し、結果を runner に積む。

    子プロセスを使えなかった分を返す（呼び出し側が 1 件ずつ処理する）。
    """
    from .pipeline import Canceled

    python = find_python()
    if python is None:
        runner.log("Python の実行ファイルが見つからないため、1 件ずつ処理します。")
        return stacks

    total = len(stacks)
    count = max(1, min(runner.o.workers, MAX_WORKERS, total))
    options = dataclasses.asdict(dataclasses.replace(
        runner.o, inputs=[], signature=None, run_log=False, workers=1))
    init = {"sys_path": [p for p in sys.path if p], "options": options,
            "signature": shared.to_json() if shared is not None else None}

    pending = collections.deque(
        (i, job, path) for i, (job, path) in enumerate(stacks))
    events = queue.Queue()
    workers = []
    results = {}
    finished = 0
    start_error = ""

    def spawn():
        try:
            workers.append(_Worker(python, init, events))
            return ""
        except OSError as exc:
            return str(exc)

    def assign(worker):
        if not pending:
            return
        worker.item = pending.popleft()
        worker.fraction = 0.0
        index, job, path = worker.item
        runner._trace("開始 [%d/%d]（プロセス %d）: %s"
                      % (index + 1, total, worker.proc.pid, path))
        worker.send({"job": [job.source, job.out_dir, job.basename],
                     "path": path})

    def report():
        done = finished + sum(w.fraction for w in workers if w.item)
        runner._report(base + span * done / total,
                       "%d 枚を同時に処理中… 完了 %d / %d"
                       % (len(workers), finished, total))

    try:
        for _ in range(count):
            start_error = spawn() or start_error
        runner.log("%d 個のプロセスで同時に処理します。" % len(workers))

        while pending or any(w.item for w in workers):
            if runner.is_canceled():
                raise Canceled()
            if not workers:
                break
            try:
                worker, msg = events.get(timeout=0.2)
            except queue.Empty:
                now = time.monotonic()
                for w in workers:
                    if not w.ready and now - w.started > READY_TIMEOUT:
                        w.proc.kill()
                continue
            if worker not in workers:
                continue

            if msg is None:  # 子が終了した
                reason = worker.last_error()
                item, was_ready = worker.item, worker.ready
                workers.remove(worker)
                worker.close()
                if not was_ready:
                    start_error = reason
                    continue
                if item:
                    _remove_parts(item[1])
                    finished += 1
                    runner._fail(item[1], RuntimeError(
                        "処理プロセスが停止しました（%s）" % reason), 2)
                if pending:
                    start_error = spawn() or start_error
            elif msg["type"] == "ready":
                worker.ready = True
                assign(worker)
            elif msg["type"] == "progress":
                worker.fraction = min(1.0, msg["pct"] / 100.0)
                report()
            elif msg["type"] == "log":
                # どのファイルの話か分かるように名前を添える
                runner.log("%s: %s" % (os.path.basename(
                    worker.item[1].source), msg["msg"]))
            elif msg["type"] in ("done", "error"):
                index, job, path = worker.item
                worker.item = None
                finished += 1
                if msg["type"] == "error":
                    runner._fail(job, RuntimeError(msg["error"]), 2)
                else:
                    sig = shared or rc.Signature.from_json(msg["signature"])
                    res = runner._result(job, path, sig)
                    results[index] = res
                    runner.log("完了: %s → %s"
                               % (job.source, res.result_path))
                report()
                assign(worker)
    finally:
        # 中止やエラーのときは動いている子を止め、書きかけを消す
        for w in workers:
            item = w.item
            w.close()
            if item:
                _remove_parts(item[1])
        runner.outcome.results.extend(results[i] for i in sorted(results))

    if pending:
        runner.log("処理プロセスを起動できないため、残り %d 件は 1 件ずつ"
                   "処理します（%s）" % (len(pending), start_error))
    return [(job, path) for _, job, path in pending]
