"""floodgate 逐次更新のテスト (新規ダウンロード・未終局ファイルの取り直し・
取り切れなかった日付の控え・指し手がまだ無い書きかけ)。

棋譜は手で書いた数手のもの。wdoor には行かない (urlopen を偽物に差し替え、
送ろうとした要求のヘッダまで確かめる)。
"""

from __future__ import annotations

import json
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


def csa_bytes(stem: str, moves=("+7776FU", "-3334FU"), finished=True,
              closed=False) -> bytes:
    """floodgate 形式の短い CSA (手書き)。finished=False は終局行なし。

    closed=True は、サーバーが棋譜を閉じたときに書く '$END_TIME: の行を付ける
    (対局が成立しないまま閉じられた棋譜は、ヘッダとこの行だけになる)。"""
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
    if closed:
        lines.append(f"'$END_TIME:{start}")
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
        self.errors: dict[str, Exception] = {}  # パス -> そこで起こす例外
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
        if path in self.errors:
            raise self.errors[path]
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


class UpdateTestBase(unittest.TestCase):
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


class FloodgateUpdateTests(UpdateTestBase):
    def test_new_games_are_downloaded_once(self) -> None:
        done = stem_of("alpha", "beta", "20261201120000")
        aborted = stem_of("alpha", "gamma", "20261201123000")
        self.server.put(done)
        # 0手不成立: サーバーが閉じた棋譜 (ヘッダと '$END_TIME の行だけ)
        self.server.put(aborted, moves=(), finished=False, closed=True)

        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual((result.downloaded, result.refreshed), (2, 0))
        self.assertEqual((result.ingest.added, result.ingest.empty), (1, 1))
        self.assertEqual((result.deleted, result.kept_empty), (2, 0))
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
        # 控え (取り切れなかった日付) が無いときの動き。控えがあれば、次の回に
        # 範囲の外でも取り直す (PendingDaysTests)
        (self.mirror / floodgate.PENDING_FILE).unlink()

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


def day_path(day: str) -> str:
    """日別の索引のパス ("2026-12-01" -> "/shogi/x/2026/12/01/")。"""
    return f"/shogi/x/{day.replace('-', '/')}/"


def file_path(stem: str) -> str:
    stamp = stem.rsplit("+", 1)[1]
    return f"/shogi/x/{stamp[:4]}/{stamp[4:6]}/{stamp[6:8]}/{stem}.csa"


