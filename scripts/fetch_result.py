# -*- coding: utf-8 -*-
"""boatrace.jp 結果ページから着順・決まり手・払戻を取得(未確定ならNone)"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import http_get, zen2han

URL = "https://www.boatrace.jp/owpc/pc/race/raceresult?rno={rno}&jcd={jcd:02d}&hd={ymd}"


def _strip(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s).replace("&nbsp;", " ").strip()


# 3連単の欄(勝式の名前から、その tbody の終わりまで)。同着のレースは当たりの組番が2つ並び、欄が長くなる
# (2026-09-14 平和島6R で 1,225 文字)。以前は 1,200 文字までしか見ず、同着のレースの払戻を読めていなかった。
_RE_3T = re.compile(r"3連単([\s\S]{0,4000}?)</tbody>")


def parse_result(html: str) -> dict | None:
    h = re.sub(r"\s+", " ", html)
    if "レース中止" in h:
        return {"status": "中止", "ninki": None}
    m = re.search(r"<table[^>]*is-w495[\s\S]*?</table>", h)
    if not m:
        return None
    pos2lane = {}
    for tb in re.findall(r"<tbody[\s\S]*?</tbody>", m.group(0)):
        tds = [_strip(x) for x in re.findall(r"<td[^>]*>[\s\S]*?</td>", tb)]
        if len(tds) < 2:
            continue
        pos = zen2han(tds[0]).strip()
        if pos.isdigit() and tds[1].isdigit():
            pos2lane.setdefault(int(pos), []).append(int(tds[1]))
    # 同着(デッドヒート)対応: 同一着順に複数艇、次着順は欠番になり得る。
    # 上位3着分の艇を着順→艇番昇順で並べ、決定的にtop3を確定する。
    top3 = []
    dead_heat = False
    for pos in sorted(pos2lane):
        lanes = sorted(pos2lane[pos])
        if len(lanes) > 1:
            dead_heat = True
        top3.extend(lanes)
        if len(top3) >= 3:
            break
    if len(top3) < 3:
        # 「不成立」と決めるのは、3連単の欄そのものが不成立の時だけ。以前はページのどこかに「不成立」と
        # あれば不成立にしていた。3艇がフライングで3艇だけ完走したレースは、3連単は成立しているのに
        # 3連複・拡連複の欄が「不成立」になる。着順の表が出そろう前にそのページを取ると不成立と決めて
        # しまい、結果のあるレースは取り直さないので、その日の画面はずっと「不成立」のままだった
        # (2026-06〜12 で 21 レース。例: 2026-12-12 多摩川7R は 1-3-2・610円。2026-12-27 に直した)。
        # 3連単が本当に不成立の時、欄は組番なしで「不成立」とだけ書かれる(2026-09-19 戸田9R で確認)。
        p3 = _RE_3T.search(h)
        if p3 and "不成立" in p3.group(1) and "numberSet1_number" not in p3.group(1):
            return {"status": "不成立", "ninki": None}
        return None  # 未確定
    top3 = top3[:3]
    order = f"{top3[0]}-{top3[1]}-{top3[2]}"

    km = re.search(r"決まり手[\s\S]{0,400}?>(逃げ|差し|まくり差し|まくり|抜き|恵まれ)<", h)
    res = {"order": order, "kimarite": km.group(1) if km else None, "ninki": None}
    if dead_heat:
        res["dead_heat"] = True

    # 同着で当たりの組番が2つある時は、先に書かれた方(着順の表と同じ、艇番の若い方)の払戻を採る
    p3 = _RE_3T.search(h)
    if p3:
        nums = re.findall(r"numberSet1_number[^>]*>(\d)<", p3.group(1))
        pay = re.search(r"(?:¥|&yen;|￥)\s*([\d,]+)", p3.group(1))
        if len(nums) >= 3 and pay:
            res["pay3t"] = int(pay.group(1).replace(",", ""))
            res["pay3t_combo"] = "-".join(nums[:3])
            nin = re.search(r"<td[^>]*>(?:\s|<[^>]+>)*(\d+)", p3.group(1)[pay.end():])
            res["ninki"] = int(nin.group(1)) if nin else None
    # 3連単の払戻がまだ出ていないページは「未確定」として扱い、結果を記録しない(次の周回で取り直す)。
    # 着順の表は払戻より先に出ることがあり、その着順は確定前のもので後から変わりうる。結果は一度記録すると
    # 取り直さないので、確定前の着順を記録するとその日はそのままになる(2026-06-20 宮島8R: 記録 3-2-5、
    # 確定 3-2-4)。確定したページには必ず払戻(または「不成立」)がある(2026-06〜12 の 30,665 レースで確認)。
    if "pay3t" not in res:
        return None
    # 着順の表と払戻の組番が食い違う時は、払戻の組番(公式の確定)を採る。update_results.evaluate と同じ決め方
    if len(set(res["pay3t_combo"].split("-"))) == 3 and res["pay3t_combo"] != order:
        print(f"result: 着順の表 {order} と払戻の組番 {res['pay3t_combo']} が違う。払戻の組番を採る", flush=True)
        res["order"] = res["pay3t_combo"]

    fk = re.search(r"複勝([\s\S]{0,1500}?)</tbody>", h)
    if fk:
        res["fuku_pay"] = {int(a): int(b.replace(",", ""))
                           for a, b in re.findall(r"numberSet1_number[^>]*>(\d)<[\s\S]{0,300}?(?:¥|&yen;|￥)\s*([\d,]+)", fk.group(1))}
    return res


def fetch_result(ymd: str, jcd: int, rno: int) -> dict | None:
    try:
        raw = http_get(URL.format(rno=rno, jcd=jcd, ymd=ymd), timeout=20, retries=2)
    except Exception as e:
        print(f"result {jcd}-{rno}R: fetch failed ({e})")
        return None
    return parse_result(raw.decode("utf-8", errors="replace"))


BEFORE_URL = "https://www.boatrace.jp/owpc/pc/race/beforeinfo?rno={rno}&jcd={jcd:02d}&hd={ymd}"

# 欠場艇の規則(設計 4.5)。直前情報のページで欠場艇の行(tbody)には is-miss が付き、展示タイムが空になる
# (2026-10-03 場18 11R 2号艇、2026-10-01 場16 12R 1号艇で確認)。True なら、欠場の印の艇を除く全艇に
# 展示タイムがあれば直前の再予測に進み、欠場艇は買い目から外す(世代2は absent_mask、世代1は強さを 1e-9)。
# False にすると今までどおり「展示タイムが6艇そろった時だけ」に戻る(印は読むが使わない)。
# 朝の予測には関係しない(番組表に欠場の印は無い)。
ABSENT_RULE = True
# 展示タイムが出ている艇がこれより少なければ再予測しない(学習データの欠場艇ありレースは4艇以上に展示あり。
# data_gaps.md 4-4。ページがまだ埋まりきっていない途中の状態を欠場と取り違えないための下限)
MIN_EX_BOATS = 4


def fetch_before_html(ymd, jcd, rno):
    raw = http_get(BEFORE_URL.format(rno=rno, jcd=jcd, ymd=ymd), timeout=20, retries=2)
    return raw.decode("utf-8", errors="replace")


def absent_lanes(bi) -> list:
    """parse_before の戻り値から欠場艇の枠(昇順)。ABSENT_RULE が False なら常に空。"""
    if not ABSENT_RULE:
        return []
    try:
        return sorted(int(x) for x in (bi.get("absent") or []))
    except Exception:
        return []


def ex_complete(bi) -> bool:
    """直前の再予測(と r["ex"] の保存)に進んでよい展示タイムのそろい方か。
    欠場の印(is-miss)が付いた艇を除く全艇に展示タイムがあり、かつ MIN_EX_BOATS 艇以上に展示があること。
    ABSENT_RULE が False なら今までどおり6艇そろいだけを通す。predict_today.predict_live と
    update_all の展示の保存が同じ条件を使う。"""
    try:
        ex = bi.get("ex") or {}
        absent = set(absent_lanes(bi))
        if len(ex) < MIN_EX_BOATS:
            return False
        return all((lane in ex) for lane in range(1, 7) if lane not in absent)
    except Exception:
        return False


# 欠場の印: class 属性(" か ' で囲む)の中に単語として is-miss がある。\b で前後を区切るので is-missing や
# is-miss2 には合わず、"is-miss" "is-fs is-miss" "is-miss is-fs" には合う(data_gaps.md 4章の実例の形)
_RE_MISS = re.compile(r"""class=(["'])[^"']*(?<![\w-])is-miss(?![\w-])[^"']*\1""")


def parse_before(html):
    """beforeinfo HTML -> {"ex": {lane: tenji_time}, "st": {lane: 展示ST}, "wind": int(m), "wave": int(cm),
    "weather": {...} | None, "absent": [欠場艇の枠(is-miss の付いた tbody)]}.
    展示タイム=各艦tbody内の >X.XX< (体重·チルト·STと区別可)。欠場艇は展示タイムが空なので ex に入らない。"""
    h = re.sub(r"\s+", " ", html)

    def wnum(title):
        m = re.search(re.escape(title) + r'</span> <span class="weather1_bodyUnitLabelData">(\d+)', h)
        return int(m.group(1)) if m else None

    ex = {}
    absent = []
    for tb in re.findall(r'<tbody[\s\S]*?</tbody>', h):
        ml = re.search(r'is-boatColor(\d)', tb)
        if not ml:
            continue
        # 欠場の印は class 属性の中の単語 is-miss だけに合わせる(部分一致だと is-missing のような
        # 別名の class が付いた艇まで欠場と誤判定し、出走する艇を買い目から外してしまう)
        if _RE_MISS.search(tb) and int(ml.group(1)) not in absent:
            absent.append(int(ml.group(1)))
        me = re.search(r'>(\d\.\d{2})<', tb)
        if me:
            ex[int(ml.group(1))] = float(me.group(1))
    st = {}
    m2 = re.search(r"<table[^>]*is-w238[\s\S]*?</table>", html)
    if m2:
        for tr in re.findall(r"<tr[\s\S]*?</tr>", m2.group(0)):
            tm = re.search(r"is-type(\d)[\s\S]*?boatImage1Time[^>]*>\s*([F.\d]+)", tr)
            if tm:
                st[int(tm.group(1))] = tm.group(2)
    def wflt(title):
        m = re.search(re.escape(title) + r'</span> <span class="weather1_bodyUnitLabelData">([\d.]+)', h)
        return float(m.group(1)) if m else None
    sky_m = re.search(r'is-weather\d+[\s\S]{0,80}?weather1_bodyUnitLabelTitle">([^<]+)<', h)
    wdir_m = re.search(r'is-windDirection[\s\S]{0,120}?is-wind(\d+)', h)
    weather = {"temp": wflt("気温"), "sky": sky_m.group(1).strip() if sky_m else None, "wspd": wnum("風速"), "wdir": int(wdir_m.group(1)) if wdir_m else None, "wtemp": wflt("水温"), "wave": wnum("波高")}
    if all(v is None for v in weather.values()):
        weather = None
    return {"ex": ex, "st": st, "wind": wnum("風速"), "wave": wnum("波高"), "weather": weather,
            "absent": sorted(absent)}


def _probe_before(ymd, jcd, rno):
    hh = re.sub(r"\s+", " ", fetch_before_html(ymd, jcd, rno))
    print("LEN", len(hh))
    print("TABLES", re.findall(r'<table[^>]*class="([^"]*)"', hh)[:20])
    mw = re.search(r'weather1[\s\S]{0,1700}', hh)
    print("WEATHER", (mw.group(0)[:1400] if mw else "NONE"))
    for m in re.finditer(r'<table[\s\S]*?</table>', hh):
        t = m.group(0)
        if ("展示" in t) or ("tenji" in t.lower()):
            tbs = re.findall(r'<tbody[\s\S]*?</tbody>', t)
            print("TENJI_NTBODY", len(tbs))
            print("TBODY0", (tbs[0][:1700] if tbs else t[:1700]))
            break
    print("NUMS", re.findall(r'.{12}\d\.\d{2}.{4}', hh)[:30])
    print("PARSED", parse_before(fetch_before_html(ymd, jcd, rno)))


if __name__ == "__main__":
    import json
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        _probe_before(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
    else:
        ymd, jcd, rno = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
        print(json.dumps(fetch_result(ymd, jcd, rno), ensure_ascii=False))
