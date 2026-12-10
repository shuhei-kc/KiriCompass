"""出典の絞り込み (島表の区間条件) のテスト。

逐次更新で出典が入れ替わりながら島が増えたDBでも、絞り込みの結果が
games を見て数えた正解と一致し、SQLite の式の深さの上限に当たらないこと。
"""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path

from kifudb import query
from kifudb.board import Position, position_key_from_sfen, normalize_sfen_main
from kifudb.db import open_for_write
from kifudb.query import PrecedentReader, classified_source

ALL_KEYS = ("floodgate", "shogizone", "wcsc", "denryusen", "denryusen_tsec",
            "other")
# GUI の枠 (floodgate と ShogiZone は1つの枠)
GROUPS = (("floodgate", "shogizone"), ("wcsc",), ("denryusen",),
          ("denryusen_tsec",), ("other",))


def hirate_sfen() -> str:
    pos = Position()
    pos.set_hirate()
    return pos.sfen_key_string()


def build_db(path: Path, plan) -> None:
    """plan = [(source, event接頭辞, 局数), ...] の順に対局を並べたDBを作る。

    どの対局も平手初期局面を1回通る (前例検索の対象になる) だけの最小の行。"""
    key = position_key_from_sfen(normalize_sfen_main(hirate_sfen()))
    conn = open_for_write(path)
    try:
        serial = 0
        for source, prefix, count in plan:
            for _ in range(count):
                serial += 1
                stamp = 20260101000000 + serial
                cursor = conn.execute(
                    "INSERT INTO games (event, source, started_at, black_name, "
                    "white_name, result, end_reason, ply_count, initial_sfen, "
                    "moves) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"{prefix}+a+b+{stamp}", source, "2026-01-01 00:00:00",
                     "a", "b", 1, "toryo", 0, None, b""))
                conn.execute(
                    "INSERT INTO position_games VALUES (?,?,?,?,?)",
                    (key, serial, cursor.lastrowid, 0, 0))
        conn.commit()
    finally:
        conn.close()


def daily_updates_plan(rounds: int):
    """大会の棋譜などを入れたあと、floodgate と ShogiZone を交互に取り込む。"""
    plan = [("wcsc", "wcsc36+r1", 5), ("other", "研究", 3),
            ("denryusen", "dr6prd+x", 4), ("denryusen", "dr5tsec+x", 4),
            ("sfen", "batch", 2), ("floodgate", "wdoor+floodgate-300-10F", 7)]
    for i in range(rounds):
        plan.append(("floodgate", "wdoor+floodgate-300-10F", 2 + i % 3))
        plan.append(("shogizone", "shogizone+hayazashi-300-2F", 1 + i % 2))
        if i % 97 == 50:    # ときどき別の出典が挟まる
            plan.append(("other", "研究", 1))
        if i % 211 == 100:
            plan.append(("wcsc", "wcsc37+r1", 2))
    plan.append(("denryusen", "dr7prd+x", 3))
    return plan


class SourceFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls._tmp.name) / "test.db"
        build_db(cls.db, daily_updates_plan(600))
        conn = open_for_write(cls.db)
        try:
            # 途中の対局を消して game_id に穴を作る (島の間のすき間)
            conn.execute("DELETE FROM position_games WHERE game_id IN (40, 41)")
            conn.execute("DELETE FROM games WHERE game_id IN (40, 41)")
            conn.commit()
            cls.truth = {}
            for gid, source, event in conn.execute(
                    "SELECT g.game_id, g.source, g.event FROM position_games pg "
                    "JOIN games g USING (game_id)"):
                key = classified_source(source, event)
                cls.truth.setdefault(
                    key if key in query.KNOWN_SOURCES else "other",
                    set()).add(gid)
        finally:
            conn.close()
        cls.sfen = hirate_sfen()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def expected(self, sources) -> set:
        return set().union(*(self.truth.get(s, set()) for s in sources))

    def fetch(self, reader, sources) -> set:
        hits = reader.precedents_page(self.sfen, limit=100000, sources=sources)
        ids = [p.game_id for p in hits]
        self.assertEqual(len(ids), len(set(ids)))
        return set(ids)

    def test_every_source_is_present(self) -> None:
        for key in ALL_KEYS:
            self.assertTrue(self.truth.get(key), key)
        with PrecedentReader(self.db) as reader:
            islands = reader._source_intervals()
        self.assertGreater(len(islands), 1200)

    def test_gui_group_combinations_match_join_truth(self) -> None:
        with PrecedentReader(self.db) as reader:
            for n in range(len(GROUPS) + 1):
                for groups in itertools.combinations(GROUPS, n):
                    sources = {key for keys in groups for key in keys}
                    with self.subTest(sources=sorted(sources)):
                        self.assertEqual(self.fetch(reader, sources),
                                         self.expected(sources))
                        # 枠の組み合わせでは区間条件のまま (結合側に落ちない)
                        condition = reader._source_condition(sources)
                        self.assertNotIn("g.source", condition)
                        self.assertLess(condition.count("pg.game_id"), 20)

    def test_single_keys_fall_back_to_join_and_match(self) -> None:
        # floodgate だけ・ShogiZone だけは島の数だけ項が要るので結合側で絞る
        with PrecedentReader(self.db) as reader:
            for sources in ({"floodgate"}, {"shogizone"},
                            {"floodgate", "wcsc", "other"},
                            {"shogizone", "denryusen_tsec"}):
                with self.subTest(sources=sorted(sources)):
                    terms = query._source_range_terms(
                        reader._source_intervals(), sources)
                    self.assertGreater(len(terms), query.MAX_SOURCE_TERMS)
                    self.assertIn("g.source", reader._source_condition(sources))
                    self.assertEqual(self.fetch(reader, sources),
                                     self.expected(sources))

    def test_all_key_combinations_match_range_terms(self) -> None:
        # 区間条件そのもの (上限で切り替える前) が、どの組み合わせでも正解と
        # 同じ対局を通すこと。SQL にせず、項を Python で評価して確かめる。
        with PrecedentReader(self.db) as reader:
            islands = reader._source_intervals()
        all_ids = sorted(set().union(*self.truth.values()))
        for n in range(len(ALL_KEYS) + 1):
            for combo in itertools.combinations(ALL_KEYS, n):
                sources = set(combo)
                terms = query._source_range_terms(islands, sources)
                ranges = []
                for term in terms:
                    words = term.split()
                    if term == "1":
                        ranges.append((float("-inf"), float("inf")))
                    elif words[1] == "BETWEEN":
                        ranges.append((int(words[2]), int(words[4])))
                    elif words[1] == "<=":
                        ranges.append((float("-inf"), int(words[2])))
                    else:
                        self.assertEqual(words[1], ">=")
                        ranges.append((int(words[2]), float("inf")))
                passed = {gid for gid in all_ids
                          if any(lo <= gid <= hi for lo, hi in ranges)}
                self.assertEqual(passed, self.expected(sources), combo)
                # つないだ区間は重ならず、間が空いている
                for (_, hi), (lo, _) in zip(ranges, ranges[1:]):
                    self.assertLess(hi + 1, lo)

    def test_ids_outside_any_island_count_as_other(self) -> None:
        # 島表が古いとき (取り込み直後など) の、表に無い game_id の扱いは
        # 「その他」のまま
        islands = [("floodgate", 10, 19), ("shogizone", 20, 29),
                   ("wcsc", 40, 49)]
        self.assertEqual(
            query._source_range_terms(islands, {"floodgate", "shogizone"}),
            ["pg.game_id BETWEEN 10 AND 29"])
        self.assertEqual(
            query._source_range_terms(islands, {"other"}),
            ["pg.game_id <= 9", "pg.game_id BETWEEN 30 AND 39",
             "pg.game_id >= 50"])
        self.assertEqual(
            query._source_range_terms(islands, {"shogizone", "other"}),
            ["pg.game_id <= 9", "pg.game_id BETWEEN 20 AND 39",
             "pg.game_id >= 50"])
        self.assertEqual(
            query._source_range_terms(
                islands, {"floodgate", "shogizone", "wcsc", "other"}), ["1"])
        self.assertEqual(query._source_range_terms(islands, set()), [])
        self.assertEqual(query._source_range_terms([], {"other"}), ["1"])
        self.assertEqual(query._source_range_terms([], {"wcsc"}), [])

    def test_condition_at_the_term_limit_runs(self) -> None:
        # 項がちょうど上限のときは区間条件のまま実行できる (式の深さに余裕がある)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "limit.db"
            plan = []
            for _ in range(query.MAX_SOURCE_TERMS):
                plan.append(("floodgate", "wdoor+floodgate-300-10F", 1))
                plan.append(("shogizone", "shogizone+hayazashi-300-2F", 1))
            build_db(db, plan)
            with PrecedentReader(db) as reader:
                condition = reader._source_condition({"floodgate"})
                self.assertNotIn("g.source", condition)
                self.assertEqual(condition.count("BETWEEN"),
                                 query.MAX_SOURCE_TERMS)
                hits = reader.precedents_page(self.sfen, limit=100000,
                                              sources={"floodgate"})
                self.assertEqual(len(hits), query.MAX_SOURCE_TERMS)
                self.assertEqual({p.source for p in hits}, {"floodgate"})


if __name__ == "__main__":
    unittest.main()
