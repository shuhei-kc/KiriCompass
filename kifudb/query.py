"""Read-side precedent lookup: sfen -> candidate moves + precedent games."""

from __future__ import annotations

import array
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .analysis import decode_evals, decode_pvs
from .board import move16_to_usi, normalize_sfen_main, position_key_from_sfen
from .db import open_read_only, resolve_db_path

# 前例一覧の1ページあたりの件数 (GUI・CLI・APIのデフォルトを一元管理)
DEFAULT_PAGE_SIZE = 1000

# 絞り込みで使う既知の出典キー。これ以外は「その他」に分類される。
# 電竜戦はTSEC (指定局面戦中心の企画。序盤統計の意味が本戦と異なる) を
# 別キーに分ける。DBの source 列は 'denryusen' のままで、島表の計算時に
# event 接頭辞 (drNtsec) で細分する仮想キー — DB分割や再構築は不要。
KNOWN_SOURCES = ("floodgate", "wcsc", "denryusen", "denryusen_tsec",
                 "shogizone")

def is_tsec_event(event: str) -> bool:
    """電竜戦eventがTSEC (指定局面戦企画) のものか。

    判定は event接頭辞 drNtsec (dr1tsec1 のような変則も先頭一致で拾う)。
    SQL側 (_TSEC_SQL) と同じ判定であること。"""
    return bool(_TSEC_EVENT_RE.match(event))


def classified_source(source: str, event: str) -> str:
    """絞り込み用の出典キー (source列 + TSEC細分) を返す。"""
    if source == "denryusen" and is_tsec_event(event):
        return "denryusen_tsec"
    return source


# 島表 (出典→game_id 連続区間) の上で1つの出典として数える出典キーの組と、
# その島のキー。逐次更新で交互に入る出典を別々に数えると、更新のたびに島が
# 分かれて表が際限なく伸び、絞り込みのたびに全部をたどることになる。まとめて
# 数えれば、島が分かれるのは他の出典 (大会の棋譜など) を取り込んだときだけ。
# 島表だけの話で、DBの source 列・出典キー (KNOWN_SOURCES) は別々のまま。
#
# floodgate と ShogiZone を出典の絞り込みで分けないのは、決めたうえでのこと
# (2026-12-10。分けて見たい実用上の需要がそこまで無い + 分けると更新の仕方に
# よっては島が肥大化する)。この組から外す・「floodgate だけ」の枠や API の
# 引数を足す前に、DESIGN.md「出典の絞り込みは game_id の区間条件で行う」を
# 読むこと。
MERGED_ISLAND_SOURCES = ("floodgate", "shogizone")
MERGED_ISLAND_KEY = "floodgate+shogizone"
# 島表の形式の版。島の分類が変わったら上げる (保存してある古い島表を捨てて
# 作り直させる)。2 = 電竜戦TSECの細分、3 = MERGED_ISLAND_KEY の導入。
SOURCE_INTERVALS_FORMAT = 3


def island_source(source: str, event: str) -> str:
    """島表の上での出典キー (classified_source + MERGED_ISLAND_KEY) を返す。

    SQL側 (_ISLAND_SRC_SQL) と同じ分類であること。"""
    if source in MERGED_ISLAND_SOURCES:
        return MERGED_ISLAND_KEY
    return classified_source(source, event)

REASON_JA = {
    "toryo": "投了", "time_up": "時間切れ", "illegal_move": "反則負け",
    "illegal_action": "反則行為", "sennichite": "千日手",
    "oute_sennichite": "王手千日手", "jishogi": "持将棋",
    "kachi": "入玉宣言", "illegal_kachi": "宣言失敗",
    "hikiwake": "引き分け", "max_moves": "最大手数",
    "chudan": "中断", "matta": "待った", "uchifuzume": "打ち歩詰め",
    "oute_kaihimore": "王手放置", "tsumi": "詰み", "fuzumi": "不詰",
    "error": "エラー", "abnormal": "異常終了",
    # .sfen連続対局の擬似対局: 課題局面までの共通手順 (sfen_ingest.py)
    "task": "課題局面",
    # buoy対局の擬似対局: 指定局面までの事前手順 (ingest.py)
    "designated": "指定局面",
}


import re as _re

_TSEC_EVENT_RE = _re.compile(r"^dr\d{1,2}tsec", _re.I)

# SQLの島表計算で使う同義の判定式 (lower + GLOB。上のregexと一致させる)
_TSEC_SQL = ("(lower(event) GLOB 'dr[0-9]tsec*' "
             "OR lower(event) GLOB 'dr[0-9][0-9]tsec*')")
_CLASSIFIED_SRC_SQL = (f"CASE WHEN source='denryusen' AND {_TSEC_SQL} "
                       "THEN 'denryusen_tsec' ELSE source END")
