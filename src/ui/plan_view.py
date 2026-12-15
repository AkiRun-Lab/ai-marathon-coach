"""
結果画面・生成中画面のHTML部品（v1.14 UI刷新）

すべて「1行のHTML文字列」を返す。空行や字下げがあるとst.markdownがコードブロックとして
表示してしまうため改行を含めない。ユーザー入力・AI由来の文字列は必ず html.escape を通す。
"""
import html
import re

from ..config import AMAZON_DAILY_TRAINER_LIST_URL, AMAZON_RACE_SHOES_LIST_URL, AMAZON_STORE_URL
from ..result_view import PHASE_NAMES, PHASE_PURPOSES, km_text, phase_index, phase_ranges

COLORS = {"E": "#3987e5", "M": "#199e70", "T": "#c98500", "I": "#9085e9", "R": "#e66767", "other": "#94a3b8"}
AFFILIATE_NOTE = "※ Amazonのアソシエイトとして適格販売により収入を得ています"
GEAR_GUIDE_URL = "https://akirun.net/marathon-gear-recommend/"


def _e(v):
    return html.escape(str(v), quote=True)


def _rich(v):
    """エスケープ後、**太字** だけ <b> にする（AI文の強調用）"""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _e(v))


def head_html(title, note=""):
    n = f'<span class="amc-label">{_e(note)}</span>' if note else ""
    return f'<div class="amc-head"><div class="amc-h2" role="heading" aria-level="2">{_e(title)}</div>{n}</div>'


def hero_html(*, name, race, dates, goal_label, goal, sub, metrics):
    cells = "".join(f'<div><div class="amc-label">{_e(a)}</div><div class="amc-metric">{_e(b)}</div></div>' for a, b in metrics)
    return (f'<div class="amc-card"><div class="amc-head"><div><div class="amc-kicker">{_e(name) + "さん" if name else "あなた"}の計画</div>'
            f'<div class="amc-race">{_e(race)}</div></div><span class="amc-chip">{_e(dates)}</span></div>'
            f'<div class="amc-hero"><div><div class="amc-label">{_e(goal_label)}</div><div class="amc-time">{_e(goal)}</div>'
            f'<div class="amc-sub">{_e(sub)}</div></div><div class="amc-metrics">{cells}</div></div></div>')


def notice_html(kind, title, body_html):
    """kind: ok / warn。body_htmlは呼び出し側でエスケープ済みのHTML"""
    return f'<div class="amc-notice {kind}"><b class="t">{_e(title)}</b><div>{body_html}</div></div>'


def phases_html(training_weeks, phase_vdots):
    cells = "".join(
        f'<div class="amc-phase p{i}"><div class="amc-label">第{s}〜{e}週</div><b>{PHASE_NAMES[i]}</b>'
        f'<div class="v">VDOT {_e(phase_vdots[i])}</div><div class="amc-label">{PHASE_PURPOSES[i]}</div></div>'
        for i, (s, e) in enumerate(phase_ranges(training_weeks)))
    return f'<div class="amc-phases">{cells}</div>'


def tag_html(kind):
    if kind in COLORS:
        return f'<span class="amc-tag" style="background:{COLORS[kind]}">{"他" if kind == "other" else kind}</span>'
    return '<span class="amc-tag off">休</span>'


def pace_table_html(phase_paces):
    """phase_paces: calculate_training_paces()["paces"] を4フェーズ分"""
    names = {"E": "イージー", "M": "マラソン", "T": "閾値", "I": "インターバル", "R": "レペティション"}
    th = "".join(f"<th>{n}</th>" for n in PHASE_NAMES)
    rows = "".join(
        f'<tr><th scope="row"><span class="amc-pk">{tag_html(k)}<span class="nm">{n}</span></span></th>'
        + "".join(f'<td>{_e(p.get(k, {}).get("display", "-"))}</td>' for p in phase_paces) + "</tr>"
        for k, n in names.items())
    return f'<div class="amc-scroll"><table class="amc-pace"><thead><tr><th></th>{th}</tr></thead><tbody>{rows}</tbody></table></div>'


