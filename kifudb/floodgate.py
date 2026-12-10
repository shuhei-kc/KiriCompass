"""floodgate (wdoor) の日別アーカイブから新規棋譜を逐次取り込む。

設計方針:
- 参照するのは終局棋譜の日別アーカイブ
  https://wdoor.c.u-tokyo.ac.jp/shogi/x/YYYY/MM/DD/ のみ (ライブページは
  叩かない)。サーバ負荷はブラウザでの観戦以下に収まるよう設計している。
- ダウンロード要否は「games.event または source_files 台帳に記録があるか」
  で判定する。0手不成立などで登録されず削除されたファイルも台帳の行が
  墓標として残るため、二度と取りに行かない。
- 取り込み後の後始末: ok / duplicate / empty はファイル削除 (台帳行は保持)、
  unfinished は保持して次サイクル以降に取り直す、error は調査のため保持する。
- ただし empty (指し手が無く、終局行も summary も無い棋譜) は、不成立と
  確かめてから片付ける。一覧には対局中の棋譜も載るので、対局が始まった直後に
  取ると、成立しなかった対局と同じ「ヘッダだけ」の棋譜になる。そこで墓標に
  すると、終局したあとも二度と取りに行かない。見分けるのは、サーバーが棋譜を
  閉じるときに書く '$END_TIME: の行 (_closed_by_server)。この行があれば不成立で
  確定。無ければ未終局と同じく保持して取り直し、日付を控えに残す。止まった
  棋譜の見切り (下の STALLED_AFTER_DAYS) と同じ条件で変わらないと確かめたら、
  そこで不成立として片付ける (ファイルを消して台帳の行を墓標に残す)。
  取り込みの判定 (ingest.py) は他の出典と共通なので変えず、ここで区別する。
- 未終局ファイルの取り直しは、その回に照合している日付 (既定は今日と昨日。
  下の控えから足した日付も含む) の棋譜だけ。If-Modified-Since は送らずに
  丸ごと取り、中身が手元と違うときだけ
  書き換える。wdoor (nginx) が 304 を返すのは If-Modified-Since が
  Last-Modified と秒まで一致したときだけなので、手元の更新時刻を送っても
  「変わっていれば 200」にはならない — 取得した瞬間がたまたま Last-Modified
  と同じ秒だと、その後に終局しても 304 が返り続けて取り直せず、それ以外は
  変わっていなくても毎回 200 で丸ごと返る。日付で絞るのは、サーバー側で
  止まって二度と終局しない対局を毎回取り直し続けないため。
- 取り切れなかった日付は覚えておき、次の回に照合範囲の外でも照合し直す
  (一時保存フォルダの PENDING_FILE。ShogiZone と同じ仕組み)。取り切れなかった
  日付とは、一覧や棋譜の取得や保存に失敗した・取った棋譜が未終局のまま
  残った・想定外の例外で抜けた、のどれかに当たる日付。照合範囲を「DBの最新
  対局」から決める呼び出し側 (GUIの起動時チェック) では、新しい日付の棋譜が
  1局でも入ると範囲が先へ進み、古い日付に残した分は範囲から外れてしまう。
  覚えておくのは PENDING_KEEP_DAYS 日まで。それを過ぎて取り残された分は、
  その日付まで含む日数で走査し直せば (GUIの「再走査」、CLIの --days) 取れる。
- 未終局で残った棋譜のために日付を控えに残すのは、対局が確実に終わっている
  時点で取り直して確かめるまで。語幹の開始日から STALLED_AFTER_DAYS 日以上
  たった回で取り直しても中身が手元と同じなら、終局が書かれないままサーバー側で
  止まった棋譜と見なす。日付だけで切らないのは、照合の間が空いたときに、
  終局済みの棋譜を取り直さないまま追うのをやめてしまうため。
"""

from __future__ import annotations

import email.utils
import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .db import open_read_only
from .ingest import IngestStats, ingest_folder

log = logging.getLogger("kifudb.floodgate")

