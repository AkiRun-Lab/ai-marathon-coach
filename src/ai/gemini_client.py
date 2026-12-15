"""
AI Marathon Coach - Gemini Client
Google Gemini API との統合（新SDK google.genai 使用）
"""
import re
from datetime import datetime
from typing import Optional, Tuple

import pandas as pd
from google import genai
from google.genai import types
import json

from ..config import (
    APP_NAME,
    APP_VERSION,
    AMAZON_STORE_URL,
    GEMINI_DEFAULT_MODEL,
    GEMINI_MAX_OUTPUT_TOKENS,
    NUM_PHASES,
    GEMINI_RESPONSE_MIME_TYPE,
    GEMINI_THINKING_MODE,
    GEMINI_THINKING_LEVEL,
    PLAN_TIMEOUT_SEC,
    get_max_output_tokens,
)
from ..vdot import (
    calculate_training_paces,
    calculate_phase_vdots,
    calculate_marathon_time_from_vdot,
    calculate_singles_paces,
    SINGLES_REPS,
)

TRAINING_STYLE_SINGLES = "ノルウェー式シングルス"


class GeminiClient:
    """Gemini APIクライアント（新SDK対応）"""
    
    def __init__(self, api_key: str, model_name: str = None):
        """
        Args:
            api_key: Gemini API Key
            model_name: 使用するモデル名（Noneの場合はデフォルトモデルを使用）
        """
        self.client = genai.Client(api_key=api_key)
        self.model_name = model_name or GEMINI_DEFAULT_MODEL
    
    def generate_content(self, prompt: str, max_output_tokens: int = None) -> Optional[str]:
        """コンテンツを生成
        
        Args:
            prompt: プロンプト
            max_output_tokens: 最大出力トークン数（Noneの場合はデフォルト値を使用）
            
        Returns:
            生成されたテキスト（失敗時はNone）
        """
        effective_max_tokens = max_output_tokens or GEMINI_MAX_OUTPUT_TOKENS
        try:
            response = self.client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    max_output_tokens=effective_max_tokens,
                    response_mime_type=GEMINI_RESPONSE_MIME_TYPE,
                    # include_thoughts は指定しない（思考サマリーは未使用。応答への混入リスクと
                    # レスポンスサイズ増を避ける。思考自体は thinking_level で有効）
                    thinking_config=types.ThinkingConfig(
                        thinking_level=GEMINI_THINKING_LEVEL,
                    ) if GEMINI_THINKING_MODE else None,
                    # SDKデフォルトは無期限のため、APIハング対策として明示タイムアウトを設定
                    # （ミリ秒指定）。超過時は下のexcept節で TIMEOUT_EXCEEDED に分類される
                    http_options=types.HttpOptions(timeout=PLAN_TIMEOUT_SEC * 1000),
                ),
            )
            return response.text
        except Exception as e:
            err_str = str(e)
            err_lower = err_str.lower()
            if "503" in err_str or "Service Unavailable" in err_str:
                raise RuntimeError(f"503_SERVICE_UNAVAILABLE: {err_str}")
            elif "429" in err_str or "Resource Exhausted" in err_str:
                raise RuntimeError(f"429_RATE_LIMITED: {err_str}")
            elif ("timeout" in err_lower or "timed out" in err_lower
                  or "deadline" in err_lower):
                # PLAN_TIMEOUT_SEC超過等のタイムアウト。呼び出し側はリトライ・フォールバックせず即断念する
                raise RuntimeError(f"TIMEOUT_EXCEEDED: {err_str}")
            else:
                raise RuntimeError(f"Gemini API エラー: {err_str}")


