# -*- coding: utf-8 -*-
"""2026-12-26 の点検で直した4点の回帰テスト(ネットワーク不使用)。

(1) 拒否(403)された実行機の見分け: common.http_get が成否を数え、block_watch が「成功0・拒否だけ」の時に
    だけ確かめて判定する。開催中ループはそれを見て後継へ交代する。
(2) 中止の会場がオッズ取得の枠を占有しない: do_odds は中止のレースを対象から外し、中止が出ている会場を
    後ろへ回す。do_morning_odds は「開けたがオッズが無い」が続く会場を飛ばす。
(3) 成績(K)がまだ無い日を書き込まない。
(4) 取り込み漏れの日を、次の朝が埋める。
判定直前の板が空だった時の扱い(中止の会場のレースを厳選にしない)は tests/test_update_all_stamps.py の 11。
実行: python tests/test_blocked_and_cancelled.py   (Windows では PYTHONUTF8=1 を付ける)"""
import json
import os
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.modules.setdefault("notify", types.SimpleNamespace(notify_events=lambda *a, **k: None))
import common as C            # noqa: E402
import block_watch as BW      # noqa: E402
import update_all as U        # noqa: E402
import update_results as UR   # noqa: E402
import build_dataset as BD    # noqa: E402


class _Plain:
    """テストがわざと起こした失敗の ::warning:: を、Actions に本物の警告(実行結果の注記)として拾わせない。
    行頭の :: を崩して出す(tests.yml の注記に、本番の警告と見分けのつかない行が並んでいた)。"""

    def __init__(self, s):
        self._s = s

    def write(self, t):
        return self._s.write(t.replace("::warning", ": :warning").replace("::error", ": :error"))

    def __getattr__(self, name):
        return getattr(self._s, name)


sys.stdout = _Plain(sys.stdout)

JST = timezone(timedelta(hours=9))
N = [0]


def ok(msg):
    N[0] += 1
    print(f"ok {N[0]}: {msg}")


# ---------------------------------------------------------------- (1) 拒否された実行機
class _Resp:
    def __init__(self, code):
        self.status_code = code
        self.content = b"x"

    def raise_for_status(self):
        if self.status_code >= 400:
            e = RuntimeError(f"{self.status_code} Client Error")
            e.response = self
            raise e


def test_http_stat():
    saved = (C._SESS, dict(C.HTTP_STAT), os.environ.get("FETCH_STAT_FILE"))
    tmp = Path(tempfile.mkdtemp()) / "stat.jsonl"
    try:
        for k in C.HTTP_STAT:
            C.HTTP_STAT[k] = 0
        codes = iter([200, 403, 403, 500, 500, 404])
        C._SESS = types.SimpleNamespace(get=lambda url, timeout=None: _Resp(next(codes)))
        assert C.http_get("u", sleep=0) == b"x"
        for want in ("403", "500", "404"):
            try:
                C.http_get("u", sleep=0)
                raise AssertionError("失敗するはず")
            except AssertionError:
                raise
            except Exception as e:
                assert want in str(e), (want, e)
        # 1回の呼び出しで1つ数える(やり直しの回数ぶんは数えない)。404 は「届いたが無い」なので成功側
        assert C.HTTP_STAT == {"ok": 2, "forbidden": 1, "err": 1}, C.HTTP_STAT
        os.environ.pop("FETCH_STAT_FILE", None)
        C._dump_http_stat()
        assert not tmp.exists(), "環境変数が無い時は書かない"
        os.environ["FETCH_STAT_FILE"] = str(tmp)
        C._dump_http_stat()
        C._dump_http_stat()
        assert [json.loads(x) for x in tmp.read_text().splitlines()] == [C.HTTP_STAT, C.HTTP_STAT]
        ok("http_get counts ok / forbidden / other once per call and appends them on exit")

        tot = BW.read_stats(tmp)
        assert tot == {"ok": 4, "forbidden": 2, "err": 2} and tmp.read_text() == "", "読んだ分は消す"
        assert BW.read_stats(tmp) == {"ok": 0, "forbidden": 0, "err": 0}
        assert BW.read_stats(tmp.with_name("none")) == {"ok": 0, "forbidden": 0, "err": 0}
        tmp.write_text('{"ok": 0, "forbidden": 3, "err": 1}\nbroken\n{"forbidden": 2}\n')
        assert BW.read_stats(tmp) == {"ok": 0, "forbidden": 5, "err": 1}, "壊れた行は飛ばす"
        ok("block_watch sums the lines since the last check and clears the file")
    finally:
        C._SESS = saved[0]
        C.HTTP_STAT.update(saved[1])
        if saved[2] is None:
            os.environ.pop("FETCH_STAT_FILE", None)
        else:
            os.environ["FETCH_STAT_FILE"] = saved[2]


