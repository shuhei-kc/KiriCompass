"""出典の絞り込み (島表の区間条件) のテスト。

逐次更新で floodgate と ShogiZone が交互に入り続けても島表が伸びず、
絞り込みの結果が games を見て数えた正解と一致し、SQLite の式の深さの
上限に当たらないこと。
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from kifudb import query
from kifudb.board import Position, position_key_from_sfen, normalize_sfen_main
from kifudb.db import open_for_write
from kifudb.query import (MERGED_ISLAND_KEY, PrecedentReader,
                          classified_source, compute_source_intervals,
                          extend_source_intervals)

try:
    import tkinter  # noqa: F401 - precedent_gui imports it at module level
except ImportError:  # pragma: no cover - headless Python without Tk
    tkinter = None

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

    どの対局も平手初期局面を1回通る (前例検索の対象になる) だけの最小の行。
    既にあるDBに呼ぶと、その続きに追加する。"""
    key = position_key_from_sfen(normalize_sfen_main(hirate_sfen()))
    conn = open_for_write(path)
    try:
        serial = conn.execute(
            "SELECT COALESCE(MAX(game_id), 0) FROM games").fetchone()[0]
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


def truth_by_key(db: Path) -> dict:
    """games を結合して数えた正解: 出典キー -> 平手初期局面を通る game_id の集合。"""
    conn = open_for_write(db)
    try:
        truth: dict = {}
        for gid, source, event in conn.execute(
                "SELECT g.game_id, g.source, g.event FROM position_games pg "
                "JOIN games g USING (game_id)"):
            key = classified_source(source, event)
            truth.setdefault(key if key in query.KNOWN_SOURCES else "other",
                             set()).add(gid)
        return truth
    finally:
        conn.close()


def expected_ids(truth: dict, sources) -> set:
    return set().union(*(truth.get(s, set()) for s in sources))


def fetch_ids(reader, sources) -> set:
    hits = reader.precedents_page(hirate_sfen(), limit=100000, sources=sources)
    ids = [p.game_id for p in hits]
    assert len(ids) == len(set(ids))
    return set(ids)


def terms_to_ranges(terms) -> list:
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
            assert words[1] == ">=", term
            ranges.append((int(words[2]), float("inf")))
    return ranges


