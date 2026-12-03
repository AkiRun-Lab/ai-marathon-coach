"""
AI Marathon Coach - UI Components
再利用可能なUIコンポーネント
"""
import os
from typing import Optional

import pandas as pd
import streamlit as st

from ..config import APP_NAME, APP_VERSION, SHOE_CTA_VARIANTS, SHOE_FINDER_URL, jst_now
from ..result_view import load_summary, race_km, shoe_split
from ..vdot import calculate_training_paces
from .input_view import footer_html, title_html
from .plan_view import head_html, load_chart_html, shoe_cta_html, shoe_finder_html, shoe_finder_paces_html, shoe_pair_html


# 週間負荷グラフの強度種別（積み上げ順）と色
# 当初は青の濃淡（強度順のordinalランプ）だったが、凡例で同系色の区別がつきにくい
# というユーザーフィードバックにより、強度ごとに色相を分けた配色へ変更（2026-07-13）。
# ダーク背景に対して色覚多様性・コントラスト検証済み。「その他」のみ中立グレー
_LOAD_CHART_TYPES = [
    ("E", "E（イージー）", "#3987e5"),      # 青
    ("M", "M（マラソン）", "#199e70"),      # 緑
    ("T", "T（閾値）", "#c98500"),          # 黄
    ("I", "I（インターバル）", "#9085e9"),  # 紫
    ("R", "R（レペ）", "#e66767"),          # 赤（最高強度＝最も熱い色）
    ("other", "その他", "#94a3b8"),
]


def build_shoe_cta_content(stats) -> Optional[dict]:
    """plan_stats（st.session_state.plan_stats）から計画連動シューズCTAの表示内容を組み立てる

    Args:
        stats: summarize_plan_stats() の戻り値の形式
               （{"weekly_load", "cta_category", "avg_weekly_km", "avg_point_sessions"}）または None

    Returns:
        {"title": str, "sub": str, "url": str, "data_line": str}
        stats不正・必須キー欠落の場合はNone（例外は投げない）

    Note:
        シューズのカテゴリ判定には avg_point_sessions（強度M/T/I/Rの日数）を内部で使うが、
        表示（data_line/文言）には回数を出さない。ユーザー入力欄「ポイント練習回数」や
        計画本文のラベルと語が衝突して混乱を招くため（2026-07-16）。表示の数値軸は
        争いのない週間走行距離のみとする。
    """
    if not isinstance(stats, dict):
        return None

    required_keys = ("weekly_load", "cta_category", "avg_weekly_km", "avg_point_sessions")
    if not all(key in stats for key in required_keys):
        return None

    try:
        km_str = str(round(float(stats["avg_weekly_km"])))
    except (TypeError, ValueError):
        return None

    weekly_load = stats["weekly_load"]
    num_weeks = len(weekly_load) if isinstance(weekly_load, list) else 0

    category = stats["cta_category"]
    variant = SHOE_CTA_VARIANTS.get(category, SHOE_CTA_VARIANTS["general"])

    title = variant["title"].format(km=km_str)
    sub = variant["sub"].format(km=km_str)
    if num_weeks:
        data_line = f"あなたの計画：全{num_weeks}週 ・ 週間走行距離 平均{km_str}km"
    else:
        data_line = f"あなたの計画：週間走行距離 平均{km_str}km"

    return {
        "title": title,
        "sub": sub,
        "url": variant["url"],
        "data_line": data_line,
    }


def render_shoe_cta(stats, weeks=None) -> bool:
    """計画連動シューズ提案CTAカードを表示する

    Args:
        stats: st.session_state.plan_stats の内容（build_shoe_cta_content参照）
        weeks: result_view.build_weeks() の戻り値（2足の距離の集計用）

    Returns:
        描画できた場合True。stats不正で描画できない場合はFalse（呼び出し側は汎用CTAにフォールバックする）
    """
    # 週平均はヒーロー・グラフと同じ値（レース当日を除く）にそろえる
    summary = load_summary(stats, weeks)
    if summary:
        stats = {**stats, "avg_weekly_km": summary["avg"]}
    content = build_shoe_cta_content(stats)
    if content is None:
        return False

    # 2足の距離が両方取れれば役割別の2択、取れなければ従来の1択カード
    split = shoe_split(weeks)
    if split:
        emphasis = "race" if stats["cta_category"] == "point_heavy" else "daily"
        card = shoe_pair_html(content["data_line"], split, emphasis)
    else:
        card = shoe_cta_html(content)
    st.markdown(card, unsafe_allow_html=True)
    return True


