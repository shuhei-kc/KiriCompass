"""floodgate 逐次更新のテスト (新規ダウンロードと未終局ファイルの取り直し)。

棋譜は手で書いた数手のもの。wdoor には行かない (urlopen を偽物に差し替え、
送ろうとした要求のヘッダまで確かめる)。
"""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from kifudb import floodgate
from kifudb.db import open_read_only
from kifudb.ingest import ingest_folder

HOST = "wdoor.c.u-tokyo.ac.jp"


def stem_of(black: str, white: str, stamp: str) -> str:
    return f"wdoor+floodgate-300-10F+{black}+{white}+{stamp}"


def csa_bytes(stem: str, moves=("+7776FU", "-3334FU"), finished=True) -> bytes:
    """floodgate 形式の短い CSA (手書き)。finished=False は終局行なし。"""
    _, _, black, white, stamp = stem.split("+")
    start = (f"{stamp[:4]}/{stamp[4:6]}/{stamp[6:8]} "
             f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}")
    lines = ["V2", f"N+{black}", f"N-{white}", f"$EVENT:{stem}",
             f"$START_TIME:{start}", "PI", "+"]
    for move in moves:
        lines += [move, "T1"]
    if finished:
        # 2手指して先手番で投了 = 後手の勝ち
        lines += ["%TORYO", f"'summary:toryo:{black} lose:{white} win"]
    return ("\n".join(lines) + "\n").encode("utf-8")


class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc) -> None:
        return None


class FakeWdoor:
    """urlopen の偽物。日別の索引と棋譜を返し、要求 (URLとヘッダ) を記録する。"""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}      # ファイル名 -> 中身
        self.requests: list = []               # urllib.request.Request

    def put(self, stem: str, **kwargs) -> None:
        self.files[f"{stem}.csa"] = csa_bytes(stem, **kwargs)

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        parts = urllib.parse.urlsplit(request.full_url)
        if (parts.scheme, parts.netloc) != ("https", HOST):
            raise AssertionError(f"想定外のホスト: {request.full_url}")
        path = urllib.parse.unquote(parts.path)
        if not path.startswith("/shogi/x/"):
            raise AssertionError(f"想定外のパス: {request.full_url}")
        day_dir, _, name = path[len("/shogi/x/"):].rpartition("/")
        day = day_dir.replace("/", "")
        if not name:    # 日別の索引
            names = sorted(n for n in self.files
                           if n[:-4].rsplit("+", 1)[1][:8] == day)
            html = "".join(f'<a href="{urllib.parse.quote(n)}">{n}</a>\n'
                           for n in names)
            return FakeResponse(html.encode("utf-8"))
        if name not in self.files or name[:-4].rsplit("+", 1)[1][:8] != day:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found",
                                         None, None)
        return FakeResponse(self.files[name])

    def paths(self) -> list[str]:
        return [urllib.parse.unquote(urllib.parse.urlsplit(r.full_url).path)
                for r in self.requests]

    def file_requests(self) -> list[str]:
        return [p.rsplit("/", 1)[1] for p in self.paths()
                if p.endswith(".csa")]

    def conditional_requests(self) -> list:
        return [r for r in self.requests
                if any(k.lower() == "if-modified-since"
                       for k, _v in r.header_items())]


class FloodgateUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "test.db"
        self.mirror = self.root / "mirror"
        self.server = FakeWdoor()
        for target, attr, value in (
                (floodgate.urllib.request, "urlopen", self.server),
                (floodgate, "DOWNLOAD_SLEEP", 0)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        ingest_folder(self.db, self.root)  # 空のDBを作る

    def run_update(self, *days: str):
        return floodgate.update_once(
            self.db, self.mirror,
            dates=[date.fromisoformat(d) for d in days])

    def events(self) -> list[str]:
        conn = open_read_only(self.db)
        try:
            return sorted(e for (e,) in conn.execute("SELECT event FROM games"))
        finally:
            conn.close()

    def ledger(self, stem: str):
        conn = open_read_only(self.db)
        try:
            return conn.execute(
                "SELECT status, ingested_at, file_mtime_ns FROM source_files "
                "WHERE path = ?", (str(self.mirror / f"{stem}.csa"),)).fetchone()
        finally:
            conn.close()

    def test_new_games_are_downloaded_once(self) -> None:
        done = stem_of("alpha", "beta", "20261201120000")
        aborted = stem_of("alpha", "gamma", "20261201123000")
        self.server.put(done)
        self.server.put(aborted, moves=(), finished=False)   # 0手不成立

        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual((result.downloaded, result.refreshed), (2, 0))
        self.assertEqual((result.ingest.added, result.ingest.empty), (1, 1))
        self.assertEqual(result.deleted, 2)
        self.assertEqual(self.events(), [done])
        self.assertEqual(list(self.mirror.glob("*")), [])
        self.assertEqual([p for p in self.server.paths() if p.endswith("/")],
                         ["/shogi/x/2026/12/01/", "/shogi/x/2026/11/30/"])
        self.assertEqual(sorted(self.server.file_requests()),
                         sorted([f"{done}.csa", f"{aborted}.csa"]))

        # 取り込み済みと墓標 (0手不成立) は二度と取らない
        self.server.requests.clear()
        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual((result.downloaded, result.refreshed), (0, 0))
        self.assertIsNone(result.ingest)
        self.assertEqual(self.server.conditional_requests(), [])

    def test_unfinished_in_range_is_rewritten_only_when_changed(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        local = self.mirror / f"{stem}.csa"
        self.server.put(stem, finished=False)    # 対局中 (終局行なし)

        result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.kept_unfinished), (1, 1))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.ledger(stem)[0], "unfinished")

        # 手元の更新時刻がサーバーの Last-Modified と同じ秒でも違っても関係ない:
        # 条件なしで取り、中身が同じなら書き換えない (更新時刻も台帳も変わらない)
        os.utime(local, ns=(1_700_000_000_000_000_000,) * 2)
        ingest_folder(self.db, self.mirror)      # 台帳を今の更新時刻に合わせる
        before_stat, before_ledger = local.stat(), self.ledger(stem)
        self.server.requests.clear()
        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual((result.downloaded, result.refreshed), (0, 0))
        self.assertIsNone(result.ingest)         # 再取り込みも起きない
        self.assertEqual(result.kept_unfinished, 1)
        self.assertEqual(local.stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(self.ledger(stem), before_ledger)

        # 終局して中身が変わったら書き換え、取り込んで片付ける
        self.server.put(stem)
        self.server.requests.clear()
        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual((result.downloaded, result.refreshed), (0, 1))
        self.assertEqual(result.ingest.added, 1)
        self.assertEqual(self.events(), [stem])
        self.assertEqual(self.ledger(stem)[0], "ok")
        self.assertFalse(local.exists())

    def test_unfinished_out_of_range_is_not_requested(self) -> None:
        stuck = stem_of("alpha", "beta", "20261120120000")
        local = self.mirror / f"{stuck}.csa"
        self.server.put(stuck, finished=False)
        self.run_update("2026-11-20")
        self.assertEqual(self.ledger(stuck)[0], "unfinished")
        before_stat, before_ledger = local.stat(), self.ledger(stuck)

        # サーバー側では終局していても、照合範囲の外なら要求を出さない
        self.server.put(stuck)
        self.server.requests.clear()
        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual(self.server.paths(),
                         ["/shogi/x/2026/12/01/", "/shogi/x/2026/11/30/"])
        self.assertEqual((result.refreshed, result.kept_unfinished), (0, 1))
        self.assertIsNone(result.ingest)
        self.assertEqual(local.stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(self.ledger(stuck), before_ledger)

        # その日付まで含めて走査し直せば取り直される (再走査での回復)
        result = self.run_update("2026-12-01", "2026-11-20")
        self.assertEqual(result.refreshed, 1)
        self.assertEqual(self.events(), [stuck])
        self.assertFalse(local.exists())
        self.assertEqual(self.server.conditional_requests(), [])

    def test_days_argument_limits_and_rescan_recovers(self) -> None:
        # GUI・CLI と同じ days 指定: 5日前に始まって取り残された未終局ファイル
        today = datetime.now(floodgate.JST).date()
        stuck = stem_of("alpha", "beta",
                        f"{today - timedelta(days=5):%Y%m%d}120000")
        self.server.put(stuck, finished=False)
        floodgate.update_once(self.db, self.mirror, days=7)
        self.assertEqual(self.ledger(stuck)[0], "unfinished")

        self.server.put(stuck)
        self.server.requests.clear()
        result = floodgate.update_once(self.db, self.mirror, days=2)
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual(result.refreshed, 0)

        result = floodgate.update_once(self.db, self.mirror, days=7)
        self.assertEqual(result.refreshed, 1)
        self.assertEqual(self.events(), [stuck])

    def test_refresh_failures_keep_the_local_file(self) -> None:
        gone = stem_of("alpha", "beta", "20261201120000")
        down = stem_of("alpha", "gamma", "20261201123000")
        for stem in (gone, down):
            self.server.put(stem, finished=False)
        self.run_update("2026-12-01")
        kept = {stem: (self.mirror / f"{stem}.csa").read_bytes()
                for stem in (gone, down)}

        del self.server.files[f"{gone}.csa"]     # 404
        real = self.server.__call__

        def flaky(request, timeout=None, context=None):
            if urllib.parse.unquote(request.full_url).endswith(f"{down}.csa"):
                self.server.requests.append(request)
                raise urllib.error.URLError("down")
            return real(request, timeout=timeout, context=context)

        with mock.patch.object(floodgate.urllib.request, "urlopen", flaky):
            result = self.run_update("2026-12-01")
        self.assertEqual((result.refreshed, result.kept_unfinished), (0, 2))
        for stem, data in kept.items():
            self.assertEqual((self.mirror / f"{stem}.csa").read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
