"""Incremental kifu-folder ingestion into the precedent database."""

from __future__ import annotations

import array
import calendar
import hashlib
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import analysis, csa, kif
from .db import open_for_write, resolve_db_path

log = logging.getLogger("kifudb.ingest")

KIFU_SUFFIXES = {".csa", ".kif", ".kifu"}

# 棋譜パーサ (csa.py / kif.py) の版。読める棋譜の範囲を広げたら上げる —
# 旧版で error になった台帳行が、ファイルが変わっていなくても1回だけ
# 読み直される (.sfen の _IMPORT_VERSION と同じ考え方)。版の記録が無い
# DB は1扱い。2 = KIFの分岐記号 '+' と「反則負け」のまで行。
PARSER_VERSION = 2

# 出典判定は「配布できる公開棋譜である」ことの証明として使う (公開/プライベート
# の振り分け) ため、接頭辞だけでなくサーバー・大会の命名構造まで要求する —
# 接頭辞一致だけでは私的なファイル名 (例 'dr2_研究メモ.kif') が偶然マッチして
# 公開DBへ紛れ込む余地がある。全1,080,482件の実eventで一致を検証済み。
# - floodgate:  wdoor+<棋戦>+<先手>+<後手>+<開始時刻14桁>。テスト対局室も
#               含めてすべて floodgate 扱い (アーカイブとURL規則が同一のため)
# - WCSC/WCSO:  ライブ配信名は wcscNN/wcsoNN + 区切り (+ か _)。
#               CSA公式棋譜集の配布名 (WCSC33〜36の
#               WCSC36-U7-nshogi-478shogi 等) も認識する。
#               WCSO は2020年オンライン開催 (=第30回)。例外: WCSC28決勝の
#               回次欠落形式 (WCSC_F1_...)
# - 電竜戦:     <大会接頭辞>+...+<開始時刻14桁>。接頭辞は dr<数字> で始まる
#               もの (将来の大会名への余裕) か、既知の変則接頭辞
#               (獅子王戦・後援大会等 → query.py の解決表)
# - ShogiZone:  shogizone+<対局条件>+<先手>+<後手>+<開始時刻14桁>
#               (floodgate と同じ形。'+' 区切りで5個以上まで要求する)
_TS_TAIL_RE = re.compile(r"\+\d{14}$")
_WCSC_EVENT_RE = re.compile(r"^wcs[co]\d+[+_]|^wcsc_f\d", re.I)
# CSA公式棋譜集のファイル名。33回以降で従来の +/_ 区切りとは
# 別に使われている形式。
# 対局者名自体に '-' を含む例 (ponkotsu-test) があるため末尾を固定個数には
# 分割せず、大会番号・予選区分(U/L)/決勝(F)・回戦・2名以上の構造だけを要求する。
_WCSC_OFFICIAL_FILE_RE = re.compile(
    r"^wcsc\d+-[ulf]\d+-.+-.+$", re.I)
_DR_PREFIX_RE = re.compile(r"^dr\d", re.I)


def date_sort_key(started_at: str) -> int:
    """'YYYY-MM-DD HH:MM:SS' -> minutes since epoch (UTC), 0 if unknown.

    Must stay consistent with the SQL expression used in the v2->v3
    migration: strftime('%s', started_at) / 60.
    """
    try:
        return calendar.timegm(time.strptime(started_at,
                                             "%Y-%m-%d %H:%M:%S")) // 60
    except (ValueError, TypeError):
        return 0


def detect_source(event_or_name: str) -> str:
    event = event_or_name
    if event.lower().startswith("wdoor+") and _TS_TAIL_RE.search(event):
        return "floodgate"
    if (event.lower().startswith("shogizone+") and _TS_TAIL_RE.search(event)
            and len(event.split("+")) >= 5):
        return "shogizone"
    if _WCSC_EVENT_RE.match(event) or _WCSC_OFFICIAL_FILE_RE.match(event):
        return "wcsc"
    if _TS_TAIL_RE.search(event):
        prefix = event.split("+", 1)[0]
        if _DR_PREFIX_RE.match(prefix):
            return "denryusen"
        # 接頭辞が 'dr\d' でない電竜戦 (獅子王戦=shishio3、後援大会=donou3、
        # 実験対局=drjikken 等) は、URL解決表で拾えれば denryusen とする。
        from .query import _denryusen_tournament
        if _denryusen_tournament(event):
            return "denryusen"
    return "other"