def create_training_prompt(
    user_data: dict,
    vdot_info: dict,
    pace_info: dict,
    target_vdot_info: dict,
    df_pace: pd.DataFrame,
    training_weeks: int,
    start_date: datetime,
    df_vdot: pd.DataFrame = None
) -> str:
    """トレーニング計画生成用のプロンプトを作成
    
    Args:
        user_data: ユーザー入力データ
        vdot_info: 現在のVDOT情報
        pace_info: ペース情報
        target_vdot_info: 目標VDOT情報
        df_pace: ペースデータフレーム
        training_weeks: トレーニング週数
        start_date: 開始日
        df_vdot: VDOTデータフレーム（オプション）
        
    Returns:
        Gemini APIに送信するプロンプト
    """
    paces = pace_info.get("paces", {}) if pace_info else {}
    current_vdot = vdot_info['vdot']
    target_vdot = target_vdot_info['vdot'] if target_vdot_info else current_vdot
    vdot_diff = round(target_vdot - current_vdot, 2)
    
    # 元の目標VDOTと調整済み目標VDOTの情報
    original_target_vdot = user_data.get("original_target_vdot")
    adjusted_target_vdot = user_data.get("adjusted_target_vdot")
    
    # 中間目標マラソンタイムを計算
    adjusted_marathon_time = ""
    if adjusted_target_vdot and df_vdot is not None:
        adjusted_marathon_time = calculate_marathon_time_from_vdot(df_vdot, adjusted_target_vdot)
    
    # VDOT調整の説明文
    vdot_adjustment_note = ""
    if adjusted_target_vdot and original_target_vdot and adjusted_target_vdot != original_target_vdot:
        # 許容VDOT差は走力・期間に応じて動的（get_max_vdot_diff）。UI表示と矛盾しないよう実値を使う
        max_vdot_diff = user_data.get('max_vdot_diff', round(adjusted_target_vdot - current_vdot, 1))
        vdot_adjustment_note = f"""
## ⚠️ 目標VDOTの調整について（情報）

ユーザーが入力した目標タイム（{user_data.get('target_time', '')}、VDOT {original_target_vdot}）と現在のVDOT（{current_vdot}）の差が許容値{max_vdot_diff}を超えています。
今回のトレーニング計画では中間目標を設定しています：

- 中間目標VDOT: {adjusted_target_vdot}（VDOT差 {max_vdot_diff}）
- 中間目標マラソンタイム: {adjusted_marathon_time}
- 最終目標: VDOT {original_target_vdot} / {user_data.get('target_time', '')}

※この情報は出力テンプレートの「基本情報」セクションに既に反映されています。追加の説明セクションを作成しないでください。
"""
    
    # レース日（フォーマット統一: YYYY/MM/DD）
    race_date_raw = user_data.get("race_date", "")
    try:
        race_dt = datetime.strptime(race_date_raw, "%Y-%m-%d")
        race_date_str = race_dt.strftime("%Y/%m/%d")
        race_weekday = ["月", "火", "水", "木", "金", "土", "日"][race_dt.weekday()]
        race_date_with_day = f"{race_dt.strftime('%m/%d')}（{race_weekday}）"
    except:
        race_date_str = race_date_raw
        race_date_with_day = race_date_raw
        race_weekday = ""
    
    # フェーズは4つ固定
    num_phases = NUM_PHASES
    weeks_per_phase = training_weeks // num_phases
    
    # フェーズごとのVDOT目標を計算
    phase_vdots = calculate_phase_vdots(current_vdot, target_vdot, num_phases)

    # 練習スタイル（ノルウェー式シングルスはVDOT表のレース記録からサブ閾値ペースを出して渡す）
    is_singles = user_data.get("training_style") == TRAINING_STYLE_SINGLES and df_vdot is not None
    
    # 各フェーズのペース情報を生成
    phase_paces_info = []
    for i, phase_vdot in enumerate(phase_vdots):
        phase_pace = calculate_training_paces(df_pace, phase_vdot)
        phase_paces = phase_pace.get("paces", {})
        phase_paces_info.append({
            "phase": i + 1,
            "vdot": phase_vdot,
            "E": phase_paces.get('E', {}).get('display', 'N/A'),
            "M": phase_paces.get('M', {}).get('display', 'N/A'),
            "T": phase_paces.get('T', {}).get('display', 'N/A'),
            "I": phase_paces.get('I', {}).get('display', 'N/A'),
            "R": phase_paces.get('R', {}).get('display', 'N/A'),
            "singles": calculate_singles_paces(df_vdot, phase_vdot) if is_singles else {},
        })
    
    # フェーズ情報をテキスト化
    phase_info_text = ""
    for p in phase_paces_info:
        phase_info_text += f"""
### フェーズ{p['phase']}（VDOT {p['vdot']}）
| ペース | 設定 |
|:---|:---|
| E (Easy) | {p['E']}/km |
| M (Marathon) | {p['M']}/km |
| T (Threshold) | {p['T']}/km |
| I (Interval) | {p['I']}/km |
| R (Repetition) | {p['R']}/km |
"""
        for key, reps, source in SINGLES_REPS:
            if key in p["singles"]:
                phase_info_text += f"| シングルス {reps}（{source}） | {p['singles'][key]['display']}/km |\n"
        if "tt5k" in p["singles"]:
            phase_info_text += f"| 5kmタイムトライアルの目安（VDOT表の5km記録） | {p['singles']['tt5k']['display']} |\n"
    
    # 練習レース情報
    practice_races_note = ""
    if user_data.get('practice_races'):
        practice_races_note = f"""
# 練習レース
{user_data.get('practice_races')}
※練習レースは指定日に配置し、Qトレーニングとしてカウント。前日・前々日はEペースのみ。
"""
    
    # ノルウェー式シングルスの指示（練習スタイルで選ばれたときだけ）
    singles_note = ""
    if is_singles:
        singles_note = f"""
# 練習スタイル：ノルウェー式シングルス（ユーザーが選択。最優先で反映してください）
ユーザーは「ノルウェー式シングルス」で計画を組むことを選びました。以下を守ってください。
- 質練習は、1日1回・週{user_data.get('point_training_days', 2)}回の**サブスレッショルド（閾値のやや下）インターバル**にします。ポイント練習回数はこの回数として扱ってください。
- メニューは次の3種類を週ごとに組み合わせます。レストはすべて1分（静止・歩き・軽いジョグのいずれでも可）。
  - 3分×8〜10本：各フェーズ表の「シングルス 3分」のペース
  - 6分×4〜6本：各フェーズ表の「シングルス 6分」のペース
  - 10分×3本：各フェーズ表の「シングルス 10分」のペース
- ペースは各フェーズ表の値をそのまま使い、**それより速く走らせないでください**（閾値を超えないことがこの方法の要点です）。advice にも「設定より速くしない」「余力を残して終える」を必要に応じて書いてください。
- サブスレッショルドの合計時間（反復の走っている時間）は、**週の走行時間の20〜25%まで**に収めてください。
- 週1回、Eペースのロング走を入れます。それ以外のサブスレッショルドではない日は、すべてEペースのジョグにします。
- **Iペース・Rペースの練習、坂ダッシュ、流し（WS）は使いません。** 考案者のやり方に合わせ、閾値を超える刺激は次の5kmタイムトライアルだけにします。
- **4〜5週ごとに1回、5kmタイムトライアル（全力の5km走）を入れます。** サブスレッショルドの回のひとつと置き換え、前日はEジョグか休養にしてください。pace には各フェーズ表の「5kmタイムトライアルの目安」のタイムをそのまま書き、**自分で計算した目標タイムは書かないでください**。advice には「結果のタイムでVDOT計算機を使い、以降のペースを見直す」と書いてください。練習レース（5km〜ハーフ）がある週は、それをタイムトライアルの代わりにして構いません。レース2週前以降（テーパー期間）には入れないでください。
- introduction か phase_overview で、「次の計画で伸びが止まっていたら、サブスレッショルドの組み方を変えるか、I・Rや坂の練習を足すことを検討する」と一言伝えてください。
- Mペース走は、実践期（フェーズ3）以降に週1回まで、サブスレッショルドの回のひとつと置き換える形でのみ使えます。
- 基礎構築期（フェーズ1）からサブスレッショルドを入れて構いません。本数は少なめから始め、フェーズが進むにつれて本数や合計時間を増やしてください。
- 2部練・ダブルスレッショルドは使いません（シングルス＝1日1回）。
- 下の4フェーズ表の「目的」の記述より、この練習スタイルの指示を優先してください。
"""

    # 開始日のフォーマット
    start_date_str = start_date.strftime("%Y/%m/%d")
    
    prompt = f"""# Role
あなたは「AIマラソンコーチ」です。ジャック・ダニエルズ博士の「ランニング・フォーミュラ」を熟知し、科学的根拠に基づいたトレーニング計画を提案します。

【重要】出力を作成する前に深く思考し、全体の整合性を確認してください。
特に、以下の点を厳重にチェックし、矛盾があれば修正してから出力してください：
1. 長期的な負荷の漸進性：急激な距離や強度の増加がないか。
2. 目標との整合性：中間目標や最終目標と、設定されたペース・距離が矛盾していないか。
3. 文脈の統一：導入文やアドバイスで述べた内容と、実際のメニュースケジュールが食い違っていないか。

# ユーザー情報
- ニックネーム: {user_data.get('name') or '未入力（呼びかけは「あなた」にしてください）'}
- 年齢: {user_data.get('age', '不明')}歳 / 性別: {user_data.get('gender', '不明')}
- 現在のベストタイム: {user_data.get('current_time', '不明')} → 目標タイム: {user_data.get('target_time', '不明')}
- 本番レース: {user_data.get('race_name', '不明')}（{race_date_str} {race_weekday}曜日）
- トレーニング期間: {start_date_str}から{race_date_str}までの{training_weeks}週間
- 練習レース: {user_data.get('practice_races', 'なし')}
- 週間走行距離: {user_data.get('weekly_distance', '不明')}km / 練習可能日数: 週{user_data.get('training_days', '不明')}日 / ポイント練習: 週{user_data.get('point_training_days', '不明')}回

# ユーザーからの要望（最優先で反映してください）
{user_data.get('concerns', 'なし')}

※ユーザーが明示的に要望していない特殊な練習手法は使用しないでください。
- **2部練（ダブルスプリット）**: ユーザー要望（concerns）に「2部練」「朝晩練習」等の記載がない限り、**絶対に**組み込まないでください。基本は1日1回の練習です。
- **ダブルスレッショルド**: これは2部練の一種ですが、非常に高強度な特殊練習です。ユーザー要望に「ダブルスレッショルド」と明確に記載がない限り、**絶対に**使用しないでください。「2部練したい」という要望だけではダブルスレッショルドにはせず、通常の「ポイント練習＋Eジョグ」等の構成にしてください。
{singles_note}# VDOT情報
- 現在: {current_vdot} → 目標: {target_vdot}（差: {vdot_diff}）
{vdot_adjustment_note}

# 4フェーズ構成（各約{weeks_per_phase}週間）
| フェーズ | 期間 | VDOT | 目的 |
|:---|:---|:---|:---|
| 1（基礎構築期） | 第1〜{weeks_per_phase}週 | {phase_vdots[0]} | Eペース中心、有酸素能力構築 |
| 2（強化期） | 第{weeks_per_phase+1}〜{weeks_per_phase*2}週 | {phase_vdots[1]} | T/I導入、持久力強化 |
| 3（実践期） | 第{weeks_per_phase*2+1}〜{weeks_per_phase*3}週 | {phase_vdots[2]} | Mペース増加、レースシミュレーション |
| 4（調整期） | 第{weeks_per_phase*3+1}〜{training_weeks}週 | {phase_vdots[3]} | レース特異的な仕上げ（テーパリングは最後の2週間のみ） |

{phase_info_text}

{practice_races_note}

## ⚠️ テーパリング（疲労抜き）は最後の2週間のみ
- 走行距離を落とすテーパリングは、本番レース前の**最後の2週間（第{training_weeks-1}週・第{training_weeks}週）だけ**にしてください。
- 第{training_weeks-2}週までは、回復週を除き走行距離を大きく落とさず、ポイント練習も通常どおり継続してください（調整期の前半はMペース走などレース特異的な練習で仕上げる期間です）。
- レース2週前（第{training_weeks-1}週）：週間走行距離をピーク週の約65〜75%にします。T・Mペースの刺激は量を減らして維持します。
- レース週（第{training_weeks}週）：本番レースを除く走行距離をピーク週の約30%前後にします。短いMペース刺激のみとし、疲労を抜き切ります。

# 出力構成
全{training_weeks}週間のトレーニング計画を、**必ず以下のJSON形式（JSONスキーマに従う）**で出力してください。Markdownのコードブロックは不要です。生JSONのみを出力してください。

## ⚠️ 絶対遵守事項：全週出力
- weekly_schedulesには**必ず第1週から第{training_weeks}週まで全{training_weeks}週分**を省略せず出力してください。
- 代表的な週だけを出力して残りを省略することは**禁止**です。
- weekly_schedulesの配列要素数は**正確に{training_weeks}個**でなければなりません。
- 各週で7日分のdaysを必ず含めてください。

## ⚠️ ポイント練習（質練習）の表記ルール
- menuに「（ポイント）」「ポイント練習」等の表記を付けてよいのは、**M・T・I・Rいずれかのペースを含む質の高い練習だけ**です（例：閾値走、インターバル、レペティション、Mペース走、Mペース区間を含むロング走）。
- **Eペースのみの練習（Eジョグ、Eランニング、ウィンドスプリント（WS）のみのジョグ、Eペースのロング走）を「ポイント練習」と表記してはいけません。** これらは通常のEペース練習として素直に記載してください。
- ユーザー要望のポイント練習回数（週{user_data.get('point_training_days', '不明')}回）は、上記の質練習で満たすことを目標にしてください。ただし基礎構築期・回復週・調整（テーパー）週など、フェーズ上その回数が適切でない週は、無理に回数を合わせず質練習を減らして構いません。**Eペース練習を水増しでポイント表記することは禁止**です。

JSON Schema:
{{
    "reasoning_summary": "string (プラン作成の思考プロセス要約)",
    "plan": {{
        "introduction": "string (挨拶、走力評価、プランのポイント)",
        "basic_info": {{
            "target_race": "string",
            "target_time": "string",
            "weekly_mileage": "string",
            "current_vdot": float,
            "target_vdot": float
        }},
        "vdot_paces": {{
            "phase_1": {{ "E": "string", "M": "string", "T": "string", "I": "string", "R": "string" }},
            "phase_2": {{ "E": "string", "M": "string", "T": "string", "I": "string", "R": "string" }},
            "phase_3": {{ "E": "string", "M": "string", "T": "string", "I": "string", "R": "string" }},
            "phase_4": {{ "E": "string", "M": "string", "T": "string", "I": "string", "R": "string" }}
        }},
        "phase_overview": "string (4フェーズ構成の概要説明)",
        "weekly_schedules": [
            {{
                "week": int,
                "dates": "string (MM/DD - MM/DD)",
                "days": [
                    {{
                        "date": "string (MM/DD (曜))",
                        "menu": "string",
                        "distance": "string",
                        "pace": "string",
                        "advice": "string"
                    }}
                ],
                "total_distance": "string"
            }}
        ],
        "precautions": ["string (注意事項1)", "string (注意事項2)", ...],
        "coach_message": "string",
        "footer": "string"
    }}
}}

※ 重要: weekly_schedulesの要素数は必ず{training_weeks}個です。省略は一切認めません。
"""
    
    return prompt


