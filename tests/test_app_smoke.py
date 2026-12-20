"""
アプリ全体のスモークテスト（Streamlit AppTest）

実際の app.py を通し、入力→生成→結果表示・CTA・エラー処理が壊れていないことを確認する。
GeminiClient は必ず偽物に差し替える（APIは呼ばない・実キーも読まない）。
"""
import json
import os
import re
import sys
from datetime import timedelta

import pandas as pd
import pytest
import streamlit_cookies_controller
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import ElementTree

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

import src.ai  # noqa: E402
from src.config import (  # noqa: E402
    AMAZON_DAILY_TRAINER_LIST_URL, AMAZON_RACE_SHOES_LIST_URL, AMAZON_STORE_URL, GEMINI_FALLBACK_LABEL, GEMINI_FALLBACK_MODEL,
    SHOE_CTA_VARIANTS, SHOE_FINDER_URL, jst_now,
)


def make_plan(weeks):
    menus = [("休養", "", ""), ("T 閾値走", "12km", "T 4:35/km"), ("Eジョグ", "10km", "E 5:40/km")]
    days = [{"date": f"01/{i + 1:02d}", "menu": menus[i % 3][0], "distance": menus[i % 3][1],
             "pace": menus[i % 3][2], "advice": "無理をしない"} for i in range(7)]
    return json.dumps({"plan": {
        "introduction": "導入文です", "basic_info": {"target_race": "テストマラソン"},
        "vdot_paces": {}, "phase_overview": "概要です",
        "weekly_schedules": [{"week": w + 1, "dates": "d", "days": days, "total_distance": "50km"}
                             for w in range(weeks)],
        "precautions": ["注意です"], "coach_message": "メッセージです", "footer": "f"}}, ensure_ascii=False)


class FakeClient:
    """モデル名を受け、respond(model_name) の結果を返す/送出する偽クライアント"""
    respond = None
    calls = []

    def __init__(self, api_key, model_name=None):
        assert api_key == "dummy"
        self.model_name = model_name

    def generate_content(self, prompt, max_output_tokens=None):
        type(self).calls.append((self.model_name, prompt))
        return type(self).respond(self.model_name, prompt)


def full_plan(_model, prompt):
    return make_plan(int(re.search(r"全(\d+)週間のトレーニング計画", prompt).group(1)))


class FakeCookies:
    store = {}

    def get(self, name):
        return type(self).store.get(name)

    def set(self, name, value, **opts):
        type(self).store[name] = value


@pytest.fixture
def app(monkeypatch):
    monkeypatch.chdir(APP_DIR)
    FakeCookies.store = {}
    monkeypatch.setattr(streamlit_cookies_controller, "CookieController", FakeCookies)
    monkeypatch.setattr(src.ai, "GeminiClient", FakeClient)
    FakeClient.calls = []
    FakeClient.respond = staticmethod(full_plan)
    at = AppTest.from_file(os.path.join(APP_DIR, "app.py"), default_timeout=60)
    at.secrets["GEMINI_API_KEY"] = "dummy"
    at.secrets["ADMIN_PASSWORD"] = "test-admin"
    return at


def by_label(items, label):
    return next(i for i in items if label in i.label)


def submit(at, weeks_ahead=20):
    at.run()
    by_label(at.text_input, "ニックネーム").set_value("太郎")
    by_label(at.text_input, "本番レース名").set_value("テストマラソン")
    by_label(at.date_input, "本番レース日").set_value(jst_now().date() + timedelta(weeks=weeks_ahead))
    by_label(at.button, "トレーニング計画を作成").click()
    at.run()
    assert not at.exception
    # AppTestはスクリプト内のst.rerun()前の要素（入力フォーム・待機画面）を木に残すため、
    # 空の木から描き直して実際の画面と同じ状態にする
    at._tree = ElementTree()
    at._tree._runner = at
    return at.run()


def md(at):
    return "\n".join(str(m.value) for m in at.markdown)


def test_initial_render(app):
    app.run()
    assert not app.exception
    assert FakeClient.calls == []


def test_blank_nickname_and_race_name_still_generate(app):
    """ニックネーム・レース名は任意（2026-12 本人指示）。空欄でも計画を作る"""
    app.run()
    by_label(app.button, "トレーニング計画を作成").click().run()
    assert not app.exception
    assert len(app.error) == 0
    assert app.session_state.user_data["name"] == ""
    assert app.session_state.user_data["race_name"] == "本番レース"
    assert any("あなたの計画" in m.value for m in app.markdown)


def test_url_params(app):
    for k, v in {"best_h": "3", "best_m": "29", "best_s": "30",
                 "target_h": "3", "target_m": "19", "target_s": "50"}.items():
        app.query_params[k] = v
    submit(app)
    assert not app.exception
    assert app.session_state.user_data["current_time"] == "3:29:30"
    assert app.session_state.user_data["target_time"] == "3:19:50"