def _buoy_designated(event: str) -> "tuple[int, str | None]":
    """buoy対局の指定手順の手数を event名から得る (棋譜コメントの代替)。

    shogi-server の buoy対局名は指定手順の手数 N を含む:
        <大会>+buoy_<局面名>_<N>_<先手>_<後手>-<持時間>-<f>+<先手>+<後手>+<時刻>
    N = サーバーが事前に並べた手数 (棋譜内の「'buoy game starting with N
    moves」コメントと同義。実ファイル10,200件で両者の一致を確認済み)。
    一次情報はコメント (rec.buoy_moves) で、本関数はコメントを持たない
    経路 (既存DBの移行) 用。戻り値: (N, 表示用の回戦名)。
    buoyでない・Nが無い場合は (0, None)。"""
    parts = event.split("+")
    if len(parts) < 5 or not parts[1].startswith("buoy_"):
        return 0, None
    buoy, black, white = parts[1], parts[2], parts[3]
    idx = buoy.rfind(f"_{black}_{white}-")
    head = buoy[:idx] if idx > 0 else buoy
    for seg in reversed(head.split("_")):
        if seg.isdigit():
            return int(seg), _round_label(head)
    return 0, _round_label(head)


def _round_label(head: str) -> str:
    """buoy名から表示用の回戦名を作る (先後入替の bottom/top は同一視)。"""
    label = head[len("buoy_"):] if head.startswith("buoy_") else head
    return re.sub(r"-(?:bottom|top)(?=_\d+$|$)", "", label)


def _ensure_designated_game(conn: sqlite3.Connection, event: str, label: str,
                            buoy_ply: int, rec, source: str,
                            touched_keys: set) -> None:
    """指定手順を「擬似対局」として1回だけ登録・索引する。

    .sfen の課題局面 (sfen_ingest.py) と同型: 同じ指定局面を戦う全対局の
    共通手順は、この擬似対局1行だけが背負う。前例一覧では終局理由
    「指定局面」の行として見え、勝敗は持たない (result NULL) ので勝率にも
    入らない。重複排除キーは指定手順の内容ハッシュ — 同じ回戦の対局は
    buoy名 (先後入替の bottom/top 等) が違っても同一の指定局面なので、
    名前でなく手順そのもので1つにまとめる (実データ621組の bottom/top
    ペア全てで手順の完全一致を確認済み)。"""
    prefix = array.array("H", rec.moves[:buoy_ply]).tobytes()
    digest = hashlib.blake2b(
        prefix + (rec.initial_sfen or "").encode(), digest_size=4).hexdigest()
    pseudo_event = f"{event.split('+', 1)[0]}+{digest}#指定局面"
    keys = rec.sfen_keys[:buoy_ply + 1]
    # 指定手順自身のハンドシェイク (初期局面に戻る前置き) はさらに除外。
    # 手順全体が初期局面に戻るだけなら、索引すべき区間が無いので登録しない。
    p_start = 0
    for ply in range(len(keys) - 1, 0, -1):
        if keys[ply] == keys[0]:
            p_start = ply
            break
    if p_start >= buoy_ply:
        return
    cursor = conn.execute(
        "INSERT OR IGNORE INTO games (event, source, started_at, black_name, "
        "white_name, result, end_reason, ply_count, initial_sfen, moves) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (pseudo_event, source, rec.start_time,
         label or f"指定{buoy_ply}手",
         "(指定手順)", None, "designated", buoy_ply, rec.initial_sfen,
         prefix))
    if cursor.rowcount == 0:
        return  # 同じ指定局面の別対局が登録済み
    game_id = cursor.lastrowid
    sort_key = date_sort_key(rec.start_time)
    rows = []
    for ply in range(p_start, buoy_ply + 1):
        next_move = rec.moves[ply] if ply < buoy_ply else 0
        rows.append((keys[ply], sort_key, game_id, ply, next_move))
        touched_keys.add(keys[ply])
    conn.executemany(
        "INSERT OR IGNORE INTO position_games VALUES (?,?,?,?,?)", rows)


# WCSC/WCSO の event から「大会」と「回戦」を取り出す (日付復元用)。
_WCSC_EDITION_RE = re.compile(r"^(WCS[CO]\d+)", re.I)
_WCSC_ROUND_RE = re.compile(r"^WCS[CO]\d+[_+]([A-Za-z]+\d+)", re.I)