# 島表用の分類式 (island_source と同じ分類)
_ISLAND_SRC_SQL = (
    "CASE WHEN source IN ("
    + ",".join(f"'{s}'" for s in MERGED_ISLAND_SOURCES)
    + f") THEN '{MERGED_ISLAND_KEY}' ELSE {_CLASSIFIED_SRC_SQL} END")

# 電竜戦: event接頭辞 → ビューアURLの大会ID (フォルダ)。
# 接頭辞は不規則で規則化できないもの (獅子王戦・後援大会・実験対局や、
# production の別綴り prod/prd 等) は明示表で対応し、規則的なもの
# (drNprd/drNprod/drNtsec/drNhdM/drNsakura) は _DENRYU_TOURNAMENT_RES で解決する。
# 表は tools/download_denryusen.py が実ダウンロードから生成する
# data/denryusen_prefix_map.txt を基にした (最頻フォルダを採用)。
_DENRYU_PREFIX_MAP = {
    "dr7tsec": "dr7_tsec7",      # TSEC7はフォルダ名が drN_tsec 規則から外れる
    "dr7prd": "dr7_prd",         # 第7回本戦はフォルダ名が drN_production でない
    "shishio3": "dr2_exhi2",     # 獅子王戦3
    "dr2ex2": "dr2_exhi2",
    "dr2long": "dr2_exhi1",      # 長時間エキシビション
    "donou3": "dr4_patronage_do3",  # 後援大会
    "drjikken": "dr4_sakura",    # 実験対局
    "dr1t4": "dr1_production",
    "dr1tsec1": "dr2_tsec",
}
_DENRYU_TOURNAMENT_RES = [
    (_re.compile(r"^dr(\d+)pro?d"), r"dr\1_production"),   # drNprd / drNprod
    (_re.compile(r"^dr(\d+)tsec"), r"dr\1_tsec"),
    (_re.compile(r"^dr(\d+)hd(\d+)"), r"dr\1_hardware\2"),
    (_re.compile(r"^dr(\d+)sakura"), r"dr\1_sakura"),
]

# 大会を跨いで掲載された対局の例外。棋譜の実体が接頭辞の示す大会に無く
# (dr2_tsec/kifufiles は404)、掲載先の大会ビューアでしか開けないもの。
_DENRYU_EVENT_OVERRIDES = {
    "dr2tsec+buoy_wakis1_t-1_27_suisho98_suisho99-300-2F"
    "+suisho98+suisho99+20210720231132": "dr2_exhi1",
}


def _denryusen_tournament(event: str) -> str | None:
    """電竜戦 event から大会ID (URLパス) を解決する。不明なら None。"""
    override = _DENRYU_EVENT_OVERRIDES.get(event)
    if override:
        return override
    prefix = event.split("+", 1)[0]
    if prefix in _DENRYU_PREFIX_MAP:
        return _DENRYU_PREFIX_MAP[prefix]
    for pattern, replacement in _DENRYU_TOURNAMENT_RES:
        if pattern.match(prefix):
            return pattern.sub(replacement, prefix)
    return None

_WCSC_EVENT_RE = _re.compile(r"^(wcsc|wcso)(\d+)", _re.I)


def _wcsc_tournament(event: str) -> tuple[str, int] | None:
    """event先頭から (種別, 回次) を返す。種別は 'wcsc' か 'wcso'(オンライン)。

    WCSO1 は2020年のオンライン開催 (実質 第30回) で、URLスラッグ・ファイル名
    ともに 'wcso1' 系を使うため 'wcsc' とは別扱いにする。
    """
    m = _WCSC_EVENT_RE.match(event)
    if m:
        return m.group(1).lower(), int(m.group(2))
    # WCSC28 決勝の一部 (F1〜F3) は配信ファイル名から回次番号が抜けており
    # (例: WCSC_F1_APR_MCB)、この形式は当該大会にのみ存在する。番号を補う。
    # URL側は event をそのまま /kifu/<event>.html に使うので改名は不要。
    if _re.match(r"^wcsc_f\d", event, _re.I):
        return "wcsc", 28
    return None