def _repair_json(json_str: str) -> str:
    """Geminiが出力する不正なJSONの修復を試みる
    
    よくあるパターン:
    - "menu"キーの欠落: { "date": "...", "休息", "distance": ... }
    - 裸の文字列値がキーなしで出現
    """
    # パターン1: "date"の後に"menu"キーなしで裸の文字列が来る場合
    # 例: "date": "07/16 (木)", "休息", "distance"
    #   → "date": "07/16 (木)", "menu": "休息", "distance"
    repaired = re.sub(
        r'("date"\s*:\s*"[^"]*")\s*,\s*"([^"]*?)"\s*,\s*"distance"',
        r'\1, "menu": "\2", "distance"',
        json_str
    )
    
    # パターン2: 任意のキーの後にキーなし裸文字列が来る場合（汎用）
    # 例: "key": "value", "bare_string", "next_key":
    #   → "key": "value", "_repaired": "bare_string", "next_key":
    # 注: "menu"等の実在キーを決め打ちで挿入すると、正しいキーが後勝ちで上書きされる
    #     （例: menuが既にある行のdistance欠落を"menu"にすると本来のmenuが消える）ため中立キーを使う
    repaired = re.sub(
        r'(:\s*"[^"]*")\s*,\s*"([^"]*?)"\s*,\s*"(\w+)"\s*:',
        r'\1, "_repaired": "\2", "\3":',
        repaired
    )
    
    # パターン3: 閉じ括弧直前の末尾カンマ（例: {...},\n] → {...}\n]）
    # 2026-11-29の検証で54本中1本発生。修復は json.loads 失敗時のみ呼ばれる
    repaired = re.sub(r',\s*([\]}])', r'\1', repaired)

    return repaired