def load_chart_html(df, stats, training_weeks, selected, types):
    """週間負荷の積み上げ棒。df は build_weekly_load_df() の戻り値"""
    load = [w for w in stats["weekly_load"] if isinstance(w, dict)]
    sums = df.groupby("週")["距離"].sum()
    top = max(float(sums.max()), 1.0)
    cols = []
    for no, w in enumerate(load, start=1):
        rows = df[df["週"] == w.get("week")].sort_values("順序", ascending=False)
        segs = "".join(
            f'<i style="height:{150.0 * r["距離"] / top:.1f}px;background:{types[int(r["順序"])][2]}" title="{_e(r["種別"])} {r["距離"]:.1f}km"></i>'
            for _idx, r in rows.iterrows())
        cols.append(f'<div class="c{" on" if no == selected else ""}"><span>{km_text(w.get("total_km"))}</span>'
                    f'<div class="b">{segs}</div><span class="w">{no}</span></div>')
    counts = [0] * len(PHASE_NAMES)
    for no in range(1, len(load) + 1):
        counts[phase_index(no, training_weeks)] += 1
    bands = "".join(f'<div class="p{i}" style="flex:{c}">{PHASE_NAMES[i]}</div>' for i, c in enumerate(counts) if c)
    used = set(df["順序"])
    legend = "".join(f'<span><i style="background:{c}"></i>{_e(label)}</span>'
                     for i, (_k, label, c) in enumerate(types) if i in used)
    width = max(len(load) * 34, 320)
    return (f'<div class="amc-scroll"><div class="amc-chart" style="min-width:{width}px" role="img" aria-label="週ごとの走行距離の積み上げ棒グラフ">'
            f'<div class="bands">{bands}</div><div class="cols">{"".join(cols)}</div></div></div><div class="amc-legend">{legend}</div>')


def week_html(week):
    rows = []
    for d in week["days"]:
        rest = d["kind"] == "rest" and not d["race"]
        tag = '<span class="amc-tag race">本番</span>' if d["race"] else tag_html(d["kind"])
        color = "#E8EDF3" if d["race"] else COLORS.get(d["kind"], "#263142")
        advice = f'<div class="amc-label">{_rich(d["advice"])}</div>' if d["advice"] else ""
        rows.append(f'<div class="amc-day{" rest" if rest else ""}{" race" if d["race"] else ""}"><span class="d">{_e(d["date"])}</span>{tag}'
                    f'<div class="m"><b>{_rich(d["menu"])}</b>{advice}</div><div class="bar"><i style="width:{d["bar"]:.1f}%;background:{color}"></i></div>'
                    f'<span class="km">{_e(d["distance"])}</span><span class="pc">{_e(d["pace"])}</span></div>')
    body = "".join(rows) or '<div class="amc-label">この週の練習データを表示できません。下の計画全文をご確認ください。</div>'
    return f'<div class="amc-days">{body}</div>'


def week_head_html(week, training_weeks):
    meta = " ・ ".join(x for x in (week["dates"], week["total"] and f'週間走行距離 {week["total"]}') if x)
    return (f'<div class="amc-weekhead"><div><b>第{week["no"]}週</b> <span class="ph">{PHASE_NAMES[week["phase"]]}'
            f'（{int(training_weeks)}週中{week["no"]}週目）</span></div><div class="amc-label">{_e(meta)}</div></div>')


def timeline_head_html(phase, active):
    return f'<div class="amc-tlhead p{phase}{" on" if active else ""}">{PHASE_NAMES[phase]}</div>'


def _cta(title, desc, url, label, note="", top="", own=False):
    rel = "noopener noreferrer" + ("" if own else " sponsored")
    n = f'<div class="amc-label">{note}</div>' if note else ""
    k = f'<div class="amc-label">{_e(top)}</div>' if top else ""
    return (f'<div class="amc-card{" own" if own else " cta"}"><div class="amc-row"><div class="txt">{k}<div class="t">{_e(title)}</div>'
            f'<div class="s">{_e(desc)}</div>{n}</div><a class="amc-btn {"alt" if own else "gold"}" href="{_e(url)}" target="_blank" rel="{rel}">{_e(label)}</a></div></div>')


def shoe_cta_html(c):
    return _cta(c["title"], c["sub"], c["url"], "👟 おすすめシューズ一覧（Amazon）を見る ›",
                "ウェア・補給などの愛用ギア一覧も同じページにあります<br>" + AFFILIATE_NOTE, c["data_line"])


def shoe_pair_html(data_line, split, emphasis):
    """計画の距離から2足の役割を示すCTA。emphasis: "daily" / "race"（強調する側）"""
    sides = [
        ("daily", ["E"], "Eペースだけの日", split["easy_km"], split["easy_pct"],
         "脚を守るデイリートレーナー", AMAZON_DAILY_TRAINER_LIST_URL, "デイリートレーナー"),
        ("race", ["M", "T", "I", "R"], "速い練習を含む日", split["fast_km"], split["fast_pct"],
         "ペースを支えるレースシューズ", AMAZON_RACE_SHOES_LIST_URL, "レースシューズ"),
    ]
    cells = "".join(
        f'<div class="amc-shoe{" on" if key == emphasis else ""}"><div class="hd">{"".join(tag_html(k) for k in kinds)}<span>{label}</span></div>'
        f'<div class="v">{_e(km)}<small>km</small><span>{pct}%</span></div>'
        f'<div class="bar"><i style="width:{pct}%;background:{COLORS[kinds[0]] if key == "daily" else COLORS["T"]}"></i></div>'
        f'<div class="role">{role}</div>'
        f'<a class="amc-btn gold{"" if key == emphasis else " line"}" href="{_e(url)}" target="_blank" rel="noopener noreferrer sponsored" '
        f'aria-label="{shoe}の一覧をAmazonで見る">Amazonで一覧を見る ›</a></div>'
        for key, kinds, label, km, pct, role, url, shoe in sides)
    return (f'<div class="amc-card cta"><div class="amc-label">{_e(data_line)}</div><div class="amc-race">この計画を走り切る2足</div>'
            f'<div class="amc-shoes">{cells}</div><div class="amc-label">{AFFILIATE_NOTE}</div></div>')