def _wcsc_url(event: str) -> str | None:
    """WCSC/WCSO の棋譜ビューアURL。回次ごとに配信元・パスが異なる。

    - 36回〜         : https://www.computer-shogi.org/live/wcscNN/html/<name>.html
                       (name は '+' を '_' に置換したフル名)
    - 33〜35回        : http://live4.computer-shogi.org/wcscNN/html/<event>.html
                       (event はフル名 '+' 区切りのまま)
    - 28〜32回        : http://live4.computer-shogi.org/wcscNN/kifu/<event>.html
                       (event は配信元の短縮名 'WCSC32_F7_YAN_TNK_1' 等)
    - WCSO1 (第30回)  : http://live4.computer-shogi.org/wcso1/kifu/<event>.html
    - 27回以前        : 個別棋譜ページ無し (非対応)
    """
    t = _wcsc_tournament(event)
    if t is None:
        return None
    kind, num = t
    # CSA公式棋譜集の配布名 (WCSC36-U7-nshogi-478shogi) からは、日時等を
    # 含むライブビューア側の対局IDを復元できない。推測URLを出さず、GUI側の
    # 棋譜コピー/ファイル表示フォールバックに任せる。
    if _re.match(r"^wcsc\d+-[ulf]\d+-", event, _re.I):
        return None
    if kind == "wcso":
        return f"http://live4.computer-shogi.org/wcso{num}/kifu/{event}.html"
    if num >= 36:
        return (f"https://www.computer-shogi.org/live/wcsc{num}"
                f"/html/{event.replace('+', '_')}.html")
    if num >= 33:
        return f"http://live4.computer-shogi.org/wcsc{num}/html/{event}.html"
    if num >= 28:
        return f"http://live4.computer-shogi.org/wcsc{num}/kifu/{event}.html"
    return None


def game_url(source: str, event: str, started_at: str = "",
             ply: int | None = None) -> str | None:
    """Public game-viewer URL for a stored game, when one exists.

    - floodgate/wdoor: https://wdoor.c.u-tokyo.ac.jp/shogi/x/YYYY/MM/DD/<event>.html
    - ShogiZone: https://shogizone.com/shogi/x/YYYY/MM/DD/<event>.html
      (floodgate と同じ形。日付は日本時間の開始日)
    - 電竜戦: https://denryu-sen.jp/denryusen/<tournament>/dist/#/<event>[/<ply>]
      (the viewer accepts a move-number anchor; tournament id needs mapping,
      e.g. event prefix 'dr5prd' -> path 'dr5_production')
    - WCSC: http://live4.computer-shogi.org/wcsc<NN>/html/<event>.html
      (WCSC26+ on live4; WCSC17-24 on live2; WCSC16 and older have no
      per-game pages — archives live at www2.computer-shogi.org/kifu/)
    """
    if "#指定局面" in event:
        return None  # 指定手順の擬似対局 (ingest.py) に対局ページは無い
    if source in ("floodgate", "wdoor") and started_at:
        date_dir = started_at[:10].replace("-", "/")
        return f"https://wdoor.c.u-tokyo.ac.jp/shogi/x/{date_dir}/{event}.html"
    if source == "shogizone" and started_at:
        date_dir = started_at[:10].replace("-", "/")
        return f"https://shogizone.com/shogi/x/{date_dir}/{event}.html"
    if source == "denryusen":
        tournament = _denryusen_tournament(event)
        if tournament is None:
            return None
        # 第1回本戦だけは SPA 以前の旧ビューア (単一HTML + '#<event>'、手数
        # アンカー無し)。新しい大会は dist/#/<event>/<ply> のSPAルート。
        # (dr1 は dist/ が 403、dist/denryusen_single.html が 200)
        if tournament.startswith("dr1_"):
            return (f"https://denryu-sen.jp/denryusen/{tournament}"
                    f"/dist/denryusen_single.html#{event}")
        anchor = f"/{ply}" if ply else ""
        return f"https://denryu-sen.jp/denryusen/{tournament}/dist/#/{event}{anchor}"
    if source == "wcsc":
        return _wcsc_url(event)
    return None


def tournament_label(source: str, event: str) -> str:
    """Short tournament id for display/post text.

    floodgate -> "floodgate", ShogiZone -> "ShogiZone", WCSC -> "WCSC35",
    電竜戦 -> "dr6_production" 等。
    """
    if source in ("floodgate", "wdoor"):
        return "floodgate"
    if source == "shogizone":
        return "ShogiZone"
    prefix = event.split("+", 1)[0]
    if source == "denryusen":
        return _denryusen_tournament(event) or prefix
    if source == "wcsc":
        # 短縮名(WCSC32_F7_...)・WCSO1・フル名すべてから大会名を取り出す。
        t = _wcsc_tournament(event)
        if t:
            kind, num = t
            return f"WCSO{num}" if kind == "wcso" else f"WCSC{num}"
        return prefix
    if source == "sfen":
        # .sfen連続対局はバッチ名 (event = '<バッチ名>#L0001' 等) を大会名扱いに
        return event.split("#", 1)[0]
    return source


@dataclass
class Candidate:
    usi: str
    game_count: int
    black_wins: int
    white_wins: int
    draws: int


@dataclass
class Precedent:
    game_id: int
    event: str
    source: str
    started_at: str
    black_name: str
    white_name: str
    next_move_usi: str          # "" if the game ended at this position
    result: int | None
    end_reason: str
    ply: int
    ply_count: int
    sort_key: int = 0           # keyset pagination cursor (see precedents_page)
    rank: int = 0               # 現在の絞り込み条件での新しい順の通し番号

    @property
    def url(self) -> str | None:
        return game_url(self.source, self.event, self.started_at, self.ply)