def convert_json_to_markdown(json_str: str, user_data: dict = None) -> Tuple[Optional[str], int, Optional[dict]]:
    """GeminiのJSON応答をMarkdown形式に変換する

    Args:
        json_str: GeminiのJSON応答文字列
        user_data: ユーザー入力データ（中間目標情報の注入に使用）

    Returns:
        (Markdown文字列, 週数, plan dict) のタプル。週数は weekly_schedules の実要素数で、
        呼び出し側の「全週出力されたか」チェックに使う（JSONの二重パース回避）。
        plan dict はパース済みのplan部分（src/plan_stats.py の集計入力用。呼び出し側での
        JSON再パースを避けるため、破棄せずここで返す）。
        パース・変換に失敗した場合は (None, 0, None)
        （エラー文字列を返すと呼び出し側で「成功した計画」として扱われてしまうため）
    """
    try:
        # JSON文字列のクリーニング（Markdownコードブロックなどで囲まれている場合の対策）
        json_str = json_str.strip()
        if json_str.startswith("```json"):
            json_str = json_str[7:]
        if json_str.startswith("```"):
            json_str = json_str[3:]
        if json_str.endswith("```"):
            json_str = json_str[:-3]
        
        # まずそのままパースを試みる
        data = None
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError:
            # パース失敗時はJSON修復を試みる
            repaired = _repair_json(json_str)
            try:
                data = json.loads(repaired)
            except json.JSONDecodeError as e:
                # 修復も失敗。原因調査用に応答の概要をサーバーログへ残す
                # （max_output_tokens到達による途中切断か、構文崩れかを末尾で判別できる）
                print(
                    f"[convert_json_to_markdown] JSON修復失敗: {e} / "
                    f"応答長={len(json_str)}字 / 先頭200字={json_str[:200]!r} / 末尾200字={json_str[-200:]!r}"
                )
                return None, 0, None
        
        # 配列のトップレベルか、オブジェクト内のplanかを確認
        plan = {}
        if isinstance(data, list) and len(data) > 0:
             # 一部のモデルは配列で返すことがある
             if "plan" in data[0]:
                 plan = data[0]["plan"]
             else:
                 plan = data[0]
        elif isinstance(data, dict):
            if "plan" in data:
                plan = data["plan"]
            else:
                plan = data
        
        # Markdown構築
        md = []
        info = plan.get('basic_info', {})
        
        # 1. はじめに
        introduction_text = plan.get('introduction', '')
        md.append(f"## はじめに\n\n{introduction_text}\n")
        
        # 中間目標が設定されている場合、はじめにの末尾に注意書きを追加
        adjusted_target_vdot = user_data.get('adjusted_target_vdot') if user_data else None
        original_target_vdot = user_data.get('original_target_vdot') if user_data else None
        if adjusted_target_vdot and original_target_vdot and adjusted_target_vdot != original_target_vdot:
            target_time = user_data.get('target_time', '')
            md.append(f"> ⚠️ **中間目標について**: 現在のVDOTと最終目標（VDOT {original_target_vdot} / {target_time}）の差が大きいため、"
                      f"本計画では**中間目標（VDOT {adjusted_target_vdot}）**を設定しています。"
                      f"この中間目標を達成した後、次のトレーニングサイクルで最終目標を目指すことをお勧めします。\n")
        
        # 2. 基本情報（中間目標がある場合はuser_dataから直接構築）
        md.append("## 基本情報\n")
        if adjusted_target_vdot and original_target_vdot and adjusted_target_vdot != original_target_vdot:
            current_time = user_data.get('current_time', '')
            adjusted_marathon_time = user_data.get('adjusted_marathon_time', '')
            md.append(f"- 目標レース: {info.get('target_race', '')}")
            md.append(f"- 現在タイム: {current_time}（VDOT {info.get('current_vdot', '')}）")
            md.append(f"- 中間目標タイム: {adjusted_marathon_time}（VDOT {adjusted_target_vdot}）")
            md.append(f"- 最終目標タイム: {user_data.get('target_time', '')}（VDOT {original_target_vdot}）")
            md.append(f"- 週間走行距離: {info.get('weekly_mileage', '')}\n")
        else:
            md.append(f"- 目標レース: {info.get('target_race', '')}")
            md.append(f"- 目標タイム: {info.get('target_time', '')}")
            md.append(f"- 週間走行距離: {info.get('weekly_mileage', '')}")
            md.append(f"- 現在VDOT: {info.get('current_vdot', '')} → 目標VDOT: {info.get('target_vdot', '')}\n")
        
        # 3. VDOTとペース
        md.append("## VDOTと設定ペース\n")
        paces = plan.get('vdot_paces', {})
        
        available_phases = []
        for i in range(1, 5):
            if paces.get(f"phase_{i}"):
                available_phases.append(i)
                
        if available_phases:
            header = "| ペース |"
            align = "|:---|"
            for i in available_phases:
                header += f" フェーズ{i} |"
                align += ":---|"
                
            md.append(header)
            md.append(align)
            
            pace_types = [
                ("E (Easy)", "E"),
                ("M (Marathon)", "M"),
                ("T (Threshold)", "T"),
                ("I (Interval)", "I"),
                ("R (Repetition)", "R")
            ]
            
            for label, key in pace_types:
                row = f"| {label} |"
                for i in available_phases:
                    val = str(paces.get(f"phase_{i}", {}).get(key, '')).strip()
                    if val.endswith('/km'):
                        row += f" {val} |"
                    elif val:
                        row += f" {val}/km |"
                    else:
                        row += " |"
                md.append(row)
            md.append("")
        
        # 4. フェーズ構成
        md.append(f"## 4フェーズ構成の概要\n\n{plan.get('phase_overview', '')}\n")
        
        # 5. 週間トレーニング計画
        md.append("## 週間トレーニング計画\n")
        weeks = plan.get('weekly_schedules', [])
        total_weeks = len(weeks)
        weeks_per_phase = total_weeks // NUM_PHASES if total_weeks >= NUM_PHASES else total_weeks
        
        for week in weeks:
            week_num = week.get('week', 0)
            
            md.append(f"**第{week_num}週（{week.get('dates', '')}）**\n")
            md.append("| 日付 | メニュー | 距離 | ペース | AIコーチからのアドバイス |")
            md.append("|:---|:---|:---|:---|:---|")
            
            for day in week.get('days', []):
                md.append(f"| {day.get('date', '')} | {day.get('menu', '')} | {day.get('distance', '')} | {day.get('pace', '')} | {day.get('advice', '')} |")
            
            md.append(f"\n週間走行距離: {week.get('total_distance', '')}\n")
            
            # フェーズ切り替わりにコンテキストCTAを挿入（Amazonおすすめギア一覧へ送客）
            if weeks_per_phase > 0 and week_num == weeks_per_phase:
                # Phase 1 終了後: 練習ギア訴求
                md.append("---")
                md.append("💡 **基礎構築期を終えたあなたへ** ── "
                          "練習の質を上げるなら、デイリートレーナーや心拍計などのギア選びも大切です。私が実走で使っている練習ギアを用途別にまとめています。")
                md.append(f"[🛒 愛用ギア一覧（Amazon）を見る →]({AMAZON_STORE_URL})\n")
                md.append("※ Amazonのアソシエイトとして適格販売により収入を得ています\n")
                md.append("---\n")
            elif weeks_per_phase > 0 and week_num == weeks_per_phase * 3:
                # Phase 3 終了後: レース準備訴求
                md.append("---")
                md.append("🏃 **レース本番が近づいてきました** ── "
                          "シューズ・補給・ウェアの準備は万全ですか？私が実走で使っているレース用シューズや補給を、用途別にAmazonのおすすめリストにまとめています。")
                md.append(f"[🛒 愛用ギア一覧（Amazon）を見る →]({AMAZON_STORE_URL})\n")
                md.append("※ Amazonのアソシエイトとして適格販売により収入を得ています\n")
                md.append("---\n")
        
        # 6. 注意事項
        md.append("## 注意事項\n")
        for item in plan.get('precautions', []):
            md.append(f"- {item}")
        md.append("")
        
        # 7. コーチからのメッセージ
        md.append(f"## コーチからのメッセージ\n\n{plan.get('coach_message', '')}\n")
        
        # フッター
        md.append("---")
        md.append(f"*{plan.get('footer', 'Generated by AI Marathon Coach')}*")

        return "\n".join(md), total_weeks, plan

    except Exception:
        # 詳細はサーバーログへ（ユーザーへの表示は呼び出し側がNone判定で行う）
        import traceback
        traceback.print_exc()
        return None, 0, None



def create_md_download(content: str) -> bytes:
    """Markdownファイルをダウンロード用バイトに変換（UTF-8 BOM付き）
    
    Args:
        content: Markdownコンテンツ
        
    Returns:
        UTF-8 BOM付きバイト列
    """
    bom = b'\xef\xbb\xbf'
    content_bytes = content.encode('utf-8')
    return bom + content_bytes