# シューマッチング診断ツールが受け付けるVDOTの範囲（apps/shoe-finder/index.html のclampVdotと同一）
SHOE_FINDER_VDOT_MIN = 30
SHOE_FINDER_VDOT_MAX = 85


def build_shoe_finder_url(vdot) -> Optional[str]:
    """VDOTからシューマッチング診断ツールのURLを組み立てる（純粋関数）

    Args:
        vdot: VDOT値（float/int想定）。None・数値以外の場合はNoneを返す

    Returns:
        "{SHOE_FINDER_URL}?vdot={整数}" 形式のURL。vdotがNone・数値変換不可の場合はNone。
        範囲外（30〜85）の値は診断ツール側と同じ規則でクランプする。
    """
    if vdot is None:
        return None
    if isinstance(vdot, bool):
        return None
    try:
        vdot_float = float(vdot)
    except (TypeError, ValueError):
        return None

    vdot_int = int(round(vdot_float))
    vdot_int = max(SHOE_FINDER_VDOT_MIN, min(vdot_int, SHOE_FINDER_VDOT_MAX))
    return f"{SHOE_FINDER_URL}?vdot={vdot_int}"


def render_shoe_finder_cta(vdot, df_pace=None) -> bool:
    """シューマッチング診断ツールへの誘導CTAカードを表示する

    Args:
        vdot: st.session_state.calculated_vdot["vdot"] の値
        df_pace: VDOT別ペース表（練習ペースの表示用。取れない場合は説明文だけのカードにする）

    Returns:
        描画できた場合True。vdotが不正で描画できない場合はFalse（何も表示しない）
    """
    url = build_shoe_finder_url(vdot)
    if url is None:
        return False

    card = shoe_finder_html(url)
    try:
        # 診断ページと数字を一致させるため、リンクに渡す整数VDOTで引く
        vdot_int = int(url.rsplit("=", 1)[1])
        card = shoe_finder_paces_html(url, vdot_int, calculate_training_paces(df_pace, vdot_int)["paces"])
    except Exception:
        pass
    st.markdown(card, unsafe_allow_html=True)
    return True


def build_weekly_load_df(stats) -> Optional[pd.DataFrame]:
    """plan_stats（st.session_state.plan_stats）から週間負荷グラフ用のlong形式DataFrameを組み立てる

    Args:
        stats: summarize_plan_stats() の戻り値の形式
               （{"weekly_load", "cta_category", "avg_weekly_km", "avg_point_sessions"}）または None

    Returns:
        列: "週"(int)・"種別"(str・表示ラベル)・"距離"(float)・"順序"(int・積み上げ順インデックス)
        distanceが0の行は含めない。statsが不正・weekly_loadが空・全breakdown合計が0の場合はNone
    """
    if not isinstance(stats, dict):
        return None

    weekly_load = stats.get("weekly_load")
    if not isinstance(weekly_load, list) or not weekly_load:
        return None

    rows = []
    for week in weekly_load:
        if not isinstance(week, dict):
            continue

        week_num = week.get("week")
        breakdown = week.get("breakdown")
        if not isinstance(breakdown, dict):
            continue

        for order, (key, label, _color) in enumerate(_LOAD_CHART_TYPES):
            try:
                distance = float(breakdown.get(key, 0.0) or 0.0)
            except (TypeError, ValueError):
                distance = 0.0

            if distance <= 0:
                continue

            rows.append({
                "週": week_num,
                "種別": label,
                "距離": distance,
                "順序": order,
            })

    if not rows:
        return None

    return pd.DataFrame(rows)


