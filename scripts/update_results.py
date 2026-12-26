# -*- coding: utf-8 -*-
"""結果更新: 指定日(既定=前日JST)のB+Kを取得してデータセットへ追記し、
その日の予測JSONと突き合わせて的中実績をdocs/accuracy.jsonに記録する。"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from build_dataset import build_day, save_year
from common import sengen_counts, sengen_picks, SENGEN_STAMP_FROM  # noqa: F401 (実績の数え方。recompute_sengen.py と共用)
from common import (is_sengen, sengen_top3p, SENGEN_MIN_ODDS, sengen_cfg_for,
                     is_matsu, matsu_top4p, MATSU_MIN_ODDS, MATSU_MAX_ODDS)

ROOT = Path(__file__).parent.parent
JST = timezone(timedelta(hours=9))


def _atomic_write_text(path: Path, text: str):
    """同一ディレクトリのtmpファイルに書いてからos.replaceで差し替える(破損防止)。"""
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def _picks_ok(r, act=None, pay=None, min_odds=SENGEN_MIN_ODDS):
    """価値フィルタ: 上位3点にオッズ3.1倍未満が含まれれば厳選対象外(300円ボックスで
    的中しても損になるため)。的中買い目(c==act)は暫定オッズが最終に更新されず残る
    ことがあるため、確定した実配当(pay/100)を優先して判定する(UI pickOdds と同一)。
    min_odds は世代のしきい値(sengen_cfg_for(r)["min_odds"])。既定は世代1の 3.1。"""
    t3 = (r.get("odds") or {}).get("t3") or {}
    for p in r["picks"][:3]:
        c = p["c"]
        if act is not None and pay and c == act:
            o = pay / 100.0
        else:
            o = t3.get(c)
        if o is not None and o < min_odds:
            return False
    return True


def _matsu_ok(r, act=None, pay=None):
    """プレミアの価値フィルタ: 上位4点は全点オッズ取得済みが前提(1つでもNoneなら対象外。
    厳選と異なりオッズ必須。オッズ帯=市場の同意が選定シグナルのため)。上限(10.0倍)判定は
    常に取得オッズそのままで行う(実配当で事後に外さない)。下限(4.1倍)判定のみ、的中買い目
    (c==act)は暫定オッズが最終に更新されず残ることがあるため、確定した実配当(pay/100)を
    優先して判定する(_picks_okと同一の流儀)。"""
    t3 = (r.get("odds") or {}).get("t3") or {}
    for p in r["picks"][:4]:
        c = p["c"]
        o = t3.get(c)
        if o is None:
            return False
        if o > MATSU_MAX_ODDS:
            return False
        o_min = pay / 100.0 if (act is not None and pay and c == act) else o
        if o_min < MATSU_MIN_ODDS:
            return False
    return True


def _model_gen(pred: dict) -> int:
    """当日ファイルの model_gen(朝の予測を作ったモデルの世代)。無い・読めない過去の日は1。
    recompute_sengen.py と同じ読み方。"""
    try:
        g = (pred or {}).get("model_gen")
        return int(g) if g is not None else 1
    except Exception:
        return 1


def evaluate(ymd: str, day_df: pd.DataFrame):
    pred_path = ROOT / "docs" / "predictions" / f"{ymd}.json"
    if not pred_path.exists():
        print(f"no prediction file for {ymd}, skip evaluation")
        return None
    pred = json.loads(pred_path.read_text())
    actual = {}
    pays = {}
    top2_lanes = {}
    abnormal_lanes = {}
    for (venue, rno), g_all in day_df.groupby(["venue", "race_no"]):
        key = (int(venue), int(rno))
        # F/L/K(スタート事故・欠場)のみ返還対象、S(失格)は舟券没収のため対象外
        # (pos欠損かつabnormalがF/L/Kで始まる艇のlaneを記録し、返還舟券の判定に使う)。
        _abn = g_all["abnormal"].astype(str)
        ab = g_all.loc[g_all["pos"].isna() & g_all["abnormal"].notna()
                       & _abn.str.startswith(("F", "L", "K")), "lane"]
        abnormal_lanes[key] = set(int(x) for x in ab)

        # 公式配当(pay3t_combo)の組番を正として採用する。K行の脱落(例: 2文字名の
        # 選手行が正規表現に不一致)でposが欠けていても、払戻情報自体は別行から
        # パースできているため、pos再構成より信頼できる。
        combo_s = g_all["pay3t_combo"].dropna()
        combo_top3 = None
        if len(combo_s):
            cm = re.match(r"^([1-6])-([1-6])-([1-6])$", str(combo_s.iloc[0]))
            if cm:
                combo_top3 = [int(cm.group(1)), int(cm.group(2)), int(cm.group(3))]

        # posからの再構成はcomboフォールバック時のみ使う。同着(デッドヒート)対応:
        # 同一着順に複数艇、次着順が欠番になり得るため、posの若い順→艇番昇順で
        # 並べ、上位3艇を決定的に確定する(欠番/重複はIndexErrorにしない)。
        g = g_all.dropna(subset=["pos"])
        pos_top3 = []
        for pos in sorted(g["pos"].unique()):
            lanes = sorted(int(x) for x in g.loc[g["pos"] == pos, "lane"])
            pos_top3.extend(lanes)
            if len(pos_top3) >= 3:
                break

        if combo_top3 is not None:
            if len(pos_top3) >= 3 and pos_top3[:3] != combo_top3:
                print(f"WARN actual mismatch {key}: pos={pos_top3[:3]} combo={combo_top3}; using combo")
            top3 = combo_top3
        elif len(pos_top3) >= 3:
            top3 = pos_top3[:3]
        else:
            continue

        a, b, c = top3[0], top3[1], top3[2]
        actual[key] = f"{a}-{b}-{c}"
        top2_lanes[key] = (a, b)
        pay = g_all["pay3t_amount"].dropna()
        pays[key] = float(pay.iloc[0]) if len(pay) else 0.0

    # gen: その日の朝の予測を作ったモデルの世代(当日ファイルの model_gen。無い過去の日は1)。
    # 画面が世代ごとに足し分けるための印で、total の足し算(main の t)には入れない。
    day = {"date": ymd, "gen": _model_gen(pred), "races": 0, "win_hit": 0,
           "top1_hit": 0, "top5_hit": 0, "top6_hit": 0, "top10_hit": 0,
           "stake5": 0, "return5": 0, "stake6": 0, "return6": 0,
           "fuku_hit": 0, "sen_n": 0, "sen_hit": 0,
           "sen_pred_sum": 0.0, "top5_pred_sum": 0.0,
           "prm_n": 0, "prm_hit": 0, "prm_pred_sum": 0.0,
           "sen_stake": 0, "sen_ret": 0, "prm_stake": 0, "prm_ret": 0,
           # 厳選の買い目のうち返還になった分(円)。sen_stake はこれを引いた後の額(下の説明)
           "sen_refund": 0,
           # 的中したのに購入額を下回った回数(recompute_sengen.pyと同一定義)
           "sen_hitloss": 0, "prm_hitloss": 0,
           # 当日予測バッジ別の全R実績(注目=att/様子見=yos)。T-15打刻のrace["att"]が
           # あるレースのみ対象(2026-09-02打刻開始。過去分は打刻が無く集計しない)
           "att_n": 0, "att_hit": 0, "att_stake": 0, "att_ret": 0,
           "yos_n": 0, "yos_hit": 0, "yos_stake": 0, "yos_ret": 0}
    for v in pred.get("venues", []):
        for r in v["races"]:
            key = (v["code"], r["no"])
            act = actual.get(key)
            if not act:
                continue
            day["races"] += 1
            picks = [p["c"] for p in r["picks"]]
            win_lane = int(act.split("-")[0])
            # 本命は保存済みの非丸めargmax(fuku.lane)を使う。boats.wp(3桁丸め)からの
            # 再計算はしない(丸め同値時に若い枠番優先バイアスが生じるため)。複勝と基準を統一。
            top_boat = r.get("fuku", {}).get("lane")
            if top_boat is None and r.get("boats"):
                top_boat = max(r["boats"], key=lambda b: b["wp"])["lane"]
            fuku_lane = top_boat
            top5p = sum(p.get("p", 0) for p in r["picks"][:5])
            top3p = sum(p.get("p", 0) for p in r["picks"][:3])
            top4p = sum(p.get("p", 0) for p in r["picks"][:4])
            if top_boat is not None and top_boat == win_lane:
                day["win_hit"] += 1
            if fuku_lane in top2_lanes.get(key, ()):
                day["fuku_hit"] += 1
            day["top5_pred_sum"] += top5p
            _pay = pays.get(key)
            # 竹/松の該当可否: 優先順位は
            #   1. r["tk"]/r["mt"](レース直下、締切15分前チェックポイントで確定/
            #      取りこぼし時は結果確定時にフォールバックで焼き込み)
            #   2. res["tk"]/res["mt"](旧仕様互換。導入前に確定済みだった本日分等)
            #   3. 従来通りの動的計算(スタンプの無い過去データ、52日互換)
            # 上位ほど遡及改変防止の確度が高いため優先する。
            # actはK帳票由来の実際の着順で、的中判定(act in picks)は優先順位に関わらず従来通り。
            rres = r.get("result") or {}
            if "tk" in r:
                is_tk = sengen_counts(r)
            elif "tk" in rres:
                is_tk = bool(rres["tk"])
            else:
                # 打刻の無いレースを後から条件に当てはめて数えるのは、打刻の方式を始める前の日だけ。
                # しきい値はレースの世代(r["g"]。無ければ1 = 0.36)で引く。
                _cfg = sengen_cfg_for(r)
                is_tk = (str(ymd) < SENGEN_STAMP_FROM
                         and is_sengen(top3p, v["code"], r["no"], _cfg)
                         and _picks_ok(r, act, _pay, _cfg.get("min_odds", SENGEN_MIN_ODDS)))
            if is_tk:
                day["sen_n"] += 1
                day["sen_pred_sum"] += top3p
                # 竹プランROI: 1レース300円投資、的中時はpay3t(100円あたり払戻)を回収。
                # フライング・出遅れ・欠場の艇を含む買い目は返還されるので、その分は購入額に数えない
                # (全Rの stake5 と同じ扱い。以前は返還分も 300円のうちに数えていて、2026-10〜12 の
                # 7レース・1,700円ぶん、厳選の回収率を低く出していた。2026-12-27 に直した)。
                # 返還した額は sen_refund に残す(recompute_sengen.py が数え直す時に引き継ぐ)。
                _sp = sengen_picks(r) if "tk" in r else picks[:3]
                _ab = abnormal_lanes.get(key, set())
                _ref = 100 * sum(1 for c in _sp[:3] if any(int(n) in _ab for n in c.split("-")))
                day["sen_stake"] += 300 - _ref
                day["sen_refund"] += _ref
                if act in _sp:
                    day["sen_hit"] += 1
                    day["sen_ret"] += pays.get(key, 0)
                    if pays.get(key, 0) < 300 - _ref:
                        day["sen_hitloss"] += 1
            if "mt" in r:
                is_mt = bool(r["mt"])
            elif "mt" in rres:
                is_mt = bool(rres["mt"])
            else:
                is_mt = is_matsu(top4p, v["code"], r["no"]) and _matsu_ok(r, act, _pay)
            if is_mt:
                day["prm_n"] += 1
                day["prm_pred_sum"] += top4p
                # 松プランROI: 1レース400円投資、的中時はpay3tを回収
                day["prm_stake"] += 400
                if act in picks[:4]:
                    day["prm_hit"] += 1
                    day["prm_ret"] += pays.get(key, 0)
                    if pays.get(key, 0) < 400:
                        day["prm_hitloss"] += 1
            if picks and picks[0] == act:
                day["top1_hit"] += 1
            # F/L等の異常艇が絡む組番は全額返還されるため、実投入額(返還されない点数)のみを
            # stakeに計上する(1点あたり100円: stake5=500円/5点, stake6=600円/6点と整合)。
            ab = abnormal_lanes.get(key, set())

            def _combo_ok(c):
                if not ab:
                    return True
                return not any(int(n) in ab for n in c.split("-"))

            day["stake5"] += 100 * sum(1 for c in picks[:5] if _combo_ok(c))
            if act in picks[:5]:
                day["top5_hit"] += 1
                day["return5"] += pays.get(key, 0)
            day["stake6"] += 100 * sum(1 for c in picks[:6] if _combo_ok(c))
            if act in picks[:6]:
                day["top6_hit"] += 1
                day["return6"] += pays.get(key, 0)
            if act in picks[:10]:
                day["top10_hit"] += 1
            # 当日予測バッジ(注目/様子見)別の全R実績。打刻値race["att"]のあるレースのみ。
            # 基準はstake5/return5(TOP5・500円・返還控除)と同一で、両者の合計は全Rの内訳。
            # 9/1以前の履歴はaccuracy.jsonへ一括遡及済み(2026-09-02、導入時点の較正を
            # 全日に適用しevaluateで再集計・全81日で公表値と一致を検証)。較正表は毎朝
            # 変わるため、遡及の再実行は数字を動かす=後出しになる。原則やらないこと。
            if r.get("att") is not None:
                g = "att" if r["att"] else "yos"
                day[g + "_n"] += 1
                day[g + "_stake"] += 100 * sum(1 for c in picks[:5] if _combo_ok(c))
                if act in picks[:5]:
                    day[g + "_hit"] += 1
                    day[g + "_ret"] += pays.get(key, 0)
    return day


# 既定(--date なし)の実行で、前日より前の何日ぶんまで「取り込み漏れ」を探して埋めるか。
CATCHUP_DAYS = 7


def _missed_days(yesterday: str) -> list:
    """前日より前の CATCHUP_DAYS 日のうち、予測は公開したのに実績(accuracy.json)に日の行が無い日を
    古い順に返す。朝の処理は前日ぶんしか取り込まないので、その日の全ての回が失敗すると(成績ファイルの
    公開遅れ、取得元の障害など)、その日は成績データにも的中実績にも永久に入らなかった(2026-12-26 の
    点検で見つけた穴。発生はしていない)。次の日以降の朝がここで拾う。"""
    try:
        acc = json.loads((ROOT / "docs" / "accuracy.json").read_text())
        have = {d.get("date") for d in acc.get("days") or []}
    except Exception:
        return []   # 実績が読めない時は埋めに行かない(前日ぶんの処理が同じ失敗を知らせる)
    base = datetime.strptime(yesterday, "%Y%m%d")
    out = []
    for back in range(CATCHUP_DAYS, 0, -1):
        d = (base - timedelta(days=back)).strftime("%Y%m%d")
        if d in have:
            continue
        try:
            pred = json.loads((ROOT / "docs" / "predictions" / f"{d}.json").read_text())
        except Exception:
            continue
        if any(v.get("races") for v in pred.get("venues") or []):
            out.append(d)
    return out


def process_day(ymd: str, skip_dataset: bool = False) -> str:
    """1日ぶんを成績データと的中実績へ反映する。戻り値: "ok" / "none"(開催なし) / "no_k"(成績が未公開)。"""
    df = build_day(ymd)
    if df is None:
        print(f"{ymd}: no data (no races held)")
        return "none"
    if not df.attrs.get("has_k", True):
        # 番組表だけ有って成績がまだ無い。以前はこのまま書き込み、成績データに「全レース結果なし」の行を、
        # 的中実績に「0レース」の日を足していた。daily_gate は日の行が有れば反映済みと見るので、
        # その日は後の回でもやり直されなかった。書き込まずに戻る(呼び出し側がやり直しへ回す)。
        print(f"{ymd}: 成績(K)がまだ公開されていない。この日は書き込まない")
        return "no_k"
    if not skip_dataset:
        save_year(df, ymd[:4])

    day = evaluate(ymd, df)
    if day:
        acc_path = ROOT / "docs" / "accuracy.json"
        acc = json.loads(acc_path.read_text()) if acc_path.exists() else {"days": []}
        acc["days"] = [d for d in acc["days"] if d["date"] != ymd] + [day]
        acc["days"].sort(key=lambda d: d["date"])
        # 日の行は全部残す。以前は直近365日で切っていたが、そのままだと公開から1年(2027-06-13)を過ぎた
        # 朝から古い日が1日ずつ落ち、画面の「累計」と厳選の通算(2026-08-04〜)が黙って「直近365日」の
        # 数字に変わってしまう(2026-12-26 に外した)。1日約0.6KB なので、10年分でも約2MB。
        t = {"races": 0, "win_hit": 0, "top1_hit": 0, "top5_hit": 0, "top6_hit": 0,
             "top10_hit": 0, "stake5": 0, "return5": 0, "stake6": 0, "return6": 0,
             "fuku_hit": 0, "sen_n": 0, "sen_hit": 0, "sen_pred_sum": 0.0, "top5_pred_sum": 0.0,
             "prm_n": 0, "prm_hit": 0, "prm_pred_sum": 0.0,
             "sen_stake": 0, "sen_ret": 0, "prm_stake": 0, "prm_ret": 0,
             "sen_hitloss": 0, "prm_hitloss": 0,
             "att_n": 0, "att_hit": 0, "att_stake": 0, "att_ret": 0,
             "yos_n": 0, "yos_hit": 0, "yos_stake": 0, "yos_ret": 0}
        for d in acc["days"]:
            for k in t:
                t[k] += d.get(k, 0)
        acc["total"] = t
        _atomic_write_text(acc_path, json.dumps(acc, ensure_ascii=False))
        print("accuracy:", json.dumps(day, ensure_ascii=False))
    return "ok"


def main():
    yesterday = (datetime.now(JST) - timedelta(days=1)).strftime("%Y%m%d")
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    ap.add_argument("--skip-dataset", action="store_true")
    a = ap.parse_args()

    if a.date is None:
        # 取り込み漏れの日を先に埋める(古い順)。失敗しても前日ぶんの処理は行う。
        for d in _missed_days(yesterday):
            print(f"::warning::{d} の結果が実績に入っていなかった。取り込み直す")
            try:
                process_day(d, a.skip_dataset)
            except Exception as e:
                print(f"::warning::{d} の取り込み直しに失敗した({type(e).__name__}: {e})。次の回がもう一度試す")

    ymd = a.date or yesterday
    if process_day(ymd, a.skip_dataset) == "no_k":
        # 終了コードを非0にして、この手順の失敗として残す(daily は continue-on-error で先へ進み、
        # daily_gate が「前日の結果が実績に未反映」と見て次の回がやり直す)。
        sys.exit(2)


if __name__ == "__main__":
    main()