class PrecedentReader:
    """Read handle with a persistent connection.

    Reuse one instance for consecutive queries (USI engine, GUI): keeping
    the connection open preserves SQLite's page cache and the mmap window,
    which avoids sporadic slow lookups from cold reads — noticeable when
    the database lives on an external drive.

    Thread-safe: one instance may be shared across threads (the GUI queries
    from worker threads and the main thread). An RLock serializes all use
    of the underlying connection.
    """

    def __init__(self, db_path: str | Path) -> None:
        # 素の名前は data/ に解決してから保持する (db.resolve_db_path)。
        # 呼び出し側は db_path 属性で「同じDBか」を判定するため、表記揺れ
        # ('csa.db' と絶対パス) が別DB扱いにならないようここで正規化する。
        self.db_path = str(resolve_db_path(db_path))
        self.conn = open_read_only(db_path)
        self._lock = threading.RLock()
        self._intervals: "list[tuple[str, int, int]] | None" = None
        self._intervals_max_gid: int | None = None

    def _source_intervals(self) -> "list[tuple[str, int, int]]":
        """出典 → game_id 連続区間 (島) の一覧。キャッシュし、取り込みで
        game_id が伸びたら再計算する。

        取り込みは出典ごとにまとめて走るため、game_id は出典ごとの連続区間に
        まとまる (島の数は取り込みバッチ数程度)。この区間表を使うと出典の
        絞り込みを position_games の主キー列 (game_id) だけで判定でき、
        games への結合なしの索引走査になる。
        島の出典キーは island_source の分類 (MERGED_ISLAND_SOURCES は1つの
        キー MERGED_ISLAND_KEY にまとまる)。compute_source_intervals /
        extend_source_intervals と同じ形式。"""
        with self._lock:
            max_gid = self.conn.execute(
                "SELECT MAX(game_id) FROM games").fetchone()[0]
            if self._intervals is None or self._intervals_max_gid != max_gid:
                self._intervals = self.conn.execute(
                    "SELECT src, MIN(game_id), MAX(game_id) FROM "
                    "(SELECT src, game_id, game_id - ROW_NUMBER() OVER "
                    " (PARTITION BY src ORDER BY game_id) AS grp FROM "
                    f" (SELECT {_ISLAND_SRC_SQL} AS src, game_id "
                    "   FROM games)) "
                    "GROUP BY src, grp").fetchall()
                self._intervals_max_gid = max_gid
            return self._intervals

    def set_source_intervals(self, intervals, max_gid) -> None:
        """事前計算した島表を渡してキャッシュを温める。

        compute_source_intervals() をバックグラウンドスレッドで走らせ、
        結果をここに渡すと、最初の出典絞り込みで数秒待たずに済む。
        渡す表は今の形式 (SOURCE_INTERVALS_FORMAT) のものであること —
        保存しておいた表を渡すときは、保存時の版を確かめてから渡す。"""
        with self._lock:
            if max_gid is not None:
                self._intervals = intervals
                self._intervals_max_gid = max_gid

    def _source_condition(self, sources: "set[str]") -> str:
        """有効出典の集合を pg.game_id の区間条件 (SQL断片) に変換する。

        通す対局は「既知の出典の島に入っていて、その出典が選ばれている」か
        「どの既知の島にも入っておらず、"other" が選ばれている」もの。
        島を game_id 順に並べ、選ばれている区間 (島と、島の間の「その他」の
        区間) が隣り合っていればつないでから BETWEEN にする。

        島表は MERGED_ISLAND_SOURCES (floodgate と shogizone) を1つの出典と
        して数えているので、その片方だけが選ばれているときは島表では
        区別できない。その場合は games 側の source 列で絞る条件
        (_source_join_condition) を返す (結果は同じで、走査は遅くなる)。
        両方選ばれている・どちらも選ばれていないときは区間条件で書ける。

        項が MAX_SOURCE_TERMS を超えるときも games 側の条件に切り替える。
        項を OR でつないだ式は項の数だけ深くなり、SQLite は深さ1000を超える
        式を "Expression tree is too large" で拒否するため。"""
        merged = sum(1 for s in MERGED_ISLAND_SOURCES if s in sources)
        if 0 < merged < len(MERGED_ISLAND_SOURCES):
            return _source_join_condition(sources)
        terms = _source_range_terms(self._source_intervals(), sources)
        if len(terms) > MAX_SOURCE_TERMS:
            return _source_join_condition(sources)
        return "AND (" + (" OR ".join(terms) if terms else "0") + ")"

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "PrecedentReader":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def lookup(self, sfen: str, max_precedents: int = DEFAULT_PAGE_SIZE):
        """Return (candidates, precedents, total_games) for a position."""
        with self._lock:
            sfen_main = normalize_sfen_main(sfen)
            key = position_key_from_sfen(sfen_main)
            candidates = [
                Candidate(move16_to_usi(m) if m else "(end)", c, b, w, d)
                for m, c, b, w, d in self.conn.execute(
                    "SELECT next_move, game_count, black_wins, white_wins, draws "
                    "FROM position_stats WHERE position_key = ? "
                    "ORDER BY game_count DESC", (key,))]
            if not candidates:
                # Singleton positions carry no stats row; aggregate on the fly
                # (at most a handful of position_games rows by construction).
                candidates = [
                    Candidate(move16_to_usi(m) if m else "(end)", c, b or 0, w or 0, d or 0)
                    for m, c, b, w, d in self.conn.execute(
                        "SELECT pg.next_move, COUNT(*), SUM(g.result IS 1), "
                        "       SUM(g.result IS 2), SUM(g.result IS 0) "
                        "FROM position_games pg JOIN games g USING (game_id) "
                        "WHERE pg.position_key = ? GROUP BY pg.next_move "
                        "ORDER BY COUNT(*) DESC", (key,))]
            total_games = sum(c.game_count for c in candidates)

            precedents = self.precedents_page(sfen, limit=max_precedents)
            return candidates, precedents, total_games

    def confluence_counts(self, sfen: str, candidates) -> "dict[str, int]":
        """各候補手を指した後の局面に「別手順で合流してくる」出現数。

        戻り値: usi -> 合流数 = (その手を指した後の局面の総出現数)
                            - (この局面からその手を直接指した出現数)。
        千日手等で同一対局が同じ局面を複数回通ると、その回数ぶん数える
        (局面インデックスが (対局, 手数) 行単位のため)。「対局数」ではなく
        出現ベースの参考値であり、勝率統計には含めない。候補手を1手適用する
        だけで求まるので合法手生成は不要 (未出現の手は transposition_moves)。
        """
        from .board import Position, apply_move16, usi_to_move16
        pos = Position()
        pos.set_sfen(normalize_sfen_main(sfen))
        out: dict[str, int] = {}
        with self._lock:
            for c in candidates:
                if not c.usi or c.usi == "(end)":
                    continue
                code = usi_to_move16(c.usi)
                if code is None:
                    continue
                nxt = pos.copy()
                try:
                    apply_move16(nxt, code)
                except (ValueError, KeyError, TypeError):
                    continue
                key = nxt.position_key()
                total = self.conn.execute(
                    "SELECT SUM(game_count) FROM position_stats "
                    "WHERE position_key = ?", (key,)).fetchone()[0]
                if total is None:  # 集計行が無い = その局面は単独対局 (合流なし)
                    total = self.conn.execute(
                        "SELECT COUNT(*) FROM position_games "
                        "WHERE position_key = ?", (key,)).fetchone()[0]
                out[c.usi] = max(total - c.game_count, 0)
        return out

    def transposition_moves(self, sfen: str, candidates) -> "list[tuple[str, int]]":
        """この局面で前例が無いが、指すと既存対局に合流する手を返す。

        戻り値: [(usi, 合流数), ...] 合流数>0 のみ、降順。
        擬似合法手 (board.Position.pseudo_legal_moves) を1手ずつ試し、到達局面に
        対局があるものを拾う。王手放置・打ち歩詰め等は未チェックだが、それらが
        作る局面には実対局が無く合流0になるため結果に混じらない。正確な合法手
        生成ではないので、大規模用途では要改修。
        """
        from .board import Position, apply_move16, move16_to_usi
        played = {c.usi for c in candidates}
        pos = Position()
        pos.set_sfen(normalize_sfen_main(sfen))
        out: list[tuple[str, int]] = []
        with self._lock:
            for code in pos.pseudo_legal_moves():
                usi = move16_to_usi(code)
                if usi in played:
                    continue
                nxt = pos.copy()
                try:
                    apply_move16(nxt, code)
                except (ValueError, KeyError, TypeError):
                    continue
                key = nxt.position_key()
                total = self.conn.execute(
                    "SELECT SUM(game_count) FROM position_stats "
                    "WHERE position_key = ?", (key,)).fetchone()[0]
                if total is None:
                    total = self.conn.execute(
                        "SELECT COUNT(*) FROM position_games "
                        "WHERE position_key = ?", (key,)).fetchone()[0]
                if total:
                    out.append((usi, total))
        out.sort(key=lambda x: -x[1])
        return out

    def precedents_page(self, sfen: str, limit: int = DEFAULT_PAGE_SIZE,
                        before: tuple[int, int, int] | None = None,
                        sources: "set[str] | None" = None,
                        start_rank: int = 0,
                        name_query: str | None = None) -> "list[Precedent]":
        """One page of precedents, newest first.

        The date lives inside the position_games primary key, so this is a
        backward index range scan: only `limit` rows are read and joined,
        with no sort step — the first (cold-cache) query on a position with
        a million precedents costs the same as any other.

        `before` = (sort_key, game_id, ply) of the last row already shown
        (keyset pagination; all values are on the returned Precedent).
        ply distinguishes repeated visits to a position within one game.

        `sources`: None で全出典。集合を渡すと出典で絞り込む。絞り込みは
        出典→game_id 連続区間の表 (_source_intervals) を介して position_games
        の主キー列だけで判定するので、結合なしの索引走査のまま — 絞り込んでも
        速度はほぼ変わらない (区間が多すぎる組み合わせだけは games 側の
        条件に切り替わり、遅くなる。_source_condition を参照)。rank は「現在の絞り込み条件での」新しい順の
        通し番号 (絞り込み無しなら全体順位)。`start_rank` は続き取得時に
        前ページ最終行の rank を渡す。

        `name_query`: 対局者名の検索式。スペース区切り=AND、大文字の OR
        または `|` =OR、`-語`=除外。AND が OR より強く結合する (OR で区切った
        塊ごとに AND を評価)。各語は先手・後手どちらかの名前への部分一致
        (ASCIIは大文字小文字を無視)。`b:語` は先手、`w:語` は後手の名前だけを
        見る (`-b:語` で除外も可)。名前は games 側にあるため走査中の結合が
        必要になり、レアな名前×前例の多い局面では数秒かかることがある。
        """
        key = position_key_from_sfen(normalize_sfen_main(sfen))
        condition, params = "", [key]
        if before is not None:
            condition = "AND (pg.sort_key, pg.game_id, pg.ply) < (?, ?, ?) "
            params += list(before)
        if name_query:
            name_sql, name_params = _name_query_condition(name_query)
            condition += name_sql
            params += name_params
        with self._lock:
            if sources is not None:
                try:
                    condition += self._source_condition(sources)
                except sqlite3.OperationalError:
                    # window関数の無い古いSQLite: 結合側で絞る (走査は遅くなる)
                    condition += _source_join_condition(sources)
            rows = self.conn.execute(
                "SELECT g.game_id, g.event, g.source, g.started_at, "
                "       g.black_name, g.white_name, pg.next_move, "
                "       g.result, g.end_reason, pg.ply, g.ply_count, "
                "       pg.sort_key "
                "FROM position_games pg JOIN games g USING (game_id) "
                f"WHERE pg.position_key = ? {condition} "
                "ORDER BY pg.sort_key DESC, pg.game_id DESC, pg.ply DESC "
                "LIMIT ?", params + [limit]).fetchall()
        return [
            Precedent(game_id=r[0], event=r[1], source=r[2],
                      started_at=r[3] or "", black_name=r[4], white_name=r[5],
                      next_move_usi=move16_to_usi(r[6]) if r[6] else "",
                      result=r[7], end_reason=r[8], ply=r[9], ply_count=r[10],
                      sort_key=r[11], rank=start_rank + i + 1)
            for i, r in enumerate(rows)]

    def get_source_path(self, game_id: int) -> str | None:
        """取り込み元の棋譜ファイルのパス (台帳に記録があれば)。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT path FROM source_files WHERE game_id = ?",
                (game_id,)).fetchone()
        return row[0] if row else None

    def get_game(self, game_id: int) -> "GameDetail | None":
        with self._lock:
            row = self.conn.execute(
                "SELECT event, source, started_at, black_name, white_name, "
                "       result, end_reason, initial_sfen, moves "
                "FROM games WHERE game_id = ?", (game_id,)).fetchone()
            if row is None:
                return None
            analysis_row = self.conn.execute(
                "SELECT evals, pvs FROM game_analysis WHERE game_id = ?",
                (game_id,)).fetchone()
        moves = array.array("H")
        moves.frombytes(row[8])
        detail = GameDetail(
            game_id=game_id, event=row[0], source=row[1], started_at=row[2] or "",
            black_name=row[3], white_name=row[4], result=row[5],
            end_reason=row[6], initial_sfen=row[7],
            moves_usi=[move16_to_usi(m) for m in moves])
        if analysis_row:
            detail.evals = decode_evals(analysis_row[0])
            detail.pvs_usi = [[move16_to_usi(m) for m in pv]
                              for pv in decode_pvs(analysis_row[1])]
        return detail


def _name_query_condition(query: str) -> "tuple[str, list[str]]":
    """対局者名の検索式を LIKE 条件のSQL断片に変換する。

    記法は検索エンジンの慣習に合わせる: スペース=AND、大文字の OR または
    `|` =OR、`-語`=除外。優先順位は AND > OR (ORで区切った塊ごとにANDを
    評価する)。各語は先手・後手どちらかの名前への部分一致で、LIKE の
    ワイルドカード文字はエスケープする。

    語の頭に `b:` (先手) / `w:` (後手) を付けると、その側の名前だけを見る
    (大文字の `B:` / `W:` も同じ)。除外と組み合わせるときは `-b:語` の順。
    `b:` だけで名前が無い語は、ただの文字列 `b:` として扱う。
    """
    def like(term: str) -> str:
        escaped = (term.replace("\\", "\\\\")
                   .replace("%", "\\%").replace("_", "\\_"))
        return f"%{escaped}%"

    groups: list[list[str]] = [[]]
    for token in query.replace("|", " OR ").split():
        if token == "OR":
            if groups[-1]:
                groups.append([])
        else:
            groups[-1].append(token)
    groups = [g for g in groups if g]
    if not groups:
        return "", []

    pair = ("(g.black_name LIKE ? ESCAPE '\\' "
            "OR g.white_name LIKE ? ESCAPE '\\')")
    side_sql = {"b": "(g.black_name LIKE ? ESCAPE '\\')",
                "w": "(g.white_name LIKE ? ESCAPE '\\')"}
    group_sqls: list[str] = []
    params: list[str] = []
    for group in groups:
        parts = []
        for term in group:
            negate = term.startswith("-") and len(term) > 1
            if negate:
                term = term[1:]
            side = term[0].lower() if len(term) > 2 and term[1] == ":" else ""
            if side in side_sql:
                term = term[2:]
                parts.append(("NOT " if negate else "") + side_sql[side])
                params.append(like(term))
            else:
                parts.append(("NOT " if negate else "") + pair)
                params += [like(term), like(term)]
        group_sqls.append("(" + " AND ".join(parts) + ")")
    return "AND (" + " OR ".join(group_sqls) + ") ", params


# 出典の絞り込みを game_id の区間条件で書くときの項数の上限。超えたら
# games 側の source 列で絞る (_source_join_condition)。SQLite の式の深さの
# 上限 (既定1000) に対して十分な余裕を取る。
MAX_SOURCE_TERMS = 200


def _source_range_terms(intervals, sources: "set[str]") -> "list[str]":
    """島表と有効出典から、pg.game_id の区間条件の項 (OR でつなぐ) を作る。

    game_id の全域を「既知の出典の島」と「それ以外の区間」(島の間・前後。
    その他の出典の対局はここに入る) に分け、前者は出典が sources にあれば、
    後者は "other" が sources にあれば選ばれているとする。選ばれている区間が
    隣り合っていれば1つにつなぐ。

    MERGED_ISLAND_KEY の島は既知の出典の島で、MERGED_ISLAND_SOURCES が全部
    sources にあるときに選ばれているとする。片方だけが sources にある場合は
    島表では表せないので、呼び出し側 (_source_condition) がここへ来る前に
    games 側の条件へ回す。"""
    selected_keys = set(sources)
    if all(s in sources for s in MERGED_ISLAND_SOURCES):
        selected_keys.add(MERGED_ISLAND_KEY)
    known = sorted((lo, hi, s) for s, lo, hi in intervals
                   if s in KNOWN_SOURCES or s == MERGED_ISLAND_KEY)
    other = "other" in sources
    # (下端, 上端, 選ばれているか)。None は「そちら側に限りが無い」。
    segments: "list[tuple[int | None, int | None, bool]]" = []
    next_lo = None                  # 次の「それ以外の区間」の下端
    for lo, hi, src in known:
        if next_lo is None or next_lo < lo:
            segments.append((next_lo, lo - 1, other))
        segments.append((lo, hi, src in selected_keys))
        next_lo = hi + 1
    segments.append((next_lo, None, other))

    terms = []
    run_lo, run_open = None, False  # つないでいる途中の選ばれた区間
    for lo, hi, selected in segments + [(None, None, False)]:
        if selected:
            if not run_open:
                run_lo, run_open = lo, True
            run_hi = hi
            continue
        if run_open:
            if run_lo is None and run_hi is None:
                terms.append("1")
            elif run_lo is None:
                terms.append(f"pg.game_id <= {run_hi}")
            elif run_hi is None:
                terms.append(f"pg.game_id >= {run_lo}")
            else:
                terms.append(f"pg.game_id BETWEEN {run_lo} AND {run_hi}")
            run_open = False
    return terms


def _source_join_condition(sources: "set[str]") -> str:
    """有効出典の集合を games 側 (g.source / g.event) の条件に変換する。

    島表を使えないとき (window関数の無い古いSQLite)、島表で区別できない
    組み合わせ (MERGED_ISLAND_SOURCES の片方だけ)、区間条件の項が多すぎる
    とき (MAX_SOURCE_TERMS) の代替。通す対局は区間条件と同じだが、
    走査中に games を見るので遅くなる。"""
    tsec = _TSEC_SQL.replace("event", "g.event")
    parts = []
    names = ",".join(f"'{s}'" for s in sorted(sources)
                     if s in ("floodgate", "wcsc", "shogizone"))
    if names:
        parts.append(f"g.source IN ({names})")
    has_dr = "denryusen" in sources
    has_tsec = "denryusen_tsec" in sources
    if has_dr and has_tsec:
        parts.append("g.source = 'denryusen'")
    elif has_dr:
        parts.append(f"(g.source = 'denryusen' AND NOT {tsec})")
    elif has_tsec:
        parts.append(f"(g.source = 'denryusen' AND {tsec})")
    if "other" in sources:
        parts.append("g.source NOT IN "
                     "('floodgate','wcsc','denryusen','shogizone')")
    return "AND (" + (" OR ".join(parts) or "0") + ")"


def compute_source_intervals(db_path: str | Path, progress=None,
                             batch: int = 50000):
    """出典→game_id 連続区間 (島) を専用接続で計算する (バックグラウンド用)。

    戻り値: (intervals, max_gid, count)。PrecedentReader.set_source_intervals
    に渡してキャッシュを温める。島の出典キーは island_source の分類
    (PrecedentReader._source_intervals と同じ形式)。読み取り専用の別接続で走るため、進行中も
    検索など他の処理をブロックしない (WALの読み取り同士は競合しない)。
    progress(done, total) を渡すとバッチごとに呼ばれる (total は概算)。
    count (総対局数) は max_gid と合わせてキャッシュ有効性の検証キーになる。
    """
    import time as _time
    conn = open_read_only(db_path)
    try:
        max_gid = conn.execute("SELECT MAX(game_id) FROM games").fetchone()[0]
        if max_gid is None:
            return [], None, 0
        intervals: list[tuple[str, int, int]] = []
        run_src, run_lo, run_hi = None, 0, 0
        cursor = conn.execute(
            "SELECT game_id, source, event FROM games ORDER BY game_id")
        done = 0
        while True:
            rows = cursor.fetchmany(batch)
            if not rows:
                break
            for gid, raw_src, event in rows:
                src = island_source(raw_src, event)
                if src == run_src and gid == run_hi + 1:
                    run_hi = gid
                else:
                    if run_src is not None:
                        intervals.append((run_src, run_lo, run_hi))
                    run_src, run_lo, run_hi = src, gid, gid
            done += len(rows)
            if progress:
                progress(done, max_gid)
            # バッチ間で一呼吸置き、同時に走る検索クエリへI/Oを譲る
            _time.sleep(0.002)
        if run_src is not None:
            intervals.append((run_src, run_lo, run_hi))
        return intervals, max_gid, done
    finally:
        conn.close()


def extend_source_intervals(db_path: str | Path, intervals,
                            since_gid: int):
    """島表を差分更新する: since_gid より後の対局だけ走査してマージする。

    逐次更新のたびに compute_source_intervals の全走査をやり直さないための
    補助。intervals は game_id 昇順で並んでいること (compute_source_intervals
    と本関数の出力はこれを満たす)。今の形式 (SOURCE_INTERVALS_FORMAT) の表を
    渡すこと — 追加分は island_source の分類でマージする。戻り値 (new_intervals, new_max_gid, added)。
    """
    conn = open_read_only(db_path)
    try:
        rows = conn.execute(
            "SELECT game_id, source, event FROM games WHERE game_id > ? "
            "ORDER BY game_id", (since_gid,)).fetchall()
    finally:
        conn.close()
    intervals = list(intervals)
    if not rows:
        return intervals, since_gid, 0
    for gid, raw_src, event in rows:
        src = island_source(raw_src, event)
        if intervals and intervals[-1][0] == src and intervals[-1][2] == gid - 1:
            intervals[-1] = (src, intervals[-1][1], gid)
        else:
            intervals.append((src, gid, gid))
    return intervals, rows[-1][0], len(rows)


def lookup(db_path: str | Path, sfen: str,
           max_precedents: int = DEFAULT_PAGE_SIZE):
    """One-shot variant of PrecedentReader.lookup (opens/closes per call)."""
    with PrecedentReader(db_path) as reader:
        return reader.lookup(sfen, max_precedents)


@dataclass
class GameDetail:
    game_id: int
    event: str
    source: str
    started_at: str
    black_name: str
    white_name: str
    result: int | None
    end_reason: str
    initial_sfen: str | None
    moves_usi: list[str] = field(default_factory=list)
    evals: list[int | None] = field(default_factory=list)   # per position slot
    pvs_usi: list[list[str]] = field(default_factory=list)  # per position slot


def get_game(db_path: str | Path, game_id: int) -> GameDetail | None:
    """One-shot variant of PrecedentReader.get_game (opens/closes per call)."""
    with PrecedentReader(db_path) as reader:
        return reader.get_game(game_id)