def _wcsc_round_key(event: str) -> str | None:
    m = _WCSC_ROUND_RE.match(event)
    return m.group(1).upper() if m else None


def _recover_wcsc_date(conn: sqlite3.Connection, event: str) -> str | None:
    """時刻を持たない大会対局の「日付」を同大会の他対局から復元する。

    完全にデータ駆動: 同じ棋譜集合を取り込めば誰でも同じ結果になる。
    優先順位は 同大会・同回戦 → 同大会・同フェーズ(L*/F*等) → 同大会 の
    最小日付。時刻は捏造せず、呼び出し側で 00:00:00 を付す。
    """
    m = _WCSC_EDITION_RE.match(event)
    if not m:
        return None
    edition = m.group(1)
    rows = conn.execute(
        "SELECT event, started_at FROM games "
        "WHERE source='wcsc' AND event LIKE ? "
        "AND started_at IS NOT NULL AND started_at != ''",
        (edition + "%",)).fetchall()
    if not rows:
        return None
    round_key = _wcsc_round_key(event)
    same_round = [sa[:10] for ev, sa in rows if round_key and _wcsc_round_key(ev) == round_key]
    if same_round:
        return min(same_round)
    phase = round_key[0] if round_key else None
    same_phase = [sa[:10] for ev, sa in rows
                  if phase and (_wcsc_round_key(ev) or "")[:1] == phase]
    if same_phase:
        return min(same_phase)
    return min(sa[:10] for _ev, sa in rows)


def _backfill_missing_dates(conn: sqlite3.Connection) -> int:
    """開始日時が無い大会対局に、復元した日付 + 00:00:00 を補う。

    大会棋譜には稀に時刻情報を持たない対局がある (WCSCの一部予選リーグ等)。
    日付不明のままだと sort_key=0 で時系列ソートの最古に沈むため、日付だけを
    復元して他対局と正しい順序で並ぶようにする。時刻(00:00:00)は「不明」を表す
    センチネルで、表示もしない。sort_key は date_sort_key と同じ規則で
    position_games にも反映する。"""
    undated = conn.execute(
        "SELECT game_id, event, initial_sfen, moves FROM games "
        "WHERE source='wcsc' AND (started_at IS NULL OR started_at = '')"
    ).fetchall()
    fixed = 0
    for game_id, event, initial_sfen, moves_blob in undated:
        date = _recover_wcsc_date(conn, event)
        if not date:
            continue
        started_at = f"{date} 00:00:00"
        conn.execute("UPDATE games SET started_at = ? WHERE game_id = ?",
                     (started_at, game_id))
        _update_game_sort_keys(conn, game_id, initial_sfen, moves_blob,
                               date_sort_key(started_at))
        fixed += 1
    return fixed


def _update_game_sort_keys(conn: sqlite3.Connection, game_id: int,
                           initial_sfen: str | None, moves_blob: bytes,
                           sort_key: int) -> None:
    """1対局分の position_games.sort_key を主キー参照だけで更新する。

    position_games には game_id 単独の索引が無く、game_id 条件だけの UPDATE は
    全表スキャンになる (統合DBでは1億行超で数分かかる)。対局の指し手を再生して
    各手数の position_key を復元し、完全な主キー (position_key, 旧sort_key=0,
    game_id, ply) で1行ずつ狙い撃ちする。索引から除外された手数 (ハンドシェイク
    等) の行は存在せず、0行更新になるだけで無害。"""
    from .board import Position, apply_move16
    pos = Position()
    try:
        if initial_sfen:
            pos.set_sfen(initial_sfen)
        else:
            pos.set_hirate()
        keys = [pos.position_key()]
        moves = array.array("H")
        moves.frombytes(moves_blob)
        for code in moves:
            apply_move16(pos, code)
            keys.append(pos.position_key())
    except (ValueError, KeyError, TypeError) as exc:
        # 再生に失敗しても取り込み全体は止めない (sort_key=0 のまま残る)。
        log.warning("sort_key backfill: replay failed for game %d: %s",
                    game_id, exc)
        return
    conn.executemany(
        "UPDATE position_games SET sort_key = ? "
        "WHERE position_key = ? AND sort_key = 0 AND game_id = ? AND ply = ?",
        [(sort_key, key, game_id, ply) for ply, key in enumerate(keys)])