def splits_merged(sources) -> bool:
    """floodgate と shogizone の片方だけを含むか (島表では区別できない組)。"""
    return len({"floodgate", "shogizone"} & set(sources)) == 1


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
        finally:
            conn.close()
        cls.truth = truth_by_key(cls.db)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def expected(self, sources) -> set:
        return expected_ids(self.truth, sources)

    def test_alternating_daily_sources_do_not_split_islands(self) -> None:
        for key in ALL_KEYS:
            self.assertTrue(self.truth.get(key), key)
        with PrecedentReader(self.db) as reader:
            islands = reader._source_intervals()
        keys = {src for src, _lo, _hi in islands}
        self.assertIn(MERGED_ISLAND_KEY, keys)
        self.assertFalse(keys & {"floodgate", "shogizone"})
        # floodgate と ShogiZone を600回交互に入れても、島が分かれるのは
        # 別の出典が挟まった所 (と game_id の穴) だけ
        merged = [iv for iv in islands if iv[0] == MERGED_ISLAND_KEY]
        self.assertLess(len(islands), 40)
        self.assertLess(len(merged), 15)
        self.assertGreater(sum(hi - lo + 1 for _s, lo, hi in merged), 2500)

    def test_sql_and_python_islands_are_the_same_table(self) -> None:
        with PrecedentReader(self.db) as reader:
            from_sql = sorted((lo, hi, src)
                              for src, lo, hi in reader._source_intervals())
        computed, max_gid, count = compute_source_intervals(self.db)
        self.assertEqual(sorted((lo, hi, src) for src, lo, hi in computed),
                         from_sql)
        self.assertEqual([lo for _s, lo, _hi in computed],
                         sorted(lo for _s, lo, _hi in computed))
        conn = open_for_write(self.db)
        try:
            self.assertEqual(
                (max_gid, count),
                conn.execute(
                    "SELECT MAX(game_id), COUNT(*) FROM games").fetchone())
        finally:
            conn.close()

    def test_gui_group_combinations_match_join_truth(self) -> None:
        with PrecedentReader(self.db) as reader:
            for n in range(len(GROUPS) + 1):
                for groups in itertools.combinations(GROUPS, n):
                    sources = {key for keys in groups for key in keys}
                    with self.subTest(sources=sorted(sources)):
                        self.assertEqual(fetch_ids(reader, sources),
                                         self.expected(sources))
                        # 枠の組み合わせでは区間条件のまま (結合側に落ちない)
                        condition = reader._source_condition(sources)
                        self.assertNotIn("g.source", condition)
                        self.assertLess(condition.count("pg.game_id"), 20)

    def test_every_key_combination_matches_join_truth(self) -> None:
        # 出典キーの全組み合わせ。floodgate / shogizone の片方だけを含む組は
        # 島表で区別できないので games 側の条件になり、それ以外は区間条件。
        with PrecedentReader(self.db) as reader:
            for n in range(len(ALL_KEYS) + 1):
                for combo in itertools.combinations(ALL_KEYS, n):
                    sources = set(combo)
                    with self.subTest(sources=combo):
                        condition = reader._source_condition(sources)
                        self.assertEqual("g.source" in condition,
                                         splits_merged(sources))
                        self.assertEqual(fetch_ids(reader, sources),
                                         self.expected(sources))

    def test_one_of_the_merged_sources_uses_join_condition(self) -> None:
        with PrecedentReader(self.db) as reader:
            for sources in ({"floodgate"}, {"shogizone"},
                            {"floodgate", "wcsc", "other"},
                            {"shogizone", "denryusen_tsec"}):
                with self.subTest(sources=sorted(sources)):
                    condition = reader._source_condition(sources)
                    self.assertIn("g.source", condition)
                    self.assertNotIn("pg.game_id", condition)
                    ids = fetch_ids(reader, sources)
                    self.assertEqual(ids, self.expected(sources))
                    self.assertTrue(ids)
            # 片方だけの指定では島表を作らない (結合側の条件だけで足りる)
            with PrecedentReader(self.db) as fresh:
                fresh._source_condition({"floodgate"})
                self.assertIsNone(fresh._intervals)

    def test_range_terms_are_disjoint_and_match_truth(self) -> None:
        # 区間条件そのもの (上限で切り替える前) を、SQL にせず Python で評価する
        with PrecedentReader(self.db) as reader:
            islands = reader._source_intervals()
        all_ids = sorted(set().union(*self.truth.values()))
        for n in range(len(ALL_KEYS) + 1):
            for combo in itertools.combinations(ALL_KEYS, n):
                sources = set(combo)
                if splits_merged(sources):
                    continue
                ranges = terms_to_ranges(
                    query._source_range_terms(islands, sources))
                passed = {gid for gid in all_ids
                          if any(lo <= gid <= hi for lo, hi in ranges)}
                self.assertEqual(passed, self.expected(sources), combo)
                # つないだ区間は重ならず、間が空いている
                for (_, hi), (lo, _) in zip(ranges, ranges[1:]):
                    self.assertLess(hi + 1, lo)

    def test_ids_outside_any_island_count_as_other(self) -> None:
        # 島表が古いとき (取り込み直後など) の、表に無い game_id の扱いは
        # 「その他」のまま。まとめたキーの島は既知の出典の島。
        islands = [(MERGED_ISLAND_KEY, 10, 29), ("wcsc", 40, 49)]
        both = {"floodgate", "shogizone"}
        self.assertEqual(query._source_range_terms(islands, both),
                         ["pg.game_id BETWEEN 10 AND 29"])
        self.assertEqual(
            query._source_range_terms(islands, {"other"}),
            ["pg.game_id <= 9", "pg.game_id BETWEEN 30 AND 39",
             "pg.game_id >= 50"])
        self.assertEqual(
            query._source_range_terms(islands, both | {"other"}),
            ["pg.game_id <= 39", "pg.game_id >= 50"])
        self.assertEqual(
            query._source_range_terms(islands, {"wcsc", "other"}),
            ["pg.game_id <= 9", "pg.game_id >= 30"])
        self.assertEqual(
            query._source_range_terms(islands, both | {"wcsc", "other"}),
            ["1"])
        self.assertEqual(query._source_range_terms(islands, {"wcsc"}),
                         ["pg.game_id BETWEEN 40 AND 49"])
        self.assertEqual(query._source_range_terms(islands, set()), [])
        self.assertEqual(query._source_range_terms([], {"other"}), ["1"])
        self.assertEqual(query._source_range_terms([], {"wcsc"}), [])

    def test_term_limit_switches_to_join_condition(self) -> None:
        # 大会の棋譜と逐次更新が交互に入ったDB: 項がちょうど上限のときは
        # 区間条件のまま実行でき、超えたら games 側の条件に切り替わる
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "limit.db"
            plan = []
            for _ in range(query.MAX_SOURCE_TERMS):
                plan.append(("wcsc", "wcsc36+r1", 1))
                plan.append(("floodgate", "wdoor+floodgate-300-10F", 1))
            build_db(db, plan)
            with PrecedentReader(db) as reader:
                condition = reader._source_condition({"wcsc"})
                self.assertNotIn("g.source", condition)
                self.assertEqual(condition.count("BETWEEN"),
                                 query.MAX_SOURCE_TERMS)
                self.assertEqual(fetch_ids(reader, {"wcsc"}),
                                 expected_ids(truth_by_key(db), {"wcsc"}))

            build_db(db, [("wcsc", "wcsc36+r1", 1)])
            truth = truth_by_key(db)
            with PrecedentReader(db) as reader:
                terms = query._source_range_terms(
                    reader._source_intervals(), {"wcsc"})
                self.assertEqual(len(terms), query.MAX_SOURCE_TERMS + 1)
                for sources in ({"wcsc"}, {"wcsc", "other"}):
                    self.assertIn("g.source",
                                  reader._source_condition(sources))
                    self.assertEqual(fetch_ids(reader, sources),
                                     expected_ids(truth, sources))
                # 逐次更新の側は島が200個でちょうど上限 (区間条件のまま)
                both = {"floodgate", "shogizone"}
                self.assertNotIn("g.source", reader._source_condition(both))
                self.assertEqual(fetch_ids(reader, both),
                                 expected_ids(truth, both))