def test_generate_and_persist(app):
    submit(app)
    assert not app.exception
    assert app.session_state.generation_state == "done"
    assert app.session_state.plan_data["introduction"] == "導入文です"
    assert len(app.session_state.plan_data["weekly_schedules"]) == app.session_state.training_weeks
    plan = app.session_state.training_plan
    app.run()
    assert not app.exception
    assert app.session_state.training_plan == plan
    assert "導入文です" in md(app)
    assert len(FakeClient.calls) == 1  # 再実行で二重生成しない


def test_result_ctas(app):
    submit(app)
    text = md(app)
    stats = app.session_state.plan_stats
    assert stats["cta_category"] in SHOE_CTA_VARIANTS
    for url in (AMAZON_DAILY_TRAINER_LIST_URL, AMAZON_RACE_SHOES_LIST_URL):
        tag = re.search(r'<a [^>]*href="' + re.escape(url) + r'"[^>]*>', text).group(0)
        assert "sponsored" in tag and 'target="_blank"' in tag
    assert "Amazonのアソシエイト" in text
    # シューズ診断CTA：リンクの整数VDOTでCSVを引いた値（診断ページと同じ）が並ぶ
    vdot = int(re.search(re.escape(SHOE_FINDER_URL) + r"\?vdot=(\d+)", text).group(1))
    p = pd.read_csv(os.path.join(APP_DIR, "data", "vdot_pace.csv")).rename(columns=str.strip).set_index("VDot").loc[vdot]
    for fast, slow in (("T", "M"), ("R", "I"), ("E_max", "E_min")):
        assert f"{p[fast]}–{p[slow]}" in text
    assert f"VDOT {vdot} の練習ペースで診断" in text
    # フェーズ1・3終了後のCTA（計画本文）
    assert app.session_state.training_plan.count(AMAZON_STORE_URL) == 2


def test_short_plan_warning_survives_rerun(app):
    FakeClient.respond = staticmethod(lambda m, p: make_plan(3))
    submit(app)
    app.run()
    assert any("3週分しか" in w.value for w in app.warning)


def test_fallback_label(app, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)

    def respond(model, prompt):
        if model != GEMINI_FALLBACK_MODEL:
            raise RuntimeError("503_SERVICE_UNAVAILABLE")
        return full_plan(model, prompt)
    FakeClient.respond = staticmethod(respond)
    submit(app)
    assert app.session_state.plan_used_fallback
    assert any(GEMINI_FALLBACK_LABEL in c.value for c in app.caption)
    # 表示名と実モデルIDの同期（例: "Gemini 3.6 Flash" ⇔ "gemini-3.6-flash"）
    assert GEMINI_FALLBACK_LABEL.lower().replace(" ", "-") == GEMINI_FALLBACK_MODEL


@pytest.mark.parametrize("bad", ["{broken", ""])
def test_bad_response_shows_retry(app, bad):
    FakeClient.respond = staticmethod(lambda m, p: bad)
    submit(app)
    assert not app.exception
    assert app.session_state.generation_state == "error"
    n = len(FakeClient.calls)
    app.run()
    assert len(FakeClient.calls) == n  # 自動再生成しない
    FakeClient.respond = staticmethod(full_plan)
    by_label(app.button, "再生成").click().run()
    assert app.session_state.generation_state == "done"


def test_plan_count_incremented_on_success(app):
    submit(app)
    assert app.session_state.generation_state == "done"
    assert app.session_state.plan_count == 1
    assert FakeCookies.store["amc_plan_count"] == "1"
    assert FakeCookies.store["amc_date"] == jst_now().strftime("%Y-%m-%d")


def test_plan_count_not_incremented_on_error(app):
    FakeClient.respond = staticmethod(lambda m, p: "{broken")
    submit(app)
    assert app.session_state.generation_state == "error"
    assert app.session_state.plan_count == 0
    assert "amc_plan_count" not in FakeCookies.store


def test_counts_reset_when_date_changes(app):
    app.run()
    app.session_state.plan_count, app.session_state.counts_loaded = 1, True
    app.session_state.counts_date = "2020-01-01"
    app.run()
    assert app.session_state.plan_count == 0
    assert app.session_state.counts_date == jst_now().strftime("%Y-%m-%d")


def test_cookie_written_before_date_reset(app):
    app.run()
    ss = app.session_state
    ss.plan_count, ss.cookie_write_pending, ss.counts_date, ss.counts_loaded = 1, True, "2020-01-01", True
    app.run()
    assert FakeCookies.store["amc_plan_count"] == "1"


