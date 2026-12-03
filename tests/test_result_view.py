"""結果画面の表示用整形・HTML部品のテスト"""
import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import result_view as rv
from src.ai.gemini_client import create_md_download
from src.ui import plan_view as pv


def day(**kw):
    d = {"date": "03/28 (日)", "menu": "Eジョグ", "distance": "10km", "pace": "E 5:40/km", "advice": ""}
    d.update(kw)
    return d


@pytest.mark.parametrize("n", [12, 13, 16, 18, 23])
def test_phase_ranges_cover_all_weeks(n):
    r = rv.phase_ranges(n)
    assert [w for s, e in r for w in range(s, e + 1)] == list(range(1, n + 1))
    assert rv.phase_index(n, n) == 3


@pytest.mark.parametrize("plan", [None, {}, {"weekly_schedules": None}, {"weekly_schedules": "x"},
                                  {"weekly_schedules": [None, {"days": None}, {"days": ["x"]}]}])
def test_build_weeks_broken_returns_empty(plan):
    assert rv.build_weeks(plan, 12) == []


def test_build_weeks_tolerates_bad_fields():
    weeks = rv.build_weeks({"weekly_schedules": [
        {"week": "第1週", "dates": None, "total_distance": 50,
         "days": [day(menu=None, distance=12, pace=["a", "b"], advice={"x": 1})]}]}, 12)
    d = weeks[0]["days"][0]
    assert d["menu"] == "-" and d["distance"] == "12" and d["pace"] == "a、b" and d["advice"] == ""
    assert pv.week_html(weeks[0])


def test_race_day_only_in_last_week():
    w = rv.build_weeks({"weekly_schedules": [{"days": [day()]}, {"days": [day(), day(date="03/27 (土)")]}]}, 12, "2027-03-28")
    assert [d["race"] for x in w for d in x["days"]] == [False, True, False]


def test_default_week():
    s = datetime(2026, 12, 7)
    assert rv.default_week_no(s, datetime(2026, 12, 3), 16) == 1
    assert rv.default_week_no(s, datetime(2026, 12, 14, 8), 16) == 2
    assert rv.default_week_no(s, datetime(2027, 12, 1), 16) == 16
    assert rv.current_week_no(s, datetime(2026, 12, 3), 16) is None
    assert rv.current_week_no(s, datetime(2026, 12, 14, 8), 16) == 2
    assert rv.current_week_no(s, datetime(2027, 12, 1), 16) is None


def test_html_is_escaped_and_single_line():
    weeks = rv.build_weeks({"weekly_schedules": [{"days": [day(menu="<script>x</script>\n\n**強調**")]}]}, 12)
    h = pv.week_html(weeks[0]) + pv.hero_html(name="<b>", race="<i>\"", dates="", goal_label="", goal="", sub="", metrics=[])
    assert "<script>" not in h and "\n" not in h
    assert "<b>強調</b>" in h and "&lt;b&gt;さん" in h


def test_time_diff():
    assert rv.time_diff_text("3:29:30", "3:19:50") == "−9:40"
    assert rv.time_diff_text("5:00:00", "3:30:00") == "−1:30:00"
    assert rv.time_diff_text("x", None) == ""


def test_load_summary():
    s = rv.load_summary({"weekly_load": [{"week": 1, "total_km": 40}, {"week": 2, "total_km": 61}]})
    assert s == {"weeks": 2, "total": "101", "avg": "51", "peak_week": 2, "peak": "61"}
    assert rv.load_summary(None) is None
    assert rv.load_summary({"weekly_load": [{"week": 1, "total_km": None}]}) is None


def _race_weeks():
    plan = {"weekly_schedules": [
        {"days": [{"date": "03/01 (月)", "menu": "Eジョグ", "distance": "62km"}]},
        {"days": [{"date": "03/06 (土)", "menu": "Eジョグ", "distance": "21km"},
                  {"date": "03/07 (日)", "menu": "レース", "distance": "42.195km"}]}]}
    return rv.build_weeks(plan, 2, "2027-03-07")


def test_load_summary_excludes_race_day():
    stats = {"weekly_load": [{"week": 1, "total_km": 62}, {"week": 2, "total_km": 63.2}]}
    assert rv.race_km(_race_weeks()) == 42.195
    assert rv.load_summary(stats, _race_weeks()) == {
        "weeks": 2, "total": "83", "avg": "42", "peak_week": 1, "peak": "62"}
    assert rv.load_summary({"weekly_load": [{"week": 1, "total_km": 42}]}, _race_weeks()) is None


def test_shoe_cta_average_matches_summary(monkeypatch):
    from src.ui import components
    out = []
    monkeypatch.setattr(components.st, "markdown", lambda body, **k: out.append(body))
    stats = {"weekly_load": [{"week": 1, "total_km": 62}, {"week": 2, "total_km": 63.2}],
             "cta_category": "balanced", "avg_weekly_km": 62.6, "avg_point_sessions": 2}
    assert components.render_shoe_cta(stats, _race_weeks())
    assert "平均42km" in out[0] and stats["avg_weekly_km"] == 62.6


def test_download():
    c, f = rv.build_download("本文", 'a/b c', False, "L", datetime(2026, 12, 3))
    assert (c, f) == ("本文", "training_plan_a_b_c_20261203.md")
    assert create_md_download(c) == b"\xef\xbb\xbf" + "本文".encode()
    c, f = rv.build_download("本文", "/", True, "Gemini X", datetime(2026, 12, 3))
    assert c == "> ※ APIの混雑のため、代替モデル（Gemini X）で生成しました。\n\n本文" and "_user_" in f


@pytest.mark.parametrize("h", [pv.gear_cta_html(), pv.phase_end_cta_html(0), pv.phase_end_cta_html(2), pv.waiting_cta_html()])
def test_amazon_ctas(h):
    assert "https://www.amazon.co.jp/shop/yancearmstron" in h
    assert 'rel="noopener noreferrer sponsored"' in h and pv.AFFILIATE_NOTE in h


def _weeks(*days):
    return rv.build_weeks({"weekly_schedules": [{"days": list(days)}]}, 12, "2027-03-28")


def test_shoe_split_excludes_race_other_and_rest():
    w = _weeks(day(date="03/22", distance="20km"), day(date="03/23", menu="T 閾値走", pace="T 4:35/km", distance="10km"),
               day(date="03/24", menu="休養", pace="", distance=""), day(date="03/25", menu="筋トレ", pace="", distance="5km"),
               day(date="03/28", menu="本番レース", pace="M 4:44/km", distance="42.2km"))
    assert rv.shoe_split(w) == {"easy_km": "20", "fast_km": "10", "easy_pct": 67, "fast_pct": 33}


@pytest.mark.parametrize("weeks", [None, [], _weeks(day(date="03/22"))])
def test_shoe_split_none_when_one_side_missing(weeks):
    assert rv.shoe_split(weeks) is None


def test_shoe_pair_html():
    h = pv.shoe_pair_html("<x>", {"easy_km": "580", "fast_km": "361", "easy_pct": 62, "fast_pct": 38}, "race")
    assert "\n" not in h and "&lt;x&gt;" in h and pv.AFFILIATE_NOTE in h
    assert h.count('rel="noopener noreferrer sponsored"') == 2 and "回" not in h
    assert h.index('amc-shoe on') > h.index("デイリートレーナー")  # 強調はレースシューズ側
