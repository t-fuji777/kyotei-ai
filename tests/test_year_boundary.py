# -*- coding: utf-8 -*-
"""年またぎ(12/31 → 1/1)と、的中実績を全期間残すことの確認。通信なし・合成データだけ。

レースのデータは年ごとのファイル(data/races/entries_YYYY.csv.gz)なので、1/1 の結果を反映する朝(1/2)に
新しい年のファイルが初めてできる。その前後で、読み込み・特徴量・実績の記録が切れないことを確かめる。

(1) build_dataset.save_year: 新しい年の最初の日は entries_<新年>.csv.gz を新しく作り、前年のファイルは変えない。
(2) entries_io.load_entries: 年ごとのファイルを全部読んで日付順に並べる。before_ymd は年をまたいで切れる。
(3) features.add_features: 1/1 の出走表の特徴量は前年12月の履歴から作られる(出走数の窓が年で切れない)。
    学習時の表(全行)と予測の経路(履歴 + 当日)で 45 列が一致する。
(4) update_results.main: 12/31 分と 1/1 分を続けて反映できる。accuracy.json の日の行は 365 日を超えても
    落とさず、total は残っている全部の日の合計(以前は直近365日で切っていた。2026-12-26 に外した)。

実行: python tests/test_year_boundary.py
"""
import json
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_dataset as BD  # noqa: E402
import entries_io as EIO  # noqa: E402
import update_results as UR  # noqa: E402
from features import add_features, FEATURES  # noqa: E402
from test_features_hist import make_synthetic, same_or_nan  # noqa: E402

KEYS = ["date", "venue", "race_no", "lane"]


