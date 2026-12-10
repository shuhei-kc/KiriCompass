"""ShogiZone 対応のテスト (出典判定・URL・取り込み・逐次更新)。

棋譜は手で書いた数手のもの。サーバーには行かない (http_get を偽物に差し替える)。
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date
from pathlib import Path
from unittest import mock

from kifudb import shogizone
from kifudb.board import Position
from kifudb.csa import parse_csa
from kifudb.db import open_read_only
from kifudb.ingest import detect_source, ingest_folder
from kifudb.query import (KNOWN_SOURCES, PrecedentReader, game_url,
                          tournament_label)

POOL = "hayazashi-300-2F"


def stem_of(black: str, white: str, stamp: str) -> str:
    return f"shogizone+{POOL}+{black}+{white}+{stamp}"


def csa_text(stem: str, moves=("+7776FU", "-3334FU"), finished=True) -> str:
    """ShogiZone 形式の短い CSA (手書き)。finished=False は終局行なし。"""
    _, _, black, white, stamp = stem.split("+")
    start = (f"{stamp[:4]}/{stamp[4:6]}/{stamp[6:8]} "
             f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}")
    lines = ["'CSA encoding=UTF-8", "V3.0", f"N+{black}", f"N-{white}",
             "'Max_Moves:512", "'Least_Time_Per_Move:0", "'Increment:2",
             f"$EVENT:{stem}", f"$START_TIME:{start}", "PI", "+",
             f"'rating:{black}+0123:{white}+4567"]
    for i, move in enumerate(moves):
        lines += [move, "T1"]
        if i == 0:
            lines.append("'** 30 -3334FU +2726FU")
    if finished:
        # 2手指して先手番で投了 = 後手の勝ち
        lines += ["%TORYO", f"'summary:toryo:{black} lose:{white} win",
                  f"'$END_TIME:{start}"]
    return "\n".join(lines) + "\n"


def record_url(stem: str) -> str:
    stamp = stem.rsplit("+", 1)[1]
    return f"/shogi/x/{stamp[:4]}/{stamp[4:6]}/{stamp[6:8]}/{stem}.csa"


def game(stem: str, status: str = "finished", url: "str | None" = None) -> dict:
    return {"id": int(stem.rsplit("+", 1)[1]), "status": status,
            "record_url": record_url(stem) if url is None else url,
            "pool": POOL}


class FakeServer:
    """http_get の偽物。日別一覧 (ページ送りつき) と棋譜を返し、URL を記録する。"""

    def __init__(self) -> None:
        self.pages: dict = {}       # (date, before) -> payload / Exception / bytes
        self.records: dict = {}     # record_url -> bytes / Exception
        self.requests: list[str] = []

    def add_day(self, day: str, pages: "list[list[dict]]") -> None:
        """pages をページ送りでつなぐ (next_cursor は 1000, 2000, ...)。"""
        for i, games in enumerate(pages):
            last = i == len(pages) - 1
            self.pages[(day, None if i == 0 else str(i * 1000))] = {
                "date": day, "games": games, "has_more": not last,
                "next_cursor": None if last else (i + 1) * 1000,
                "limit": 100, "total": sum(len(p) for p in pages),
                "timezone": "Asia/Tokyo"}

    def __call__(self, url: str, since_mtime=None):
        self.requests.append(url)
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme, parts.netloc) != ("https", "shogizone.com"):
            raise AssertionError(f"想定外のホストへのアクセス: {url}")
        if parts.path == "/api/archive/day":
            query = urllib.parse.parse_qs(parts.query)
            if query.get("limit") != ["100"]:
                raise AssertionError(f"limit が 100 でない: {url}")
            key = (query["date"][0], query.get("before", [None])[0])
            answer = self.pages.get(key, {"games": [], "has_more": False,
                                          "next_cursor": None})
        else:
            answer = self.records.get(parts.path)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return json.dumps(answer).encode("utf-8")
        return answer

    def record_requests(self) -> list[str]:
        return [urllib.parse.urlsplit(u).path for u in self.requests
                if "/api/" not in u]


class SourceTests(unittest.TestCase):
    def test_detect_source(self) -> None:
        for event in (
                "shogizone+hayazashi-300-2F+Abbe_Condenser+BB-TSEC5_2t"
                "+20261209235358",
                stem_of("alpha", "beta", "20261201120000"),
                stem_of("a.b", "c_d-e", "20261018104926")):
            self.assertEqual(detect_source(event), "shogizone", event)
        for event in (
                "shogizone+研究メモ",                          # 接頭辞だけ
                "shogizone+alpha+beta+20261201120000",        # 4個しかない
                f"shogizone+{POOL}+alpha+beta+2026120112",    # 14桁でない
                f"shogizone+{POOL}+alpha+beta+20261201120000_memo",
                f"shogizone_{POOL}+alpha+beta+c+20261201120000",
                "shogizone"):
            self.assertEqual(detect_source(event), "other", event)
        # 既存の判定は変わらない
        self.assertEqual(
            detect_source("wdoor+floodgate-300-10F+a+b+20260701000000"),
            "floodgate")

    def test_url_and_label(self) -> None:
        event = stem_of("alpha", "beta", "20261209235358")
        self.assertEqual(
            game_url("shogizone", event, "2026-12-09 23:53:58"),
            f"https://shogizone.com/shogi/x/2026/12/09/{event}.html")
        self.assertIsNone(game_url("shogizone", event, ""))
        self.assertEqual(tournament_label("shogizone", event), "ShogiZone")
        self.assertIn("shogizone", KNOWN_SOURCES)

    def test_record_name_accepts_only_relative_record_paths(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.assertEqual(shogizone.record_name(record_url(stem)), stem + ".csa")
        self.assertEqual(
            shogizone.record_name(record_url(stem).replace("+", "%2B")),
            stem + ".csa")
        for bad in (
                None, 123,
                f"https://shogizone.com{record_url(stem)}",
                f"//evil.example{record_url(stem)}",
                f"/kifu/2026/12/01/{stem}.csa",
                f"/shogi/x/2026/12/01/../../../{stem}.csa",
                f"/shogi/x/2026/12/01/sub/{stem}.csa",
                f"/shogi/x/2026/12/01/..%2F{stem}.csa",
                f"/shogi/x/2026/12/01/{stem}.html",
                f"/shogi/x/2026/12/01/{stem}.csa?x=1",
                f"/shogi/x/2026/12/01/{stem}.csa\n",
                "/shogi/x/2026/12/01/memo.csa",
                "/shogi/x/2026/12/01/shogizone+memo.csa"):
            self.assertIsNone(shogizone.record_name(bad), bad)


    def test_record_name_rejects_names_over_200_bytes(self) -> None:
        def url_for(black: str) -> str:
            return record_url(stem_of(black, "beta", "20261201120000"))

        base = len((stem_of("", "beta", "20261201120000") + ".csa").encode())
        fits = "a" * (200 - base)
        self.assertEqual(len(shogizone.record_name(url_for(fits)).encode()), 200)
        self.assertIsNone(shogizone.record_name(url_for(fits + "a")))
        # 文字数でなく UTF-8 のバイト数で数える
        wide = "将" * ((200 - base) // 3 + 1)
        self.assertLess(len(stem_of(wide, "beta", "20261201120000")) + 4, 200)
        self.assertIsNone(shogizone.record_name(url_for(wide)))

    def test_catch_up_days(self) -> None:
        # 空いた日数 + 2 (前回の時点で対局中だった対局の開始日まで戻る)
        for gap, expected in ((0, (2, False)), (1, (3, False)),
                              (5, (7, False)), (6, (7, True)),
                              (30, (7, True)), (None, (2, False))):
            self.assertEqual(shogizone.catch_up_days(gap, 7), expected, gap)


class IngestTests(unittest.TestCase):
    def test_parse_and_ingest(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        rec = parse_csa(csa_text(stem), source_name=stem + ".csa")
        self.assertTrue(rec.finished)
        self.assertEqual(len(rec.moves), 2)
        self.assertEqual((rec.event, rec.black_name, rec.white_name),
                         (stem, "alpha", "beta"))
        self.assertEqual(rec.start_time, "2026-12-01 12:00:00")
        self.assertTrue(rec.has_analysis)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "2026" / "12" / "01"
            folder.mkdir(parents=True)
            (folder / f"{stem}.csa").write_text(csa_text(stem),
                                                encoding="utf-8")
            db = root / "test.db"
            stats = ingest_folder(db, root / "2026")
            self.assertEqual((stats.added, stats.errors), (1, 0))
            conn = open_read_only(db)
            try:
                rows = conn.execute(
                    "SELECT event, source FROM games").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [(stem, "shogizone")])
            self.assertNotIn("#", rows[0][0])

            pos = Position()
            pos.set_hirate()
            sfen = pos.sfen_key_string()
            with PrecedentReader(db) as reader:
                hits = reader.precedents_page(sfen, sources={"shogizone"})
                self.assertEqual(len(hits), 1)
                self.assertEqual(
                    hits[0].url,
                    f"https://shogizone.com/shogi/x/2026/12/01/{stem}.html")
                self.assertEqual(
                    reader.precedents_page(sfen, sources={"other"}), [])
                self.assertEqual(
                    reader.precedents_page(sfen, sources={"floodgate"}), [])


    def test_cli_import_folder_takes_only_shogizone_files(self) -> None:
        path = (Path(__file__).resolve().parents[1] / "tools"
                / "update_shogizone.py")
        spec = importlib.util.spec_from_file_location("update_shogizone", path)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        stem = stem_of("alpha", "beta", "20261201120000")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "x7z" / "2026" / "12" / "01"
            folder.mkdir(parents=True)
            (folder / f"{stem}.csa").write_text(csa_text(stem),
                                                encoding="utf-8")
            (folder / "研究メモ.csa").write_text(csa_text(stem),
                                               encoding="utf-8")
            db = root / "test.db"
            stats = cli.import_folder(str(db), str(root / "x7z"))
            self.assertEqual((stats.scanned, stats.added, stats.errors),
                             (1, 1, 0))
            conn = open_read_only(db)
            try:
                rows = conn.execute(
                    "SELECT event, source FROM games").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [(stem, "shogizone")])


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "test.db"
        self.mirror = self.root / "mirror"
        self.server = FakeServer()
        # 偽の「今日」。run_update / run_logged が、照合するいちばん新しい日に
        # 合わせる (本番でも、照合するいちばん新しい日が今日)。
        self.today = date(2026, 12, 31)
        for target, value in (("http_get", self.server),
                              ("DOWNLOAD_SLEEP", 0),
                              ("_today", lambda: self.today)):
            patcher = mock.patch.object(shogizone, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        ingest_folder(self.db, self.root)  # 空のDBを作る

    def add_record(self, stem: str, **kwargs) -> None:
        self.server.records[record_url(stem)] = csa_text(
            stem, **kwargs).encode("utf-8")

    def run_update(self, *days: str):
        dates = [date.fromisoformat(d) for d in days]
        self.today = max(dates)
        return shogizone.update_once(self.db, self.mirror, dates=dates)

    def events(self) -> list[str]:
        conn = open_read_only(self.db)
        try:
            return sorted(e for (e,) in conn.execute(
                "SELECT event FROM games WHERE source='shogizone'"))
        finally:
            conn.close()

    def leftovers(self) -> list[str]:
        """一時保存フォルダに残ったファイル (取り切れなかった日付の控えは除く)。"""
        return sorted(f.name for f in self.mirror.glob("*")
                      if f.name != shogizone.PENDING_FILE)

    def pending(self) -> list[str]:
        """控えに残っている日付 (次の回も照合する日付)。"""
        return sorted(str(d) for d in shogizone.load_pending_days(self.mirror))

    def listed_days(self) -> list[str]:
        """一覧を取りに行った日付 (要求した順)。"""
        return [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)["date"][0]
                for u in self.server.requests if "/api/" in u]

    def test_pages_status_and_record_url_checks(self) -> None:
        first = stem_of("alpha", "beta", "20261201230000")
        second = stem_of("beta", "alpha", "20261201100000")
        playing = stem_of("alpha", "gamma", "20261201235000")
        for stem in (first, second, playing):
            self.add_record(stem)
        self.server.add_day("2026-12-01", [
            [game(first), game(playing, status="active"),
             game(first, url=f"https://evil.example{record_url(first)}"),
             game(first, url="/shogi/x/2026/12/01/memo.csa"),
             game(first, url=f"/shogi/x/2026/12/01/../{first}.csa"),
             {"status": "finished"}, "broken"],
            [game(second)]])

        with self.assertLogs("kifudb.shogizone", level="WARNING") as logs:
            result = self.run_update("2026-12-01")
        self.assertEqual(len(logs.records), 4)   # 捨てた record_url の記録
        self.assertEqual((result.downloaded, result.index_errors), (2, 0))
        self.assertEqual(result.ingest.added, 2)
        self.assertEqual(self.events(), sorted([first, second]))
        # 2ページ目は before=<next_cursor> で取る。棋譜は終局済みの2局だけ。
        lists = [u for u in self.server.requests if "/api/" in u]
        self.assertEqual(len(lists), 2)
        self.assertNotIn("before=", lists[0])
        self.assertIn("before=1000", lists[1])
        self.assertEqual(sorted(self.server.record_requests()),
                         sorted([record_url(first), record_url(second)]))
        # 取り込んだファイルは残さない
        self.assertEqual(list(self.mirror.glob("*.csa")), [])
        self.assertEqual(result.deleted, 2)
        # 対局中の対局があった日付は控えに残る
        self.assertEqual((self.pending(), result.pending_days),
                         (["2026-12-01"], 1))
        self.assertIn("次の回も照合する日付 1日分", result.summary())

        # 対局中だった1局が終局すれば、次の回はその1局だけ取る
        self.server.requests.clear()
        self.server.add_day("2026-12-01", [
            [game(first), game(playing)], [game(second)]])
        result = self.run_update("2026-12-01")
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(self.server.record_requests(), [record_url(playing)])
        self.assertEqual(self.events(), sorted([first, second, playing]))
        self.assertEqual((self.pending(), result.pending_days), ([], 0))
        self.assertNotIn("次の回も照合", result.summary())

    def test_ingested_games_and_tombstones_are_not_fetched_again(self) -> None:
        known = stem_of("alpha", "beta", "20261201120000")
        aborted = stem_of("alpha", "gamma", "20261201130000")
        # known は 7z の展開フォルダから取り込み済み
        folder = self.root / "x7z" / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        (folder / f"{known}.csa").write_text(csa_text(known), encoding="utf-8")
        ingest_folder(self.db, self.root / "x7z")
        self.add_record(known)
        self.add_record(aborted, moves=(), finished=False)   # 0手不成立
        self.server.add_day("2026-12-01", [[game(known), game(aborted)]])

        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.record_requests(), [record_url(aborted)])
        self.assertEqual((result.downloaded, result.ingest.empty), (1, 1))
        self.assertEqual(list(self.mirror.glob("*.csa")), [])

        self.server.requests.clear()
        result = self.run_update("2026-12-01")
        self.assertEqual(self.server.record_requests(), [])   # 墓標
        self.assertEqual(result.downloaded, 0)
        self.assertIsNone(result.ingest)
        self.assertEqual(self.events(), [known])

    def test_list_failures_do_not_stop_other_days(self) -> None:
        good = stem_of("alpha", "beta", "20261203120000")
        self.add_record(good)
        self.server.pages[("2026-12-01", None)] = urllib.error.URLError("down")
        self.server.pages[("2026-12-02", None)] = b"<html>maintenance</html>"
        self.server.pages[("2026-12-04", None)] = {"games": "oops"}
        self.server.pages[("2026-12-05", None)] = TimeoutError("timed out")
        self.server.add_day("2026-12-03", [[game(good)]])

        result = self.run_update("2026-12-01", "2026-12-02", "2026-12-03",
                                 "2026-12-04", "2026-12-05")
        self.assertEqual(result.index_errors, 4)
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(self.events(), [good])

    def test_download_failure_and_non_record_response(self) -> None:
        down = stem_of("alpha", "beta", "20261201120000")
        page = stem_of("alpha", "gamma", "20261201130000")
        good = stem_of("alpha", "delta", "20261201140000")
        self.server.records[record_url(down)] = urllib.error.URLError("down")
        self.server.records[record_url(page)] = b"<html>maintenance</html>"
        self.add_record(good)
        self.server.add_day("2026-12-01",
                            [[game(down), game(page), game(good)]])

        result = self.run_update("2026-12-01")
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(self.events(), [good])
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 棋譜でない応答は保存も墓標もしないので、直れば次の回に取れる
        self.add_record(down)
        self.add_record(page)
        result = self.run_update("2026-12-01")
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(self.events(), sorted([down, page, good]))
        self.assertEqual(self.pending(), [])

    def test_unfinished_file_is_fetched_again_while_listed(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem, finished=False)   # 終局行の無い書きかけ
        self.server.add_day("2026-12-01", [[game(stem)]])

        result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.kept_unfinished), (1, 1))
        self.assertEqual(self.events(), [])
        self.assertTrue((self.mirror / f"{stem}.csa").is_file())

        # 中身が同じなら書き換えない (取り込みも走らない)
        result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.refreshed), (0, 0))
        self.assertIsNone(result.ingest)
        self.assertEqual(result.kept_unfinished, 1)

        # 未終局のまま残った日付は控えに入り、照合範囲の外になっても取り直す
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.server.requests.clear()
        result = self.run_update("2026-12-02")
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-12-02"])
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual((result.refreshed, result.kept_unfinished), (0, 1))
        self.assertEqual(self.pending(), ["2026-12-01"])

        self.add_record(stem)
        result = self.run_update("2026-12-03")
        self.assertEqual((result.downloaded, result.refreshed), (0, 1))
        self.assertEqual(self.events(), [stem])
        self.assertEqual(list(self.mirror.glob("*.csa")), [])
        self.assertEqual(self.pending(), [])

    def test_stalled_unfinished_file_is_dropped_after_a_late_refetch(
            self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem, finished=False)   # いつまでも終局行が付かない
        self.server.add_day("2026-12-01", [[game(stem)]])
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 翌日: 取り直しても同じだが、対局からまだ24時間たっていないかも
        # しれない (23:59 開始なら 0:00 の照合は1分後)。追い続ける
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-02")
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual([ln for ln in lines if "追うのをやめます" in ln], [])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 翌々日: 対局は確実に終わっている。取り直しても同じなら止まった棋譜
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-03")
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-12-03"])
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual((result.refreshed, result.kept_unfinished), (0, 1))
        given_up = [ln for ln in lines if "追うのをやめます" in ln]
        self.assertEqual(len(given_up), 1)
        self.assertIn("2026-12-01", given_up[0])
        self.assertIn(f"{stem}.csa", given_up[0])
        self.assertEqual((result.pending_days, self.pending()), (0, []))

        # それ以降は要求を出さない。ファイルは残る (未終局保持として数える)
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual(self.listed_days(), ["2026-12-04"])
        self.assertEqual(self.server.record_requests(), [])
        self.assertEqual(result.kept_unfinished, 1)
        self.assertEqual([ln for ln in lines if "やめます" in ln], [])
        self.assertEqual(self.leftovers(), [f"{stem}.csa"])

    def test_unfinished_file_is_refetched_however_late_the_next_run_is(
            self) -> None:
        # 書きかけを拾ったあと照合が何日か空いても、終局済みの棋譜を取り直す
        # (日付だけで「もう追わない」と決めると、ここで取りこぼす)
        stem = stem_of("alpha", "beta", "20261201235900")
        self.add_record(stem, finished=False)
        self.server.add_day("2026-12-01", [[game(stem)]])
        self.run_update("2026-12-01")
        self.assertEqual(self.events(), [])

        self.add_record(stem)                   # そのあと終局行まで書かれた
        newer = stem_of("beta", "gamma", "20261205100000")
        self.add_record(newer)
        self.server.add_day("2026-12-05", [[game(newer)]])
        result = self.run_update("2026-12-05", "2026-12-04")
        self.assertEqual(result.refreshed, 1)
        self.assertEqual(self.events(), sorted([stem, newer]))
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_stalled_file_needs_one_late_refetch_and_no_more(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem, finished=False)
        self.server.add_day("2026-12-01", [[game(stem)]])
        self.run_update("2026-12-01")

        # 照合が空いた: 次の回の1回の取り直しで、止まっていると分かる
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual(len([ln for ln in lines if "追うのをやめます" in ln]), 1)
        self.assertEqual(self.pending(), [])
        self.server.requests.clear()
        self.run_update("2026-12-06")
        self.assertEqual(self.server.record_requests(), [])

    def test_unfinished_file_that_still_changes_is_kept_pending(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem, finished=False)
        self.server.add_day("2026-12-01", [[game(stem)]])
        self.run_update("2026-12-01")

        # 遅い時点の取り直しで中身が変わった (まだ未終局): 止まっていない
        self.add_record(stem, moves=("+7776FU", "-3334FU", "+2726FU"),
                        finished=False)
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual((result.refreshed, result.kept_unfinished), (1, 1))
        self.assertEqual([ln for ln in lines if "追うのをやめます" in ln], [])
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 次の回に変わっていなければ、そこで止まった棋譜と見なす
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(result.refreshed, 0)
        self.assertEqual(self.pending(), [])

    def test_late_first_download_is_confirmed_by_one_more_fetch(self) -> None:
        # 初めて取った時点で対局から日数がたっていても、1回は取り直して確かめる
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem, finished=False)
        self.server.add_day("2026-12-01", [[game(stem)]])
        result = self.run_update("2026-12-05", "2026-12-01")
        self.assertEqual((result.downloaded, result.kept_unfinished), (1, 1))
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.server.requests.clear()
        self.run_update("2026-12-06")
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual(self.pending(), [])

    def test_stalled_file_does_not_hide_another_failure_on_its_day(
            self) -> None:
        stalled = stem_of("alpha", "beta", "20261201120000")
        lost = stem_of("alpha", "gamma", "20261201130000")
        self.add_record(stalled, finished=False)
        self.server.records[record_url(lost)] = urllib.error.URLError("reset")
        self.server.add_day("2026-12-01", [[game(stalled), game(lost)]])
        self.run_update("2026-12-01")
        # 止まった棋譜は見切れても、取れていない棋譜があるので日付は控えに残る
        result, lines = self.run_logged("2026-12-04")
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.assertEqual([ln for ln in lines if "追うのをやめます" in ln], [])
        self.add_record(lost)
        result, lines = self.run_logged("2026-12-05")
        self.assertEqual(self.events(), [lost])
        self.assertEqual(self.pending(), [])
        self.assertEqual(len([ln for ln in lines if "追うのをやめます" in ln]), 1)

    def test_day_that_never_completes_is_given_up_after_a_week(self) -> None:
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.add_day("2026-12-01", [[game(stem)]])   # 棋譜は無いまま (404)
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        # 控えにある間 (照合するいちばん新しい日を含めて7日) は取りに行く
        self.server.requests.clear()
        result, _lines = self.run_logged("2026-12-07")
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual((result.expired_days, result.pending_days), (0, 1))

        # それを過ぎたら追わない
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-08")
        self.assertEqual(self.listed_days(), ["2026-12-08"])
        self.assertEqual(self.server.record_requests(), [])
        self.assertEqual(result.expired_days, 1)
        self.assertEqual(
            len([ln for ln in lines
                 if "2026-12-01" in ln and "照合をやめます" in ln]), 1)
        self.assertEqual((self.pending(), self.leftovers()), ([], []))

    def test_pending_day_inside_a_long_range_is_not_reported_as_given_up(
            self) -> None:
        # 7日より長く遡る回 (CLI の --days 30 など) では、控えの日付が照合範囲に
        # 入っている。その日付は照合しているので「照合をやめます」とは言わない
        stem = stem_of("alpha", "beta", "20261201120000")
        self.server.add_day("2026-12-01", [[game(stem)]])   # 棋譜は無いまま (404)
        self.run_update("2026-12-01")
        self.assertEqual(self.pending(), ["2026-12-01"])

        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-10", "2026-12-01")
        self.assertEqual(self.listed_days(), ["2026-12-01", "2026-12-10"])
        self.assertEqual(self.server.record_requests(), [record_url(stem)])
        self.assertEqual(result.expired_days, 0)
        self.assertEqual([ln for ln in lines if "照合をやめます" in ln], [])
        self.assertEqual(self.pending(), ["2026-12-01"])    # まだ取れていない

    def run_logged(self, *days: str):
        lines: list[str] = []
        dates = [date.fromisoformat(d) for d in days]
        self.today = max(dates)
        result = shogizone.update_once(
            self.db, self.mirror, log_line=lines.append, dates=dates)
        return result, lines

    def many_games(self, count: int, day: str = "20261201") -> list[str]:
        stems = [stem_of("alpha", f"p{i:02d}", f"{day}{10 + i:02d}0000")
                 for i in range(count)]
        for stem in stems:
            self.add_record(stem)
        self.server.add_day(f"{day[:4]}-{day[4:6]}-{day[6:]}",
                            [[game(s) for s in stems]])
        return stems

    def http_error(self, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError("https://shogizone.com/x", code,
                                      "error", None, None)

    def test_normal_run_counts_as_checked(self) -> None:
        stems = self.many_games(2)
        result, _lines = self.run_logged("2026-12-01", "2026-11-30")
        self.assertEqual((result.downloaded, result.failed), (2, 0))
        self.assertEqual((result.days_listed, result.aborted), (2, False))
        self.assertTrue(result.checked)
        self.assertNotIn("打ち切り", result.summary())
        self.assertEqual(self.events(), sorted(stems))

    def test_three_download_failures_in_a_row_stop_the_run(self) -> None:
        stems = self.many_games(8)
        # 1局目は取れる。2〜4局目が続けて失敗 (503・429・通信エラー)
        self.server.records[record_url(stems[1])] = self.http_error(503)
        self.server.records[record_url(stems[2])] = self.http_error(429)
        self.server.records[record_url(stems[3])] = urllib.error.URLError("x")
        self.server.add_day("2026-12-02", [[game(stems[0])]])

        result, lines = self.run_logged("2026-12-01", "2026-12-02")
        self.assertTrue(result.aborted)
        self.assertFalse(result.checked)
        self.assertEqual((result.downloaded, result.failed), (1, 3))
        self.assertIn("打ち切り", result.summary())
        self.assertTrue(any("打ち切" in line for line in lines))
        # 打ち切ったあとは、残りの棋譜にも次の日の一覧にも行かない
        self.assertEqual(self.server.record_requests(),
                         [record_url(s) for s in stems[:4]])
        self.assertEqual(
            len([u for u in self.server.requests if "/api/" in u]), 1)
        # それまでに取れた分は取り込んで片付ける
        self.assertEqual(result.ingest.added, 1)
        self.assertEqual(self.events(), [stems[0]])
        self.assertEqual(self.leftovers(), [])
        # 打ち切った日付も、行かなかった日付も、控えに残る
        self.assertEqual(self.pending(), ["2026-12-01", "2026-12-02"])
        self.assertEqual(result.pending_days, 2)

        # 直れば次の回に残りを取る (照合範囲が先へ進んでいても)
        for stem in stems[1:4]:
            self.add_record(stem)
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-03")
        self.assertEqual(self.listed_days(),
                         ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertTrue(any("取り切れなかった日付も照合" in ln
                            and "2026-12-01, 2026-12-02" in ln for ln in lines))
        self.assertEqual((result.downloaded, result.aborted), (7, False))
        self.assertTrue(result.checked)
        self.assertEqual(self.events(), sorted(stems))
        self.assertEqual((self.pending(), result.pending_days), ([], 0))
        self.assertFalse((self.mirror / shogizone.PENDING_FILE).exists())

    def test_failures_that_are_not_consecutive_do_not_stop_the_run(self) -> None:
        stems = self.many_games(7)
        for i in (0, 1, 3, 4, 6):
            self.server.records[record_url(stems[i])] = self.http_error(503)
        self.server.records[record_url(stems[4])] = b"<html>busy</html>"

        result, _lines = self.run_logged("2026-12-01")
        self.assertFalse(result.aborted)
        self.assertTrue(result.checked)
        self.assertEqual((result.downloaded, result.failed), (2, 5))
        self.assertEqual(len(self.server.record_requests()), 7)
        self.assertEqual(self.events(), sorted([stems[2], stems[5]]))

    def test_three_list_failures_in_a_row_stop_the_run(self) -> None:
        good = stem_of("alpha", "beta", "20261204120000")
        self.add_record(good)
        self.server.pages[("2026-12-01", None)] = self.http_error(503)
        self.server.pages[("2026-12-02", None)] = b"<html>maintenance</html>"
        self.server.pages[("2026-12-03", None)] = self.http_error(429)
        self.server.add_day("2026-12-04", [[game(good)]])

        result, lines = self.run_logged("2026-12-01", "2026-12-02",
                                        "2026-12-03", "2026-12-04")
        self.assertTrue(result.aborted)
        self.assertFalse(result.checked)
        self.assertEqual((result.index_errors, result.days_listed), (3, 0))
        self.assertEqual(len(self.server.requests), 3)     # 4日目には行かない
        self.assertTrue(any("打ち切" in line for line in lines))
        self.assertEqual(self.events(), [])

    def test_all_lists_failing_is_not_checked(self) -> None:
        self.server.pages[("2026-12-01", None)] = self.http_error(503)
        self.server.pages[("2026-12-02", None)] = urllib.error.URLError("x")
        result, _lines = self.run_logged("2026-12-01", "2026-12-02")
        self.assertEqual((result.index_errors, result.days_listed), (2, 0))
        self.assertFalse(result.aborted)
        self.assertFalse(result.checked)    # 一覧が1日分も取れていない

        # 1日分でも取れれば確認済み
        self.server.add_day("2026-12-02", [[]])
        result, _lines = self.run_logged("2026-12-01", "2026-12-02")
        self.assertEqual((result.index_errors, result.days_listed), (1, 1))
        self.assertTrue(result.checked)

    def test_save_error_is_counted_and_does_not_stop_the_run(self) -> None:
        stems = self.many_games(3)
        real_write = shogizone._write_atomic

        def flaky_write(dest, data):
            if dest.name == f"{stems[1]}.csa":
                raise PermissionError(13, "Permission denied", str(dest))
            real_write(dest, data)

        with mock.patch.object(shogizone, "_write_atomic", flaky_write):
            result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.failed), (2, 1))
        self.assertFalse(result.aborted)
        self.assertTrue(any("保存失敗" in line and stems[1] in line
                            for line in lines))
        self.assertEqual(self.events(), sorted([stems[0], stems[2]]))

        self.assertEqual(self.pending(), ["2026-12-01"])
        self.run_update("2026-12-01")       # 保存できるようになれば取れる
        self.assertEqual(self.events(), sorted(stems))
        self.assertEqual(self.pending(), [])

        # 保存の失敗が続くときは、取得を重ねずに打ち切る
        more = self.many_games(6, day="20261202")

        def broken_write(dest, data):
            raise OSError(28, "No space left on device")

        with mock.patch.object(shogizone, "_write_atomic", broken_write), \
                self.assertLogs("kifudb.shogizone", level="WARNING") as logs:
            result, _lines = self.run_logged("2026-12-02")
        # 控えも書けないが、回そのものは最後まで進む (警告だけ残す)
        self.assertTrue(any("控えを書けません" in r.getMessage()
                            for r in logs.records))
        self.assertTrue(result.aborted)
        self.assertEqual((result.downloaded, result.failed), (0, 3))
        self.assertEqual(self.server.record_requests()[-3:],
                         [record_url(s) for s in more[:3]])

    def test_listed_record_missing_on_server_is_logged(self) -> None:
        stems = self.many_games(2)
        del self.server.records[record_url(stems[0])]      # 404 (None が返る)
        result, lines = self.run_logged("2026-12-01")
        self.assertEqual((result.downloaded, result.failed), (1, 0))
        self.assertFalse(result.aborted)
        self.assertEqual(
            len([ln for ln in lines if "404" in ln and stems[0] in ln]), 1)
        self.assertEqual(self.events(), [stems[1]])
        self.assertEqual(self.leftovers(), [])
        # 一覧にあるのに無かった棋譜は、あとから置かれるかもしれない
        self.assertEqual(self.pending(), ["2026-12-01"])
        self.add_record(stems[0])
        self.run_update("2026-12-05")
        self.assertEqual(self.events(), sorted(stems))
        self.assertEqual(self.pending(), [])

    def test_days_are_scanned_oldest_first(self) -> None:
        shogizone.update_once(self.db, self.mirror, days=3)
        listed = self.listed_days()
        self.assertEqual(len(listed), 3)
        self.assertEqual(listed, sorted(listed))
        # 日付を渡したときも、控えの日付と合わせて古い順
        self.server.requests.clear()
        self.run_update("2026-12-03", "2026-12-01", "2026-12-02", "2026-12-01")
        self.assertEqual(self.listed_days(),
                         ["2026-12-01", "2026-12-02", "2026-12-03"])

    # --- 取り切れなかった日付の控え (照合範囲の外になっても取りこぼさない) ---

    def test_game_in_progress_is_fetched_after_its_day_leaves_the_range(
            self) -> None:
        # 12/08 23:55 に始まり、12/09 の回ではまだ対局中だった対局
        late = stem_of("alpha", "gamma", "20261208235500")
        early = stem_of("beta", "gamma", "20261209000010")
        for stem in (late, early):
            self.add_record(stem)
        self.server.add_day("2026-12-08", [[game(late, status="active")]])
        self.server.add_day("2026-12-09", [[game(early)]])
        self.run_update("2026-12-08", "2026-12-09")
        self.assertEqual(self.events(), [early])
        self.assertEqual(self.pending(), ["2026-12-08"])

        # 次の回の照合範囲に 12/08 が入っていなくても、控えから照合して取る
        self.server.add_day("2026-12-08", [[game(late)]])
        self.server.requests.clear()
        result, lines = self.run_logged("2026-12-10", "2026-12-11")
        self.assertEqual(self.listed_days(),
                         ["2026-12-08", "2026-12-10", "2026-12-11"])
        self.assertEqual(self.server.record_requests(), [record_url(late)])
        self.assertEqual(self.events(), sorted([late, early]))
        self.assertTrue(any("取り切れなかった日付も照合" in ln
                            and "2026-12-08" in ln for ln in lines))
        self.assertEqual((self.pending(), result.pending_days), ([], 0))

        # 取り切れた日付には、もう行かない
        self.server.requests.clear()
        self.run_update("2026-12-11", "2026-12-12")
        self.assertEqual(self.listed_days(), ["2026-12-11", "2026-12-12"])

    def test_one_failed_download_is_retried_after_its_day_leaves_the_range(
            self) -> None:
        # 照合範囲のいちばん古い日の棋譜が、1件だけ一時的に失敗する
        old = stem_of("alpha", "gamma", "20261208235500")
        new = stem_of("beta", "gamma", "20261210100000")
        self.add_record(new)
        self.server.records[record_url(old)] = TimeoutError("timed out")
        self.server.add_day("2026-12-08", [[game(old)]])
        self.server.add_day("2026-12-10", [[game(new)]])
        result = self.run_update("2026-12-08", "2026-12-09", "2026-12-10")
        self.assertEqual((result.failed, result.aborted), (1, False))
        self.assertEqual(self.events(), [new])
        self.assertEqual(self.pending(), ["2026-12-08"])

        # 翌日の照合範囲は 12/09 からだが、12/08 も照合し直して取る
        self.add_record(old)
        result = self.run_update("2026-12-09", "2026-12-10", "2026-12-11")
        self.assertEqual((result.downloaded, result.failed), (1, 0))
        self.assertEqual(self.events(), sorted([old, new]))
        self.assertEqual(self.pending(), [])

    def test_day_whose_list_failed_is_scanned_again(self) -> None:
        missed = stem_of("alpha", "beta", "20261208120000")
        self.add_record(missed)
        self.server.pages[("2026-12-08", None)] = self.http_error(503)
        result = self.run_update("2026-12-08", "2026-12-09")
        self.assertEqual((result.index_errors, result.days_listed), (1, 1))
        self.assertEqual(self.pending(), ["2026-12-08"])

        self.server.add_day("2026-12-08", [[game(missed)]])
        self.run_update("2026-12-10")
        self.assertEqual(self.events(), [missed])
        self.assertEqual(self.pending(), [])

    def test_list_that_could_not_be_read_to_the_end_is_scanned_again(
            self) -> None:
        first = stem_of("alpha", "beta", "20261208120000")
        second = stem_of("alpha", "gamma", "20261208110000")
        for stem in (first, second):
            self.add_record(stem)
        # 2ページ目があると言うのに、次ページの指定が進まない
        self.server.pages[("2026-12-08", None)] = {
            "games": [game(first)], "has_more": True, "next_cursor": 1000}
        self.server.pages[("2026-12-08", "1000")] = {
            "games": [], "has_more": True, "next_cursor": 1000}
        self.run_update("2026-12-08")
        self.assertEqual(self.events(), [first])
        self.assertEqual(self.pending(), ["2026-12-08"])

        self.server.add_day("2026-12-08", [[game(first)], [game(second)]])
        self.run_update("2026-12-10")
        self.assertEqual(self.events(), sorted([first, second]))
        self.assertEqual(self.pending(), [])

    def test_days_left_by_an_unexpected_error_are_scanned_again(self) -> None:
        stems = self.many_games(2, day="20261208")
        more = self.many_games(1, day="20261209")
        answers = dict(self.server.records)

        def crashing(url, since_mtime=None):
            if url.endswith(urllib.parse.quote(f"{stems[1]}.csa", safe="+")):
                raise RuntimeError("想定外")
            return self.server(url, since_mtime)

        with mock.patch.object(shogizone, "http_get", crashing):
            with self.assertRaises(RuntimeError):
                self.run_update("2026-12-08", "2026-12-09")
        # 例外で抜けても、取り切れたと確かめられなかった日付は控えに残る
        self.assertEqual(self.pending(), ["2026-12-08", "2026-12-09"])

        self.assertEqual(answers, self.server.records)
        self.run_update("2026-12-10")
        self.assertEqual(self.events(), sorted(stems + more))
        self.assertEqual(self.pending(), [])

    def test_pending_file_format_and_unreadable_file(self) -> None:
        path = self.mirror / shogizone.PENDING_FILE
        self.server.pages[("2026-12-08", None)] = self.http_error(503)
        self.server.pages[("2026-12-07", None)] = self.http_error(503)
        self.run_update("2026-12-08", "2026-12-07", "2026-12-09")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         ["2026-12-07", "2026-12-08"])

        # 読めない控えは無いものとして進め、その回の結果で書き直す
        for raw in (b"{broken", b'{"2026-12-07": 1}', b'["2026-13-40"]',
                    b"[20261207]", b"\xff\xfe"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertLogs("kifudb.shogizone", level="WARNING"):
                    self.assertEqual(
                        shogizone.load_pending_days(self.mirror), set())
                self.server.requests.clear()
                with self.assertLogs("kifudb.shogizone", level="WARNING"):
                    self.run_update("2026-12-09")
                self.assertEqual(self.listed_days(), ["2026-12-09"])
                self.assertFalse(path.exists())     # 12/09 は取り切れている

    def test_days_behind(self) -> None:
        self.assertIsNone(shogizone.days_behind(self.db))
        stem = stem_of("alpha", "beta", "20261201120000")
        self.add_record(stem)
        self.server.add_day("2026-12-01", [[game(stem)]])
        self.run_update("2026-12-01")
        gap = shogizone.days_behind(self.db)
        self.assertIsInstance(gap, int)
        self.assertGreaterEqual(gap, 0)


if __name__ == "__main__":
    unittest.main()
