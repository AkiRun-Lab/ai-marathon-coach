"""
結果画面の表示用データ整形（純粋関数・streamlit非依存）

計画JSONはAI生成のため、キー欠落・null・型違いが起こりうる。ここで表示用の文字列・数値に正規化する。
計算ロジックは持たない（強度分類・距離集計は plan_stats を使う）。
"""
import re
from datetime import datetime
from typing import Optional

from .config import NUM_PHASES
from .plan_stats import classify_day, parse_distance_km

PHASE_NAMES = ["基礎構築期", "強化期", "実践期", "調整期"]
PHASE_PURPOSES = [
    "Eペース中心で有酸素能力の土台をつくる",
    "T・Iペースで持久力とスピードを強化する",
    "Mペースを増やしてレースペースに適応する",
    "レース特異的な仕上げ（テーパリングは最後の2週間）",
]


def text(value) -> str:
    """AI由来の値を1行の表示文字列にする（None・リスト等も許容）"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(t for t in (text(v) for v in value) if t)
    if isinstance(value, dict):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def km_text(value) -> str:
    """距離の丸めはここに統一する（画面内での値の食い違い防止）"""
    try:
        return str(int(float(value) + 0.5))
    except (TypeError, ValueError, OverflowError):
        return "-"


def phase_ranges(training_weeks: int) -> list:
    """[(開始週, 終了週)] を4フェーズ分返す（プロンプトと同じ割り方。端数は最終フェーズ）"""
    size = training_weeks // NUM_PHASES
    return [(size * i + 1, size * (i + 1) if i < NUM_PHASES - 1 else training_weeks)
            for i in range(NUM_PHASES)]


def phase_index(week_no: int, training_weeks: int) -> int:
    for i, (start, end) in enumerate(phase_ranges(training_weeks)):
        if start <= week_no <= end:
            return i
    return NUM_PHASES - 1


def _race_label(race_date) -> Optional[tuple]:
    try:
        d = datetime.strptime(str(race_date), "%Y-%m-%d")
    except ValueError:
        return None
    return d.month, d.day


def _is_race_day(date_text: str, race_md) -> bool:
    m = re.match(r"(?:\d{4}/)?(\d{1,2})/(\d{1,2})(?!\d)", date_text)
    return bool(race_md and m and (int(m.group(1)), int(m.group(2))) == race_md)


def build_weeks(plan, training_weeks: int, race_date=None) -> list:
    """計画dictを週カード用データにする。表示できる週がなければ空リスト。

    戻り値の各要素: {no, phase, dates, total, days:[{date, kind, menu, distance, pace, advice, km, bar, race}]}
    noは配列順（1始まり）。AIの week 値は型も連番も保証されないため使わない。
    """
    raw = plan.get("weekly_schedules") if isinstance(plan, dict) else None
    if not isinstance(raw, list):
        return []
    race_md = _race_label(race_date)
    weeks = []
    for no, week in enumerate(raw, start=1):
        if not isinstance(week, dict):
            continue
        raw_days = week.get("days")
        days = []
        for d in raw_days if isinstance(raw_days, list) else []:
            if not isinstance(d, dict):
                continue
            menu, pace = text(d.get("menu")), text(d.get("pace"))
            date = text(d.get("date"))
            days.append({
                "date": date, "kind": classify_day(menu, pace), "menu": menu or "-",
                "distance": text(d.get("distance")), "pace": pace, "advice": text(d.get("advice")),
                "km": parse_distance_km(text(d.get("distance"))) or 0.0,
                # 同じ月日が計画の初めに現れることもあるため、最終週に限る
                "race": no == len(raw) and _is_race_day(date, race_md),
            })
        longest = max((d["km"] for d in days), default=0.0)
        for d in days:
            km = d["km"]
            d["bar"] = 100.0 * km / longest if longest > 0 and d["kind"] != "rest" else 0.0
        weeks.append({"no": no, "phase": phase_index(no, training_weeks),
                      "dates": text(week.get("dates")), "total": text(week.get("total_distance")),
                      "days": days})
    return weeks if any(w["days"] for w in weeks) else []


def default_week_no(start_date, today, num_weeks: int) -> int:
    """初期表示する週。計画期間中なら今日を含む週、開始前は第1週、終了後は最終週。"""
    try:
        n = (today.date() - start_date.date()).days // 7 + 1
    except AttributeError:
        return 1
    return max(1, min(n, max(num_weeks, 1)))


def current_week_no(start_date, today, num_weeks: int) -> Optional[int]:
    """今日を含む週。計画期間外ならNone"""
    try:
        n = (today.date() - start_date.date()).days // 7 + 1
    except AttributeError:
        return None
    return n if 1 <= n <= num_weeks else None


def race_km(weeks) -> float:
    """レース当日の距離（練習量の集計から除くため）"""
    return sum(d["km"] for w in weeks or [] for d in w["days"] if d["race"])


def load_summary(stats, weeks=None) -> Optional[dict]:
    """{weeks, total, avg, peak_week, peak} （表示用文字列）。集計不能ならNone

    weeks（build_weeksの戻り値）があれば、最終週からレース当日の距離を除く。
    含めるとレース週が「ピーク週」になってしまうため。
    """
    load = stats.get("weekly_load") if isinstance(stats, dict) else None
    if not isinstance(load, list):
        return None
    rows = []
    for w in load:
        if not isinstance(w, dict):
            continue
        try:
            rows.append((w.get("week"), float(w.get("total_km") or 0.0)))
        except (TypeError, ValueError):
            rows.append((w.get("week"), 0.0))
    if not rows:
        return None
    rows[-1] = (rows[-1][0], max(0.0, rows[-1][1] - race_km(weeks)))
    if max(km for _w, km in rows) <= 0:
        return None
    total = sum(km for _w, km in rows)
    peak_week, peak = max(rows, key=lambda r: r[1])
    return {"weeks": len(rows), "total": km_text(total), "avg": km_text(total / len(rows)),
            "peak_week": peak_week, "peak": km_text(peak)}


def shoe_split(weeks) -> Optional[dict]:
    """Eペースだけの日（E）と速い練習を含む日（M/T/I/R）の距離と割合

    レース当日・「その他」・休養は含めない。日単位の分類のため「速いペースの距離」ではない。
    どちらかが0kmなら2足の提案にならないためNone。
    """
    easy = fast = 0.0
    for week in weeks or []:
        for d in week["days"]:
            if d["race"]:
                continue
            if d["kind"] == "E":
                easy += d["km"]
            elif d["kind"] in ("M", "T", "I", "R"):
                fast += d["km"]
    easy_km, fast_km = km_text(easy), km_text(fast)
    if "0" in (easy_km, fast_km):
        return None
    pct = int(easy / (easy + fast) * 100 + 0.5)
    return {"easy_km": easy_km, "fast_km": fast_km, "easy_pct": pct, "fast_pct": 100 - pct}


def time_diff_text(current: str, target: str) -> str:
    """'3:29:30','3:19:50' → '−9:40'"""
    try:
        sec = [sum(int(x) * u for x, u in zip(t.split(":"), (3600, 60, 1))) for t in (current, target)]
    except (ValueError, AttributeError):
        return ""
    diff = sec[1] - sec[0]
    a = abs(diff)
    body = f"{a // 3600}:{a % 3600 // 60:02d}:{a % 60:02d}" if a >= 3600 else f"{a // 60}:{a % 60:02d}"
    return ("−" if diff < 0 else "+" if diff > 0 else "±") + body


def build_download(plan_md: str, name: str, used_fallback: bool, fallback_label: str, today) -> tuple:
    """ダウンロード用の (Markdown文字列, ファイル名)"""
    content = plan_md
    if used_fallback:
        # 注記はダウンロード内容の先頭に付ける（計画本文そのものには混ぜない）
        content = f"> ※ APIの混雑のため、代替モデル（{fallback_label}）で生成しました。\n\n" + plan_md
    # ファイル名に使えない文字・空白をアンダースコアに置換
    safe = re.sub(r'[\\/:*?"<>|\s]+', '_', name).strip('_') or 'user'
    return content, f"training_plan_{safe}_{today.strftime('%Y%m%d')}.md"
