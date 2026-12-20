"""
マラソントレーニング・プランナー - Streamlit App
ジャック・ダニエルズのVDOT理論に基づくトレーニング計画生成

バージョンは src/config.py の APP_VERSION を正とする
"""

import hmac
import html
import streamlit as st
import streamlit.components.v1 as components
import time
import threading
from datetime import datetime, timedelta

from streamlit_cookies_controller import CookieController

# ローカルモジュール
from src.config import (
    APP_NAME, APP_VERSION, MIN_TRAINING_WEEKS,
    get_max_vdot_diff, validate_training_conditions,
    get_max_output_tokens, jst_now,
    GEMINI_AVAILABLE_MODELS, GEMINI_DEFAULT_MODEL,
    GEMINI_FALLBACK_MODEL, GEMINI_FALLBACK_LABEL, FALLBACK_MAX_ATTEMPTS,
    NUM_PHASES, MAX_PLAN_GENERATIONS_PER_SESSION,
)
from src.data_loader import load_csv_data
from src.vdot import (
    calculate_vdot_from_time,
    calculate_training_paces,
    calculate_marathon_time_from_vdot,
    calculate_phase_vdots,
)
from src.ai import GeminiClient, create_training_prompt
from src.ai.gemini_client import create_md_download, TRAINING_STYLE_SINGLES

TRAINING_STYLES = ["標準", TRAINING_STYLE_SINGLES]
from src.plan_stats import summarize_plan_stats
from src.ui import load_css
from src.ui import plan_view as pv
from src.ui import input_view as iv
from src import result_view as rv
from src.ui.components import (
    render_header,
    render_footer,
    render_vdot_explanation,
    render_shoe_cta,
    render_shoe_finder_cta,
    render_weekly_load_chart,
)


# =============================================
# ページ設定
# =============================================
st.set_page_config(
    page_title=f"{APP_NAME} v{APP_VERSION}",
    page_icon="🏃",
    layout="wide",
    initial_sidebar_state="collapsed"
)


# =============================================
# Cookie による1日あたりの計画生成回数カウント（SDTと同じ作り）
# =============================================
_cookie_controller = CookieController()


