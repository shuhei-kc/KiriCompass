#!/usr/bin/env python3
"""CLI: ShogiZoneの新規棋譜を1回取り込んで終了する。

Usage:
    python3 tools/update_shogizone.py <db_path> [--jitter SEC] [--days N]
    python3 tools/update_shogizone.py <db_path> --import-folder DIR

GUIの「DB更新」ウィンドウ (起動時チェック・今すぐ更新) と同じ
kifudb.shogizone.update_once を呼ぶだけの薄いラッパー。
DBが無ければ空で新規作成する。

--import-folder は過去分の取り込み用: 年ごとのまとめ
(https://shogizone.com/ の shogizone<年>.7z) を展開したフォルダを渡すと、
その中のShogiZone棋譜を取り込む。サーバーには行かない。
"""

from __future__ import annotations

import argparse
import logging
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kifudb.db import open_for_write, resolve_db_path  # noqa: E402
from kifudb.ingest import detect_source, ingest_folder  # noqa: E402
from kifudb.shogizone import update_once  # noqa: E402

DEFAULT_MIRROR = Path(__file__).resolve().parent.parent / "data" / "shogizone"


def import_folder(db_path: str, folder: str):
    """展開済みフォルダ内のShogiZone棋譜を取り込む (サーバーには行かない)。

    対象はファイル名からShogiZoneと判定できるものだけ — 公開前例DBに
    他の棋譜が紛れ込まないようにするため (GUIの振り分け取り込みと同じ判定)。"""
    skipped = 0

    def is_shogizone(path: Path) -> bool:
        nonlocal skipped
        if detect_source(path.stem) == "shogizone":
            return True
        skipped += 1
        return False

    stats = ingest_folder(db_path, folder, file_filter=is_shogizone)
    if skipped:
        logging.info("ShogiZone以外の棋譜 %d件は対象外", skipped)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path")
    parser.add_argument("--mirror", default=str(DEFAULT_MIRROR),
                        help=f"一時保存フォルダ (既定: {DEFAULT_MIRROR})")
    parser.add_argument("--days", type=int, default=3,
                        help="今日から遡って照合する日数 (既定: 3 = 1日1回の実行で、"
                             "前回の時点で対局中だった対局まで照合し直せる日数)。"
                             "取り切れなかった日付は一時保存フォルダに控えてあり、"
                             "この日数の外でも次の回に照合する (7日まで)")
    parser.add_argument("--jitter", type=int, default=0, metavar="SEC",
                        help="開始前に 0〜SEC 秒のランダムな待ちを入れる (既定: 0)")
    parser.add_argument("--log", default=None, help="ログファイル")
    parser.add_argument("--import-folder", default=None, metavar="DIR",
                        help="7z を展開したフォルダを取り込んで終了する "
                             "(サーバーには行かない)")
    args = parser.parse_args()

    handlers = [logging.StreamHandler()]
    if args.log:
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")

    if args.import_folder is not None and not Path(args.import_folder).is_dir():
        parser.error(f"フォルダがありません: {args.import_folder}")

    # ヘッドレス初回運用: DBが無ければスキーマだけの空DBを作る
    # (update_once は読み取り接続から始まるため、無いと開けずに終わる)。
    if not resolve_db_path(args.db_path).is_file():
        logging.info("DBが無いため新規作成: %s", resolve_db_path(args.db_path))
        open_for_write(args.db_path).close()

    if args.import_folder is not None:
        stats = import_folder(args.db_path, args.import_folder)
        print(stats.summary())
        return

    if args.jitter > 0:
        delay = random.uniform(0, args.jitter)
        logging.info("jitter: %.0f秒待機", delay)
        time.sleep(delay)

    result = update_once(args.db_path, args.mirror, days=args.days)
    print(result.summary())


if __name__ == "__main__":
    main()