class IngestStats:
    def __init__(self) -> None:
        self.scanned = 0
        self.added = 0
        self.skipped_unchanged = 0
        self.unfinished = 0
        self.empty = 0
        self.duplicates = 0
        self.errors = 0
        self.error_files: list[str] = []   # "<ファイル名> (<理由>)"、先頭のみ保持

    def record_error(self, path: Path, message: str) -> None:
        self.errors += 1
        log.warning("error: %s (%s)", path.name, message)
        if len(self.error_files) < 100:
            self.error_files.append(f"{path.name} ({message})")

    def summary(self) -> str:
        return (f"scanned={self.scanned} added={self.added} "
                f"unchanged={self.skipped_unchanged} unfinished={self.unfinished} "
                f"aborted={self.empty} duplicates={self.duplicates} "
                f"errors={self.errors}")

    def summary_ja(self) -> str:
        """GUI向けの要約。0件の項目は省く。"""
        parts = [f"確認 {self.scanned}件", f"追加 {self.added}局"]
        for count, label in ((self.skipped_unchanged, "登録済み"),
                             (self.unfinished, "未終局"),
                             (self.empty, "不成立"),
                             (self.duplicates, "重複"),
                             (self.errors, "エラー")):
            if count:
                parts.append(f"{label} {count}件")
        return " / ".join(parts)


def ingest_folder(db_path: str | Path, folder: str | Path,
                  batch_size: int = 500,
                  pv_max_moves: int = 255,
                  progress=None, file_filter=None,
                  cache_mb: int = 256) -> IngestStats:
    """Scan `folder` recursively and add finished games not yet in the DB.

    Safe to re-run: unchanged files are skipped via the source_files ledger,
    unfinished/errored files are retried once their size or mtime changes.
    Errored files are also retried once after a parser upgrade
    (PARSER_VERSION), even if unchanged.
    `file_filter(path)` を渡すと True のファイルだけを対象にする
    (公開/プライベートの振り分け取り込みに使う)。
    """
    folder = Path(folder)
    # 取り込み先を必ずログに残す (素の名前は data/ に解決される)
    log.info("database: %s", resolve_db_path(db_path))
    conn = open_for_write(db_path, cache_mb=cache_mb)
    stats = IngestStats()

    # 旧バージョンが 'wdoor' と分類したレコードを floodgate に正規化する。
    migrated = conn.execute(
        "UPDATE games SET source='floodgate' WHERE source='wdoor'").rowcount
    if migrated:
        conn.commit()
        log.info("migrated %d games: source 'wdoor' -> 'floodgate'", migrated)

    files = sorted(p for p in folder.rglob("*")
                   if p.suffix.lower() in KIFU_SUFFIXES and p.is_file()
                   and (file_filter is None or file_filter(p)))
    total = len(files)
    log.info("found %d kifu files under %s", total, folder)

    # 現行パーサより前に error になった行は台帳に無いものとして扱い、読み直す
    ledger = {path: (size, mtime_ns) for path, size, mtime_ns in conn.execute(
        "SELECT path, file_size, file_mtime_ns FROM source_files "
        "WHERE NOT (status = 'error' AND ingested_at < ?)",
        (_parser_upgraded_at(conn),))}

    touched_keys: set[int] = set()
    started = time.time()
    in_batch = 0

    for index, path in enumerate(files, 1):
        stats.scanned += 1
        if progress and index % 100 == 0:
            progress(index, total)
        st = path.stat()
        key = str(path)
        if ledger.get(key) == (st.st_size, st.st_mtime_ns):
            stats.skipped_unchanged += 1
            continue

        status, detail, game_id = _ingest_file(conn, path, touched_keys, stats,
                                               pv_max_moves)
        conn.execute(
            "INSERT OR REPLACE INTO source_files "
            "(path, file_size, file_mtime_ns, status, detail, game_id) "
            "VALUES (?,?,?,?,?,?)",
            (key, st.st_size, st.st_mtime_ns, status, detail, game_id))
        in_batch += 1

        if in_batch >= batch_size:
            _refresh_stats(conn, touched_keys)
            conn.commit()
            in_batch = 0
            log.info("progress %d/%d (%s)", index, total, stats.summary())

    _refresh_stats(conn, touched_keys)
    backfilled = _backfill_missing_dates(conn)
    if backfilled:
        log.info("recovered dates for %d undated tournament game(s) "
                 "from sibling games", backfilled)
    conn.commit()
    # WALを本体へ畳み、-wal/-shm をほぼ空に戻す。残った -wal をユーザが
    # 手で消して直近の取り込みを失う事故を防ぐ。読み取り接続が同時に
    # 開いているときは畳める分だけ畳む (ベストエフォート、次回に持ち越し)。
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError:
        pass
    conn.close()
    log.info("done in %.1fs: %s", time.time() - started, stats.summary())
    return stats