def _safe_count(value) -> int:
    """cookie値をintに変換する。破損・改ざん値は0扱い（読み込み不能で
    counts_loaded が永遠に立たなくなるのを防ぐ）"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _load_cookie_counts(controller) -> int:
    """読み込み専用。書き込みは cookie_write_pending ブロックで行う。
    Cookieの日付が今日（JST）でなければ0扱い。"""
    today = jst_now().strftime("%Y-%m-%d")
    cookie_date = controller.get("amc_date") or ""
    if cookie_date != today:
        return 0
    return _safe_count(controller.get("amc_plan_count") or "0")


def _plan_limited() -> bool:
    return st.session_state.plan_count >= MAX_PLAN_GENERATIONS_PER_SESSION and not st.session_state.is_admin


# =============================================
# セッション状態の初期化
# =============================================
def init_session_state():
    """セッション状態を初期化"""
    defaults = {
        "form_submitted": False,
        "user_data": {},
        "calculated_vdot": None,
        "target_vdot": None,
        "training_paces": None,
        "training_plan": None,
        "plan_stats": None,
        # パース済みの計画dict（結果画面のカード表示用。型は保証されないため利用側で防御する）
        "plan_data": None,
        # 週数不足の警告文（rerunで消えないよう保持する）
        "plan_warning": None,
        # 結果画面で選択中の週（計画の配列順・1始まり）
        "selected_week": None,
        # 次の結果画面の描画で先頭へスクロールするか（送信直後・生成完了直後のみ）
        "scroll_to_top": False,
        "data_loaded": False,
        "training_weeks": 12,
        "start_date": None,
        "selected_model": GEMINI_DEFAULT_MODEL,
        # 計画生成の状態管理: pending（未生成）/ running（生成中）/ done / error
        "generation_state": "pending",
        "generation_error": None,
        "generation_thread": None,
        "api_result": None,
        "generation_start_time": None,
        # ワーカースレッドと進捗ループで共有する進捗辞書（fallback / attempt）
        "progress_state": None,
        # 直近の計画が代替モデル（フォールバック）で生成されたか
        "plan_used_fallback": False,
        # 1日あたりの計画生成回数（Cookieと同期）・管理者フラグ
        "plan_count": 0,
        "is_admin": False,
        "counts_loaded": False,
        "cookie_write_pending": False,
        "_first_render_done": False,
        "counts_date": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


# =============================================
# 計画生成のリトライ＋503フォールバック（中核ループ）
# =============================================
# 503/429リトライの最大回数（初回＋MAX_RETRIES回＝計3回試行）
MAX_RETRIES = 2


def _call_with_retry_and_fallback(make_client, selected_model, prompt,
                                  max_tokens, progress_state,
                                  sleep_func=time.sleep):
    """リトライ＋503フォールバックの中核ループ（ワーカースレッド実行用・st.*禁止）

    - ステージ1: ユーザー選択モデルで MAX_RETRIES+1 回まで試行
      （503/429は指数バックオフで再試行。既存挙動のまま）
    - ステージ1が503で尽きた場合のみ、ステージ2: GEMINI_FALLBACK_MODEL で
      FALLBACK_MAX_ATTEMPTS 回まで試行する（progress_state["fallback"]=True をセット）
    - 429で尽きた場合・TIMEOUT_EXCEEDED・その他の確定エラーはフォールバックしない

    Args:
        make_client: モデル名を受けてクライアントを返すファクトリ（本番はGeminiClient）
        progress_state: 進捗ループと共有するdict。"fallback"（代替モデル試行中か）と
                        "attempt"（現ステージ内の試行番号・1始まり）を更新する
        sleep_func: バックオフ待機関数（単体テストで差し替え可能）

    Returns:
        (response, error): 成功時 (テキスト, None) / 失敗時 (None, 例外)
    """
    stages = [
        (selected_model, MAX_RETRIES + 1),
        (GEMINI_FALLBACK_MODEL, FALLBACK_MAX_ATTEMPTS),
    ]
    last_error = None
    for stage_index, (model_name, max_attempts) in enumerate(stages):
        if stage_index == 1:
            progress_state["fallback"] = True
        client = make_client(model_name)
        for attempt in range(max_attempts):
            progress_state["attempt"] = attempt + 1
            try:
                response = client.generate_content(prompt, max_output_tokens=max_tokens)
                return response, None
            except Exception as e:
                last_error = e
                err_str = str(e)
                # リトライは一時的なエラー（503/429）のみ。認証エラー・タイムアウト等の
                # 確定失敗は即時終了（既存挙動維持）
                retryable = ("503_SERVICE_UNAVAILABLE" in err_str
                             or "429_RATE_LIMITED" in err_str)
                if not retryable:
                    return None, e
                if attempt < max_attempts - 1:
                    sleep_func(2 ** (attempt + 1))
        # ステージの試行が尽きた。フォールバックに進むのは503で尽きた場合のみ
        if "503_SERVICE_UNAVAILABLE" not in str(last_error):
            break
    return None, last_error


# =============================================
# メイン UI
# =============================================
def main():
    init_session_state()

    if not st.session_state.counts_loaded:
        if st.session_state._first_render_done:
            # 2回目以降の描画: コンポーネントがロード中 or 済み
            try:
                st.session_state.plan_count = _load_cookie_counts(_cookie_controller)
                st.session_state.counts_loaded = True
            except Exception:
                # null rerun による TypeError を捕捉、次の自動 rerun に委ねる
                pass
        else:
            # 初回描画: コンポーネント未ロードのためスキップ
            st.session_state._first_render_done = True

    # rerun直前にset()すると書き込みが失われるため、次の描画サイクル先頭でまとめて書く
    if st.session_state.get("cookie_write_pending"):
        _cookie_opts = dict(
            same_site='none',
            secure=True,
            partitioned=True,
            expires=jst_now() + timedelta(days=2),
        )
        _cookie_controller.set("amc_date", jst_now().strftime("%Y-%m-%d"), **_cookie_opts)
        _cookie_controller.set("amc_plan_count", str(st.session_state.plan_count), **_cookie_opts)
        st.session_state.cookie_write_pending = False

    # タブを開いたまま日付をまたいだら、回数を新しい日に合わせる（Cookieの書き込みより後に行う）
    _today = jst_now().strftime("%Y-%m-%d")
    if st.session_state.counts_date != _today:
        if st.session_state.counts_date is not None:
            st.session_state.plan_count = 0
        st.session_state.counts_date = _today

    # サイドバー（管理者認証。is_admin は session_state のみで保持し、Cookieには保存しない）
    with st.sidebar:
        st.subheader("設定")
        if st.session_state.is_admin:
            st.success("管理者モード（回数制限なし）")
            if st.button("ログアウト", key="amc_admin_logout"):
                st.session_state.is_admin = False
                st.rerun()
        else:
            admin_pw = st.text_input("管理者パスワード", type="password", key="admin_pw_input")
            if st.button("ログイン", key="amc_admin_login"):
                try:
                    expected_pw = st.secrets.get("ADMIN_PASSWORD", "")
                except Exception:
                    expected_pw = ""
                # ADMIN_PASSWORD未設定時は空パスワードが一致してしまうため、未設定なら常に拒否
                if expected_pw and hmac.compare_digest(admin_pw.encode(), str(expected_pw).encode()):
                    st.session_state.is_admin = True
                    st.rerun()
                else:
                    st.error("パスワードが違います")
    
    # CSS読み込み
    load_css()
    
    # ヘッダー
    render_header()
    
    # データ読み込み
    df_vdot, df_pace, verification_log = load_csv_data()
    
    if not verification_log["success"]:
        st.error("CSVデータの読み込みに失敗しました。")
        for error in verification_log["errors"]:
            st.error(error)
        return
    
    st.session_state.data_loaded = True
    st.session_state.df_vdot = df_vdot
    st.session_state.df_pace = df_pace
    
    # API Key確認
    api_key = st.secrets.get("GEMINI_API_KEY", "")
    if not api_key:
        st.error("⚠️ Gemini API Keyが設定されていません。.streamlit/secrets.tomlで設定してください。")
        return
    
    # メインコンテンツ
    if not st.session_state.form_submitted:
        render_input_form(df_vdot, df_pace)
    else:
        render_result_page(df_vdot, df_pace, api_key)
    
    # フッター
    render_footer()


def render_input_form(df_vdot, df_pace):
    """入力フォームを表示"""
    
    # URLパラメータから初期値を取得（AMC連携）
    # ?best_h=4&best_m=0&best_s=0&target_h=3&target_m=30&target_s=0
    query_params = st.query_params
    
    # デバッグ用：パラメータ表示（本番では削除またはコメントアウト）
    # with st.expander("Debug: URL Parameters"):
    #     st.write(query_params)

    def get_param(key, default, low=0, high=59):
        """範囲外の値は入力欄がエラーになるため既定値に戻す"""
        try:
            val = query_params.get(key)
            if val is None:
                return default
            # リスト（古いバージョンや複数指定）の場合の対応
            if isinstance(val, list):
                val = val[0]
            num = int(val)
            return num if low <= num <= high else default
        except (ValueError, TypeError):
            return default

    # デフォルト設定（パラメータがない場合はこの値）
    default_best_h = get_param("best_h", 4, 2, 6)
    default_best_m = get_param("best_m", 0)
    default_best_s = get_param("best_s", 0)
    
    default_target_h = get_param("target_h", 3, 2, 6)
    default_target_m = get_param("target_m", 30)
    default_target_s = get_param("target_s", 0)
    
    # ユーザーマニュアル・利用規約
    with st.expander("📖 使い方・用語説明・利用規約", expanded=False):
        st.markdown("""
### 🚀 使い方
1. 基礎走力（現在と目標のマラソンタイム）を入力
2. トレーニング条件（週間距離、練習日数）を入力
3. 目標レース情報を入力
4. 「トレーニング計画を作成」ボタンをクリック

---

### 💡 用語説明

#### VDOT
ジャック・ダニエルズ博士が考案した走力指標。マラソンタイムから算出されます。

#### ペースの種類
| 記号 | 名称 | 説明 |
|:-----|:-----|:-----|
| E | Easy | ゆっくりジョグ。会話できるペース |
| M | Marathon | マラソンレースペース |
| T | Threshold | 閾値ペース。1時間維持できる強度 |
| I | Interval | インターバル走のペース |
| R | Repetition | 短距離の全力に近いペース |

#### 練習スタイル
| 用語 | 説明 |
|:-----|:-----|
| 2部練 | Eペースジョグを午前と午後に分ける |
| セット練 | 土日連続でポイント練習 |
| ノルウェー式シングルス | 閾値よりやや遅いインターバルを週2〜3回、4〜5週ごとに5kmタイムトライアル、ほかはジョグ（「練習スタイル」で選択） |
| ダブルスレッショルド | 午前と午後に閾値走（要望時のみ） |

---

### ⚙️ 自動調整機能

- **VDOT差の調整**: 目標が高すぎる場合、中間目標が自動設定されます
- **トレーニング条件の調整**: 最低条件を満たさない場合、自動で調整されます

---

### 📜 利用規約・注意事項