class IncrementalIslandTests(unittest.TestCase):
    """取り込みのあと、追加分だけ走査して島表にマージする経路。"""

    def test_extend_matches_full_recompute_and_truth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.db"
            build_db(db, daily_updates_plan(5))
            islands, max_gid, count = compute_source_intervals(db)
            n_start = len(islands)
            with PrecedentReader(db) as reader:
                reader.set_source_intervals(islands, max_gid)
                # 逐次更新を交互に60回 (途中で大会の棋譜が1回入る)
                for i in range(60):
                    batch = [("floodgate", "wdoor+floodgate-300-10F", 2),
                             ("shogizone", "shogizone+hayazashi-300-2F", 1)]
                    if i == 30:
                        batch.insert(1, ("wcsc", "wcsc38+r1", 2))
                    for step in batch:
                        build_db(db, [step])
                        islands, new_gid, added = extend_source_intervals(
                            db, islands, max_gid)
                        self.assertEqual(added, step[2])
                        max_gid, count = new_gid, count + added
                        reader.set_source_intervals(islands, max_gid)
                    if i in (0, 29, 30, 31, 59):
                        truth = truth_by_key(db)
                        for groups in itertools.chain.from_iterable(
                                itertools.combinations(GROUPS, n)
                                for n in range(len(GROUPS) + 1)):
                            sources = {k for keys in groups for k in keys}
                            self.assertNotIn(
                                "g.source", reader._source_condition(sources))
                            self.assertEqual(fetch_ids(reader, sources),
                                             expected_ids(truth, sources),
                                             (i, sorted(sources)))
                        for sources in ({"floodgate"}, {"shogizone"}):
                            self.assertEqual(fetch_ids(reader, sources),
                                             expected_ids(truth, sources))
            # 差分更新を重ねた表は、作り直した表と同じ。増えた島は3つだけ:
            # 最初の逐次更新の島 (元の表の末尾は電竜戦)、途中で挟まった
            # 大会の島、その後ろの逐次更新の島
            fresh, fresh_gid, fresh_count = compute_source_intervals(db)
            self.assertEqual(islands, fresh)
            self.assertEqual((max_gid, count), (fresh_gid, fresh_count))
            self.assertEqual(len(islands), n_start + 3)