def _parser_upgraded_at(conn: sqlite3.Connection) -> str:
    """このDBが現行の PARSER_VERSION を使い始めた時刻 (台帳と同じUTC表記)。

    これより前に記録された error 行が「旧パーサで読めなかった」行。読み直した
    行は INSERT OR REPLACE で記録時刻が新しくなるので、二度目は無い。判定が
    フォルダ単位でなく行単位なので、版が上がった後に別フォルダを先に取り
    込んでも、残りのフォルダの error 行は次にそのフォルダを取り込むときに
    漏れなく読み直される。"""
    row = conn.execute(
        "SELECT value FROM meta WHERE key='parser_version'").fetchone()
    try:
        current = int(row[0]) if row else 1
    except ValueError:
        current = 1
    if current < PARSER_VERSION:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('parser_version', ?)",
                     (str(PARSER_VERSION),))
        conn.execute("INSERT OR REPLACE INTO meta "
                     "VALUES ('parser_upgraded_at', datetime('now'))")
        conn.commit()
    row = conn.execute(
        "SELECT value FROM meta WHERE key='parser_upgraded_at'").fetchone()
    return row[0] if row else ""


def _ingest_file(conn: sqlite3.Connection, path: Path,
                 touched_keys: set, stats: IngestStats,
                 pv_max_moves: int = 255):
    try:
        raw = path.read_bytes()
        if path.suffix.lower() in (".kif", ".kifu"):
            rec = kif.parse_kif(kif.decode_kif_bytes(raw), source_name=path.name)
        else:
            rec = csa.parse_csa(csa.decode_bytes(raw), source_name=path.name)
    except (csa.CsaParseError, OSError) as exc:
        stats.record_error(path, str(exc))
        return "error", str(exc), None
    except Exception as exc:  # noqa: BLE001 - パース段階の想定外例外を隔離
        stats.record_error(path, f"{type(exc).__name__}: {exc}")
        return "error", f"{type(exc).__name__}: {exc}", None

    # パース後のDB書き込みも、想定外の例外はこの1ファイルだけ error にして
    # 続行する (利用者環境固有の壊れた棋譜など、事前に想定しきれない不良への
    # 最終防衛)。書き込みは「危険な計算をすべて先に済ませてから INSERT する」
    # 順序 (_store_record) なので、ここが例外で抜けても中途半端な行は残らない。
    # SQLiteのトランザクション制御には手を出さない (Python版差の副作用回避)。
    try:
        return _store_record(conn, path, rec, touched_keys, stats, pv_max_moves)
    except Exception as exc:  # noqa: BLE001 - 1ファイルの不良で全体を止めない
        stats.record_error(path, f"{type(exc).__name__}: {exc}")
        return "error", f"{type(exc).__name__}: {exc}", None


_WCSC_ALIAS_TIME_TOLERANCE = timedelta(seconds=2)


def _wcsc_time_bounds(started_at: str) -> tuple[str, str] | None:
    """WCSCの配信版と公式版の記録時刻差を吸収する。

    WCSC33の実データに、全指し手が同一で開始時刻だけ1秒異なる
    1局がある。2秒より広げず、初期局面・全指し手の完全一致も別途
    必須にすることで、同時刻帯の別対局を誤統合しない。
    """
    try:
        value = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    lo = value - _WCSC_ALIAS_TIME_TOLERANCE
    hi = value + _WCSC_ALIAS_TIME_TOLERANCE
    fmt = "%Y-%m-%d %H:%M:%S"
    return lo.strftime(fmt), hi.strftime(fmt)