def gear_cta_html():
    return _cta("この計画を支えるギアをAmazonで",
                "私が実走で使っているシューズ・ウェア・補給を、用途別にAmazonのおすすめリストにまとめました。毎日の練習とレース本番に効く一足・一品を探す入口にどうぞ。",
                AMAZON_STORE_URL, "🛒 愛用ギア一覧（Amazon）を見る ›", AFFILIATE_NOTE)


def shoe_finder_html(url):
    return _cta("あなたの練習ペースに合うシューズは？",
                "VDOTから練習ペース帯を算出し、レース用・スピード練用・デイリー用のおすすめを診断します。",
                url, "👟 シューズ診断を開く ›", own=True)


def shoe_finder_paces_html(url, vdot, paces):
    """練習ペース3分類を見せるシューズ診断CTA。paces: 整数VDOTのペース（診断ページと同じ値・同じ分類）"""
    def span(fast, slow):
        a, b = paces[fast]["display"], paces[slow]["display"]
        return a if a == b else f"{a}–{b}"
    cells = "".join(
        f'<div class="amc-shoe"><div class="hd">{"".join(tag_html(k) for k in kinds)}<span>{label}</span></div>'
        f'<div class="v pace">{_e(span(fast, slow))}<small>/km</small></div></div>'
        for kinds, label, fast, slow in (("MT", "レース・テンポ走", "T", "M"), ("IR", "スピード練", "R", "I"),
                                         ("E", "ジョグ・ロング走", "E_max", "E_min")))
    return (f'<div class="amc-card own"><div class="amc-label">VDOT {_e(vdot)} の練習ペースで診断</div>'
            f'<div class="amc-race">あなたのペースに合うモデルは？</div><div class="amc-shoes three">{cells}</div>'
            f'<a class="amc-btn alt wide" href="{_e(url)}" target="_blank" rel="noopener noreferrer">👟 このペースに合うモデルを見る ›</a>'
            f'<div class="amc-label center">入力不要 ・ VDOTは引き継がれます</div></div>')


def phase_end_cta_html(phase):
    """フェーズ1・3の最終週に出すCTA（文言は計画Markdown内のCTAと同じ）"""
    if phase == 0:
        t, s = ("基礎構築期を終えたあなたへ", "練習の質を上げるなら、デイリートレーナーや心拍計などのギア選びも大切です。私が実走で使っている練習ギアを用途別にまとめています。")
    else:
        t, s = ("レース本番が近づいてきました", "シューズ・補給・ウェアの準備は万全ですか？私が実走で使っているレース用シューズや補給を、用途別にAmazonのおすすめリストにまとめています。")
    return _cta(t, s, AMAZON_STORE_URL, "🛒 愛用ギア一覧（Amazon）を見る →", AFFILIATE_NOTE)


def waiting_cta_html():
    return (f'<div class="amc-card"><div class="amc-h2">計画ができるまで、ギア選びをチェックしませんか？</div><div class="amc-wait">'
            f'<a class="amc-btn alt" href="{GEAR_GUIDE_URL}" target="_blank" rel="noopener noreferrer">マラソンおすすめギア総まとめ ›</a>'
            f'<a class="amc-btn gold" href="{AMAZON_STORE_URL}" target="_blank" rel="noopener noreferrer sponsored">愛用ギア一覧（Amazon）を見る ›</a></div>'
            f'<div class="amc-label">{AFFILIATE_NOTE}</div></div>')


def progress_html(weeks, elapsed, progress, message):
    m, s = divmod(int(elapsed), 60)
    return (f'<div class="amc-card amc-prog"><div class="amc-head"><div class="amc-race">AIが{int(weeks)}週間の計画を作成中</div>'
            f'<div class="amc-clock">{m}:{s:02d}</div></div><div class="track"><i style="width:{progress * 100:.0f}%"></i></div>'
            f'<div class="amc-sub">{_e(message)}</div></div>')