def _load_gui():
    path = Path(__file__).resolve().parents[1] / "tools" / "precedent_gui.py"
    spec = importlib.util.spec_from_file_location("precedent_gui", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(tkinter is None, "tkinter is not available")
class IntervalCacheTests(unittest.TestCase):
    """島表の永続キャッシュ (runtime/source_intervals.json) の版の扱い。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.gui = _load_gui()

    def test_cache_of_another_format_is_discarded_and_rebuilt(self) -> None:
        gui = self.gui
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.db"
            cache = Path(tmp) / "source_intervals.json"
            build_db(db, daily_updates_plan(20))
            islands, max_gid, count = compute_source_intervals(db)
            entry_key = str(db.resolve())
            # 以前の形式: floodgate と shogizone を別々の島として数えた表
            conn = open_for_write(db)
            try:
                old_islands = []
                for gid, source, event in conn.execute(
                        "SELECT game_id, source, event FROM games "
                        "ORDER BY game_id"):
                    key = classified_source(source, event)
                    if old_islands and old_islands[-1][0] == key \
                            and old_islands[-1][2] == gid - 1:
                        old_islands[-1][2] = gid
                    else:
                        old_islands.append([key, gid, gid])
            finally:
                conn.close()
            self.assertGreater(len(old_islands), len(islands) + 30)
            old_entry = {"max_gid": max_gid, "count": count,
                         "intervals": old_islands}

            with unittest.mock.patch.object(gui, "INTERVALS_CACHE_PATH", cache):
                self.assertEqual(gui.INTERVALS_CACHE_VERSION,
                                 query.SOURCE_INTERVALS_FORMAT)
                for label, entry in (("版なし", old_entry),
                                     ("前の版", {**old_entry, "v": 2}),
                                     ("先の版", {**old_entry, "v": 99})):
                    with self.subTest(label):
                        cache.write_text(json.dumps({entry_key: entry}),
                                         encoding="utf-8")
                        self.assertIsNone(gui.load_interval_sidecar(str(db)))

                # 作り直して保存すると、今の形式で読める (古い内容は残らない)
                gui.save_interval_sidecar(str(db), islands, max_gid, count)
                self.assertEqual(gui.load_interval_sidecar(str(db)),
                                 (islands, max_gid, count))
                saved = json.loads(cache.read_text(encoding="utf-8"))[entry_key]
                self.assertEqual(saved["v"], query.SOURCE_INTERVALS_FORMAT)
                self.assertEqual({iv[0] for iv in saved["intervals"]}
                                 & {"floodgate", "shogizone"}, set())

                # DBが変わったら (件数・最大IDの不一致) 今の形式でも使わない
                build_db(db, [("floodgate", "wdoor+floodgate-300-10F", 1)])
                self.assertIsNone(gui.load_interval_sidecar(str(db)))


if __name__ == "__main__":
    unittest.main()
