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
        for target, value in (("http_get", self.server),
                              ("DOWNLOAD_SLEEP", 0)):
            patcher = mock.patch.object(shogizone, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        ingest_folder(self.db, self.root)  # 空のDBを作る

    def add_record(self, stem: str, **kwargs) -> None:
        self.server.records[record_url(stem)] = csa_text(
            stem, **kwargs).encode("utf-8")

    def run_update(self, *days: str):
        return shogizone.update_once(
            self.db, self.mirror,
            dates=[date.fromisoformat(d) for d in days])

    def events(self) -> list[str]:
        conn = open_read_only(self.db)
        try:
            return sorted(e for (e,) in conn.execute(
                "SELECT event FROM games WHERE source='shogizone'"))
        finally:
            conn.close()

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

        # 対局中だった1局が終局すれば、次の回はその1局だけ取る
        self.server.requests.clear()
        self.server.add_day("2026-12-01", [
            [game(first), game(playing)], [game(second)]])
        result = self.run_update("2026-12-01")
        self.assertEqual(result.downloaded, 1)
        self.assertEqual(self.server.record_requests(), [record_url(playing)])
        self.assertEqual(self.events(), sorted([first, second, playing]))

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
        self.assertEqual(list(self.mirror.glob("*")), [])

        # 棋譜でない応答は保存も墓標もしないので、直れば次の回に取れる
        self.add_record(down)
        self.add_record(page)
        result = self.run_update("2026-12-01")
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(self.events(), sorted([down, page, good]))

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

        # 一覧に載っていない日の照合では取りに行かない
        self.server.requests.clear()
        result = self.run_update("2026-12-02")
        self.assertEqual(self.server.record_requests(), [])
        self.assertEqual(result.kept_unfinished, 1)

        self.add_record(stem)
        result = self.run_update("2026-12-01")
        self.assertEqual((result.downloaded, result.refreshed), (0, 1))
        self.assertEqual(self.events(), [stem])
        self.assertEqual(list(self.mirror.glob("*.csa")), [])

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
