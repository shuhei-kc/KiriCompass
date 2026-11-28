"""評価値・読み筋コメント ('**) のスロット割り当て。"""

from __future__ import annotations

import unittest

from kifudb.board import move16_to_usi
from kifudb.csa import parse_csa

HEADER = "V2.2\nN+Normal\nN-SelfPv\nPI\n+\n"


def pvs_usi(rec) -> list[list[str]]:
    return [[move16_to_usi(m) for m in pv] for pv in rec.pvs]


class AnalysisSlotTests(unittest.TestCase):
    def test_self_move_pv_is_kept_when_opponent_also_comments(self) -> None:
        # 先手は「指した後の局面」の読み筋 (相手の応手から始まる) を書き、
        # 後手は自分の指し手から始まる読み筋を書く。後手の解析は相手と
        # 衝突させず、指した後の局面に先頭1手を外して置く。
        rec = parse_csa(HEADER + "\n".join([
            "+7776FU", "'** 30 -3334FU +2726FU",
            "-3334FU", "'** 25 -3334FU +2726FU -8384FU",
            "+2726FU", "'** 40 -8384FU",
            "-8384FU", "'** 35 -8384FU +2625FU",
            "%TORYO",
        ]) + "\n")
        self.assertEqual(rec.evals, [None, 30, 25, 40, 35])
        self.assertEqual(pvs_usi(rec), [
            [], ["3c3d", "2g2f"], ["2g2f", "8c8d"], ["8c8d"], ["2f2e"]])

    def test_self_move_pv_stays_on_its_own_slot_without_opponent(self) -> None:
        # 相手がコメントを書かない対局でも同じ規則 (以前は1手前へ移していた)。
        rec = parse_csa(HEADER + "\n".join([
            "+7776FU",
            "-3334FU", "'** -12 -3334FU +2726FU",
            "+2726FU",
            "-8384FU", "'** 5 -8384FU",
            "%TORYO",
        ]) + "\n")
        self.assertEqual(rec.evals, [None, None, -12, None, 5])
        self.assertEqual(pvs_usi(rec), [[], [], ["2g2f"], [], []])

    def test_normal_comments_are_unchanged(self) -> None:
        rec = parse_csa(HEADER + "\n".join([
            "'** 0 +7776FU",
            "+7776FU", "'** 10 -3334FU",
            "-3334FU", "'** -5 +2726FU",
            "%TORYO",
        ]) + "\n")
        self.assertEqual(rec.evals, [0, 10, -5])
        self.assertEqual(pvs_usi(rec), [["7g7f"], ["3c3d"], ["2g2f"]])


if __name__ == "__main__":
    unittest.main()