def _find_wcsc_alias(conn: sqlite3.Connection, event: str, started_at: str,
                     initial_sfen: str | None, moves_blob: bytes):
    """Return the opposite-form row for the same WCSC game, if unambiguous."""
    bounds = _wcsc_time_bounds(started_at)
    edition_match = _WCSC_EDITION_RE.match(event)
    if bounds is None or edition_match is None:
        return None
    edition = edition_match.group(1).lower()
    incoming_official = bool(_WCSC_OFFICIAL_FILE_RE.match(event))
    rows = conn.execute(
        "SELECT game_id, event, started_at, black_name, white_name, "
        "       result, end_reason "
        "FROM games "
        "WHERE source='wcsc' AND started_at BETWEEN ? AND ? "
        "  AND COALESCE(initial_sfen, '') = ? AND moves = ?",
        (bounds[0], bounds[1], initial_sfen or "", moves_blob)).fetchall()
    candidates = []
    for row in rows:
        other_edition = _WCSC_EDITION_RE.match(row[1])
        if other_edition is None or other_edition.group(1).lower() != edition:
            continue
        # 公式アーカイブ名とライブ観戦名の間だけを統合する。
        # 同形式の複数局は、全指し手が偶然同じでも別局の可能性がある。
        if bool(_WCSC_OFFICIAL_FILE_RE.match(row[1])) == incoming_official:
            continue
        candidates.append(row)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        log.warning("ambiguous WCSC alias, kept separately: %s", event)
    return None


def _replace_game_sort_key(conn: sqlite3.Connection, game_id: int,
                           keys: list[int], old_sort_key: int,
                           new_sort_key: int) -> None:
    """Change one game's indexed time without scanning position_games."""
    if old_sort_key == new_sort_key:
        return
    conn.executemany(
        "UPDATE position_games SET sort_key = ? "
        "WHERE position_key = ? AND sort_key = ? AND game_id = ? AND ply = ?",
        [(new_sort_key, key, old_sort_key, game_id, ply)
         for ply, key in enumerate(keys)])


def _merge_wcsc_alias(conn: sqlite3.Connection, event: str, rec,
                      moves_blob: bytes, analysis_blobs,
                      touched_keys: set) -> int | None:
    """Merge official/live representations while retaining their best metadata.

    Identity is deliberately strict: same WCSC edition, opposite filename
    forms, start times within two seconds, identical initial position and
    identical complete move sequence.  The live representation supplies the
    viewer event id and explicit server result; the official archive supplies
    human-readable player names.  No position row is inserted or deleted.
    """
    existing = _find_wcsc_alias(
        conn, event, rec.start_time, rec.initial_sfen, moves_blob)
    if existing is None:
        return None
    (game_id, old_event, old_started_at, old_black, old_white,
     old_result, old_reason) = existing
    incoming_official = bool(_WCSC_OFFICIAL_FILE_RE.match(event))

    if incoming_official:
        # Existing row is the live representation.  Keep its URL-bearing id,
        # explicit result/reason and server timestamp; take display names from
        # the official archive.
        new_event = old_event
        new_started_at = old_started_at
        new_black = rec.black_name or old_black
        new_white = rec.white_name or old_white
        new_result = old_result
        new_reason = old_reason
    else:
        # Existing row is the official representation.  Upgrade it in place so
        # source_files and every position row retain the same game_id.
        new_event = event
        new_started_at = rec.start_time
        new_black = old_black or rec.black_name
        new_white = old_white or rec.white_name
        new_result = rec.result
        new_reason = rec.end_reason

    collision = conn.execute(
        "SELECT game_id FROM games WHERE event = ? AND game_id != ?",
        (new_event, game_id)).fetchone()
    if collision is not None:
        log.warning("WCSC alias event already belongs to another row: %s",
                    new_event)
        return None

    conn.execute(
        "UPDATE games SET event=?, started_at=?, black_name=?, white_name=?, "
        "result=?, end_reason=? WHERE game_id=?",
        (new_event, new_started_at, new_black, new_white,
         new_result, new_reason, game_id))
    _replace_game_sort_key(
        conn, game_id, rec.sfen_keys, date_sort_key(old_started_at),
        date_sort_key(new_started_at))
    if old_result != new_result:
        touched_keys.update(rec.sfen_keys)

    # Live analysis is preferred when both forms contain it.  If only the
    # official file has analysis, retain it instead of discarding useful data.
    if analysis_blobs is not None:
        has_existing = conn.execute(
            "SELECT 1 FROM game_analysis WHERE game_id = ?", (game_id,)
        ).fetchone() is not None
        if not incoming_official or not has_existing:
            conn.execute("INSERT OR REPLACE INTO game_analysis VALUES (?,?,?)",
                         (game_id, analysis_blobs[0], analysis_blobs[1]))
    return game_id