class PendingDaysTests(UpdateTestBase):
    """取り切れなかった日付の控え (照合範囲の外でも次の回に照合し直す)。"""

    def setUp(self) -> None:
        super().setUp()
        # 偽の「今日」。run_update / run_logged が、照合するいちばん新しい日に
        # 合わせる (本番でも、照合するいちばん新しい日が今日)。
        self.today = date(2026, 12, 31)
        patcher = mock.patch.object(floodgate, "_today", lambda: self.today)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_update(self, *days: str):
        return self.run_logged(*days)[0]

    def run_logged(self, *days: str):
        dates = [date.fromisoformat(d) for d in days]
        self.today = max(dates)
        lines: list[str] = []
        result = floodgate.update_once(self.db, self.mirror, dates=dates,
                                       log_line=lines.append)
        return result, lines

    def pending(self) -> list[str]:
        """控えに残っている日付 (次の回も照合する日付)。"""
        return sorted(str(d) for d in floodgate.load_pending_days(self.mirror))

    def leftovers(self) -> list[str]:
        """一時保存フォルダに残ったファイル (控えは除く)。"""
        return sorted(f.name for f in self.mirror.glob("*")
                      if f.name != floodgate.PENDING_FILE)

    def listed_days(self) -> list[str]:
        """索引を取りに行った日付 (要求した順)。"""
        return [p[len("/shogi/x/"):-1].replace("/", "-")
                for p in self.server.paths() if p.endswith("/")]

    def given_up(self, lines: list[str]) -> list[str]:
        return [ln for ln in lines if "追うのをやめます" in ln]

    def add_newer_game(self) -> str:
        """12/05 の終局済みの対局 (入ると、DBの最新対局が先へ進む)。"""
        newer = stem_of("beta", "gamma", "20261205100000")
        self.server.put(newer)
        return newer

    # -- 範囲から外れた日付を、次の回に照合し直す ---------------------------

    def test_day_whose_list_failed_is_scanned_again(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem)
        self.server.errors[day_path("2026-12-01")] = urllib.error.URLError("x")
        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual((result.index_errors, result.pending_days), (1, 1))
        self.assertIn("次の回も照合する日付 1日分", result.summary())
        self.assertEqual(self.pending(), ["2026-12-01"])
        path = self.mirror / floodgate.PENDING_FILE
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         ["2026-12-01"])

        # 新しい日付の棋譜が入って範囲が先へ進んでも、控えの日付は照合する
        # (控えの日付が先、そのあと指定の日付)
        del self.server.errors[day_path("2026-12-01")]
        newer = self.add_newer_game()
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-05", "2026-12-04")
        self.assertEqual(self.listed_days(),
                         ["2026-12-01", "2026-12-05", "2026-12-04"])
        self.assertEqual(
            len([ln for ln in lines
                 if "2026-12-01" in ln and "取り切れなかった日付も照合" in ln]), 1)
        self.assertEqual(self.events(), sorted([stem, newer]))
        # 全部取れた日付は控えから外れ、控えが空ならファイルごと消える
        self.assertEqual((result.pending_days, result.expired_days), (0, 0))
        self.assertNotIn("次の回も照合", result.summary())
        self.assertEqual(self.pending(), [])
        self.assertFalse(path.exists())
        self.assertEqual(list(self.mirror.glob("*")), [])

        # 控えが空になったあとは、範囲の日付だけ
        self.server.requests.clear()
        self.run_update("2026-12-06", "2026-12-05")
        self.assertEqual(self.listed_days(), ["2026-12-06", "2026-12-05"])

    def test_failed_download_is_retried_after_its_day_leaves_the_range(
            self) -> None:
        got = stem_of("alpha", "beta", "20261201120000")
        lost = stem_of("alpha", "gamma", "20261201130000")
        self.server.put(got)
        self.server.put(lost)
        self.server.errors[file_path(lost)] = urllib.error.URLError("reset")
        result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.failed), (1, 1))
        self.assertEqual(len([ln for ln in lines if "ダウンロード失敗" in ln]), 1)
        self.assertEqual(self.events(), [got])
        self.assertEqual(self.pending(), ["2026-12-01"])

        self.server.errors.clear()
        newer = self.add_newer_game()
        self.server.requests.clear()
        result = self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(sorted(self.server.file_requests()),
                         sorted([f"{lost}.csa", f"{newer}.csa"]))
        self.assertEqual(self.events(), sorted([got, lost, newer]))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_listed_file_missing_on_server_keeps_its_day(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem)
        self.server.errors[file_path(stem)] = urllib.error.HTTPError(
            "https://" + HOST + file_path(stem), 404, "Not Found", None, None)
        result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.failed), (0, 0))
        self.assertEqual(len([ln for ln in lines if "(404)" in ln]), 1)
        self.assertEqual(self.pending(), ["2026-12-01"])

    def test_save_error_does_not_stop_the_run_and_is_retried(self) -> None:
        bad = stem_of("alpha", "beta", "20261201120000")
        good = stem_of("alpha", "gamma", "20261201130000")
        self.server.put(bad)
        self.server.put(good)
        real = floodgate._write_atomic

        def failing(dest, data):
            if dest.name == f"{bad}.csa":
                raise OSError("disk")
            real(dest, data)

        with mock.patch.object(floodgate, "_write_atomic", failing):
            result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.failed), (1, 1))
        self.assertIn("取得・保存の失敗 1件", result.summary())
        self.assertEqual(len([ln for ln in lines if "保存失敗" in ln]), 1)
        self.assertEqual(self.events(), [good])
        self.assertEqual(self.pending(), ["2026-12-01"])

        newer = self.add_newer_game()
        self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(self.events(), sorted([bad, good, newer]))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_days_left_by_an_unexpected_error_are_scanned_again(self) -> None:
        first = stem_of("alpha", "beta", "20261201120000")
        crash = stem_of("alpha", "gamma", "20261201130000")
        other = stem_of("beta", "gamma", "20261202100000")
        for stem in (first, crash, other):
            self.server.put(stem)
        self.server.errors[file_path(crash)] = RuntimeError("想定外")
        with self.assertRaises(RuntimeError):
            self.run_update("2026-12-02", "2026-12-01")
        # 例外で抜けた回は、照合した日付がすべて控えに残る (先に全部取れていた
        # 12/02 も、取り込みまで進んでいないので外さない)
        self.assertEqual(self.pending(), ["2026-12-01", "2026-12-02"])
        self.assertEqual(self.events(), [])

        self.server.errors.clear()
        newer = self.add_newer_game()
        self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(self.events(), sorted([first, crash, other, newer]))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_error_during_ingest_keeps_every_scanned_day(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem)
        with mock.patch.object(floodgate, "ingest_folder",
                               side_effect=RuntimeError("想定外")):
            with self.assertRaises(RuntimeError):
                self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.run_update("2026-12-05")
        self.assertEqual(self.events(), [stem])
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_unfinished_file_is_refetched_however_late_the_next_run_is(
            self) -> None:
        # 書きかけを拾ったあと照合が何日か空いても、終局済みの棋譜を取り直す
        # (日付だけで「もう追わない」と決めると、ここで取りこぼす)
        stem = stem_of("alpha", "beta", "20261201235900")
        self.server.put(stem, finished=False)
        result = self.run_update("2026-12-01")
        self.assertEqual((result.kept_unfinished, result.pending_days), (1, 1))
        self.assertEqual((self.events(), self.pending()), ([], ["2026-12-01"]))

        self.server.put(stem)                   # そのあと終局まで書かれた
        newer = self.add_newer_game()
        self.server.requests.clear()
        result = self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(result.refreshed, 1)
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual(self.events(), sorted([stem, newer]))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    # -- 指し手がまだ無い書きかけ -------------------------------------------

    def test_header_only_file_is_fetched_again_after_the_game_ends(
            self) -> None:
        # 対局が始まった直後に取ると、ヘッダだけで指し手も終局の印も無い。
        # 不成立として片付けてしまうと、終局したあとも二度と取りに行かない
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-12-01")
        self.assertEqual(self.events(), [])

        self.server.put(stem)                   # そのあと終局まで書かれた
        self.server.requests.clear()
        self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(self.events(), [stem])

    def test_header_only_file_is_kept_and_its_day_stays_pending(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False)
        result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.deleted), (1, 0))
        self.assertEqual((result.kept_empty, result.kept_unfinished), (1, 0))
        self.assertIn("指し手なし保持 1", result.summary())
        self.assertEqual(self.ledger(stem)[0], "empty")
        self.assertEqual(self.leftovers(), [f"{stem}.csa"])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 新しい日付の棋譜が入って範囲が先へ進んでも、控えの日付として取り直す
        self.server.put(stem)
        newer = self.add_newer_game()
        self.server.requests.clear()
        result = self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(sorted(self.server.file_requests()),
                         sorted([f"{stem}.csa", f"{newer}.csa"]))
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual((result.refreshed, result.kept_empty), (1, 0))
        self.assertNotIn("指し手なし保持", result.summary())
        self.assertEqual(self.events(), sorted([stem, newer]))
        self.assertEqual(self.ledger(stem)[0], "ok")
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_header_only_file_follows_the_game_through_to_its_end(
            self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        local = self.mirror / f"{stem}.csa"
        self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-12-01")

        # まだ始まっていない: 取り直しても同じなら書き換えない (再取り込みも無い)
        before_stat, before_ledger = local.stat(), self.ledger(stem)
        self.server.requests.clear()
        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual((result.refreshed, result.kept_empty), (0, 1))
        self.assertIsNone(result.ingest)
        self.assertEqual(local.stat().st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(self.ledger(stem), before_ledger)

        # 指し手が書かれたら未終局の棋譜になる
        self.server.put(stem, finished=False)
        result = self.run_update("2026-12-01")
        self.assertEqual(
            (result.refreshed, result.kept_empty, result.kept_unfinished),
            (1, 0, 1))
        self.assertEqual(self.ledger(stem)[0], "unfinished")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 終局したら取り込んで片付ける
        self.server.put(stem, closed=True)
        result = self.run_update("2026-12-01")
        self.assertEqual((result.refreshed, result.ingest.added), (1, 1))
        self.assertEqual(self.events(), [stem])
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_header_only_file_closed_by_the_server_is_cleared_at_once(
            self) -> None:
        # 対局が成立しないまま閉じられた棋譜 (ヘッダと '$END_TIME の行だけ) は、
        # 待たずに不成立として片付ける。日付は控えに残さない
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False, closed=True)
        result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.ingest.empty), (1, 1))
        self.assertEqual((result.deleted, result.kept_empty), (1, 0))
        self.assertEqual(self.ledger(stem)[0], "empty")
        self.assertEqual(
            (self.events(), self.pending(), self.leftovers()), ([], [], []))
        self.assertEqual([ln for ln in lines if "片付けます" in ln], [])

        # 墓標: 照合範囲にあっても二度と取らない
        self.server.requests.clear()
        self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [])

    def test_header_only_file_is_cleared_when_the_server_closes_it(
            self) -> None:
        # 閉じられる前に取ってしまった不成立の対局: 次の回に閉じた印を見て片付ける
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-12-01")
        self.assertEqual(self.leftovers(), [f"{stem}.csa"])

        self.server.put(stem, moves=(), finished=False, closed=True)
        self.server.requests.clear()
        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(
            (result.refreshed, result.deleted, result.kept_empty), (1, 1, 0))
        self.assertEqual(self.ledger(stem)[0], "empty")
        self.assertEqual(
            (self.events(), self.pending(), self.leftovers()), ([], [], []))
        self.server.requests.clear()
        self.run_update("2026-12-01")
        self.assertEqual(self.server.file_requests(), [])

    def test_header_only_files_that_never_start_are_cleared_after_a_late_refetch(
            self) -> None:
        # 閉じた印も付かないまま、ヘッダだけで止まっている (同じ回に始まるはず
        # だった対局がまとめて残った)。永久には追わない
        stems = [stem_of("alpha", white, "20261201120000")
                 for white in ("beta", "gamma", "delta")]
        names = sorted(f"{stem}.csa" for stem in stems)
        for stem in stems:
            self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 翌日: 取り直しても同じだが、対局からまだ24時間たっていないかも
        # しれない。追い続ける
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-02")
        self.assertEqual(sorted(self.server.file_requests()), names)
        self.assertEqual((result.deleted, result.kept_empty), (0, 3))
        self.assertEqual([ln for ln in lines if "片付けます" in ln], [])
        self.assertEqual((self.pending(), self.leftovers()),
                         (["2026-12-01"], names))

        # 翌々日: 対局は確実に終わっている。取り直しても同じなら、始まらない
        # まま止まった棋譜。不成立として片付ける (ファイルを消して墓標を残す)
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-03")
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-12-03"])
        self.assertEqual(sorted(self.server.file_requests()), names)
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual(
            (result.refreshed, result.deleted, result.kept_empty), (0, 3, 0))
        self.assertIsNone(result.ingest)
        cleared = [ln for ln in lines if "片付けます" in ln]
        self.assertEqual(len(cleared), 1)
        for name in names:
            self.assertIn(name, cleared[0])
        self.assertEqual(self.given_up(lines), [])
        self.assertEqual((result.pending_days, self.pending()), (0, []))
        self.assertEqual(self.leftovers(), [])
        for stem in stems:
            self.assertEqual(self.ledger(stem)[0], "empty")

        # それ以降は、その日付が照合範囲にあっても要求を出さない
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-04", "2026-12-01")
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual((result.deleted, result.kept_empty), (0, 0))
        self.assertEqual([ln for ln in lines if "片付けます" in ln], [])
        self.assertEqual(self.events(), [])

    def test_late_first_download_of_a_header_only_file_is_confirmed_once(
            self) -> None:
        # 初めて取った時点で対局から日数がたっていても、1回は取り直して確かめる
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False)
        result = self.run_update("2026-12-05", "2026-12-01")
        self.assertEqual((result.downloaded, result.kept_empty), (1, 1))
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.server.requests.clear()
        result = self.run_update("2026-12-06")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual((result.deleted, result.kept_empty), (1, 0))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))
        self.server.requests.clear()
        self.run_update("2026-12-07")
        self.assertEqual(self.server.file_requests(), [])

    def test_header_only_refetch_failure_is_not_taken_as_never_started(
            self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-12-01")
        # 取り直せなかった回は確かめられていない (通信の失敗でも 404 でも)
        for error in (urllib.error.URLError("down"),
                      urllib.error.HTTPError("https://" + HOST + file_path(stem),
                                             404, "Not Found", None, None)):
            self.server.errors[file_path(stem)] = error
            result, lines = self.run_logged("2026-12-04")
            self.assertEqual((result.deleted, result.kept_empty), (0, 1))
            self.assertEqual([ln for ln in lines if "片付けます" in ln], [])
            self.assertEqual((self.pending(), self.leftovers()),
                             (["2026-12-01"], [f"{stem}.csa"]))
        self.server.errors.clear()
        self.server.put(stem)
        self.run_update("2026-12-05")
        self.assertEqual(self.events(), [stem])
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_header_only_file_out_of_range_is_not_requested(self) -> None:
        # 控えが無くなったあと (7日を過ぎた・控えを消した) は、範囲の外の
        # 棋譜に要求を出さない。ファイルは残り、再走査で決着がつく
        started = stem_of("alpha", "beta", "20261120120000")
        aborted = stem_of("alpha", "gamma", "20261120123000")
        for stem in (started, aborted):
            self.server.put(stem, moves=(), finished=False)
        self.run_update("2026-11-20")
        (self.mirror / floodgate.PENDING_FILE).unlink()

        self.server.put(started)                # 片方は終局まで進んでいた
        self.server.requests.clear()
        result = self.run_update("2026-12-01", "2026-11-30")
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual((result.refreshed, result.kept_empty), (0, 2))
        self.assertIsNone(result.ingest)
        self.assertEqual(self.pending(), [])

        # その日付まで含めて走査し直す: 終局した棋譜は取り込み、変わらない
        # 棋譜は (開始日から2日以上たっているので) 不成立として片付ける
        result, lines = self.run_logged("2026-12-01", "2026-11-20")
        self.assertEqual((result.refreshed, result.kept_empty), (1, 0))
        self.assertEqual(self.events(), [started])
        cleared = [ln for ln in lines if "片付けます" in ln]
        self.assertEqual(len(cleared), 1)
        self.assertIn(f"{aborted}.csa", cleared[0])
        self.assertNotIn(f"{started}.csa", cleared[0])
        self.assertEqual(self.ledger(aborted)[0], "empty")
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_cleared_header_only_file_does_not_hide_another_failure_on_its_day(
            self) -> None:
        never = stem_of("alpha", "beta", "20261201120000")
        lost = stem_of("alpha", "gamma", "20261201130000")
        self.server.put(never, moves=(), finished=False)
        self.server.put(lost)
        self.server.errors[file_path(lost)] = urllib.error.URLError("reset")
        self.run_update("2026-12-01")
        # 始まらなかった棋譜は片付けても、取れていない棋譜があるので日付は残る
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual(len([ln for ln in lines if "片付けます" in ln]), 1)
        self.assertEqual((self.pending(), self.leftovers()),
                         (["2026-12-01"], []))
        self.server.errors.clear()
        self.run_update("2026-12-05")
        self.assertEqual(self.events(), [lost])
        self.assertEqual(self.pending(), [])

    def test_header_only_file_without_a_start_time_in_its_name_is_cleared(
            self) -> None:
        # 語幹から開始日を読めない棋譜は取り直す先が分からない。待たずに片付ける
        self.mirror.mkdir(parents=True, exist_ok=True)
        odd = self.mirror / "wdoor+floodgate-300-10F+alpha+beta.csa"
        odd.write_bytes(csa_bytes(stem_of("alpha", "beta", "20261201120000"),
                                  moves=(), finished=False))
        result = self.run_update("2026-12-01")
        self.assertEqual(
            (result.ingest.empty, result.deleted, result.kept_empty),
            (1, 1, 0))
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    # -- 覚えておく期間 -----------------------------------------------------

    def test_day_that_never_completes_is_given_up_after_a_week(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem)
        self.server.errors[file_path(stem)] = urllib.error.URLError("reset")
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 控えにある間 (照合するいちばん新しい日を含めて7日) は取りに行く
        self.server.requests.clear()
        result = self.run_update("2026-12-07")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual((result.expired_days, result.pending_days), (0, 1))

        # それを過ぎたら追わない (日付をログに出す)
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-08")
        self.assertEqual(self.listed_days(), ["2026-12-08"])
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual((result.expired_days, result.pending_days), (1, 0))
        self.assertIn("照合をやめた日付 1日分", result.summary())
        self.assertEqual(
            len([ln for ln in lines
                 if "2026-12-01" in ln and "照合をやめます" in ln]), 1)
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

        # その日付まで含めて走査し直せば取れる
        self.server.errors.clear()
        result, lines = self.run_logged("2026-12-08", "2026-12-01")
        self.assertEqual(self.events(), [stem])
        self.assertEqual([ln for ln in lines if "照合をやめます" in ln], [])

    def test_pending_day_inside_a_long_range_is_not_reported_as_given_up(
            self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem)
        self.server.errors[file_path(stem)] = urllib.error.URLError("reset")
        self.run_update("2026-12-01")

        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-10", "2026-12-01")
        self.assertEqual(self.listed_days(), ["2026-12-10", "2026-12-01"])
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual((result.expired_days, result.pending_days), (0, 1))
        self.assertEqual([ln for ln in lines if "照合をやめます" in ln], [])

    # -- 止まった棋譜 -------------------------------------------------------

    def test_stalled_unfinished_files_are_dropped_after_a_late_refetch(
            self) -> None:
        # 開始時刻が同じ対局が、まとめて終局しないまま止まっている
        stems = [stem_of("alpha", white, "20261201120000")
                 for white in ("beta", "gamma", "delta")]
        names = sorted(f"{stem}.csa" for stem in stems)
        for stem in stems:
            self.server.put(stem, finished=False)
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 翌日: 取り直しても同じだが、対局からまだ24時間たっていないかも
        # しれない (23:59 開始なら 0:00 の照合は1分後)。追い続ける
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-02")
        self.assertEqual(sorted(self.server.file_requests()), names)
        self.assertEqual(self.given_up(lines), [])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 翌々日: 対局は確実に終わっている。取り直しても同じなら止まった棋譜
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-03")
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-12-03"])
        self.assertEqual(sorted(self.server.file_requests()), names)
        self.assertEqual(self.server.conditional_requests(), [])
        self.assertEqual((result.refreshed, result.kept_unfinished), (0, 3))
        self.assertIsNone(result.ingest)
        given_up = self.given_up(lines)
        self.assertEqual(len(given_up), 1)
        self.assertIn("2026-12-01", given_up[0])
        for name in names:
            self.assertIn(name, given_up[0])
        self.assertEqual((result.pending_days, self.pending()), (0, []))

        # それ以降は要求を出さない。ファイルは残る (未終局保持として数える)
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual(self.listed_days(), ["2026-12-04"])
        self.assertEqual(self.server.file_requests(), [])
        self.assertEqual(result.kept_unfinished, 3)
        self.assertEqual([ln for ln in lines if "やめます" in ln], [])
        self.assertEqual(self.leftovers(), names)

    def test_stalled_file_needs_one_late_refetch_and_no_more(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        self.run_update("2026-12-01")

        # 照合が空いた: 次の回の1回の取り直しで、止まっていると分かる
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(len(self.given_up(lines)), 1)
        self.assertEqual(self.pending(), [])
        self.server.requests.clear()
        self.run_update("2026-12-06")
        self.assertEqual(self.server.file_requests(), [])

    def test_unfinished_file_that_still_changes_is_kept_pending(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        self.run_update("2026-12-01")

        # 遅い時点の取り直しで中身が変わった (まだ未終局): 止まっていない
        self.server.put(stem, moves=("+7776FU", "-3334FU", "+2726FU"),
                        finished=False)
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual((result.refreshed, result.kept_unfinished), (1, 1))
        self.assertEqual(self.given_up(lines), [])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 次の回に変わっていなければ、そこで止まった棋譜と見なす
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(result.refreshed, 0)
        self.assertEqual(len(self.given_up(lines)), 1)
        self.assertEqual(self.pending(), [])

    def test_late_first_download_is_confirmed_by_one_more_fetch(self) -> None:
        # 初めて取った時点で対局から日数がたっていても、1回は取り直して確かめる
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        result = self.run_update("2026-12-05", "2026-12-01")
        self.assertEqual((result.downloaded, result.kept_unfinished), (1, 1))
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.server.requests.clear()
        self.run_update("2026-12-06")
        self.assertEqual(self.server.file_requests(), [f"{stem}.csa"])
        self.assertEqual(self.pending(), [])

    def test_refetch_failure_is_not_taken_as_stalled(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        self.run_update("2026-12-01")
        # 取り直せなかった回は確かめられていない (通信の失敗でも 404 でも)
        for error in (urllib.error.URLError("down"),
                      urllib.error.HTTPError("https://" + HOST + file_path(stem),
                                             404, "Not Found", None, None)):
            self.server.errors[file_path(stem)] = error
            result, lines = self.run_logged("2026-12-04")
            self.assertEqual(self.given_up(lines), [])
            self.assertEqual(self.pending(), ["2026-12-01"])
        self.server.errors.clear()
        self.server.put(stem)
        self.run_update("2026-12-05")
        self.assertEqual(self.events(), [stem])
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_stalled_file_does_not_hide_another_failure_on_its_day(
            self) -> None:
        stalled = stem_of("alpha", "beta", "20261201120000")
        lost = stem_of("alpha", "gamma", "20261201130000")
        self.server.put(stalled, finished=False)
        self.server.put(lost)
        self.server.errors[file_path(lost)] = urllib.error.URLError("reset")
        self.run_update("2026-12-01")
        # 止まった棋譜は見切れても、取れていない棋譜があるので日付は控えに残る
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.assertEqual(self.given_up(lines), [])
        self.server.errors.clear()
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(self.events(), [lost])
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.given_up(lines)), 1)

    def test_stalled_file_does_not_hide_a_changing_file_on_its_day(
            self) -> None:
        stalled = stem_of("alpha", "beta", "20261201120000")
        moving = stem_of("alpha", "gamma", "20261201130000")
        self.server.put(stalled, finished=False)
        self.server.put(moving, finished=False)
        self.run_update("2026-12-01")
        self.server.put(moving, moves=("+7776FU", "-3334FU", "+2726FU"),
                        finished=False)
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual((result.refreshed, self.pending()),
                         (1, ["2026-12-01"]))
        self.assertEqual(self.given_up(lines), [])

    # -- 控えのファイル -----------------------------------------------------

    def test_unreadable_or_missing_pending_file_is_treated_as_empty(
            self) -> None:
        path = self.mirror / floodgate.PENDING_FILE
        self.assertEqual(floodgate.load_pending_days(self.mirror), set())
        self.assertEqual(
            floodgate.load_pending_days(self.root / "no-such-folder"), set())
        self.run_update("2026-12-09")           # 控えが無い: 範囲の日付だけ
        self.assertEqual(self.listed_days(), ["2026-12-09"])
        self.assertFalse(path.exists())

        # 読めない控えは無いものとして進め、その回の結果で書き直す
        for raw in (b"{broken", b'{"2026-12-07": 1}', b'["2026-13-40"]',
                    b"[20261207]", b"\xff\xfe"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertLogs("kifudb.floodgate", level="WARNING"):
                    self.assertEqual(
                        floodgate.load_pending_days(self.mirror), set())
                self.server.requests.clear()
                with self.assertLogs("kifudb.floodgate", level="WARNING"):
                    self.run_update("2026-12-09")
                self.assertEqual(self.listed_days(), ["2026-12-09"])
                self.assertFalse(path.exists())     # 12/09 は取り切れている

    def test_pending_file_that_cannot_be_written_does_not_stop_the_run(
            self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        real = floodgate._write_atomic

        def failing(dest, data):
            if dest.name == floodgate.PENDING_FILE:
                raise OSError("read-only")
            real(dest, data)

        with mock.patch.object(floodgate, "_write_atomic", failing):
            with self.assertLogs("kifudb.floodgate", level="WARNING"):
                result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.kept_unfinished), (1, 1))

    def test_default_days_use_today_and_pending(self) -> None:
        # days 指定 (GUI・CLI): 今日から遡る範囲に、控えの日付を足す
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.put(stem, finished=False)
        self.today = date(2026, 12, 1)
        floodgate.update_once(self.db, self.mirror, days=2)
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-11-30"])
        self.server.put(stem)
        self.today = date(2026, 12, 6)
        self.server.requests.clear()
        result = floodgate.update_once(self.db, self.mirror, days=2)
        self.assertEqual(self.listed_days(),
                         ["2026-12-01", "2026-12-06", "2026-12-05"])
        self.assertEqual((result.refreshed, self.events()), (1, [stem]))


if __name__ == "__main__":
    unittest.main()