BASE_URL = "https://wdoor.c.u-tokyo.ac.jp/shogi/x"
USER_AGENT = "KiriCompass-kifudb updater (github.com/shuhei-kc/KiriCompass)"
REQUEST_TIMEOUT = 30
DOWNLOAD_SLEEP = 0.2        # 連続ダウンロード間の小休止 (礼儀)
JST = timezone(timedelta(hours=9))  # wdoorの日別ディレクトリはJST基準
# 取り切れなかった日付の控え (一時保存フォルダの中。JSON の日付の配列)。
PENDING_FILE = "pending_days.json"
# 取り切れなかった日付を覚えておく日数 (照合するいちばん新しい日を含めて数える)。
# これより古い日付は追わない — 取れないままの棋譜を、いつまでも照合し続けない
# ため。GUI が起動時に照合する上限 (7日) と同じにしてある。
PENDING_KEEP_DAYS = 7
# 未終局で残った棋譜を「止まっていて、もう変わらない」と見なせるようになるまでの
# 日数。語幹の開始日 (JST) が今日 (JST) からこの日数以上前なら、対局の開始から
# 24時間以上たっている (その日の 23:59 に始まった対局でも、翌々日の 0:00 には
# 24時間を超える)。1局の長さの上限は持ち時間と最大手数で決まる。持ち時間は
# 対局名 (語幹の2つ目の部分) の末尾の2つの数字で、floodgate-300-10F なら
# 持ち時間300秒・1手ごとに10秒の加算 (末尾の F が加算の印。F が無ければ
# 2つ目の数字は秒読み)。最大手数は棋譜の 'Max_Moves: の行にある。300秒 + 10秒の
# 加算で512手まで指すと、先後合わせて最長 (300 + 10×256)×2 秒 = 約95分。
# 24時間はそれよりずっと長い。アーカイブには floodgate 以外の対局名の棋譜も
# 載り、持ち時間は対局名ごとに決まるので、数字が違っても成り立つように余裕を
# 大きく取ってある。
STALLED_AFTER_DAYS = 2

_CSA_HREF_RE = re.compile(r'href="([^"/]+\.csa)"')
_STEM_DATE_RE = re.compile(r"(\d{8})\d{6}$")
# サーバーが棋譜を閉じるときに書く行 (終局した対局にも、始まる前に成立せず
# 閉じられた対局にも付く。対局中の棋譜には無い)。
_END_TIME_RE = re.compile(rb"^'\$END_TIME:", re.MULTILINE)

# 後始末の分類: ファイルを削除する台帳status (行は墓標として残す)
_DELETE_STATUSES = ("ok", "duplicate", "empty")


@dataclass
class UpdateResult:
    downloaded: int = 0         # 新規に取得したファイル数
    refreshed: int = 0          # 未終局の再取得数
    deleted: int = 0            # 取り込み後に削除したファイル数
    kept_unfinished: int = 0    # 保持した未終局ファイル数
    kept_error: int = 0         # 保持したエラーファイル数
    index_errors: int = 0       # インデックス取得に失敗した日数
    ingest: IngestStats | None = None

    def summary(self) -> str:
        parts = [f"新規DL {self.downloaded}", f"再取得 {self.refreshed}"]
        if self.ingest is not None:
            parts.append(f"取り込み ({self.ingest.summary()})")
        parts.append(f"削除 {self.deleted}")
        if self.kept_unfinished:
            parts.append(f"未終局保持 {self.kept_unfinished}")
        if self.kept_error:
            parts.append(f"エラー保持 {self.kept_error}")
        if self.index_errors:
            parts.append(f"インデックス失敗 {self.index_errors}日分")
        return " / ".join(parts)


@dataclass
class FloodgateUpdateResult(UpdateResult):
    """floodgate の update_once の結果 (UpdateResult は ShogiZone と共通の土台)。"""
    failed: int = 0             # 取得・保存に失敗した棋譜の数
    pending_days: int = 0       # 取り切れず、次の回も照合する日付の数
    expired_days: int = 0       # 取り切れないまま、追うのをやめた日付の数
    kept_empty: int = 0         # 指し手も閉じた印も無いので保持した棋譜の数

    def summary(self) -> str:
        parts = [super().summary()]
        if self.kept_empty:
            parts.append(f"指し手なし保持 {self.kept_empty}")
        if self.failed:
            parts.append(f"取得・保存の失敗 {self.failed}件")
        if self.pending_days:
            parts.append(f"次の回も照合する日付 {self.pending_days}日分")
        if self.expired_days:
            parts.append(f"照合をやめた日付 {self.expired_days}日分")
        return " / ".join(parts)