def _store_record(conn: sqlite3.Connection, path: Path, rec,
                  touched_keys: set, stats: IngestStats,
                  pv_max_moves: int):
    """パース済みレコードをDBへ書き込む。

    array packing 等「例外を投げ得る計算」はすべて最初の INSERT より前に
    済ませる。こうすると _ingest_file 側の except で抜けても games 行が
    中途半端に残らない (SAVEPOINTに頼らずに部分書き込みを防ぐ)。"""
    if not rec.finished:
        if not rec.moves:
            # Header-only record: the game never started (e.g. one side
            # failed to connect and the server closed the game).
            stats.empty += 1
            log.info("aborted game (no moves), skipped: %s", path.name)
            return "empty", "no moves", None
        stats.unfinished += 1
        log.info("no result recorded (%d moves), skipped: %s",
                 len(rec.moves), path.name)
        return "unfinished", f"{len(rec.moves)} moves, no result", None
    for warning in rec.parse_warnings:
        log.warning("%s: %s", path.name, warning)

    # --- 例外を投げ得る計算 (array packing 等) は INSERT より前に済ませる ---
    # ここで壊れた棋譜が弾かれても、まだ何も書き込んでいないので部分行が残らない。
    moves_blob = array.array("H", rec.moves).tobytes()
    analysis_blobs = None
    if rec.has_analysis:
        pvs = ([pv[:pv_max_moves] for pv in rec.pvs] if pv_max_moves < 255
               else rec.pvs)
        analysis_blobs = (analysis.encode_evals(rec.evals),
                          analysis.encode_pvs(pvs))

    event = rec.event or path.stem
    source = detect_source(event)
    # 公式配布CSAには、$EVENT が一意な対局IDではなく「第36回…二次予選7回戦」
    # のような大会・回戦名だけのものがある。一方、配布ファイル名は大会番号・
    # 回戦・対局者を含む一意な正式名である。内容側で出典を判定できず、ファイル名
    # 側では判定できる場合は、出典と重複排除キーの双方に正式ファイル名を使う。
    # GUIの公開/プライベート振り分けも同じ detect_source(path.stem) を使うため、
    # 事前振り分けとDB内のsourceが一致する。
    if source == "other":
        filename_source = detect_source(path.stem)
        if filename_source != "other":
            event = path.stem
            source = filename_source
    if source == "other":
        # 私的棋譜の event はファイル名語幹で、公開棋譜と違い一意性の保証が
        # ない (別フォルダの「対局1.kif」同士が別対局、はありがち)。指し手
        # 内容のハッシュを重複排除キーに含め、同名別対局は両方登録し、
        # 同一内容の複製だけを弾く。ハッシュは内容から決定的に決まるので、
        # DBから復元した棋譜の再取り込みでも同じ event になり二重登録しない。
        content = moves_blob + (rec.initial_sfen or "").encode()
        suffix = "#" + hashlib.blake2b(content, digest_size=4).hexdigest()
        if not event.endswith(suffix):
            event += suffix

    # WCSC33以降は、同じ対局に「公式棋譜集のハイフン名」と
    # 「観戦ページ用の日時入り名」がある。event だけでは別局になるため、
    # 強い同一性条件で既存行と統合する。ライブ版の event と終局情報を
    # 残すことでURLと反則側の明示情報を保ち、公式版の表示名を使う。
    if source == "wcsc":
        merged = _merge_wcsc_alias(
            conn, event, rec, moves_blob, analysis_blobs, touched_keys)
        if merged is not None:
            stats.duplicates += 1
            log.info("same WCSC game, metadata merged: %s", path.name)
            return "duplicate", "same WCSC game; metadata merged", merged

    # --- ここから DB 書き込み (以降は例外を投げ得る計算を挟まない) ---
    cursor = conn.execute(
        "INSERT OR IGNORE INTO games "
        "(event, source, started_at, black_name, white_name, result, "
        " end_reason, ply_count, initial_sfen, moves) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (event, source, rec.start_time, rec.black_name,
         rec.white_name, rec.result, rec.end_reason, len(rec.moves),
         rec.initial_sfen, moves_blob))
    if cursor.rowcount == 0:
        stats.duplicates += 1
        log.info("duplicate, skipped: %s", path.name)
        row = conn.execute(
            "SELECT game_id FROM games WHERE event = ?", (event,)).fetchone()
        return "duplicate", None, row[0] if row else None
    game_id = cursor.lastrowid

    if analysis_blobs is not None:
        conn.execute("INSERT OR REPLACE INTO game_analysis VALUES (?,?,?)",
                     (game_id, analysis_blobs[0], analysis_blobs[1]))

    # 電竜戦buoy等の「初期局面に戻る前置き手順(ハンドシェイク)」を索引から除外する。
    # 例: 開始4手が玉の往復 (5i5h 5a5b 5h5i 5b5a) で平手に戻り、その後に実戦。
    # 初期局面へ完全に戻るのは実質この種の無効手順だけなので、初期局面が
    # 再出現する最後の ply までを前置きとみなし、そこから索引する。ply番号は
    # 元のまま (moves 本体も完全保持) なのでビューアの手数アンカーはズレない。
    keys = rec.sfen_keys
    n_moves = len(rec.moves)
    start_ply = 0
    for ply in range(len(keys) - 1, 0, -1):
        if keys[ply] == keys[0]:
            start_ply = ply
            break
    # buoy対局 (TSEC指定局面・本戦入札等) は、サーバーが事前に並べた指定手順
    # を対局本体の索引から外し、代わりに「指定手順」擬似対局として1回だけ
    # 索引する — 指定局面までの手はこの対局のエンジンが選んだ手ではなく、
    # そのまま数えると序盤統計が汚れるため (.sfenの課題局面と同じ扱い)。
    # 手数の一次情報は棋譜内コメント (rec.buoy_moves)、無ければbuoy名のN。
    name_ply, buoy_label = _buoy_designated(event)
    buoy_ply = getattr(rec, "buoy_moves", 0) or name_ply
    if buoy_ply > start_ply:
        if buoy_ply <= n_moves:
            # 指定手順を完全に含む場合のみ擬似対局を作る (途中で切れた棋譜
            # から作ると不完全な手順が別ハッシュで登録されてしまう)
            _ensure_designated_game(conn, event, buoy_label, buoy_ply, rec,
                                    source, touched_keys)
        # 指定局面ちょうどで終局した対局 (buoy_ply == n_moves) は終局行のみ、
        # 指定手順の途中で切れた対局は最終局面の行のみが索引される
        start_ply = min(buoy_ply, n_moves)
    rows = []
    sort_key = date_sort_key(rec.start_time)
    for ply in range(start_ply, len(keys)):
        position_key = keys[ply]
        next_move = rec.moves[ply] if ply < n_moves else 0
        rows.append((position_key, sort_key, game_id, ply, next_move))
        touched_keys.add(position_key)
    conn.executemany(
        "INSERT OR IGNORE INTO position_games VALUES (?,?,?,?,?)", rows)
    stats.added += 1
    return "ok", None, game_id