def ok(msg):
    print("ok   " + msg)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="year_boundary_"))
    saved = (BD.OUT_DIR, EIO.ROOT, UR.ROOT, UR.build_day, UR.evaluate, sys.argv)
    try:
        BD.OUT_DIR = tmp / "data" / "races"
        EIO.ROOT = tmp
        # 2026-12-03 〜 2027-01-11 の 40 日(1会場・1日3レース)。全選手が12月に走っている
        df = make_synthetic(n_days=40, venues=(3,), races_per_day=3, n_racers=24, seed=7, start="20261203")
        df["date"] = df["date"].astype(str)
        assert df["date"].min() == "20261203" and df["date"].max() == "20270111"
        d26 = df[df["date"] < "20270101"]
        d27 = df[df["date"] >= "20270101"]

        # ---- (1) 年ごとのファイル
        BD.save_year(d26, "2026")
        f26, f27 = BD.OUT_DIR / "entries_2026.csv.gz", BD.OUT_DIR / "entries_2027.csv.gz"
        b26 = f26.read_bytes()
        assert f26.exists() and not f27.exists()
        BD.save_year(d27[d27["date"] == "20270101"], "2027")      # 1/2 の朝に 1/1 分を反映
        assert f27.exists(), "新しい年のファイルができていない"
        assert f26.read_bytes() == b26, "前年のファイルが書き換わった"
        ok("(1) 1/1 分で entries_2027.csv.gz が新しくでき、entries_2026.csv.gz は変わらない")

        # ---- (2) 読み込み
        a = EIO.load_entries()
        assert len(a) == len(d26) + 18 and a["date"].tolist() == sorted(a["date"].tolist())
        assert a["date"].max() == "20270101"
        b = EIO.load_entries("20270101")                          # 1/1 の朝の予測が使う履歴(前日まで)
        assert len(b) == len(d26) and b["date"].max() == "20261231"
        c = EIO.load_entries("20270102")
        assert len(c) == len(d26) + 18 and c["date"].max() == "20270101"
        e = EIO.load_entries("20261231")                          # 前年の日付を指定しても、新年のファイルに邪魔されない
        assert e["date"].max() == "20261230"
        for ymd in sorted(d27["date"].unique())[1:]:              # 残りの日も1日ずつ足す(毎朝の動きと同じ)
            BD.save_year(d27[d27["date"] == ymd], "2027")
        full = EIO.load_entries().reset_index(drop=True)
        want = df.sort_values(KEYS).reset_index(drop=True)
        assert len(full) == len(want) and (full[KEYS].astype(str).to_numpy() == want[KEYS].astype(str).to_numpy()).all()
        ok("(2) 年ごとのファイルを通して読め、before_ymd は年をまたいで切れる")

        # ---- (3) 特徴量(1/1 の出走表)
        D = "20270101"
        upto = df[df["date"] <= D].reset_index(drop=True)
        is_day = upto["date"] == D
        hist, day = upto[~is_day], upto[is_day].copy()
        tr = add_features(upto, upto).loc[day.index, FEATURES].to_numpy(dtype=np.float64)    # 学習時の表
        pr = add_features(hist, day)[FEATURES].to_numpy(dtype=np.float64)                  # 予測の経路
        eq = same_or_nan(tr, pr)
        bad = {FEATURES[j]: int((~eq[:, j]).sum()) for j in range(len(FEATURES)) if (~eq[:, j]).any()}
        assert not bad, f"1/1 の特徴量が学習時の表と予測の経路で食い違う: {bad}"
        for col in ("r_n365", "r_n90"):
            j = FEATURES.index(col)
            assert (pr[:, j] > 0).all(), f"{col}: 前年12月の出走が数えられていない {pr[:, j]}"
        ok("(3) 1/1 の特徴量は前年12月の履歴から作られ、学習時の表と予測の経路で一致する")

        # ---- (4) 結果の反映と実績の記録
        UR.ROOT = tmp
        (tmp / "docs").mkdir()
        shutil.rmtree(BD.OUT_DIR)
        BD.save_year(d26[d26["date"] < "20261231"], "2026")       # 12/30 までが入っている状態から始める
        UR.build_day = lambda ymd: df[df["date"] == ymd].copy()
        UR.evaluate = lambda ymd, day_df: {"date": ymd, "races": len(day_df) // 6, "top5_hit": 1, "sen_n": 1, "sen_hit": 1}
        start = date(2026, 12, 30) - timedelta(days=399)          # 12/30 までの 400 日分の行を先に置く
        seed = [{"date": (start + timedelta(days=i)).strftime("%Y%m%d"), "races": 2, "top5_hit": 1, "sen_n": 1, "sen_hit": 0}
                for i in range(400)]
        assert seed[-1]["date"] == "20261230"
        (tmp / "docs" / "accuracy.json").write_text(json.dumps({"days": seed}), encoding="utf-8")
        for ymd in ("20261231", "20270101"):
            sys.argv = ["update_results.py", "--date", ymd]
            UR.main()
        assert f27.exists() and pd.read_csv(f27, dtype={"date": str})["date"].unique().tolist() == ["20270101"]
        assert pd.read_csv(f26, dtype={"date": str})["date"].max() == "20261231"
        acc = json.loads((tmp / "docs" / "accuracy.json").read_text(encoding="utf-8"))
        dates = [d["date"] for d in acc["days"]]
        assert len(dates) == 402, f"日の行が落ちている({len(dates)} 行。402 のはず)"
        assert dates == sorted(dates) and dates[0] == seed[0]["date"] and dates[-2:] == ["20261231", "20270101"]
        t = acc["total"]
        assert t["races"] == 400 * 2 + 3 + 3 and t["top5_hit"] == 402 and t["sen_n"] == 402 and t["sen_hit"] == 2, t
        sys.argv = ["update_results.py", "--date", "20270101"]    # 同じ日をやり直しても増えない
        UR.main()
        acc2 = json.loads((tmp / "docs" / "accuracy.json").read_text(encoding="utf-8"))
        assert len(acc2["days"]) == 402 and acc2["total"] == t
        ok("(4) 12/31 → 1/1 を続けて反映でき、実績は 365 日を超えても全部残って total は全日の合計")
    finally:
        BD.OUT_DIR, EIO.ROOT, UR.ROOT, UR.build_day, UR.evaluate, sys.argv = saved
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL OK")


if __name__ == "__main__":
    main()