1. 本サービスはAIによるトレーニング計画の参考情報を提供するものであり、医療・運動指導の専門家によるアドバイスに代わるものではありません。
2. 生成されるトレーニング計画の正確性・安全性を保証するものではありません。実施にあたっては、ご自身の体調や健康状態を考慮し、**自己責任**で行ってください。
3. 怪我、体調不良、その他いかなる損害が生じた場合も、運営者は一切の責任を負いません。
4. 持病のある方、健康に不安のある方は、事前に医師や専門家にご相談ください。
5. 入力された情報はトレーニング計画の生成にのみ使用され、保存・収集されません。
6. **ご利用のお願い**: 本サービスはAPI利用料の関係で、1日の生成回数に制限があります。より多くの方にご利用いただくため、**お一人様1日1回の利用**にご協力ください。
        """)
    
    # --- STEP 1 走力 ---
    with st.container(key="amc-step-1"):
        st.markdown(iv.step_html(1, "走力", "フルマラソンのタイム"), unsafe_allow_html=True)
        col1, col2 = st.columns(2)
        with col1:
            current_h, current_m, current_s = _time_inputs(
                "現在のベストタイム", "current", default_best_h, default_best_m, default_best_s)
        with col2:
            target_h, target_m, target_s = _time_inputs(
                "目標タイム", "target", default_target_h, default_target_m, default_target_s)
        # レース日（STEP 2）の週数が決まってから描くための場所
        vdot_slot = st.empty()

    # --- STEP 2 レース ---
    today = jst_now()
    with st.container(key="amc-step-2"):
        st.markdown(iv.step_html(2, "レース"), unsafe_allow_html=True)
        col1, col2 = st.columns(2)
        with col1:
            st.markdown(iv.label_html("本番レース名", "任意"), unsafe_allow_html=True)
            race_name = st.text_input("本番レース名", placeholder="例: 東京マラソン",
                                      label_visibility="collapsed", key="race_name")
            st.markdown(iv.label_html("本番レース日"), unsafe_allow_html=True)
            race_date = st.date_input(
                "本番レース日",
                value=today.date() + timedelta(days=90),
                min_value=today.date(),  # 過去日付は選択不可（週数が負になるのを防ぐ）
                label_visibility="collapsed", key="race_date", format="YYYY/MM/DD",
            )
        with col2:
            st.markdown(iv.label_html("練習レース", "任意"), unsafe_allow_html=True)
            practice_races = st.text_area("練習レース", placeholder="例: 1/11 NYハーフ\n1/18 赤羽ハーフ", height=120,
                                          label_visibility="collapsed", key="practice_races")
        training_weeks, start_date = calculate_schedule(race_date, today)
        st.markdown(iv.schedule_html(training_weeks, start_date, start_date.date() < today.date()),
                    unsafe_allow_html=True)

    # --- STEP 3 練習条件 ---
    with st.container(key="amc-step-3"):
        st.markdown(iv.step_html(3, "練習条件"), unsafe_allow_html=True)
        col1, col2 = st.columns(2)
        with col1:
            with st.container(key="amc-field-dist"):
                weekly_distance = st.number_input("週間走行距離（km）", min_value=10, max_value=250, value=60, step=5,
                                                  key="weekly_distance")
        with col2:
            with st.container(key="amc-field-days"):
                training_days = st.radio("練習可能日数/週", [1, 2, 3, 4, 5, 6, 7], index=5, horizontal=True,
                                         key="amc_pill_days")
                # 日数を減らすと選べる回数も減る。選択肢が変わるとウィジェットの値が既定値に戻るため、
                # 利用者が選んだ回数を別に覚えておき、選べる範囲に収めて毎回入れ直す
                # ノルウェー式シングルスはサブ閾値を週2〜3回（練習日数が足りなければ日数まで）
                singles = st.session_state.get("amc_pill_style") == TRAINING_STYLE_SINGLES
                if singles:
                    point_options = list(range(min(2, training_days), min(training_days, 3) + 1))
                else:
                    point_options = list(range(1, min(training_days, 4) + 1))
                wanted = st.session_state.get("point_wanted", 2)
                st.session_state.amc_pill_point = min(max(wanted, point_options[0]), point_options[-1])
                point_training_days = st.radio("ポイント練習回数/週", point_options, horizontal=True,
                                               key="amc_pill_point", on_change=_remember_point)
                if wanted > point_options[-1]:
                    reason = "ノルウェー式シングルス" if singles and training_days > 3 else "練習日数"
                    st.caption(f"{reason}に合わせて、ポイント練習は週{point_options[-1]}回になります。")
                elif wanted < point_options[0]:
                    st.caption(f"ノルウェー式シングルスに合わせて、ポイント練習は週{point_options[0]}回になります。")

        with st.container(key="amc-field-style"):
            training_style = st.radio("練習スタイル", TRAINING_STYLES, horizontal=True, key="amc_pill_style")
            if training_style == TRAINING_STYLE_SINGLES:
                st.caption("週2〜3回、閾値よりやや遅いペースのインターバル（3分・6分・10分の反復）と、"
                           "4〜5週ごとの5kmタイムトライアル。ほかはすべてジョグで組みます。")

        col1, col2, col3 = st.columns([2, 1, 2])
        with col1:
            st.markdown(iv.label_html("ニックネーム", "任意"), unsafe_allow_html=True)
            name = st.text_input("ニックネーム", placeholder="例: 太郎", label_visibility="collapsed", key="nickname")
        with col2:
            st.markdown(iv.label_html("年齢"), unsafe_allow_html=True)
            age = st.number_input("年齢", min_value=10, max_value=100, value=40, label_visibility="collapsed", key="age")
        with col3:
            st.markdown(iv.label_html("性別"), unsafe_allow_html=True)
            gender = st.radio("性別", ["男性", "女性", "その他"], horizontal=True,
                              label_visibility="collapsed", key="amc_pill_gender")

        st.markdown(iv.label_html("AIコーチへの連絡事項", "任意"), unsafe_allow_html=True)
        concerns = st.text_area(
            "AIコーチへの連絡事項",
            placeholder="例: 右膝に違和感がある、2/5は練習できない、土日セット練希望",
            height=90, label_visibility="collapsed", key="concerns")

    # 走力の予告（計算は送信処理と同じ関数。送信するまで計画は作らない）
    current_vdot = calculate_vdot_from_time(
        df_vdot, "フルマラソン", current_h * 3600 + current_m * 60 + current_s)["vdot"]
    target_vdot = calculate_vdot_from_time(
        df_vdot, "フルマラソン", target_h * 3600 + target_m * 60 + target_s)["vdot"]
    max_diff = get_max_vdot_diff(current_vdot, training_weeks) if current_vdot else None
    vdot_slot.markdown(iv.vdot_preview_html(current_vdot, target_vdot, max_diff), unsafe_allow_html=True)
    notice_slot = st.empty()
    if target_vdot:
        notice = iv.requirement_html(
            validate_training_conditions(target_vdot, weekly_distance, training_days, point_training_days),
            weekly_distance, training_days, point_training_days)
        if notice:
            notice_slot.markdown(notice, unsafe_allow_html=True)

    # AIモデル選択（開発者オプション: URLに ?dev=1 を指定した場合のみ表示）
    selected_model = GEMINI_DEFAULT_MODEL
    if query_params.get("dev") == "1":
        model_options = list(GEMINI_AVAILABLE_MODELS.keys())
        model_labels = list(GEMINI_AVAILABLE_MODELS.values())
        selected_model_label = st.selectbox(
            "使用するAIモデル（開発者オプション）",
            model_labels,
            index=model_options.index(GEMINI_DEFAULT_MODEL),
            help="Flash: 高精度な計画生成 / Flash Lite: 高速・軽量な計画生成"
        )
        selected_model = model_options[model_labels.index(selected_model_label)]

    with st.container(key="amc-card-quota"):
        st.markdown(iv.quota_html(st.session_state.plan_count, st.session_state.is_admin,
                                  MAX_PLAN_GENERATIONS_PER_SESSION), unsafe_allow_html=True)

    if _plan_limited():
        st.warning(f"1日あたりの計画生成は{MAX_PLAN_GENERATIONS_PER_SESSION}回までです。明日またお試しください。")
    elif st.button("トレーニング計画を作成", use_container_width=True, type="primary", key="amc_submit"):
        st.session_state.selected_model = selected_model
        process_form_submission(
            name, age, gender, current_h, current_m, current_s,
            target_h, target_m, target_s, race_name, race_date,
            practice_races, weekly_distance, training_days,
            point_training_days, concerns, df_vdot, df_pace, training_style
        )


def _remember_point():
    st.session_state.point_wanted = st.session_state.amc_pill_point


def _time_inputs(label, prefix, h, m, s):
    """時・分・秒の入力欄（キーは {prefix}_h / _m / _s）"""
    with st.container(key=f"amc-field-{prefix}"):
        st.markdown(iv.label_html(label), unsafe_allow_html=True)
        with st.container(key=f"amc-hms-{prefix}"):
            return (
                st.number_input("時間", min_value=2, max_value=6, value=h, step=1, key=f"{prefix}_h"),
                st.number_input("分", min_value=0, max_value=59, value=m, step=1, key=f"{prefix}_m"),
                st.number_input("秒", min_value=0, max_value=59, value=s, step=1, key=f"{prefix}_s"),
            )


def calculate_schedule(race_date, today):
    """レース日と今日から (計画週数, 開始日) を求める（入力画面の予告と送信処理で共用）"""
    race_dt = datetime.combine(race_date, datetime.min.time())
    days_until_race = (race_dt - today).days
    actual_weeks = days_until_race // 7
    
    # 12週未満の場合はレース日から逆算して12週前を開始日に設定
    # 12週以上の場合は今日から開始
    if actual_weeks < MIN_TRAINING_WEEKS:
        # レース日から12週前の月曜日を計算
        start_date = race_dt - timedelta(weeks=MIN_TRAINING_WEEKS)
        # 月曜日に調整（その週の月曜日）
        days_since_monday = start_date.weekday()
        start_date = start_date - timedelta(days=days_since_monday)
        # 月曜調整後の実際の週数を再計算（端数は切り上げて1週間とする）
        actual_days = (race_dt - start_date).days
        training_weeks = (actual_days + 6) // 7
    else:
        # 開始日は今日の次の月曜日（または今日が月曜なら今日）
        if today.weekday() == 0:
            start_date = today.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            days_until_monday = 7 - today.weekday()
            start_date = today + timedelta(days=days_until_monday)
            start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        # 週数は開始日（月曜）からレース日までの実期間で数える（端数は切り上げ）。
        # 今日からの日数//7 だと日曜・月曜の生成で実期間より1週少なくなり、
        # AIが開始日を1週後ろへずらしていた（v1.13.5で修正）
        training_weeks = ((race_dt - start_date).days + 6) // 7
    return training_weeks, start_date


def process_form_submission(name, age, gender, current_h, current_m, current_s,
                           target_h, target_m, target_s, race_name, race_date,
                           practice_races, weekly_distance, training_days,
                           point_training_days, concerns, df_vdot, df_pace, training_style="標準"):
    """フォーム送信を処理"""
    # ニックネーム・レース名は任意（空欄なら呼びかけは「あなた」、レース名は「本番レース」）
    name = (name or "").strip()
    race_name = (race_name or "").strip() or "本番レース"
    
    # タイムを秒に変換
    current_seconds = current_h * 3600 + current_m * 60 + current_s
    target_seconds = target_h * 3600 + target_m * 60 + target_s
    
    current_time = f"{current_h}:{current_m:02d}:{current_s:02d}"
    target_time = f"{target_h}:{target_m:02d}:{target_s:02d}"
    
    # VDOT計算
    vdot_result = calculate_vdot_from_time(df_vdot, "フルマラソン", current_seconds)
    target_vdot_result = calculate_vdot_from_time(df_vdot, "フルマラソン", target_seconds)
    
    if not vdot_result["vdot"] or not target_vdot_result["vdot"]:
        st.error("VDOT計算に失敗しました")
        return
    
    vdot_diff = target_vdot_result["vdot"] - vdot_result["vdot"]
    
    # トレーニング期間の計算（VDOT差判定に必要なため先に計算）
    training_weeks, start_date = calculate_schedule(race_date, jst_now())

    # 現在のVDOTとトレーニング期間に応じた許容VDOT差を取得
    max_vdot_diff = get_max_vdot_diff(vdot_result["vdot"], training_weeks)
    
    # VDOT差が大きい場合の調整
    original_target_vdot = target_vdot_result["vdot"]
    adjusted_target_vdot = None
    if vdot_diff > max_vdot_diff:
        adjusted_target_vdot = round(vdot_result["vdot"] + max_vdot_diff, 2)
    
    # トレーニング条件の判定
    training_validation = validate_training_conditions(
        target_vdot_result["vdot"], 
        weekly_distance, 
        training_days, 
        point_training_days
    )
    
    # 最低条件を満たさない場合、自動調整
    effective_weekly_distance = weekly_distance
    effective_training_days = training_days
    effective_point_training_days = point_training_days
    
    if not training_validation['is_valid']:
        effective_weekly_distance = max(weekly_distance, training_validation['min_distance'])
        effective_training_days = max(training_days, training_validation['min_days'])
        effective_point_training_days = max(point_training_days, training_validation['min_point'])
    if training_style == TRAINING_STYLE_SINGLES:
        # シングルスは週3回まで（最低条件の自動調整で4回にしない）
        effective_point_training_days = min(effective_point_training_days, 3)
    
    # データ保存
    st.session_state.user_data = {
        "name": name,
        "age": age,
        "gender": gender,
        "current_time": current_time,
        "target_time": target_time,
        "race_name": race_name,
        "race_date": race_date.strftime("%Y-%m-%d"),
        "practice_races": practice_races,
        "weekly_distance": effective_weekly_distance,  # 調整済み
        "training_days": effective_training_days,      # 調整済み
        "point_training_days": effective_point_training_days,  # 調整済み
        "original_weekly_distance": weekly_distance,   # 元の入力
        "original_training_days": training_days,       # 元の入力
        "original_point_training_days": point_training_days,  # 元の入力
        "concerns": concerns,
        "training_style": training_style,
        "vdot_diff": round(vdot_diff, 2),
        "max_vdot_diff": max_vdot_diff,
        "original_target_vdot": original_target_vdot,
        "adjusted_target_vdot": adjusted_target_vdot,
        "training_validation": training_validation
    }
    
    st.session_state.calculated_vdot = vdot_result
    st.session_state.target_vdot = target_vdot_result
    
    if vdot_result["vdot"]:
        pace_result = calculate_training_paces(df_pace, vdot_result["vdot"])
        st.session_state.training_paces = pace_result
    
    st.session_state.training_weeks = training_weeks
    st.session_state.start_date = start_date
    # 生成状態をリセット（前回の計画・エラー・スレッド参照を破棄）
    st.session_state.training_plan = None
    st.session_state.plan_stats = None
    st.session_state.plan_data = None
    st.session_state.plan_warning = None
    st.session_state.selected_week = None
    st.session_state.generation_state = "pending"
    st.session_state.generation_error = None
    st.session_state.generation_thread = None
    st.session_state.api_result = None
    st.session_state.progress_state = None
    st.session_state.plan_used_fallback = False
    st.session_state.form_submitted = True
    st.session_state.scroll_to_top = True
    st.rerun()


def render_result_page(df_vdot, df_pace, api_key):
    """結果ページを表示"""
    user_data = st.session_state.user_data
    vdot_info = st.session_state.calculated_vdot
    pace_info = st.session_state.training_paces
    target_vdot = st.session_state.target_vdot
    vdot_diff = user_data.get("vdot_diff", 0)
    training_weeks = st.session_state.training_weeks
    start_date = st.session_state.start_date
    
    _scroll_to_top_once()
    # 進捗カードは画面の先頭に出す（スマホでは目標カードやお知らせの下だと画面外になるため）。
    # 後続の要素位置がずれないよう、入れ物は毎回置く
    progress_slot = st.empty()

    # ユーザー入力情報の表示
    with st.expander("📝 入力内容を確認", expanded=False):
        col1, col2 = st.columns(2)
        with col1:
            st.markdown(f"""