def test_block_decision():
    assert BW.suspicious({"ok": 0, "forbidden": 1, "err": 0})
    assert BW.suspicious({"ok": 0, "forbidden": 9, "err": 3})
    assert not BW.suspicious({"ok": 1, "forbidden": 9, "err": 0}), "1件でも届いていれば拒否ではない"
    assert not BW.suspicious({"ok": 0, "forbidden": 0, "err": 9}), "時間切れだけなら拒否ではない(取得元の不調)"
    assert not BW.suspicious({"ok": 0, "forbidden": 0, "err": 0}), "取得が無い周回は判断しない"
    naps = []
    assert BW.probe(get=lambda: "forbidden", sleep=naps.append) is True and len(naps) == BW.PROBE_TRIES - 1
    for seq in (["ok"], ["forbidden", "ok"], ["forbidden", "forbidden", "err"], ["err"]):
        it = iter(seq)
        assert BW.probe(get=lambda: next(it), sleep=lambda s: None) is False, seq
    ok("blocked only when every confirmation request is a 403")

    # main: 環境変数なし → 0。成功が混じる → 確かめずに 0。拒否だけ → 確かめて 3 / 0
    saved = (BW.probe, os.environ.get("FETCH_STAT_FILE"))
    tmp = Path(tempfile.mkdtemp()) / "stat.jsonl"
    probes = []
    try:
        os.environ.pop("FETCH_STAT_FILE", None)
        BW.probe = lambda: probes.append(1) or True
        assert BW.main() == 0 and not probes
        os.environ["FETCH_STAT_FILE"] = str(tmp)
        tmp.write_text('{"ok": 1, "forbidden": 5, "err": 0}\n')
        assert BW.main() == 0 and not probes, "届いた取得があれば確かめに行かない(通信を増やさない)"
        tmp.write_text('{"ok": 0, "forbidden": 2, "err": 0}\n')
        assert BW.main() == 3 and len(probes) == 1
        tmp.write_text('{"ok": 0, "forbidden": 2, "err": 0}\n')
        BW.probe = lambda: False
        assert BW.main() == 0
        ok("block_watch exits 3 only for a confirmed block")
    finally:
        BW.probe = saved[0]
        if saved[1] is None:
            os.environ.pop("FETCH_STAT_FILE", None)
        else:
            os.environ["FETCH_STAT_FILE"] = saved[1]


