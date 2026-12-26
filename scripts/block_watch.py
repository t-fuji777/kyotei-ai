#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""この実行機が boatrace.jp から拒否(403)されているかを見分ける。開催中ループ(auto-update)が毎周回呼ぶ。

経緯(2026-12-26): GitHub の実行機は回ごとに別のサーバーで、まれに boatrace.jp / mbrace.or.jp から
丸ごと拒否される実行機に当たる。2026-12-12 と 12-26 の朝は、7:00 から5時間の引き継ぎ(10:05 頃)まで
結果・オッズ・展示・再予測が1件も取れず、その間のレースは全てオッズも展示も無いまま締切15分前の
確定になった(12-26 は10レース、12-12 は13レース。5R 以降の確定が始まる前だったので厳選の候補は
巻き込まれなかった)。次の実行機に替わった瞬間に直っているので、拒否されていると分かった時点で
5時間を待たずに交代すればよい。

仕組み:
  1. scripts/common.http_get が成否を数え、各スクリプトの終了時に FETCH_STAT_FILE へ1行足す。
  2. この処理がそれを読み(読んだ分は消す)、前回の確認からの取得が「成功0・拒否1以上」だった時だけ
     boatrace.jp を PROBE_TRIES 回たたいて確かめる。全て 403 なら拒否と判定する。
     1回でも届けば拒否ではない(一時的な失敗や、特定のページだけの問題で交代しない)。
  3. 通信が増えるのは、既に拒否が出ている時の確認(最大3回)だけ。

終了コード: 0 = 拒否されていない(または判断材料が無い) / 3 = 拒否されている。
それ以外の失敗(ファイルが読めない等)でも 0 で終わる(見張りの不具合でループを止めない)。
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

PROBE_URL = "https://www.boatrace.jp/owpc/pc/race/index"
PROBE_TRIES = 3
PROBE_GAP_SEC = 8


def read_stats(path) -> dict:
    """FETCH_STAT_FILE に溜まった行を合計して返し、ファイルを空にする。無ければ全て0。"""
    tot = {"ok": 0, "forbidden": 0, "err": 0}
    p = Path(path)
    if not p.exists():
        return tot
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
        p.write_text("", encoding="utf-8")
    except Exception:
        return tot
    for ln in lines:
        try:
            d = json.loads(ln)
        except Exception:
            continue
        for k in tot:
            try:
                tot[k] += int(d.get(k, 0))
            except Exception:
                pass
    return tot


def suspicious(tot) -> bool:
    """前回の確認からの取得が、1件も届かず拒否だけだったか。"""
    return tot["ok"] == 0 and tot["forbidden"] > 0


def probe(get=None, tries=PROBE_TRIES, gap=PROBE_GAP_SEC, sleep=time.sleep) -> bool:
    """boatrace.jp を tries 回たたき、全て 403 なら True(拒否されている)。
    1回でも届く、または 403 以外の失敗(時間切れ・5xx 等)が混じれば False。"""
    if get is None:
        from common import http_get, _is_forbidden

        def get():
            try:
                http_get(PROBE_URL, timeout=15, retries=1)
                return "ok"
            except Exception as e:
                return "forbidden" if _is_forbidden(e) else "err"
    for i in range(tries):
        if get() != "forbidden":
            return False
        if i + 1 < tries:
            sleep(gap)
    return True


def main() -> int:
    path = os.environ.get("FETCH_STAT_FILE")
    if not path:
        return 0
    tot = read_stats(path)
    if not suspicious(tot):
        return 0
    print(f"block_watch: この周回の取得は 成功0・拒否{tot['forbidden']}・その他の失敗{tot['err']}。"
          f"boatrace.jp に届くか確かめる", flush=True)
    if probe():
        print("block_watch: 確認の取得も全て 403。この実行機は拒否されている", flush=True)
        return 3
    print("block_watch: 確認の取得は 403 ではなかった。拒否とは判定しない", flush=True)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:   # 見張りの不具合でループを止めない
        print(f"block_watch: 判定できなかった({type(e).__name__})", flush=True)
        code = 0
    # common の終了時の書き出し(確認の取得ぶん)が次の周回の判定に混ざらないよう、数を消してから終わる
    try:
        import common
        for _k in common.HTTP_STAT:
            common.HTTP_STAT[_k] = 0
    except Exception:
        pass
    sys.exit(code)