# CA証明書バンドルのよくある場所 (python.org版PythonはOSの証明書ストアを
# 見ないため、既定コンテキストのCAが空になる環境がある)
_CA_BUNDLE_CANDIDATES = (
    "/etc/ssl/cert.pem",                    # macOS (LibreSSL同梱)
    "/etc/ssl/certs/ca-certificates.crt",   # Debian/Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",     # RHEL系
)


def _ssl_context() -> ssl.SSLContext:
    """TLS検証に使うコンテキストを、環境に応じて多段フォールバックで作る。

    certifi → 既定ストア (CAが実際に入っている場合のみ) → OS標準のバンドル
    ファイル → 最後の手段として検証なし (明示的に警告を出す)。配布先で
    「Install Certificates.command を実行してください」と言わずに済ませる。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0):
        return context
    for cafile in _CA_BUNDLE_CANDIDATES:
        if Path(cafile).is_file():
            try:
                return ssl.create_default_context(cafile=cafile)
            except ssl.SSLError:
                continue
    log.warning("CA証明書ストアが見つからないため、TLS検証なしで接続します "
                "(pip install certifi で検証を有効にできます)")
    return ssl._create_unverified_context()  # noqa: SLF001


_SSL_CTX = _ssl_context()


def http_get(url: str, since_mtime: float | None = None) -> bytes | None:
    """GET。since_mtime を渡すと If-Modified-Since 付き。304/404 は None。

    update_once は since_mtime を使わない (wdoor が 304 を返すのは日時が
    Last-Modified と完全に一致したときだけで、更新の有無の判定に使えないため。
    モジュール冒頭の説明を参照)。

    UAの明示とTLSフォールバック (_ssl_context) 込みの共通ヘルパー。
    大会ダウンローダ (download_wcsc / download_denryusen) もこれを使う —
    外部ライブラリ (requests) に依存しないための一元化。"""
    headers = {"User-Agent": USER_AGENT}
    if since_mtime is not None:
        headers["If-Modified-Since"] = email.utils.formatdate(
            since_mtime, usegmt=True)
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT,
                                    context=_SSL_CTX) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (304, 404):
            return None
        raise


def _write_atomic(dest: Path, data: bytes) -> None:
    """一時ファイル経由で書いてからリネームする (原子的)。

    直接書くと、書き込み途中でプロセスが落ちたときに切断されたCSAが残り、
    未終局として保持される。tmp経由なら中断してもdestは生まれず、次サイクルの
    「ローカルに無い」判定で取り直される。"""
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)


def list_day(day: date) -> list[str]:
    """日別インデックスから .csa ファイル名を列挙する (無い日は空リスト)。"""
    data = http_get(f"{BASE_URL}/{day:%Y/%m/%d}/")
    if data is None:
        return []
    html = data.decode("utf-8", errors="replace")
    names = {urllib.parse.unquote(m) for m in _CSA_HREF_RE.findall(html)}
    return sorted(names)


def _stem_day(stem: str) -> "date | None":
    """語幹の末尾14桁 (開始時刻) の日付。読めないときは None。"""
    m = _STEM_DATE_RE.search(stem)
    if m is None:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def _closed_by_server(path: Path) -> bool:
    """棋譜に、サーバーが閉じた印 ('$END_TIME: の行) があるか。

    読めないときは False (閉じたと確かめられないので、次の回にまた確かめる)。"""
    try:
        return _END_TIME_RE.search(path.read_bytes()) is not None
    except OSError:
        return False


def _day_url(day_str: str, name: str) -> str:
    return (f"{BASE_URL}/{day_str[:4]}/{day_str[4:6]}/{day_str[6:8]}/"
            f"{urllib.parse.quote(name)}")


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
    """DB内の最新floodgate対局からの経過日数 (JST)。floodgate棋譜が無ければ None。

    起動時チェックの遡り日数をDB自身から決めるための補助。固定日数だと
    「久しぶりの起動で取りこぼす / 毎回無駄に遡る」の両方が起きる。"""
    conn = open_read_only(db_path)
    try:
        row = conn.execute("SELECT MAX(started_at) FROM games "
                           "WHERE source='floodgate'").fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    last = datetime.strptime(row[0][:10], "%Y-%m-%d").date()
    return max((datetime.now(JST).date() - last).days, 0)


def update_once(db_path: str | Path, mirror_dir: str | Path,
                days: int = 2, log_line=None,
                dates: "list[date] | None" = None) -> FloodgateUpdateResult:
    """1サイクル実行: インデックス照合 → 新規DL → 取り込み → 後始末。

    `days` は今日から遡る日数 (既定2 = 日付をまたいで終局する対局への保険)。
    `dates` を渡すと代わりにその日付リストを走査する (過去の抜け監査用)。
    どちらの場合も、前の回までに取り切れなかった日付 (PENDING_FILE) を足して
    照合する (控えの日付を古い順に、そのあと指定の日付を)。
    保持中の未終局ファイルを取り直すのも、この範囲の日付に始まった対局だけ。
    ネットワークエラーや保存の失敗はその日・その棋譜をスキップして続行する。
    スキップした分の日付は控えに残り、次の回に照合し直す (PENDING_KEEP_DAYS
    日まで)。未終局で残った棋譜のために日付を控えに残すのは、対局が確実に
    終わっている時点 (語幹の開始日から STALLED_AFTER_DAYS 日以上) で取り直して、
    中身が変わらないと確かめるまで。指し手がまだ無い棋譜 (台帳では empty) も、
    サーバーが閉じた印が無い間は同じように保持して取り直す。
    DBへの書き込みは ingest_folder の1箇所のみ。
    """
    mirror = Path(mirror_dir)
    mirror.mkdir(parents=True, exist_ok=True)
    for stale in mirror.glob("*.tmp"):  # 中断された書き込みの残骸を掃除
        stale.unlink(missing_ok=True)
    result = FloodgateUpdateResult()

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
            "(その日付まで含む日数で走査し直せば取り直せます)")
    if extra:
        say("前の回に取り切れなかった日付も照合します: "
            f"{', '.join(map(str, extra))}")
    scan = extra + list(dates)

    # 取り切れたと確かめられた日付。これ以外は控えに残して次の回も照合する —
    # 「取り切れなかった理由」を数え上げるのではなく、取り切れた日付だけを
    # 外す。最後まで進んだときにだけ入れるので、想定外の例外で抜けた回は
    # 照合した日付がすべて控えに残る。
    clean: set[date] = set()
    try:
        listed: set[date] = set()       # 一覧にあった分を全部取れた日付
        # --- 新規ファイルの検出とダウンロード (判定は読み取り接続) ---
        conn = open_read_only(db_path)
        try:
            for day in scan:
                try:
                    names = list_day(day)
                except (urllib.error.URLError, OSError) as exc:
                    result.index_errors += 1
                    say(f"{day} のインデックス取得に失敗: {exc}")
                    continue
                complete = True
                for name in names:
                    dest = mirror / name
                    if dest.exists():
                        continue  # 保持中の未終局/エラー分
                    stem = name[:-4]
                    if conn.execute("SELECT 1 FROM games WHERE event = ?",
                                    (stem,)).fetchone():
                        continue  # 取り込み済み
                    if conn.execute(
                            "SELECT 1 FROM source_files WHERE path = ?",
                            (str(dest),)).fetchone():
                        continue  # 墓標 (0手不成立などで登録されず削除済み)
                    try:
                        data = http_get(f"{BASE_URL}/{day:%Y/%m/%d}/"
                                         f"{urllib.parse.quote(name)}")
                    except (urllib.error.URLError, OSError) as exc:
                        result.failed += 1
                        complete = False
                        say(f"ダウンロード失敗 {name}: {exc}")
                        continue
                    if data is None:
                        complete = False
                        say(f"一覧にあるが棋譜が無い (404): {name}")
                        continue
                    try:
                        _write_atomic(dest, data)
                    except OSError as exc:
                        # 保存できない棋譜1つで回全体を止めない
                        result.failed += 1
                        complete = False
                        say(f"保存失敗 {name}: {exc}")
                        continue
                    result.downloaded += 1
                    time.sleep(DOWNLOAD_SLEEP)
                if complete:
                    listed.add(day)

            # --- 保持中の未終局ファイルを取り直す (照合中の日付の対局だけ) ---
            # If-Modified-Since は送らず、中身が手元と違うときだけ書き換える
            # (理由はモジュール冒頭の説明)。範囲外のファイルには要求を出さない。
            # 指し手がまだ無い棋譜 (empty) も、手元に残してある間は取り直す
            # (片付けたものはファイルが無いので、下の is_file で外れる)。
            scan_days = {f"{day:%Y%m%d}" for day in scan}
            unchanged: set[str] = set()     # 取り直しても中身が同じだったもの
            mirror_resolved = mirror.resolve()
            for (path,) in conn.execute(
                    "SELECT path FROM source_files "
                    "WHERE status IN ('unfinished', 'empty')"):
                p = Path(path)
                m = _STEM_DATE_RE.search(p.stem)
                if m is None or m.group(1) not in scan_days:
                    continue  # 語幹の開始日 (= 日別ディレクトリ) が照合範囲の外
                if p.parent.resolve() != mirror_resolved or not p.is_file():
                    continue  # ミラー外 (元コーパス由来) は対象外
                try:
                    data = http_get(_day_url(m.group(1), p.name))
                    same = data is not None and data == p.read_bytes()
                except (urllib.error.URLError, OSError) as exc:
                    say(f"再取得失敗 {p.name}: {exc}")
                    continue
                time.sleep(DOWNLOAD_SLEEP)
                if same:
                    unchanged.add(p.name)
                if data is None or same:
                    continue  # 書き換えない (更新時刻も変えない → 再取り込みも無い)
                try:
                    _write_atomic(p, data)  # mtime更新 → 台帳が自動的に再取り込み
                except OSError as exc:
                    result.failed += 1
                    say(f"保存失敗 {p.name}: {exc}")
                    continue
                result.refreshed += 1

            # クラッシュ等で台帳に載る前のファイルが残っていないか
            has_pending = any(
                conn.execute("SELECT 1 FROM source_files WHERE path = ?",
                             (str(f),)).fetchone() is None
                for f in mirror.glob("*.csa"))
        finally:
            conn.close()

        # --- 取り込み (唯一の書き込み) ---
        if result.downloaded or result.refreshed or has_pending:
            result.ingest = ingest_folder(db_path, mirror)

        # --- 後始末: 台帳statusに応じて削除/保持 ---
        scan_set = set(scan)
        open_days: set[date] = set()            # まだ追う棋譜が残っている日付
        stalled: dict[date, list[str]] = {}     # 止まっていると見なした棋譜
        never_started: list[str] = []           # 指し手が無いまま変わらない棋譜
        conn = open_read_only(db_path)
        try:
            for f in sorted(mirror.glob("*.csa")):
                row = conn.execute(
                    "SELECT status FROM source_files WHERE path = ?",
                    (str(f),)).fetchone()
                status = row[0] if row else None
                day = _stem_day(f.stem)
                waiting = False
                if status == "empty" and day is not None:
                    # 指し手が無く、終局行も summary も無い棋譜。サーバーが
                    # 閉じていれば不成立で確定 (下で消す)。閉じた印が無ければ、
                    # 対局が始まった直後の書きかけかもしれない。
                    # (語幹から日付を読めない棋譜は取り直せないので、待たない)
                    if _closed_by_server(f):
                        pass
                    elif (f.name in unchanged
                            and (today - day).days >= STALLED_AFTER_DAYS):
                        # 対局が確実に終わっている時点で取り直しても同じ中身
                        # = 始まらないまま止まっている。不成立として片付ける。
                        never_started.append(f.name)
                    else:
                        waiting = True
                if status in _DELETE_STATUSES and not waiting:
                    f.unlink()
                    result.deleted += 1
                    continue
                if status == "error":
                    result.kept_error += 1
                    continue
                if status == "unfinished":
                    result.kept_unfinished += 1
                elif waiting:
                    result.kept_empty += 1
                # status None (未取り込み) は次サイクルに委ねて保持
                if day not in scan_set:
                    continue    # 照合範囲の外の棋譜は追わない
                if (status == "unfinished" and f.name in unchanged
                        and (today - day).days >= STALLED_AFTER_DAYS):
                    # 対局が確実に終わっている時点で取り直しても同じ中身
                    # = サーバー側で止まっている。この棋譜のためには、
                    # 日付を控えに残さない。
                    stalled.setdefault(day, []).append(f.name)
                else:
                    # まだ書き足されるかもしれない (この回に初めて取った・
                    # 取り直せなかった・変わった・対局からまだ間が無い)。
                    open_days.add(day)
        finally:
            conn.close()
        clean = listed - open_days
        if never_started:
            say("指し手が無いまま変わらない棋譜を、不成立として片付けます: "
                f"{', '.join(never_started)}")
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