def render_weekly_load_chart(stats, training_weeks, selected_week, weeks=None) -> bool:
    """週間負荷（強度種別ごとの走行距離）の積み上げ棒グラフを表示する

    Returns:
        描画できた場合True。statsが不正で描画できない場合はFalse
    """
    df = build_weekly_load_df(stats)
    summary = load_summary(stats, weeks)
    if df is None or summary is None:
        return False

    note = (f"全{summary['weeks']}週 合計{summary['total']}km ・ 週平均{summary['avg']}km "
            f"・ ピーク週は第{summary['peak_week']}週（{summary['peak']}km）"
            + ("※レース当日を除く" if race_km(weeks) else ""))
    with st.container(key="amc-card-load"):
        st.markdown(
            head_html("週間負荷の推移", note)
            + load_chart_html(df, stats, training_weeks, selected_week, _LOAD_CHART_TYPES),
            unsafe_allow_html=True,
        )
        st.caption(
            "週間走行距離の増やし方は、前週比10%以内が目安としてよく用いられます。"
            "距離が下がる週は回復週で、意図的な設計です。"
        )
    return True


def load_css() -> None:
    """外部CSSファイルを読み込んで適用"""
    css_path = os.path.join(os.path.dirname(__file__), "styles.css")
    
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            css_content = f.read()
        st.markdown(f"<style>{css_content}</style>", unsafe_allow_html=True)
    else:
        # フォールバック：インラインCSS
        st.markdown("""
        <style>
            .main-header { font-size: 2.5rem; color: #1E88E5; text-align: center; }
            .version-tag { font-size: 0.9rem; color: #888; text-align: center; }
            .sub-header { font-size: 1.2rem; color: #666; text-align: center; margin-bottom: 2rem; }
        </style>
        """, unsafe_allow_html=True)


def render_header() -> None:
    """アプリヘッダーを表示"""
    st.markdown(title_html(APP_NAME, APP_VERSION), unsafe_allow_html=True)


def render_footer() -> None:
    """フッターを表示（開発者情報・ブログリンク含む）"""
    st.markdown("---")

    # 更新履歴（CHANGELOG.mdから読み込み）
    with st.expander("📋 更新履歴", expanded=False):
        changelog_path = os.path.join(os.path.dirname(__file__), "../../CHANGELOG.md")
        try:
            with open(changelog_path, "r", encoding="utf-8") as f:
                changelog_content = f.read()
            st.markdown(changelog_content)
        except FileNotFoundError:
            st.markdown("更新履歴ファイルが見つかりません。")

    st.markdown(footer_html(APP_NAME, APP_VERSION, jst_now().year), unsafe_allow_html=True)


def render_vdot_explanation() -> None:
    """VDOT解説を表示"""
    with st.expander("📖 VDOTとは", expanded=False):
        st.markdown("""
VDOTは、ジャック・ダニエルズ博士が考案した走力指標です。現在のタイムから算出され、適切なトレーニングペースを導き出すことができます。

- **E (Easy)**: 会話ができる楽なペース。全体の70-80%をこのペースで。
- **M (Marathon)**: フルマラソンの目標ペース。
- **T (Threshold)**: 乳酸閾値ペース。20〜30分維持できる強度。
- **I (Interval)**: インターバルペース。3〜5分維持できる強度。
- **R (Repetition)**: 反復ペース。短い距離のスピード練習用。
""")


def render_disclaimer() -> None:
    """利用規約・注意事項を表示"""
    with st.expander("📜 利用規約・注意事項（必ずお読みください）"):
        st.markdown("""
1. 本サービスはAIによるトレーニング計画の参考情報を提供するものであり、医療・運動指導の専門家によるアドバイスに代わるものではありません。

2. 生成されるトレーニング計画の正確性・安全性を保証するものではありません。実施にあたっては、ご自身の体調や健康状態を考慮し、**自己責任**で行ってください。

3. 怪我、体調不良、その他いかなる損害が生じた場合も、運営者は一切の責任を負いません。

4. 持病のある方、健康に不安のある方は、事前に医師や専門家にご相談ください。

5. 入力された情報はトレーニング計画の生成にのみ使用され、保存・収集されません。

6. **ご利用のお願い**: 本サービスはAPI利用料の関係で、1日の生成回数に制限があります。より多くの方にご利用いただくため、**お一人様1日1回の利用**にご協力ください。
""")