def test_broken_cookie_value_treated_as_zero(app):
    FakeCookies.store = {"amc_date": jst_now().strftime("%Y-%m-%d"), "amc_plan_count": "abc"}
    app.run()
    app.run()  # 初回描画はCookie読み込みをスキップするため2回目で読む
    assert not app.exception
    assert app.session_state.counts_loaded is True
    assert app.session_state.plan_count == 0


def test_yesterday_cookie_treated_as_zero(app):
    yesterday = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    FakeCookies.store = {"amc_date": yesterday, "amc_plan_count": "1"}
    app.run()
    app.run()
    assert app.session_state.counts_loaded is True
    assert app.session_state.plan_count == 0


def test_new_submission_resets_plan(app):
    # 1セッションで2回生成するため、上限に止められないよう管理者モードにする
    app.run()
    app.session_state.is_admin = True
    submit(app)
    app.session_state["form_submitted"] = False
    app.session_state["plan_warning"] = "古い警告"
    FakeClient.respond = staticmethod(lambda m, p: "{broken")
    submit(app)
    assert app.session_state.plan_data is None
    assert app.session_state.plan_warning is None
    assert app.session_state.selected_week is None


def test_week_switch_and_phase_end_cta(app):
    def btn(key):
        return next(b for b in app.button if b.key == key)

    def has_cta(t):
        return any("amc-card cta" in m.value and t in m.value for m in app.markdown)

    submit(app)
    n = len(FakeClient.calls)
    weeks = app.session_state.training_weeks
    assert app.session_state.selected_week == 1
    assert btn("amc_prev").disabled and not btn("amc_next").disabled
    assert len([b for b in app.button if b.key.startswith("amc_wk_")]) == weeks
    assert not has_cta("基礎構築期を終えたあなたへ")
    last = weeks // 4
    btn(f"amc_wk_{last}").click().run()
    assert has_cta("基礎構築期を終えたあなたへ")
    btn("amc_next").click().run()  # 期をまたいで次の週へ
    assert app.session_state.selected_week == last + 1
    assert not has_cta("基礎構築期を終えたあなたへ")
    btn(f"amc_wk_{last * 3}").click().run()
    assert has_cta("レース本番が近づいて")
    btn(f"amc_wk_{weeks}").click().run()
    assert btn("amc_next").disabled
    btn("amc_prev").click().run()
    assert app.session_state.selected_week == weeks - 1
    assert not app.exception and len(FakeClient.calls) == n


def test_unusable_schedule_falls_back_to_markdown(app):
    FakeClient.respond = staticmethod(lambda m, p: '{"plan": {"introduction": "導入文です"}}')
    submit(app)
    assert not app.exception
    assert any("## はじめに" in m.value for m in app.markdown)
    assert any("この計画を支えるギア" in m.value for m in app.markdown)  # 汎用CTA


def test_intermediate_goal(app):
    for k, v in {"best_h": "5", "target_h": "3", "target_m": "0"}.items():
        app.query_params[k] = v
    submit(app)
    assert not app.exception
    assert "今回の中間目標タイム" in md(app)
    assert "中間目標タイム: " + app.session_state.user_data["adjusted_marathon_time"] in app.session_state.training_plan


def test_url_params_out_of_range_use_defaults(app):
    for k, v in {"best_h": "9", "best_m": "75", "target_h": "1", "target_s": "x"}.items():
        app.query_params[k] = v
    app.run()
    assert not app.exception
    assert [app.number_input(key=k).value for k in ("current_h", "current_m", "target_h", "target_s")] == [4, 0, 3, 0]


def test_point_sessions_follow_training_days(app):
    app.run()
    app.radio(key="amc_pill_point").set_value(4).run()
    assert app.radio(key="amc_pill_point").value == 4
    app.radio(key="amc_pill_days").set_value(3).run()
    # 選べる範囲に収め、画面で知らせる（以前は送信時に黙って2へ戻っていた）
    assert app.radio(key="amc_pill_point").value == 3
    assert any("週3回になります" in c.value for c in app.caption)
    app.radio(key="amc_pill_days").set_value(6).run()
    assert app.radio(key="amc_pill_point").value == 4  # 日数を戻せば選んだ回数も戻る


def test_submitted_values_match_screen(app):
    app.run()
    app.radio(key="amc_pill_point").set_value(4).run()
    app.radio(key="amc_pill_days").set_value(3).run()
    submit(app)
    ud = app.session_state.user_data
    assert (ud["original_training_days"], ud["original_point_training_days"]) == (3, 3)
    assert (ud["age"], ud["gender"], ud["original_weekly_distance"]) == (40, "男性", 60)


