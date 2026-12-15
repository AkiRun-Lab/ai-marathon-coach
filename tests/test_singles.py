"""
ノルウェー式シングルス（練習スタイル）のテスト
"""
import os
import sys
from datetime import datetime

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.vdot.paces import calculate_singles_paces, calculate_training_paces
from src.ai.gemini_client import create_training_prompt, TRAINING_STYLE_SINGLES

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")


@pytest.fixture
def df_vdot():
    return pd.read_csv(os.path.join(DATA, "vdot_list.csv"))


@pytest.fixture
def df_pace():
    return pd.read_csv(os.path.join(DATA, "vdot_pace.csv"))


def test_singles_paces_from_race_times(df_vdot):
    """VDOT 45：15km 1:06:57・ハーフ 1:40:20・マラソン 3:28:26 から計算する"""
    row = df_vdot[df_vdot["VDOT"] == 45].iloc[0]
    to_s = lambda t: sum(int(x) * 60 ** i for i, x in enumerate(reversed(str(t).split(":"))))
    p = calculate_singles_paces(df_vdot, 45)
    assert p["short"]["seconds"] == round(to_s(row["15km"]) / 15)
    assert p["mid"]["seconds"] == round(to_s(row["HalfMarathon"]) / 21.0975)
    hm, m = to_s(row["HalfMarathon"]) / 21.0975, to_s(row["Marathon"]) / 42.195
    assert p["long"]["seconds"] == round((hm + m) / 2)


@pytest.mark.parametrize("vdot", [33, 38.4, 45, 54, 58, 60])
def test_singles_paces_order(df_vdot, df_pace, vdot):
    """3分 ≦ 6分 ≦ 10分 の順に遅くなり、10分はMペースより速い"""
    p = calculate_singles_paces(df_vdot, vdot)
    m = calculate_training_paces(df_pace, vdot)["paces"]["M"]["seconds"]
    assert p["short"]["seconds"] <= p["mid"]["seconds"] <= p["long"]["seconds"] < m


def test_singles_paces_out_of_range(df_vdot):
    assert calculate_singles_paces(df_vdot, 5) == {}


def _prompt(df_vdot, df_pace, style):
    user_data = {"name": "テスト", "age": 50, "gender": "男性", "current_time": "3:30:00",
                 "target_time": "3:20:00", "race_name": "テスト", "race_date": "2027-03-07",
                 "weekly_distance": 60, "training_days": 5, "point_training_days": 2,
                 "concerns": "", "training_style": style}
    vdot_info = {"vdot": 44.5}
    return create_training_prompt(user_data, vdot_info, calculate_training_paces(df_pace, 44.5),
                                  {"vdot": 47.0}, df_pace, 16, datetime(2026, 11, 16), df_vdot)


def test_prompt_with_singles(df_vdot, df_pace):
    prompt = _prompt(df_vdot, df_pace, TRAINING_STYLE_SINGLES)
    assert "練習スタイル：ノルウェー式シングルス" in prompt
    assert prompt.count("シングルス 3分×8〜10本（15kmレースペース）") == 4
    assert prompt.count("シングルス 10分×3本（ハーフとマラソンの中間）") == 4
    assert "Iペース・Rペースの練習、坂ダッシュ、流し（WS）は使いません" in prompt
    assert "週の走行時間の20〜25%まで" in prompt
    assert "週1回、Eペースのロング走" in prompt
    assert "伸びが止まっていたら" in prompt
    assert "4〜5週ごとに1回、5kmタイムトライアル" in prompt
    assert prompt.count("5kmタイムトライアルの目安（VDOT表の5km記録）") == 4
    assert "自分で計算した目標タイムは書かないでください" in prompt


def test_prompt_standard_has_no_singles(df_vdot, df_pace):
    for style in ("標準", None):
        prompt = _prompt(df_vdot, df_pace, style)
        assert "シングルス" not in prompt


def test_tt5k_matches_vdot_table(df_vdot):
    """VDOT 58 の5km記録 17:33 をそのまま目安にする"""
    row = df_vdot[df_vdot["VDOT"] == 58].iloc[0]
    assert calculate_singles_paces(df_vdot, 58)["tt5k"]["display"] == str(row["5000m"])
