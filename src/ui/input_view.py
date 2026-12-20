"""
入力画面・ヘッダー・フッターのHTML部品（v1.14 UI刷新）。1行のHTML文字列を返す（plan_view参照）
"""
import html

BLOG_URL = "https://akirun.net/"
GUIDE_URL = "https://akirun.net/ai-marathon-coach-guide/"


def _e(v):
    return html.escape(str(v), quote=True)


def quota_html(plan_used, is_admin, max_plan):
    """残り回数カード。固定文言と整数のみ（エスケープ不要）"""
    if is_admin:
        return '<div class="amc-quota">管理者モード（回数制限なし）</div>'
    p = max(max_plan - plan_used, 0)
    return f'<div class="amc-quota">今日の残り：計画 <b>{p}</b> 回</div>'


def title_html(name, version):
    return (f'<div class="amc-title"><div class="k">MARATHON TRAINING PLANNER</div><div class="h" role="heading" aria-level="1">{_e(name).replace("・", "・<wbr>")}</div>'
            f'<div class="s">ジャック・ダニエルズのVDOT理論に基づく、あなただけのトレーニング計画</div><div class="v">v{_e(version)}</div></div>')


def step_html(number, title, note=""):
    n = f'<span class="amc-label">{_e(note)}</span>' if note else ""
    return f'<div class="amc-step"><span class="n">{int(number)}</span><span class="t" role="heading" aria-level="2">{_e(title)}</span>{n}</div>'


def label_html(text, badge=""):
    b = f'<span class="bd{" req" if badge == "必須" else ""}">{_e(badge)}</span>' if badge else ""
    return f'<div class="amc-flabel">{_e(text)}{b}</div>'


def vdot_preview_html(current, target, max_diff):
    """current/target: VDOT（計算できなければNone）。max_diff: 1サイクルの目安（Noneなら非表示）"""
    if not current or not target:
        return '<div class="amc-vdot"><span class="amc-label">このタイムではVDOTを計算できません。入力をご確認ください。</span></div>'
    diff = round(target - current, 2)
    over = max_diff is not None and diff > max_diff
    if diff <= 0:
        note = f"VDOT差 {diff}（目標が現在のベストと同じか遅い設定です）"
    elif over:
        note = f"VDOT差 {diff}（1サイクルの目安 {max_diff} を超えるため、中間目標を設定して計画します）"
    else:
        note = f"VDOT差 {diff}（1サイクルの目安 {max_diff} 以内）"
    return (f'<div class="amc-vdot"><div class="g"><span class="l">現在のVDOT</span><b>{current}</b></div><i class="ar"></i>'
            f'<div class="g"><span class="l">目標のVDOT</span><b class="on">{target}</b></div><div class="nt{" over" if over else ""}">{_e(note)}</div></div>')


def schedule_html(weeks, start_date, is_past):
    wd = "月火水木金土日"[start_date.weekday()]
    tail = "（過去の日付から始まる計画です。今の週から進めてください）" if is_past else ""
    return (f'<div class="amc-sched"><b>{int(weeks)}</b>週間の計画<span class="amc-label">{start_date.strftime("%Y/%m/%d")}（{wd}）開始{tail}</span></div>')


def requirement_html(validation, distance, days, points):
    """最低条件を下回るときの予告（調整後の値は送信後の処理と同じ）"""
    if validation.get("is_valid", True):
        return ""
    rows = [("週間走行距離", distance, validation["min_distance"], "km"),
            ("練習日数", days, validation["min_days"], "日"), ("ポイント練習", points, validation["min_point"], "回")]
    items = "、".join(f"{lb} {v}{u} → {m}{u}" for lb, v, m, u in rows if v < m)
    return f'<div class="amc-notice warn"><b class="t">目標タイムに必要な最低条件に合わせて自動調整します</b><div>{_e(items)}</div></div>'


def footer_html(name, version, year):
    return (f'<div class="amc-foot"><div><b>開発者：</b>あきら</div><div class="amc-sub">フルマラソンPB <b>2:46:27</b></div><div class="bt">'
            f'<a class="amc-btn alt" href="{BLOG_URL}" target="_blank" rel="noopener noreferrer">AkiRun ブログ ›</a>'
            f'<a class="amc-btn ghost" href="{GUIDE_URL}" target="_blank" rel="noopener noreferrer">使い方ガイド ›</a></div>'
            f'<div class="amc-label">{_e(name)} v{_e(version)} ｜ © 2025–{int(year)} AkiRun</div></div>')