def test_live_preview(app):
    app.run()
    text = md(app)
    assert "現在のVDOT" in text and "週間の計画" in text
    assert FakeClient.calls == []
    by_label(app.date_input, "本番レース日").set_value(jst_now().date() + timedelta(weeks=8)).run()
    assert "過去の日付から始まる計画" in md(app)
    app.number_input(key="weekly_distance").set_value(10).run()
    assert "自動調整します" in md(app)
    assert not app.exception and FakeClient.calls == []


def test_footer_links(app):
    app.run()
    assert "https://akirun.net/ai-marathon-coach-guide/" in md(app) and 'href="https://akirun.net/"' in md(app)


def test_scroll_to_top_only_once(app):
    submit(app)
    assert app.session_state.scroll_to_top is False
    assert not app.exception


def test_training_style_singles_limits_point_sessions(app):
    app.run()
    assert app.radio(key="amc_pill_style").value == "標準"
    app.radio(key="amc_pill_point").set_value(4).run()
    app.radio(key="amc_pill_style").set_value("ノルウェー式シングルス").run()
    # シングルスは週2〜3回。4回を選んでいたら3回に収め、理由を知らせる
    assert app.radio(key="amc_pill_point").options == ["2", "3"]
    assert app.radio(key="amc_pill_point").value == 3
    assert any("ノルウェー式シングルスに合わせて" in c.value for c in app.caption)
    assert any("3分・6分・10分" in c.value for c in app.caption)
    # 標準に戻すと4回まで選べる
    app.radio(key="amc_pill_style").set_value("標準").run()
    assert app.radio(key="amc_pill_point").options == ["1", "2", "3", "4"]


def test_training_style_singles_raises_one_session_to_two(app):
    app.run()
    app.radio(key="amc_pill_point").set_value(1).run()
    app.radio(key="amc_pill_style").set_value("ノルウェー式シングルス").run()
    assert app.radio(key="amc_pill_point").value == 2
    assert any("週2回になります" in c.value for c in app.caption)


# ---- 回数制限 STEP B ----

def _limit_reached(app):
    app.run()
    app.session_state.plan_count, app.session_state.counts_loaded = 1, True


def _texts(items):
    return "\n".join(str(i.value) for i in items)


def test_limit_hides_button_and_warns(app):
    _limit_reached(app)
    app.run()
    assert not any("トレーニング計画を作成" in b.label for b in app.button)
    assert "1日あたりの計画生成は1回までです" in _texts(app.warning)


def test_limit_blocks_generation_on_result_page(app):
    # 管理者で一度生成して結果画面の状態を作り、管理者を外して未生成状態に戻す
    app.run()
    app.session_state.is_admin = True
    submit(app)
    n = len(FakeClient.calls)
    ss = app.session_state
    ss.is_admin, ss.plan_count, ss.counts_loaded = False, 1, True
    ss.training_plan, ss.plan_data, ss.generation_state = None, None, "pending"
    app.run()
    assert not app.exception
    assert len(FakeClient.calls) == n  # 上限時はAPIを呼ばない
    assert app.session_state.generation_state == "pending"
    assert "1日あたりの計画生成は1回までです" in _texts(app.warning)
    by_label(app.button, "入力に戻る").click()
    app.run()
    assert app.session_state.form_submitted is False


def test_quota_card_text(app):
    app.run()
    assert "今日の残り：計画 <b>1</b> 回" in md(app)
    app.session_state.is_admin = True
    app.run()
    assert "管理者モード（回数制限なし）" in md(app)


def _login(app, pw):
    app.run()
    by_label(app.text_input, "管理者パスワード").set_value(pw)
    by_label(app.button, "ログイン").click()
    return app.run()


def test_admin_login_ok_bypasses_limit(app):
    _limit_reached(app)
    _login(app, "test-admin")
    assert app.session_state.is_admin is True
    assert any("トレーニング計画を作成" in b.label for b in app.button)
    assert not any("1日あたりの計画生成" in str(w.value) for w in app.warning)


def test_admin_login_wrong_password(app):
    _login(app, "wrong")
    assert app.session_state.is_admin is False
    assert "パスワードが違います" in _texts(app.error)


@pytest.mark.parametrize("configured", ["", None])
def test_admin_login_rejected_when_password_unset(app, configured):
    if configured is None:
        del app.secrets["ADMIN_PASSWORD"]
    else:
        app.secrets["ADMIN_PASSWORD"] = configured
    _login(app, "")
    assert app.session_state.is_admin is False
    assert "パスワードが違います" in _texts(app.error)


def test_admin_logout(app):
    app.run()
    app.session_state.is_admin = True
    app.run()
    by_label(app.button, "ログアウト").click()
    app.run()
    assert app.session_state.is_admin is False