**基本情報**
- ニックネーム: {user_data.get('name') or '未入力'}
- 年齢: {user_data.get('age', '-')}歳
- 性別: {user_data.get('gender', '-')}
            """)
            st.markdown(f"""
**トレーニング条件**
- 週間走行距離: {user_data.get('weekly_distance', '-')}km
- 練習可能日数: {user_data.get('training_days', '-')}日/週
- ポイント練習: {user_data.get('point_training_days', '-')}回/週
- 練習スタイル: {user_data.get('training_style', '標準')}
            """)
        with col2:
            st.markdown(f"""
**目標設定**
- 現在のタイム: {user_data.get('current_time', '-')}
- 目標タイム: {user_data.get('target_time', '-')}
- 本番レース: {user_data.get('race_name', '-')}
- レース日: {user_data.get('race_date', '-')}
            """)
            if user_data.get('practice_races'):
                st.markdown(f"""
**練習レース**
{user_data.get('practice_races', 'なし')}
                """)
        if user_data.get('concerns'):
            st.markdown(f"""
**その他要望・相談事項**
{user_data.get('concerns', 'なし')}
            """)
    
    # 調整済み目標VDOTの取得
    adjusted_target_vdot = user_data.get("adjusted_target_vdot")
    original_target_vdot = user_data.get("original_target_vdot")
    max_vdot_diff = user_data.get("max_vdot_diff", 3.0)
    effective_target_vdot = adjusted_target_vdot if adjusted_target_vdot else target_vdot['vdot']
    is_intermediate = bool(vdot_diff > max_vdot_diff and adjusted_target_vdot)
    if is_intermediate:
        # user_dataに中間目標マラソンタイムを保存（Markdown変換で使用するため、生成より前に行う）
        user_data['adjusted_marathon_time'] = calculate_marathon_time_from_vdot(df_vdot, adjusted_target_vdot)

    render_hero(user_data, vdot_info, effective_target_vdot, training_weeks, start_date, is_intermediate)
    render_notices(user_data, vdot_info, vdot_diff, training_weeks, start_date, is_intermediate)

    # トレーニング計画生成
    # 状態機械: pending（未生成）→ running（生成中）→ done / error
    # - 自動再実行はしない（エラー時は「再生成する」ボタンからのみ再実行）
    # - 生成中にrerunが起きても、session_stateに保持したスレッドへ再接続する（APIの二重コール防止）
    gen_state = st.session_state.get("generation_state", "pending")

    # 復旧ガード: running なのにスレッド参照が無い場合は未生成扱いに戻す
    if gen_state == "running" and st.session_state.get("generation_thread") is None:
        gen_state = "pending"
        st.session_state.generation_state = "pending"

    # 回数上限に達している場合は生成を始めない（APIを呼ばず入力画面へ戻す）
    if not st.session_state.training_plan and gen_state == "pending" and _plan_limited():
        st.warning(f"1日あたりの計画生成は{MAX_PLAN_GENERATIONS_PER_SESSION}回までです。明日またお試しください。")
        if st.button("← 入力に戻る", key="amc_limit_back", use_container_width=True):
            st.session_state.form_submitted = False
            st.session_state.scroll_to_top = True
            st.rerun()
        return

    if not st.session_state.training_plan and gen_state != "error":
        st.toast("🏃 トレーニング計画を作成中です。1〜2分お待ちください...", icon="🏃")
        
        # 待ち時間に読めるコンテンツ（進捗カードは画面の先頭のprogress_slot）
        render_phase_paces(vdot_info, effective_target_vdot, training_weeks, df_pace)
        st.markdown(pv.waiting_cta_html(), unsafe_allow_html=True)

        if gen_state == "pending":
            # 生成開始: スレッドと結果コンテナをsession_stateに保持してから起動する
            try:
                selected_model = st.session_state.get('selected_model', GEMINI_DEFAULT_MODEL)
                effective_target_vdot_for_prompt = {"vdot": effective_target_vdot}
                prompt = create_training_prompt(
                    user_data, vdot_info, pace_info, effective_target_vdot_for_prompt,
                    df_pace, training_weeks, start_date, df_vdot
                )
                max_tokens = get_max_output_tokens(training_weeks)

                # APIコールをバックグラウンドスレッドで実行
                api_result = {'response': None, 'error': None}
                progress_state = {'fallback': False, 'attempt': 0}

                def make_client(model_name):
                    return GeminiClient(api_key, model_name=model_name)

                def run_api_call():
                    response, error = _call_with_retry_and_fallback(
                        make_client, selected_model, prompt, max_tokens, progress_state
                    )
                    api_result['response'] = response
                    api_result['error'] = error

                thread = threading.Thread(target=run_api_call, daemon=True)
                st.session_state.api_result = api_result
                st.session_state.progress_state = progress_state
                st.session_state.generation_thread = thread
                st.session_state.generation_start_time = time.time()
                st.session_state.generation_state = "running"
                thread.start()

            except Exception as e:
                st.session_state.generation_state = "error"
                st.session_state.generation_error = f"処理中にエラーが発生しました: {str(e)}"

        # 進捗表示と結果回収（生成中のrerun後もここで同じスレッドに再接続する）
        thread = st.session_state.get("generation_thread")
        if thread is not None:
            ESTIMATED_SECONDS = 90
            # watchdog: 単発のAPIハングはクライアント側のPLAN_TIMEOUT_SEC（600秒）で即断念する
            # 設計のため、リトライ・バックオフ分の余裕をみて700秒で進捗ループ自体を打ち切る
            # （APIハング時にループが永久に回り続けるのを防ぐ）
            GENERATION_TIMEOUT_SECONDS = 700

            progress_state = st.session_state.get("progress_state") or {}
            start_time = st.session_state.get("generation_start_time") or time.time()
            timed_out = False
            while thread.is_alive():
                elapsed = time.time() - start_time
                if elapsed >= GENERATION_TIMEOUT_SECONDS:
                    timed_out = True
                    break
                progress = min(0.95, elapsed / ESTIMATED_SECONDS)
                minutes, seconds = divmod(int(elapsed), 60)
                # RFD/SDTと同一様式（段階的文言は完了間近と誤解させるため廃止・経過時間一本）
                if progress_state.get("fallback"):
                    msg = f"混雑のため代替モデルで計画を生成中... {minutes}分{seconds:02d}秒経過"
                elif progress_state.get("attempt", 0) > 1:
                    msg = (
                        f"トレーニング計画を作成中... {minutes}分{seconds:02d}秒経過"
                        f"（API混雑のため自動再試行{progress_state['attempt']}回目/最大{MAX_RETRIES+1}回）"
                    )
                else:
                    msg = f"トレーニング計画を作成中... {minutes}分{seconds:02d}秒経過（目安 1〜2分）"
                progress_slot.markdown(
                    pv.progress_html(training_weeks, elapsed, progress, msg), unsafe_allow_html=True)
                time.sleep(0.5)

            if timed_out:
                # watchdog発火: スレッドはdaemonのため放置してよい。
                # 状態機械の保持物をクリアして error へ遷移する（通常のエラー処理と同じ流儀）
                st.session_state.generation_thread = None
                st.session_state.api_result = None
                st.session_state.progress_state = None
                st.session_state.generation_state = "error"
                st.session_state.generation_error = "⚠️ 計画の生成に時間がかかりすぎています。時間をおいて再試行してください。"
            else:
                thread.join()

                api_result = st.session_state.get("api_result") or {'response': None, 'error': None}
                used_fallback = bool(progress_state.get("fallback"))
                # スレッドは回収済み。以後のrerunで再接続・再実行されないよう破棄する
                st.session_state.generation_thread = None
                st.session_state.api_result = None
                st.session_state.progress_state = None

                # エラー処理（自動再実行はせず、エラー状態として保存する）
                if api_result['error'] is not None:
                    err_str = str(api_result['error'])
                    if "503_SERVICE_UNAVAILABLE" in err_str:
                        error_msg = (f"⚠️ サーバーが混雑しているため応答できませんでした"
                                     f"（代替モデル含め{MAX_RETRIES+1+FALLBACK_MAX_ATTEMPTS}回試行）。"
                                     f"しばらく待ってから再度お試しください。")
                    elif "429_RATE_LIMITED" in err_str:
                        error_msg = f"⚠️ APIのリクエスト上限に達しました（{MAX_RETRIES+1}回試行）。時間をおいてから再度お試しください。"
                    elif "TIMEOUT_EXCEEDED" in err_str:
                        error_msg = "⚠️ 計画生成が10分を超えたため中断しました。時間をおいて再試行してください。"
                    else:
                        error_msg = f"APIエラーが発生しました: {err_str}"
                    st.session_state.generation_state = "error"
                    st.session_state.generation_error = error_msg

                elif not api_result['response']:
                    st.session_state.generation_state = "error"
                    st.session_state.generation_error = "⚠️ AIからの応答が空でした。混雑している可能性があります。時間をおいて再生成をお試しください。"

                else:
                    response = api_result['response']
                    # JSONからMarkdownへの変換（失敗時は (None, 0, None) が返る）
                    from src.ai.gemini_client import convert_json_to_markdown
                    markdown_plan, actual_weeks, plan_dict = convert_json_to_markdown(response, user_data=user_data)

                    if markdown_plan is None:
                        st.session_state.generation_state = "error"
                        st.session_state.generation_error = "⚠️ AIの応答データの変換に失敗しました。お手数ですが「再生成する」ボタンをお試しください。"
                    else:
                        # 週数チェック（警告のみ、ブロックはしない。表示は計画の直前で行う）
                        st.session_state.plan_warning = None
                        if actual_weeks < training_weeks:
                            st.session_state.plan_warning = (f"⚠️ AIが{training_weeks}週中{actual_weeks}週分しか出力できませんでした。再度お試しください。")

                        st.session_state.training_plan = markdown_plan
                        st.session_state.plan_data = plan_dict
                        st.session_state.plan_stats = summarize_plan_stats(plan_dict)
                        st.session_state.plan_used_fallback = used_fallback
                        st.session_state.generation_state = "done"
                        # 成功時のみ回数を数える（次の描画の先頭でCookieに書く）
                        st.session_state.plan_count += 1
                        st.session_state.cookie_write_pending = True

        # 完了・エラーが確定したら、待機画面を残さないよう描き直す
        if st.session_state.generation_state in ("done", "error"):
            st.session_state.scroll_to_top = True
            st.rerun()

    # 生成エラーの表示と再生成ボタン（rerunによる自動再実行はしない）
    if st.session_state.get("generation_state") == "error" and not st.session_state.training_plan:
        st.error(st.session_state.get("generation_error") or "エラーが発生しました。")
        if st.button("🔄 再生成する", key="amc_retry", use_container_width=True, type="primary"):
            st.session_state.generation_state = "pending"
            st.session_state.generation_error = None
            st.session_state.scroll_to_top = True
            st.rerun()

    # トレーニング計画表示
    if st.session_state.training_plan:
        render_plan(user_data, vdot_info, effective_target_vdot, training_weeks, start_date, df_pace)

    # 補足情報（計算根拠）
    render_vdot_explanation()
    with st.expander("📐 VDOT計算過程を確認"):
        st.code(vdot_info.get("calculation_log", "計算ログなし"))
        if pace_info and pace_info.get("calculation_log"):
            st.code(pace_info.get("calculation_log", ""))


def _scroll_to_top_once():
    """入力画面のスクロール位置が残り、結果が途中から表示されるのを防ぐ（失敗しても表示には影響しない）"""
    # 要素の位置がずれると後続が作り直されスクロールが動くため、入れ物は毎回置く
    with st.container(key="amc-scroll"):
        slot = st.empty()
    if not st.session_state.get("scroll_to_top"):
        return
    st.session_state.scroll_to_top = False
    with slot:
        # 同じ内容のままだと再実行されないため、時刻を入れて毎回別の内容にする
        components.html(
            f"<!-- {time.time()} -->"
            """<script>
            const go = () => { try {
              const main = window.parent.document.querySelector('[data-testid="stMain"]');
              if (main) main.scrollTo(0, 0);
            } catch (e) {}
            // WordPressの埋め込みでは外側のページを動かせないため、合図だけ送る（受け側はdocs/wordpress-embed.html）
            try { window.top.postMessage({type: 'amc:scroll-top'}, '*'); } catch (e) {} };
            go(); setTimeout(go, 200); setTimeout(go, 700);
            </script>""", height=0)


def _build_weeks(user_data, training_weeks):
    """週カード用データ（AI出力の型は保証されないため、失敗時は空リスト＝従来のMarkdown表示）"""
    try:
        return rv.build_weeks(st.session_state.get("plan_data"), training_weeks, user_data.get("race_date"))
    except Exception:
        return []


def render_hero(user_data, vdot_info, effective_target_vdot, training_weeks, start_date, is_intermediate):
    """目標タイムのヒーローカード（生成後は距離の指標も出す）"""
    goal = user_data.get("adjusted_marathon_time") if is_intermediate else user_data.get("target_time", "")
    diff = rv.time_diff_text(user_data.get("current_time", ""), goal)
    sub = f"現在 {user_data.get('current_time', '-')}" + (f" から {diff}" if diff else "")
    if is_intermediate:
        sub += f"（最終目標 {user_data.get('target_time', '')}）"
    metrics = [("現在 → 目標VDOT", f"{vdot_info['vdot']} → {effective_target_vdot}"),
               ("計画期間", f"{training_weeks}週")]
    summary = rv.load_summary(st.session_state.get("plan_stats"), _build_weeks(user_data, training_weeks))
    if summary:
        metrics += [("週平均距離", f"{summary['avg']}km"), ("ピーク週", f"{summary['peak']}km")]
    race_dt = datetime.strptime(user_data["race_date"], "%Y-%m-%d")
    st.markdown(pv.hero_html(
        name=user_data.get("name", ""), race=user_data.get("race_name", ""),
        dates=f"{start_date.strftime('%Y/%m/%d')} 開始 ・ {race_dt.strftime('%Y/%m/%d')} レース",
        goal_label="今回の中間目標タイム" if is_intermediate else "目標タイム",
        goal=goal or "-", sub=sub, metrics=metrics), unsafe_allow_html=True)


def render_notices(user_data, vdot_info, vdot_diff, training_weeks, start_date, is_intermediate):
    """条件の自動調整・目標設定・期間のお知らせ"""
    tv = user_data.get("training_validation") or {}
    if tv and not tv.get('is_valid', True):
        items = [
            ("週間走行距離", user_data.get("original_weekly_distance"), tv['min_distance'], "km"),
            ("練習日数", user_data.get("original_training_days"), tv['min_days'], "日"),
            ("ポイント練習", user_data.get("original_point_training_days"), tv['min_point'], "回"),
        ]
        lis = "".join(f"<li>{label}: {o}{unit} → <strong>{m}{unit}</strong></li>"
                      for label, o, m, unit in items if o is not None and o < m)
        st.markdown(pv.notice_html(
            "warn", "トレーニング条件の自動調整",
            "目標タイム達成に必要な最低条件を満たしていないため、以下のように自動調整してトレーニング計画を生成します："
            f"<ul>{lis}</ul>入力された条件と異なりますが、目標達成に必要な練習量です。"
            "現在の条件で難しい場合は、目標タイムの見直しをご検討ください。"), unsafe_allow_html=True)

    max_diff = user_data.get("max_vdot_diff", 3.0)
    if is_intermediate:
        orig, adj = user_data.get("original_target_vdot"), user_data.get("adjusted_target_vdot")
        st.markdown(pv.notice_html(
            "warn", "目標タイムについての重要なお知らせ",
            f"現在のVDOT（{vdot_info['vdot']}）と入力された目標VDOT（{orig}）の差が<strong>{vdot_diff}</strong>あります。"
            f"現在の走力レベルでは、VDOT差<strong>{max_diff}</strong>までが1サイクルで達成可能な目安です。"
            "そこで、今回のトレーニング計画では<strong>中間目標</strong>を設定します："
            f"<ul><li><strong>中間目標VDOT:</strong> {adj}（VDOT差 {max_diff}）</li>"
            f"<li><strong>中間目標マラソンタイム:</strong> {html.escape(str(user_data.get('adjusted_marathon_time')))}</li></ul>"
            f"この中間目標を達成した後、次のトレーニングサイクルで最終目標（VDOT {orig} / {user_data.get('target_time', '')}）を目指すことをお勧めします。"
            "<strong>段階的なアプローチ</strong>により、怪我のリスクを減らし、着実にタイムを縮めていくことができます。"),
            unsafe_allow_html=True)
    else:
        st.markdown(pv.notice_html(
            "ok", "目標設定は適切です",
            f"VDOT差 <strong>{vdot_diff}</strong> は、{training_weeks}週間のトレーニングで十分達成可能な範囲です。"),
            unsafe_allow_html=True)

    # トレーニング期間の警告（12週未満の場合のみ）
    days_until_race = (datetime.strptime(user_data.get("race_date", ""), "%Y-%m-%d") - jst_now()).days
    weeks_until_race = days_until_race // 7
    if weeks_until_race < MIN_TRAINING_WEEKS:
        st.markdown(pv.notice_html(
            "warn", "トレーニング期間について",
            f"レース日までの期間が<strong>{weeks_until_race}週間</strong>と、推奨される最低{MIN_TRAINING_WEEKS}週間に満たないため、{MIN_TRAINING_WEEKS}週間のトレーニング計画を生成しました。<br>"
            f"計画上の開始日は<strong>{start_date.strftime('%Y/%m/%d')}（過去の日付）</strong>になっています。<br>"
            f"実際には<strong>本日から計画を参考に</strong>して、残りの{weeks_until_race}週間でできる限りのトレーニングを行ってください。過去の週のメニューは飛ばして、現在の週から始めてください。"),
            unsafe_allow_html=True)


def render_phase_paces(vdot_info, effective_target_vdot, training_weeks, df_pace):
    """4フェーズ構成とフェーズ別設定ペース（CSV計算値。プロンプトに渡す値と同じ）"""
    vdots = calculate_phase_vdots(vdot_info['vdot'], effective_target_vdot, NUM_PHASES)
    paces = [calculate_training_paces(df_pace, v).get("paces", {}) for v in vdots]
    with st.container(key="amc-card-paces"):
        st.markdown(pv.head_html(f"4フェーズ構成と設定ペース（全{training_weeks}週間）", "ペースは /km")
                    + pv.phases_html(training_weeks, vdots) + pv.pace_table_html(paces),
                    unsafe_allow_html=True)


def _select_week(no):
    st.session_state.selected_week = no


def render_week_browser(weeks, training_weeks, start_date):
    """全週のタイムライン（期＝見出し、週＝ボタン）と週カード"""
    by_no = {w["no"]: w for w in weeks}
    nos = list(by_no)
    today = jst_now()
    if st.session_state.get("selected_week") not in by_no:
        default = rv.default_week_no(start_date, today, nos[-1])
        st.session_state.selected_week = default if default in by_no else nos[0]
    no = st.session_state.selected_week
    this_week = rv.current_week_no(start_date, today, nos[-1])
    week = by_no[no]
    phase = week["phase"]

    with st.container(key="amc-card-weeks"):
        st.markdown(pv.head_html("週間トレーニング計画", "番号を押すと、その週の練習を表示します"), unsafe_allow_html=True)
        with st.container(key="amc-tl"):
            for i in sorted({w["phase"] for w in weeks}):
                with st.container(key=f"amc-tl-p{i}"):
                    st.markdown(pv.timeline_head_html(i, i == phase), unsafe_allow_html=True)
                    with st.container(key=f"amc-tl-w{i}", horizontal=True):
                        for w in weeks:
                            if w["phase"] == i:
                                label = f"{w['no']} 今週" if w["no"] == this_week else str(w["no"])
                                st.button(label, key=f"amc_wk_{w['no']}", on_click=_select_week, args=(w["no"],),
                                          type="primary" if w["no"] == no else "secondary")
        pos = nos.index(no)
        with st.container(key="amc-tl-nav"):
            prev_no = nos[pos - 1] if pos > 0 else None
            next_no = nos[pos + 1] if pos < len(nos) - 1 else None
            st.button(f"◀ 第{prev_no}週" if prev_no else "◀", key="amc_prev", disabled=prev_no is None,
                      on_click=_select_week, args=(prev_no,))
            st.markdown(pv.week_head_html(week, training_weeks), unsafe_allow_html=True)
            st.button(f"第{next_no}週 ▶" if next_no else "▶", key="amc_next", disabled=next_no is None,
                      on_click=_select_week, args=(next_no,))
        st.markdown(pv.week_html(week), unsafe_allow_html=True)
    # フェーズ1・3の最終週にギアCTA（計画Markdown内のCTAと同じ位置）。
    # 後続の要素位置がずれないよう、入れ物は毎回置く
    cta_slot = st.empty()
    if phase in (0, 2) and no == rv.phase_ranges(training_weeks)[phase][1]:
        cta_slot.markdown(pv.phase_end_cta_html(phase), unsafe_allow_html=True)
    return no


def render_plan(user_data, vdot_info, effective_target_vdot, training_weeks, start_date, df_pace):
    """生成済み計画の表示"""
    plan_md = st.session_state.training_plan
    plan = st.session_state.get("plan_data")
    stats = st.session_state.get("plan_stats")

    if st.session_state.get("plan_used_fallback"):
        st.caption(f"※ APIの混雑のため、代替モデル（{GEMINI_FALLBACK_LABEL}）で生成しました。")
    if st.session_state.get("plan_warning"):
        st.warning(st.session_state.plan_warning)

    weeks = _build_weeks(user_data, training_weeks)

    if weeks:
        load_slot = st.container()
        selected = render_week_browser(weeks, training_weeks, start_date)
        with load_slot:
            render_weekly_load_chart(stats, training_weeks, selected, weeks)
    else:
        st.markdown(plan_md)

    render_phase_paces(vdot_info, effective_target_vdot, training_weeks, df_pace)

    if weeks:
        with st.container(key="amc-card-coach"):
            st.markdown(pv.head_html("AIコーチから"), unsafe_allow_html=True)
            for title, field in (("はじめに", "introduction"), ("4フェーズ構成の概要", "phase_overview"),
                                 ("注意事項", "precautions"), ("コーチからのメッセージ", "coach_message")):
                value = plan.get(field)
                if isinstance(value, list):
                    body = "\n".join(f"- {rv.text(v)}" for v in value if rv.text(v))
                else:
                    body = str(value or "")
                if body:
                    st.markdown(f"**{title}**\n\n{body}")
        with st.expander("📋 計画全文を一覧で見る（全週）", expanded=False):
            st.markdown(plan_md)

    # ダウンロード
    content, filename = rv.build_download(
        plan_md, user_data.get('name', 'user'), bool(st.session_state.get("plan_used_fallback")),
        GEMINI_FALLBACK_LABEL, jst_now())
    st.download_button(
        label="📥 週間トレーニング計画をダウンロード", data=create_md_download(content),
        file_name=filename, mime="text/markdown", use_container_width=True, key="amc_download")

    # 計画連動シューズCTA（集計が取れないときは従来の汎用ギアCTAにフォールバック）
    if not render_shoe_cta(stats, weeks):
        st.markdown(pv.gear_cta_html(), unsafe_allow_html=True)

    # シューマッチング診断ツールへの誘導（VDOTが取れない場合は非表示。アプリ本体は壊さない）
    try:
        render_shoe_finder_cta(vdot_info.get("vdot") if isinstance(vdot_info, dict) else None, df_pace)
    except Exception:
        pass


if __name__ == "__main__":
    main()