def _refresh_stats(conn: sqlite3.Connection, touched_keys: set) -> None:
    """Recompute stats for touched positions from position_games.

    Rows are kept only for positions reached by 2 or more games; singleton
    positions (the vast majority) are aggregated on the fly at query time.
    Recomputing from position_games keeps the table correct under
    incremental updates regardless of this pruning.
    """
    if not touched_keys:
        return
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS touched (k INTEGER PRIMARY KEY)")
    conn.execute("DELETE FROM touched")
    conn.executemany("INSERT OR IGNORE INTO touched VALUES (?)",
                     [(k,) for k in touched_keys])
    conn.execute("DELETE FROM position_stats "
                 "WHERE position_key IN (SELECT k FROM touched)")
    conn.execute(
        "INSERT INTO position_stats "
        "SELECT pg.position_key, pg.next_move, COUNT(*), "
        "       SUM(g.result IS 1), SUM(g.result IS 2), SUM(g.result IS 0) "
        "FROM position_games pg JOIN games g USING (game_id) "
        "WHERE pg.position_key IN "
        "      (SELECT position_key FROM position_games "
        "       WHERE position_key IN (SELECT k FROM touched) "
        "       GROUP BY position_key HAVING COUNT(*) >= 2) "
        "GROUP BY pg.position_key, pg.next_move")
    touched_keys.clear()