def test_loop_wiring():
    yml = (REPO / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
    sh = (REPO / "scripts" / "ensure_loop.sh").read_text(encoding="utf-8")
    assert "hops:" in yml and "BLOCK_HOPS: ${{ github.event.inputs.hops }}" in yml
    assert 'export FETCH_STAT_FILE=' in yml and "python scripts/block_watch.py || rc=$?" in yml
    assert 'sleep "$wait"' not in yml, "交代の間隔は眠って待たない(周回を続けながら待つ)"
    assert yml.count("\n            check_block\n") == 1 and yml.count("\n              check_block\n") == 1, \
        "軽い周回の後と、重い周回の後の2か所で確かめる"
    assert 'ensure_loop.sh --handoff "$((HOPS + 1))"' in yml and '[ "$HOPS" -ge 6 ]' in yml
    assert 'bash scripts/ensure_loop.sh --handoff || true' in yml, "5時間の引き継ぎは hops を渡さない(0 に戻る)"
    assert '-f "hops=$HOPS"' in sh and "tr -cd '0-9'" in sh
    r = subprocess.run(["bash", "-n", str(REPO / "scripts" / "ensure_loop.sh")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    ok("the loop checks for a blocked runner twice per cycle and hands off with a hop count")


# ---------------------------------------------------------------- (2) 中止の会場とオッズ取得の枠
def _race(no, deadline, t3=None, prov=False, status=None, cand=False):
    p = (0.2 if cand else 0.05)
    r = {"no": no, "deadline": deadline, "fuku": {"lane": 1},
         "picks": [{"c": c, "p": p} for c in ("1-2-3", "1-3-2", "2-1-3", "1-2-4")]}
    if t3 is not None:
        r["odds"] = {"t3": dict(t3)}
        if prov:
            r["odds"]["prov"] = True
    if status:
        r["result"] = {"status": status, "ninki": None}
    return r


BOARD = {"1-2-3": 9.9, "1-3-2": 9.9, "2-1-3": 9.9, "1-2-4": 9.9}
FULL = {"fuku": {1: "1.0-1.5"}, "t3": dict(BOARD), "f3": {}, "t2": {}, "f2": {}, "k": {}}


def _patched(fn, **stubs):
    saved = {k: getattr(U, k) for k in list(stubs) + ["time", "RECORD_BOARDS"]}
    try:
        for k, v in stubs.items():
            setattr(U, k, v)
        U.time = types.SimpleNamespace(sleep=lambda s: None, monotonic=lambda: 0.0)
        U.RECORD_BOARDS = False
        return fn()
    finally:
        for k, v in saved.items():
            setattr(U, k, v)


def test_do_odds_cancelled():
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=JST)
    seen = []

    def f_odds(ymd, jcd, rno):
        seen.append((jcd, rno))
        return dict(FULL)

    # 場1: 1R〜3R が中止(1R は朝の板のまま・2R はオッズ無し・3R は不成立ではなく中止で候補)、4R はこれから(候補)。
    # 場2: これから締切の9レース(候補ではない)。枠は8。
    v1 = {"code": 1, "races": [_race(1, "11:00", BOARD, prov=True, status="中止"),
                               _race(2, "11:30", status="中止"),
                               _race(3, "11:50", BOARD, prov=True, status="中止", cand=True),
                               _race(4, "12:30", cand=True)]}
    v2 = {"code": 2, "races": [_race(n, f"12:{10 + n}") for n in range(1, 10)]}
    pred = {"venues": [v1, v2]}
    n = _patched(lambda: U.do_odds(pred, now, "20261226"), fetch_odds=f_odds)
    assert n == 8 and all(j == 2 for j, _ in seen) and len(seen) == 8, seen
    assert all("final" not in (r.get("odds") or {}) for r in v1["races"]), "中止のレースは取りに行かない"
    ok("cancelled races leave the odds queue; a stopped venue no longer jumps ahead of live venues")

    # 枠が余っていれば、中止が出ている会場のこれからのレースも取りに行く(一部だけ中止の日のため)
    seen.clear()
    v2["races"] = v2["races"][:3]
    for r in v2["races"]:
        r.pop("odds", None)
    n = _patched(lambda: U.do_odds(pred, now, "20261226"), fetch_odds=f_odds)
    assert sorted(seen) == [(1, 4), (2, 1), (2, 2), (2, 3)], seen
    ok("a not-yet-run race at a stopped venue is still fetched when slots are free")

    # 不成立は発売があったレース。従来どおり締切後の板を1回取って final にする
    seen.clear()
    v3 = {"code": 3, "races": [_race(1, "11:00", BOARD, prov=True, status="不成立")]}
    n = _patched(lambda: U.do_odds({"venues": [v3]}, now, "20261226"), fetch_odds=f_odds)
    assert seen == [(3, 1)] and v3["races"][0]["odds"].get("final") is True
    ok("a void race (不成立) still gets its final board")


def test_morning_sweep():
    now = datetime(2026, 12, 26, 8, 0, 0, tzinfo=JST)
    seen = []
    empty_venues = {1}

    def f_t3(ymd, jcd, rno):
        seen.append((jcd, rno))
        if jcd in empty_venues:
            return {}                     # 開けたがオッズが無い(終日中止の会場)
        return dict(BOARD)

    def venues():
        return [{"code": c, "races": [_race(n, f"1{n % 10}:30" if n < 10 else "15:30") for n in range(1, 13)]}
                for c in (1, 2, 3)]

    pred = {"venues": venues()}
    n = _patched(lambda: U.do_morning_odds(pred, now, "20261226"), fetch_t3=f_t3)
    assert seen[:2] == [(1, 1), (1, 2)] and all(j == 2 for j, _ in seen[2:]) and len(seen) == 12, seen
    assert n == 10 and sum(1 for r in pred["venues"][1]["races"] if (r.get("odds") or {}).get("prov")) == 10
    ok("a venue with no odds costs 2 requests per run instead of all 12")

    # 次の回: 場1でまた2件、残りは場2の残り2件と場3の8件
    seen.clear()
    n = _patched(lambda: U.do_morning_odds(pred, now, "20261226"), fetch_t3=f_t3)
    assert [j for j, _ in seen] == [1, 1, 2, 2] + [3] * 8 and n == 10, seen
    ok("the sweep reaches the later venues on the following runs")

    # 中止の結果が付いた会場は丸ごと外す
    seen.clear()
    pred = {"venues": venues()}
    pred["venues"][0]["races"][0]["result"] = {"status": "中止", "ninki": None}
    n = _patched(lambda: U.do_morning_odds(pred, now, "20261226"), fetch_t3=f_t3)
    assert all(j == 2 for j, _ in seen) and len(seen) == 12 and n == 12, seen
    ok("a venue with a cancelled race is dropped from the morning sweep")

    # 通信の失敗(None)は「オッズが無い」に数えない(従来どおり先頭から12件を試す)
    seen.clear()
    pred = {"venues": venues()}
    n = _patched(lambda: U.do_morning_odds(pred, now, "20261226"),
                 fetch_t3=lambda ymd, jcd, rno: seen.append((jcd, rno)))
    assert n == 0 and [j for j, _ in seen] == [1] * 12, seen
    ok("network failures are not mistaken for a venue with no odds")

    # 7:45 より前は何もしない(従来どおり)
    seen.clear()
    early = datetime(2026, 12, 26, 7, 30, 0, tzinfo=JST)
    assert _patched(lambda: U.do_morning_odds({"venues": venues()}, early, "20261226"), fetch_t3=f_t3) == 0
    assert not seen
    ok("no morning sweep before 7:45")


def test_absent_boat_is_recorded():
    # 直前情報で欠場の印が付いた艇を r["ab"] に残す。展示がまだ出ていなくても残し、書き込ませる(True)
    pages = {}
    saved = (U.fetch_before_html, U.parse_before)
    try:
        U.fetch_before_html = lambda ymd, jcd, rno: ""
        U.parse_before = lambda html: dict(pages)
        r = {"no": 5}
        pages.update({"st": {}, "ex": {}, "weather": None, "absent": [4]})
        assert U._fill_st_ex(r, "20261226", 1) is True and r == {"no": 5, "ab": [4]}, r
        assert U._fill_st_ex(r, "20261226", 1) is False, "同じ内容なら書き込みを増やさない"
        pages.update({"st": {1: ".10", 2: ".12"}, "ex": {}, "weather": {"sky": "晴"}})
        assert U._fill_st_ex(r, "20261226", 1) is True and r["ab"] == [4] and r["st_ex"] == {"1": ".10", "2": ".12"}
        r2 = {"no": 6}
        pages.update({"st": {}, "absent": []})
        assert U._fill_st_ex(r2, "20261226", 1) is False and "ab" not in r2
    finally:
        U.fetch_before_html, U.parse_before = saved
    import merge_dayfile as M
    import predict_today as PT
    assert "ab" in M._OBSERVED_FIELDS and tuple(M._OBSERVED_FIELDS) == tuple(PT._OBSERVED_FIELDS), \
        "見た欠場艇の記録は、朝のやり直しや上流との merge でも引き継ぐ"
    ok("a withdrawn boat seen on the pre-race page is recorded and carried across merges")


# ---------------------------------------------------------------- 「不成立」の見分けと取り直し
def _result_page(rows, bets):
    """結果ページの合成 HTML(boatrace.jp の実物の形に合わせた最小限)。
    rows: [(着順の欄の文字, 艇番), ...]。bets: {勝式: (組番, 払戻, 人気) または None(不成立)}。"""
    out = ['<table class="is-w495"><thead><tr><th>着</th><th>枠</th></tr></thead>']
    for pos, lane in rows:
        out.append('<tbody><tr><td class="is-fs14">%s</td><td class="is-fs14 is-fBold is-boatColor%d">%d</td>'
                   '<td>選手</td><td>1\'50"0</td></tr></tbody>' % (pos, lane, lane))
    out.append('</table><table><thead><tr><th>勝式</th><th>組番</th><th>払戻金</th><th>人気</th></tr></thead>')
    for name, b in bets.items():
        if b is None:
            cell, pay, nin = "不成立 ", "&yen;100", "&nbsp;"
        else:
            cell = '<div class="numberSet1_row">' + '<span class="numberSet1_text">-</span>'.join(
                '<span class="numberSet1_number is-type%s">%s</span>' % (x, x) for x in b[0].split("-")) + "</div>"
            pay, nin = "&yen;%d" % b[1], str(b[2])
        out.append('<tbody><tr class="is-p3-0"><td rowspan="2">%s</td><td>%s</td>'
                   '<td><span class="is-payout1">%s</span></td><td>%s</td></tr></tbody>' % (name, cell, pay, nin))
    out.append("</table>")
    return "\n".join(out)


def test_void_result():
    import fetch_result as FR
    import merge_dayfile as M
    F3 = [("１", 1), ("２", 3), ("３", 2), ("Ｆ", 4), ("Ｆ", 5), ("Ｆ", 6)]
    # 3艇フライング・3艇完走: 3連単は成立、3連複と拡連複は「不成立」と書かれる(2026-12-12 多摩川7R の形)
    settled = _result_page(F3, {"3連単": ("1-3-2", 610, 4), "3連複": None, "2連単": ("1-3", 280, 2), "拡連複": None})
    r = FR.parse_result(settled)
    assert r and r.get("order") == "1-3-2" and r.get("pay3t") == 610 and r.get("ninki") == 4, r
    # 同じレースの、着順がまだ出そろっていないページ。以前はここで「不成立」と決めていた
    early = _result_page(F3[3:], {"3連複": None, "拡連複": None})
    assert FR.parse_result(early) is None, "着順が出そろう前は未確定(不成立と決めない)"
    early2 = _result_page(F3[:2] + F3[3:], {"3連単": ("1-3-2", 610, 4), "3連複": None})
    assert FR.parse_result(early2) is None
    # 本当の不成立: 完走2艇。3連単の欄が組番なしの「不成立」(2026-09-19 戸田9R の形)
    void = _result_page([("１", 1), ("２", 2), ("Ｆ", 3), ("Ｆ", 4), ("Ｆ", 5), ("Ｆ", 6)],
                        {"3連単": None, "3連複": None, "2連単": ("1-2", 100, 1), "拡連複": None})
    assert FR.parse_result(void) == {"status": "不成立", "ninki": None}
    assert FR.parse_result("<p>レース中止</p>") == {"status": "中止", "ninki": None}
    assert FR.parse_result("<html></html>") is None
    ok("a race is void only when the trifecta row itself says so")

    # 同着(3着が2艇): 3連単の欄に当たりの組番が2つ並び、欄が長くなる。先に書かれた方の払戻を読む
    dh = _result_page([("１", 3), ("２", 6), ("３", 1), ("３", 2), ("５", 4), ("６", 5)], {"3連単": ("3-6-1", 2400, 19)})
    filler = '<tr class="is-p3-0"><td>&nbsp; </td><td><span class="is-payout1">&nbsp;</span></td><td>&nbsp;</td></tr>'
    second = ('<tr class="is-p3-0"><td><div class="numberSet1_row"><span class="numberSet1_number is-type3">3</span>'
              '<span class="numberSet1_number is-type6">6</span><span class="numberSet1_number is-type2">2</span></div></td>'
              '<td><span class="is-payout1">&yen;1,290</span></td><td>4</td></tr>')
    dh = dh.replace("<td>19</td></tr></tbody>", "<td>19</td></tr>" + second + filler * 12 + "</tbody>")
    assert len(dh[dh.index("3連単"):]) > 1500
    r = FR.parse_result(dh)
    assert r and r["order"] == "3-6-1" and r.get("dead_heat") is True and r.get("pay3t") == 2400 and r.get("ninki") == 19, r
    ok("a dead-heat race keeps its payout")

    # 着順は出たが払戻がまだのページは未確定(確定前の着順を記録しない)。払戻の組番と食い違えば払戻の方を採る
    ALL6 = [("１", 3), ("２", 2), ("３", 5), ("４", 4), ("５", 1), ("６", 6)]
    assert FR.parse_result(_result_page(ALL6, {})) is None, "払戻が出るまでは未確定"
    r = FR.parse_result(_result_page(ALL6, {"3連単": ("3-2-4", 1750, 21)}))
    assert r and r["order"] == "3-2-4" and r["pay3t"] == 1750 and r["pay3t_combo"] == "3-2-4", r
    r = FR.parse_result(_result_page(ALL6, {"3連単": ("3-2-5", 990, 3)}))
    assert r and r["order"] == "3-2-5" and r["pay3t"] == 990
    ok("placings without a payout are not recorded; the payout combination is the official order")

    # 「不成立」と記録したレースは、締切20分後に1回だけ取り直して確かめる
    now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=JST)
    calls = []
    answer = {}

    def f_res(ymd, jcd, rno):
        calls.append(rno)
        a = answer.get(rno)
        return dict(a) if a else None

    def run(races):
        return _patched(lambda: U.do_results({"venues": [{"code": 5, "races": races}]}, now, "20261226"),
                        fetch_result=f_res)
    young = _race(1, "11:50", status="不成立")              # 締切10分後: まだ取り直さない
    fixed = _race(2, "11:30", status="不成立", cand=True)    # 取り直すと着順が出ている
    still = _race(3, "11:20", status="不成立")              # 取り直しても不成立
    stuck = _race(4, "11:10", status="不成立")              # 取り直しても決まらない
    stop = _race(5, "11:00", status="中止")                 # 中止は取り直さない
    done = _race(6, "10:50"); done["result"] = {"order": "1-2-3", "pay3t": 500}
    answer.update({2: {"order": "1-3-2", "kimarite": "逃げ", "ninki": 4, "pay3t": 610},
                   3: {"status": "不成立", "ninki": None}})
    races = [young, fixed, still, stuck, stop, done]
    n = run(races)
    assert sorted(calls) == [2, 3, 4] and n == 3, (calls, n)
    assert fixed["result"].get("order") == "1-3-2" and fixed["result"].get("pay3t") == 610 \
        and "hit_t6" in fixed["result"] and "status" not in fixed["result"], fixed["result"]
    assert "tk" in fixed, "訂正した結果でも、打刻の無いレースは通常どおり判定を焼き込む"
    assert still["result"] == {"status": "不成立", "ninki": None, "rc": 1}, still["result"]
    assert stuck["result"].get("status") == "不成立" and stuck["result"].get("rcn") == 1 and not stuck["result"].get("rc")
    assert young["result"] == {"status": "不成立", "ninki": None} and stop["result"] == {"status": "中止", "ninki": None}
    calls.clear()
    run(races); run(races)
    assert calls == [4, 4] and stuck["result"].get("rc") == 1, (calls, stuck["result"])
    calls.clear()
    assert run(races) == 0 and calls == [], "確かめ終わったレースは二度と取りに行かない"
    ok("a void verdict is re-checked once, 20 minutes after the deadline, and corrected if the race was valid")

    # merge: 着順のある方が勝つ。どちらも着順なしなら、確かめた印のある方
    V = {"status": "不成立", "ninki": None}
    assert M._pick_observed("result", {"order": "1-3-2"}, dict(V)) == {"order": "1-3-2"}
    assert M._pick_observed("result", dict(V, rc=1), dict(V)) == dict(V, rc=1)
    assert M._pick_observed("result", dict(V), dict(V, rc=1)) == dict(V, rc=1)
    assert M._pick_observed("result", dict(V), {"order": "1-3-2"}) == {"order": "1-3-2"}
    ok("merging keeps a corrected or re-checked result")


def test_venue_stopped():
    assert U._venue_stopped({"races": [{"result": {"status": "中止"}}, {}]})
    assert not U._venue_stopped({"races": [{"result": {"status": "不成立"}}, {"result": {"order": "1-2-3"}}, {}]})
    assert not U._venue_stopped({})
    # 1レースだけ中止して再開した会場は打ち切りと見なさない。後ろがまた中止なら打ち切り
    resumed = {"races": [{"no": 1, "result": {"order": "1-2-3"}}, {"no": 2, "result": {"status": "中止"}},
                         {"no": 3, "result": {"order": "1-2-3"}}, {"no": 4}]}
    assert not U._venue_stopped(resumed)
    resumed["races"][3]["result"] = {"status": "中止"}
    assert U._venue_stopped(resumed)
    ok("_venue_stopped looks only at 中止")


# ---------------------------------------------------------------- (3)(4) 前日の結果の取り込み
def _day_df(ymd, has_k=True):
    df = pd.DataFrame([{c: None for c in BD.ENTRY_COLS}])
    df["date"] = ymd
    df.attrs["has_k"] = has_k
    return df


def _with_results(fn, today="20270103", acc_days=(), pred_days=(), no_k=(), boom=()):
    """update_results を一時フォルダで動かす。戻り値: (終了コード, 取り込んだ日, accuracy.json の日付)。"""
    tmp = Path(tempfile.mkdtemp())
    (tmp / "docs" / "predictions").mkdir(parents=True)
    (tmp / "docs" / "accuracy.json").write_text(json.dumps(
        {"days": [{"date": d, "races": 5} for d in acc_days], "total": {}}), encoding="utf-8")
    for d, races in pred_days:
        (tmp / "docs" / "predictions" / f"{d}.json").write_text(json.dumps(
            {"date": d, "venues": [{"code": 1, "races": [{"no": 1}] * races}]}), encoding="utf-8")
    built, saved_years = [], []

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(int(today[:4]), int(today[4:6]), int(today[6:]), 2, 30, tzinfo=JST)

    def f_build(ymd):
        built.append(ymd)
        if ymd in boom:
            raise RuntimeError("download failed")
        return _day_df(ymd, has_k=ymd not in no_k)

    saved = (UR.ROOT, UR.build_day, UR.save_year, UR.evaluate, UR.datetime, sys.argv)
    code = 0
    try:
        UR.ROOT = tmp
        UR.build_day = f_build
        UR.save_year = lambda df, year: saved_years.append((df["date"].iloc[0], year))
        UR.evaluate = lambda ymd, df: {"date": ymd, "races": 7}
        UR.datetime = FakeDT
        try:
            fn()
        except SystemExit as e:
            code = e.code or 0
    finally:
        UR.ROOT, UR.build_day, UR.save_year, UR.evaluate, UR.datetime, sys.argv = saved
    acc = json.loads((tmp / "docs" / "accuracy.json").read_text(encoding="utf-8"))
    return code, built, saved_years, [d["date"] for d in acc["days"]]


def _main(*args):
    def go():
        sys.argv = ["update_results.py"] + list(args)
        UR.main()
    return go


def test_no_k():
    # 番組表だけ有って成績がまだ無い → 何も書かず、終了コード 2(daily_gate が次の回にやり直させる)
    code, built, saved_years, days = _with_results(_main(), acc_days=["20270101"],
                                                   pred_days=[("20270101", 3), ("20270102", 3)], no_k=["20270102"])
    assert code == 2 and built == ["20270102"] and saved_years == [] and days == ["20270101"], (code, built, days)
    ok("a day whose results file is not published yet is not written (exit 2)")

    # build_day そのものが印を付ける(B だけ有る / 両方有る)
    saved = (BD.download_day, BD.parse_b, BD.parse_k)
    racer = {k: None for k in ("lane", "toban", "name", "age", "branch", "weight", "class", "nat_win", "nat_in2",
                               "loc_win", "loc_in2", "motor_no", "motor_in2", "boat_no", "boat_in2")}
    try:
        BD.parse_b = lambda txt, ymd: [{"venue": 1, "race_no": 1, "race_type": "x", "distance": 1800,
                                        "deadline": "10:00", "racers": [dict(racer, lane=1)]}]
        BD.parse_k = lambda txt, ymd: []
        BD.download_day = lambda kind, ymd: "x" if kind == "B" else None
        assert BD.build_day("20270102").attrs["has_k"] is False
        BD.download_day = lambda kind, ymd: "x"
        assert BD.build_day("20270102").attrs["has_k"] is True
        BD.download_day = lambda kind, ymd: None
        assert BD.build_day("20270102") is None
    finally:
        BD.download_day, BD.parse_b, BD.parse_k = saved
    ok("build_day reports whether the results file was there")


def test_withdrawn_boat_rows():
    """成績の欠場の行(K0 / K1)を読む。以前は読めず、欠場の艇は「結果なし」の行として成績データに入っていた
    (欠場の行を除く entries_io と、返還を数える update_results が働いていなかった)。実物の行(2026-12-12 下関4R)。"""
    k = "\n".join([
        "19KBGN",
        "   4R       一般\u3000\u3000\u3000\u3000                 H1800m  晴\u3000  風  北\u3000\u3000 2m  波\u3000  2cm",
        "  着 艇 登番 \u3000選\u3000手\u3000名\u3000\u3000ﾓｰﾀｰ ﾎﾞｰﾄ 展示 進入 ｽﾀｰﾄﾀｲﾐﾝｸ ﾚｰｽﾀｲﾑ 逃げ\u3000\u3000\u3000",
        "-------------------------------------------------------------------------------",
        "  01  1 4079 出\u3000畑\u3000\u3000孝\u3000典 57   14  6.73   1    0.17     1.47.4",
        "  02  5 3730 塩\u3000崎\u3000\u3000優\u3000司 20   63  6.88   4    0.22     1.49.9",
        "  03  6 5217 藤\u3000原\u3000\u3000碧\u3000生 26   66  6.75   5    0.19     1.51.1",
        "  04  3 3809 吉\u3000田\u3000\u3000\u3000\u3000光 18   68  6.78   2    0.15     1.52.4",
        "  05  4 5268 山\u3000本\u3000\u3000幸\u3000也 22   20  6.83   3    0.20      .  . ",
        "  K1  2 4794 和\u3000田\u3000\u3000拓\u3000也 58   44 K .         K .        .  . ",
        "",
        "        単勝     1          130  ",
        "        3連単   1-5-6        2340  人気     8 ",
        "19KEND",
    ])
    import contextlib, io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        races = C.parse_k(k, "20261212")
    assert "PARSE_K_DROP" not in buf.getvalue(), buf.getvalue()
    assert len(races) == 1 and len(races[0]["rows"]) == 6, races
    wd = [x for x in races[0]["rows"] if x["lane"] == 2][0]
    assert wd == {"pos": None, "abnormal": "K1", "lane": 2, "toban": 4794, "motor_no": 58, "boat_no": 44,
                  "ex_time": None, "course": None, "st": None}, wd
    assert [x["pos"] for x in races[0]["rows"] if x["lane"] != 2] == [1, 2, 3, 4, 5]
    assert races[0]["pay_3t"] == {"combo": "1-5-6", "amount": 2340}
    # 欠場でない行は今までの読み方のまま(欠場用の読み方には合わない)
    assert not C.RE_K_ROW_ABSENT.match(C.zen2han("  05  4 5268 山\u3000本\u3000\u3000幸\u3000也 22   20  6.83   3    0.20      .  . "))
    assert not C.RE_K_ROW_ABSENT.match(C.zen2han("  F   3 4944 田\u3000代\u3000\u3000達\u3000也 15   25  6.81   3   F0.01      .  . "))
    assert C.RE_K_ROW_ABSENT.match(C.zen2han("  K0  4 5144 中\u3000尾\u3000\u3000彩\u3000香 47   67 K .         K .        .  . "))
    ok("withdrawn boats (K0 / K1) are read from the results file")

    # コースに入れなかった出遅れの艇(進入コースの欄が空)も読む。実物の行(2026-12-26 大村9R)
    m = C.RE_K_ROW.match(C.zen2han("  L0  2 4803 飯\u3000田\u3000\u3000庄\u3000吾 26   58  6.85       L .        .  . "))
    assert m and m.group(1) == "L0" and m.group(2) == "2" and m.group(7) == "6.85" and m.group(8) is None, m
    k2 = k.replace("  K1  2 4794 和\u3000田\u3000\u3000拓\u3000也 58   44 K .         K .        .  . ",
                   "  L0  2 4794 和\u3000田\u3000\u3000拓\u3000也 58   44  6.85       L .        .  . ")
    with contextlib.redirect_stdout(io.StringIO()):
        late = [x for x in C.parse_k(k2, "20261212")[0]["rows"] if x["lane"] == 2][0]
    assert late["abnormal"] == "L0" and late["pos"] is None and late["course"] is None and late["st"] is None \
        and late["ex_time"] == 6.85, late
    # コースの有る行は今までどおり
    m = C.RE_K_ROW.match(C.zen2han("  L0  4 4803 飯\u3000田\u3000\u3000庄\u3000吾 26   58  6.96   4   L .        .  . "))
    assert m and m.group(8) == "4", m
    ok("late starters that never took a course are read (empty course column)")

    # 成績データを読む入口は欠場の行を除く(学習と当日の予測の履歴には入れない)
    import entries_io as EIO
    import pandas as _pd
    rows = [{"date": "20261212", "venue": 19, "race_no": 4, "lane": i, "abnormal": ("K1" if i == 2 else None)}
            for i in range(1, 7)]
    saved = (EIO.entries_files, _pd.read_csv)
    try:
        EIO.entries_files = lambda: ["entries_2026.csv.gz"]
        EIO.pd.read_csv = lambda f, dtype=None: _pd.DataFrame(rows)
        got = EIO.load_entries()
    finally:
        EIO.entries_files, EIO.pd.read_csv = saved
    assert list(got["lane"]) == [1, 3, 4, 5, 6], list(got["lane"])
    ok("withdrawn rows are left out when the race data is loaded")


def test_catchup():
    # 今日 1/3。実績は 12/30 まで。12/31 と 1/1 は予測を公開したのに実績が無い(朝の処理が全滅した想定)。
    # 12/29 は予測ファイルが無い日、12/28 はレースの無い予測。どちらも拾わない。
    preds = [("20261228", 0), ("20261230", 3), ("20261231", 3), ("20270101", 3), ("20270102", 3)]
    code, built, saved_years, days = _with_results(_main(), acc_days=["20261227", "20261230"], pred_days=preds)
    assert code == 0 and built == ["20261231", "20270101", "20270102"], built
    assert saved_years == [("20261231", "2026"), ("20270101", "2027"), ("20270102", "2027")], saved_years
    assert days == ["20261227", "20261230", "20261231", "20270101", "20270102"], days
    ok("missed days are filled in, oldest first, across the year boundary")

    # 漏れが無ければ前日だけ(通信を増やさない)
    code, built, _, days = _with_results(_main(), acc_days=["20261231", "20270101"],
                                         pred_days=[("20261231", 3), ("20270101", 3), ("20270102", 3)])
    assert built == ["20270102"] and days[-1] == "20270102"
    ok("nothing extra is fetched when no day is missing")

    # 埋め直しが失敗しても、前日ぶんは取り込む。8日より前の漏れは拾わない
    preds = [("20261220", 3), ("20270101", 3), ("20270102", 3)]
    code, built, _, days = _with_results(_main(), acc_days=["20261219"], pred_days=preds, boom=["20270101"])
    assert code == 0 and built == ["20270101", "20270102"] and days == ["20261219", "20270102"], (built, days)
    ok("a failed catch-up does not block yesterday; the look-back is limited to %d days" % UR.CATCHUP_DAYS)

    # 日付を指定した実行(手動のやり直し)は、その日だけ
    code, built, _, days = _with_results(_main("--date", "20270101"), acc_days=[],
                                         pred_days=[("20261231", 3), ("20270101", 3)])
    assert built == ["20270101"] and days == ["20270101"]
    ok("--date processes only that day")


if __name__ == "__main__":
    test_http_stat()
    test_block_decision()
    test_loop_wiring()
    test_do_odds_cancelled()
    test_morning_sweep()
    test_venue_stopped()
    test_withdrawn_boat_rows()
    test_void_result()
    test_absent_boat_is_recorded()
    test_no_k()
    test_catchup()
    print("ALL OK (%d checks)" % N[0])
