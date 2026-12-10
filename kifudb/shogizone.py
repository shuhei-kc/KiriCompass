"""ShogiZone (shogizone.com) の日別一覧から新規棋譜を逐次取り込む。

設計方針 (流れは floodgate.py と同じ):
- 参照するのは日別の一覧 (JSON)
  https://shogizone.com/api/archive/day?date=YYYY-MM-DD&limit=100[&before=<next_cursor>]
  と、そこに載っている終局済み (status == "finished") の棋譜だけ。対局中の
  棋譜は取らない (次の回で終局済みとして拾う)。過去分は年ごとの 7z を
  展開してフォルダ取り込みする (tools/update_shogizone.py --import-folder)。
- ダウンロード要否の判定と取り込み後の後始末は floodgate と同じ
  (games.event か source_files 台帳の墓標があれば取らない。ok / duplicate /
  empty は削除、unfinished と error は保持)。
- 棋譜の応答には Last-Modified / ETag が付かないので If-Modified-Since は
  使えない。未終局で残ったファイルは、照合中の日付の一覧に載っている間だけ
  取り直し、中身が変わっていたときだけ書き換える。
- 通信の失敗 (一覧・棋譜の取得。HTTP のエラー応答も含む) が
  MAX_CONSECUTIVE_FAILURES 回続いたら、その回の残りの取得をやめる。それまでに
  取れた分は取り込んで後始末する。
- 取り切れなかった日付は覚えておき、次の回に照合範囲の外でも照合し直す
  (一時保存フォルダの PENDING_FILE)。取り切れなかった日付とは、対局中の対局が
  載っていた・一覧や棋譜の取得や保存に失敗した・取った棋譜が未終局のまま
  残った・途中で打ち切った、のどれかに当たる日付。照合範囲は「DBの最新対局」
  から決めるので、新しい日付の棋譜が1局でも入ると範囲が先へ進み、古い日付に
  残した分は範囲から外れてしまう。覚えておくのは PENDING_KEEP_DAYS 日まで。
- 未終局で残った棋譜を追うのは、対局が確実に終わっている時点で取り直して
  確かめるまで。一覧の日付から STALLED_AFTER_DAYS 日以上たった回で取り直しても
  中身が変わらなければ、終局行が付かないまま止まった棋譜と見なし、その棋譜の
  ために日付を控えに残すことはしない (何日取り直しても変わらないものに要求を
  出し続けない)。日付だけで切らないのは、照合の間が空いたときに、終局済みの
  棋譜を取り直さないまま追うのをやめてしまうため。
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .db import open_read_only
from .floodgate import (JST, UpdateResult, _DELETE_STATUSES, _write_atomic,
                        http_get)
from .ingest import detect_source, ingest_folder

log = logging.getLogger("kifudb.shogizone")

BASE_URL = "https://shogizone.com"
DAY_API_URL = BASE_URL + "/api/archive/day"
PAGE_LIMIT = 100            # サーバー側の上限 (500 を頼んでも 100 件)
MAX_PAGES = 50              # 1日ぶんのページ送りの上限 (次ページの指定が進まないときの保険)
DOWNLOAD_SLEEP = 1.0        # 連続アクセス間の小休止 (floodgate の 0.2 秒より長く)
MAX_CONSECUTIVE_FAILURES = 3    # 失敗がこの回数続いたら、その回の取得を打ち切る
MAX_NAME_BYTES = 200        # 保存するファイル名の長さの上限 (UTF-8 のバイト数)
# 取り切れなかった日付の控え (一時保存フォルダの中。JSON の日付の配列)。
PENDING_FILE = "pending_days.json"
# 取り切れなかった日付を覚えておく日数 (照合するいちばん新しい日を含めて数える)。
# これより古い日付は追わない — 終局しないまま残った対局などを、いつまでも
# 照合し続けないため。GUI が1回に照合する上限 (7日) と同じにしてある。
PENDING_KEEP_DAYS = 7
# 未終局で残った棋譜を「止まっていて、もう変わらない」と見なせるようになるまでの
# 日数。一覧の日付が今日 (JST) からこの日数以上前なら、対局の開始から24時間以上
# たっている (その日の 23:59 に始まった対局でも、翌々日の 0:00 には24時間を
# 超える。一覧の日付は JST — 応答の timezone は Asia/Tokyo)。1局の長さの上限は
# 最大手数と持ち時間で決まり (512手・300秒+1手2秒なら30分足らず、加算が
# 1手10秒でも約95分)、それよりずっと長く取ってある。上限の数字や日付の
# 区切りが多少違っていても成り立つようにするための余裕。
STALLED_AFTER_DAYS = 2

# record_url は「/shogi/x/YYYY/MM/DD/<ファイル名>.csa」の相対パスだけ受け付ける
# (一覧に書かれた先へそのまま取りに行くので、他ホストや別の場所を指すものは捨てる)。
_RECORD_URL_RE = re.compile(r"/shogi/x/\d{4}/\d{2}/\d{2}/([^/\\?#]+\.csa)")
# ファイル名はそのままローカルの保存名になるので、パス区切りや制御文字は拒否する。
_BAD_NAME_RE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')

_NETWORK_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


def record_name(record_url) -> str | None:
    """一覧の record_url を検査し、保存するファイル名を返す (受け付けないものは None)。

    ファイル名の語幹が detect_source で shogizone になるものだけ取る —
    取り込み後に公開棋譜 (source='shogizone') として登録されることの保証。"""
    if not isinstance(record_url, str):
        return None
    m = _RECORD_URL_RE.fullmatch(record_url)
    if m is None:
        return None
    name = urllib.parse.unquote(m.group(1))
    if _BAD_NAME_RE.search(name) or not name.endswith(".csa"):
        return None
    if len(name.encode("utf-8", errors="replace")) > MAX_NAME_BYTES:
        return None     # 長すぎる名前は保存できないことがある
    if detect_source(name[:-4]) != "shogizone":
        return None
    return name


def _record_download_url(record_url: str) -> str:
    # 一覧に書かれたパスをそのまま使う ('+' や既存の %XX は変えない)。
    return BASE_URL + urllib.parse.quote(record_url, safe="/+%")


def _looks_like_record(data: bytes, stem: str) -> bool:
    """取得した中身がその対局の CSA か ($EVENT 行が語幹と一致するか)。

    メンテナンス中の案内ページなどを棋譜として保存すると、0手不成立の墓標が
    残って二度と取りに行かなくなる。実棋譜 2,695 局すべてで $EVENT は
    ファイル名の語幹と一致している。"""
    return f"$EVENT:{stem}".encode("utf-8") in data


@dataclass
class DayList:
    """日別一覧を読んだ結果。"""
    record_urls: list[str]      # 終局済みで、検査を通った棋譜の record_url
    not_finished: int = 0       # 終局していない対局の数 (次の回に取る)
    truncated: bool = False     # ページ送りを最後まで読めなかった

    @property
    def complete(self) -> bool:
        """この一覧で、その日の棋譜が全部わかったか。"""
        return not self.not_finished and not self.truncated


def list_day(day: date, log_line=None) -> DayList:
    """日別一覧から、終局済みの棋譜の record_url を列挙する (無い日は空)。

    next_cursor をたどって全ページ読む。status が finished 以外 (対局中) と、
    record_url が検査を通らないものは record_urls に入れない。対局中の対局が
    あった・ページ送りを最後まで読めなかったときは complete が False になる
    (呼び出し側が、その日付を次の回も照合する)。応答が JSON として読めない
    ときは ValueError (呼び出し側でその日を飛ばす)。"""
    def say(message: str) -> None:
        log.info(message)
        if log_line:
            log_line(message)

    records: dict[str, None] = {}   # 順序を保った重複排除
    not_finished = rejected = 0
    truncated = False
    cursor = None
    for page in range(MAX_PAGES):
        if page:
            time.sleep(DOWNLOAD_SLEEP)
        query = {"date": f"{day:%Y-%m-%d}", "limit": PAGE_LIMIT}
        if cursor is not None:
            query["before"] = cursor
        data = http_get(f"{DAY_API_URL}?{urllib.parse.urlencode(query)}")
        if data is None:
            truncated = page > 0    # 続きのページだけ無い (1ページ目の 404 は「無い日」)
            break
        payload = json.loads(data.decode("utf-8"))
        games = payload.get("games") if isinstance(payload, dict) else None
        if not isinstance(games, list):
            raise ValueError("一覧の形式が想定と違います")
        for game in games:
            if not isinstance(game, dict):
                rejected += 1
                continue
            if game.get("status") != "finished":
                not_finished += 1
                continue
            record_url = game.get("record_url")
            if record_name(record_url) is None:
                rejected += 1
                log.warning("record_url を受け付けません: %r", record_url)
                continue
            records[record_url] = None
        next_cursor = payload.get("next_cursor")
        if not payload.get("has_more") or next_cursor is None:
            break
        if next_cursor == cursor:
            say(f"{day} の一覧: 次ページの指定が進まないため打ち切り")
            truncated = True
            break
        cursor = next_cursor
    else:
        say(f"{day} の一覧: {MAX_PAGES}ページで打ち切り")
        truncated = True
    if not_finished:
        say(f"{day} の一覧: 対局中 {not_finished}局は次回に取得")
    if rejected:
        say(f"{day} の一覧: record_url を受け付けなかったもの {rejected}件")
    return DayList(list(records), not_finished, truncated)


def _today() -> date:
    """今日 (JST)。"""
    return datetime.now(JST).date()


def load_pending_days(mirror_dir: str | Path) -> set[date]:
    """取り切れなかった日付の控えを読む (無い・読めないときは空)。"""
    path = Path(mirror_dir) / PENDING_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("日付の配列ではありません")
        return {date.fromisoformat(item) for item in raw}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError) as exc:
        # 読めない控えは無いものとして進める (照合範囲の分は今までどおり取れる)
        log.warning("取り切れなかった日付の控えを読めません (%s): %s", path, exc)
        return set()


def _save_pending_days(mirror: Path, days: "set[date]") -> None:
    """取り切れなかった日付の控えを書く。無ければファイルごと消す。"""
    path = mirror / PENDING_FILE
    try:
        if days:
            _write_atomic(path, json.dumps(
                [f"{d:%Y-%m-%d}" for d in sorted(days)]).encode("utf-8"))
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("取り切れなかった日付の控えを書けません (%s): %s", path, exc)


def days_behind(db_path: str | Path) -> int | None:
    """DB内の最新ShogiZone対局からの経過日数 (JST)。ShogiZone棋譜が無ければ None。"""
    conn = open_read_only(db_path)
    try:
        row = conn.execute("SELECT MAX(started_at) FROM games "
                           "WHERE source='shogizone'").fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    last = datetime.strptime(row[0][:10], "%Y-%m-%d").date()
    return max((datetime.now(JST).date() - last).days, 0)


def catch_up_days(gap: "int | None", max_days: int) -> "tuple[int, bool]":
    """前回からの空き (days_behind) から、照合する日数を決める。

    戻り値は (日数, 上限で切ったか)。日数は「空いた日数 + 2」— 前回の時点で
    対局中だった対局は一覧に載っていても取らないので、次の回にその開始日まで
    照合し直す必要がある。前回の時点でDBの最新対局の開始日を L とすると、
    そのとき対局中だった対局は L 以降に始まっているか、日付をまたいで L の
    前日に始まっている。今日から数えて L の前日までが「空いた日数 + 2」日。
    ShogiZone棋譜が無いDB (gap が None) は今日と昨日の2日。

    この日数で拾えるのは「前回の時点で対局中だった対局」まで。取得に失敗した
    棋譜のように、もっと古い日付に残した分は update_once が控え (PENDING_FILE)
    から拾う。控えが無い・消えたときも、この日数の分は取れる。"""
    if gap is None:
        return min(2, max_days), False
    days = gap + 2
    return (max_days, True) if days > max_days else (days, False)


@dataclass
class ShogizoneUpdateResult(UpdateResult):
    days_listed: int = 0        # 一覧を取得できた日数
    failed: int = 0             # 取得・保存に失敗した棋譜の数
    aborted: bool = False       # 失敗が続いたため、残りの取得を打ち切った
    pending_days: int = 0       # 取り切れず、次の回も照合する日付の数
    expired_days: int = 0       # 取り切れないまま、追うのをやめた日付の数

    @property
    def checked(self) -> bool:
        """この回で照合ができたと言えるか (一覧が1日分でも取れ、打ち切っていない)。"""
        return self.days_listed > 0 and not self.aborted

    def summary(self) -> str:
        parts = [super().summary()]
        if self.failed:
            parts.append(f"取得・保存の失敗 {self.failed}件")
        if self.aborted:
            parts.append("失敗が続いたため打ち切り")
        if self.pending_days:
            parts.append(f"次の回も照合する日付 {self.pending_days}日分")
        return " / ".join(parts)


def update_once(db_path: str | Path, mirror_dir: str | Path,
                days: int = 3, log_line=None,
                dates: "list[date] | None" = None) -> ShogizoneUpdateResult:
    """1サイクル実行: 一覧の照合 → 新規DL → 取り込み → 後始末。

    `days` は今日 (JST) から遡る日数。既定3 = 1日1回の実行で、前回の時点で
    対局中だった対局 (前回の日かその前日に始まっている) まで照合し直せる日数
    (catch_up_days を参照)。`dates` を渡すと代わりにその日付リストを走査する。
    どちらの場合も、前の回までに取り切れなかった日付 (PENDING_FILE) を足して、
    古い日付から順に照合する。
    ネットワークや JSON のエラーはその日・その棋譜をスキップして続行する。
    失敗が MAX_CONSECUTIVE_FAILURES 回続いたら残りの取得をやめ
    (result.aborted)、それまでに取れた分を取り込む。スキップした分・やめた分の
    日付は控えに残り、次の回に照合し直す (PENDING_KEEP_DAYS 日まで)。
    未終局で残った棋譜のために日付を控えに残すのは、対局が確実に終わっている
    時点 (一覧の日付から STALLED_AFTER_DAYS 日以上) で取り直して、中身が
    変わらないと確かめるまで。
    DBへの書き込みは ingest_folder の1箇所のみ。
    """
    mirror = Path(mirror_dir)
    mirror.mkdir(parents=True, exist_ok=True)
    for stale in mirror.glob("*.tmp"):  # 中断された書き込みの残骸を掃除
        stale.unlink(missing_ok=True)
    result = ShogizoneUpdateResult()

    def say(message: str) -> None:
        log.info(message)
        if log_line:
            log_line(message)

    today = _today()
    if dates is None:
        dates = [today - timedelta(days=i) for i in range(days)]

    # 前の回までに取り切れなかった日付を足す。古すぎるものは追うのをやめる。
    keep_from = (max(dates, default=today)
                 - timedelta(days=PENDING_KEEP_DAYS - 1))
    pending_before = load_pending_days(mirror)
    carried = pending_before - set(dates)   # 範囲内の分はどのみち照合する
    expired = sorted(d for d in carried if d < keep_from)
    extra = sorted(d for d in carried if d >= keep_from)
    if expired:
        result.expired_days = len(expired)
        say(f"取り切れないまま{PENDING_KEEP_DAYS}日を過ぎた日付は照合をやめます: "
            f"{', '.join(map(str, expired))} "
            "(抜けた棋譜は、年別まとめの 7z を取り込めば埋まります)")
    if extra:
        say("前の回に取り切れなかった日付も照合します: "
            f"{', '.join(map(str, extra))}")
    # 古い日付から順に照合する: 途中で打ち切っても、DBの最新対局
    # (次の回の照合範囲を決める基準) より古い側に取り残しができない。
    scan = sorted(set(dates) | set(extra))

    # 取り切れたと確かめられた日付。これ以外は控えに残して次の回も照合する —
    # 「取り切れなかった理由」を数え上げるのではなく、取り切れた日付だけを
    # 外すので、打ち切り・想定外の例外で残した日付も漏れずに控えへ入る。
    clean: set[date] = set()
    day_of: dict[str, date] = {}    # この回の一覧に載っていた棋譜 → 日付
    try:
        # --- 新規ファイルの検出とダウンロード (判定は読み取り接続) ---
        conn = open_read_only(db_path)
        try:
            rechecked: set[str] = set()     # この回に取り直しを試みた未終局ファイル
            unchanged: set[str] = set()     # そのうち、取り直しても中身が同じだったもの
            failures = 0                    # 続いている失敗の数 (成功で 0 に戻る)

            def failed_again() -> bool:
                """失敗を1つ数える。打ち切るなら True。"""
                nonlocal failures
                failures += 1
                if failures < MAX_CONSECUTIVE_FAILURES:
                    return False
                result.aborted = True
                say(f"失敗が{failures}回続いたため、この回の残りの取得を打ち切ります")
                return True

            for day in scan:
                if result.aborted:
                    break
                try:
                    listing = list_day(day, log_line=log_line)
                except (*_NETWORK_ERRORS, ValueError) as exc:
                    result.index_errors += 1
                    say(f"{day} の一覧取得に失敗: {exc}")
                    failed_again()
                    continue
                failures = 0
                result.days_listed += 1
                complete = listing.complete     # この日付を取り切れたか
                for record_url in listing.record_urls:
                    if result.aborted:
                        break
                    name = record_name(record_url)
                    if name is None:
                        continue
                    day_of.setdefault(name, day)
                    dest = mirror / name
                    stem = name[:-4]
                    refresh = False
                    if dest.exists():
                        # 保持中のファイル。未終局のものだけ取り直す (一覧では
                        # 終局済みなので、前回は書きかけを拾った可能性がある)。
                        # エラー分は保持。
                        row = conn.execute(
                            "SELECT status FROM source_files WHERE path = ?",
                            (str(dest),)).fetchone()
                        if not row or row[0] != "unfinished" or name in rechecked:
                            continue
                        rechecked.add(name)
                        refresh = True
                    elif conn.execute("SELECT 1 FROM games WHERE event = ?",
                                      (stem,)).fetchone():
                        continue  # 取り込み済み
                    elif conn.execute(
                            "SELECT 1 FROM source_files WHERE path = ?",
                            (str(dest),)).fetchone():
                        continue  # 墓標 (0手不成立などで登録されず削除済み)
                    try:
                        data = http_get(_record_download_url(record_url))
                    except _NETWORK_ERRORS as exc:
                        result.failed += 1
                        complete = False
                        say(f"ダウンロード失敗 {name}: {exc}")
                        time.sleep(DOWNLOAD_SLEEP)
                        failed_again()
                        continue
                    time.sleep(DOWNLOAD_SLEEP)
                    if data is None:
                        failures = 0    # 応答はあった
                        complete = False
                        say(f"一覧にあるが棋譜が無い (404): {name}")
                        continue
                    if not _looks_like_record(data, stem):
                        result.failed += 1
                        complete = False
                        say(f"棋譜として読めない応答のため保存しません: {name}")
                        failed_again()
                        continue
                    try:
                        if refresh:
                            if data != dest.read_bytes():
                                _write_atomic(dest, data)  # 台帳が自動的に再取り込み
                                result.refreshed += 1
                            else:
                                unchanged.add(name)
                        else:
                            _write_atomic(dest, data)
                            result.downloaded += 1
                    except OSError as exc:
                        # 保存できない棋譜1つで回全体を止めない。続くようなら
                        # (ディスクが一杯など) 取得を重ねても無駄なので打ち切る。
                        result.failed += 1
                        complete = False
                        say(f"保存失敗 {name}: {exc}")
                        failed_again()
                        continue
                    failures = 0
                if complete and not result.aborted:
                    clean.add(day)

            # クラッシュ等で台帳に載る前のファイルが残っていないか
            has_uningested = any(
                conn.execute("SELECT 1 FROM source_files WHERE path = ?",
                             (str(f),)).fetchone() is None
                for f in mirror.glob("*.csa"))
        finally:
            conn.close()

        # --- 取り込み (唯一の書き込み) ---
        if result.downloaded or result.refreshed or has_uningested:
            result.ingest = ingest_folder(db_path, mirror)

        # --- 後始末: 台帳statusに応じて削除/保持 ---
        stalled: dict[date, list[str]] = {}     # 止まっていると見なした棋譜
        conn = open_read_only(db_path)
        try:
            for f in sorted(mirror.glob("*.csa")):
                row = conn.execute(
                    "SELECT status FROM source_files WHERE path = ?",
                    (str(f),)).fetchone()
                status = row[0] if row else None
                if status in _DELETE_STATUSES:
                    f.unlink()
                    result.deleted += 1
                elif status == "unfinished":
                    result.kept_unfinished += 1
                    # 一覧では終局済みなのに未終局のまま残った棋譜 (この回の
                    # 一覧に載っていた分だけ追う)。
                    day = day_of.get(f.name)
                    if day is None:
                        pass
                    elif (f.name in unchanged
                          and (today - day).days >= STALLED_AFTER_DAYS):
                        # 対局が確実に終わっている時点で取り直しても同じ中身
                        # = サーバー側で止まっている。この棋譜のためには、
                        # 日付を控えに残さない。
                        stalled.setdefault(day, []).append(f.name)
                    else:
                        # まだ書き足されるかもしれない (この回は取り直せ
                        # なかった・変わった・対局からまだ間が無い)。
                        clean.discard(day)
                elif status == "error":
                    result.kept_error += 1
                # status None (未取り込み) は次サイクルに委ねて保持
        finally:
            conn.close()
        for day, names in sorted(stalled.items()):
            if day in pending_before and day in clean:
                say(f"{day} の未終局の棋譜は、取り直しても変わらないので"
                    f"追うのをやめます: {', '.join(names)}")
    finally:
        left = set(scan) - clean
        result.pending_days = len(left)
        _save_pending_days(mirror, left)

    say(result.summary())
    return result
