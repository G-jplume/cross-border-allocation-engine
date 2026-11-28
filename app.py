"""
分仓占比计算引擎 - Streamlit Web App

运行方式:
    streamlit run app.py

页面结构:
  侧边栏  参数面板（分组 + 生效状态标注 + 自检）
  主区域  1.上传数据 → 2.开始计算 → 3.结果 → 4.占比微调 → 5.可视化 → 6.导出
"""
import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go
import io
import os
import json
import hashlib

from allocation_settings import (recommend_settings, validate_history, effective_results,
                                 normalize_ratios, SAMPLING_KEYS)

from allocation_engine import AllocationEngine, WAREHOUSES

st.set_page_config(
    page_title="分仓占比计算引擎",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ==========================================================
# session_state 初始化
# ==========================================================
for k, v in [("df_raw", None), ("df_results", None), ("engine", None),
             ("agg_results", {}), ("checks", []), ("edited_ratios", None),
             ("reduction_summary", None), ("batch_edits", {}), ("manual_edits", {}),
              ("calculation_revision", 0)]:
    if k not in st.session_state:
        st.session_state[k] = v

WH_COLORS = {"美西": "#4e79a7", "美东": "#f28e2b", "美南GA": "#e15759", "美南TX": "#76b7b2"}
FONT = dict(family="Microsoft YaHei, sans-serif")

# 从独立文件读取使用说明（单一数据源，guide.md 同步生成 docx）
_guide_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guide.md")
with open(_guide_path, encoding="utf-8") as _gf:
    GUIDE_MD = _gf.read()


def get_seasonal_defaults(df):
    """从数据中提取品类列表，默认强季节品类留空（引擎计算偏移量后注入）。"""
    if df is None or df.empty or "一级分类" not in df.columns:
        return [], []
    cats_all = sorted(df["一级分类"].dropna().astype(str).unique().tolist())
    cats_all = [c for c in cats_all if c.strip()]
    return cats_all, []


def compute_seasonal_shifts_preview(df, target_months_set, cat_shift_threshold=0.15):
    """预算品类级分仓偏移量，返回推荐的强季节品类列表。

    target_months_set: 目标期月份编号集合（如 {1, 2, 3}），用月份而非年月序列匹配历史数据。
    """
    if df is None or df.empty or "一级分类" not in df.columns:
        return [], {}
    df_tmp = df.copy()
    df_tmp["在目标期"] = df_tmp["月"].apply(lambda m: int(m) in target_months_set)
    in_target = df_tmp[df_tmp["在目标期"]]
    out_target = df_tmp[~df_tmp["在目标期"]]
    whs = WAREHOUSES

    def calc_ratios(group):
        wh_sums = {wh: group[wh].sum() for wh in whs}
        total = sum(wh_sums.values())
        if total == 0:
            return None
        return {wh: wh_sums[wh] / total for wh in whs}

    def calc_shift(a, b):
        if a is None or b is None:
            return 0.0
        return sum(abs(a.get(wh, 0) - b.get(wh, 0)) for wh in whs)

    cats_in = {}
    cats_out = {}
    for label, group in in_target.groupby("一级分类"):
        cats_in[label] = calc_ratios(group)
    for label, group in out_target.groupby("一级分类"):
        cats_out[label] = calc_ratios(group)

    shifts = {}
    for label in set(list(cats_in.keys()) + list(cats_out.keys())):
        shifts[label] = calc_shift(cats_in.get(label), cats_out.get(label))

    recommended = [c for c, s in sorted(shifts.items(), key=lambda x: -x[1]) if s >= cat_shift_threshold]
    return recommended, shifts


def read_csv_auto(path):
    """自动检测编码读取CSV。"""
    try:
        return pd.read_csv(path, encoding="utf-8-sig", dtype=str)
    except UnicodeDecodeError:
        return pd.read_csv(path, encoding="gbk", dtype=str)


def clear_stale_results():
    """参数变更时清空旧结果。"""
    st.session_state.df_results = None
    st.session_state.engine = None
    st.session_state.agg_results = {}
    st.session_state.checks = []
    st.session_state.edited_ratios = None
    st.session_state.reduction_summary = None
    st.session_state.batch_edits = {}
    st.session_state.manual_edits = {}


def edit_values(sku):
    return {wh: float(st.session_state[f'tune_{st.session_state.calculation_revision}_{sku}_{wh}']) / 100 for wh in WAREHOUSES}

def save_single_edit(sku, mode):
    try:
        base_row = st.session_state.df_results.loc[st.session_state.df_results['SKU'].astype(str) == str(sku)].iloc[0]
        original = {wh: float(base_row['调整后_' + wh]) for wh in WAREHOUSES}
        base = st.session_state.manual_edits.get(sku, original)
        values = edit_values(sku)
        if mode == 'reset':
            st.session_state.manual_edits.pop(sku, None)
            values = original
        elif mode == 'auto':
            pivot = max(WAREHOUSES, key=lambda w: abs(values[w] - base[w]))
            others = [w for w in WAREHOUSES if w != pivot]
            remaining = sum(base[w] for w in others)
            values = {pivot: values[pivot], **{w: (1-values[pivot]) * (base[w]/remaining if remaining > 0 else 1/3) for w in others}}
            st.session_state.manual_edits[sku] = normalize_ratios(values)
        else:
            if abs(sum(values.values()) - 1) > 1e-6:
                raise ValueError('四仓合计必须等于100%，请调整或使用自动补足。')
            st.session_state.manual_edits[sku] = normalize_ratios(values)
        for wh in WAREHOUSES:
            st.session_state[f'tune_{st.session_state.calculation_revision}_{sku}_{wh}'] = float(values[wh] * 100)
        st.session_state.edit_error = ''
    except (ValueError, KeyError) as exc:
        st.session_state.edit_error = str(exc)

def save_batch_edit(level, target, mode):
    try:
        current = effective_results(st.session_state.df_results, st.session_state.manual_edits)
        group = current.loc[current[level] == target]
        prefix = 'bdelta_' if mode == '整体偏移' else 'bval_'
        values = {wh: float(st.session_state[prefix+wh]) / 100 for wh in WAREHOUSES}
        expected = 0 if mode == '整体偏移' else 1
        if abs(sum(values.values()) - expected) > 1e-6:
            raise ValueError('批量增减合计须为0，直接设置占比合计须为100%。')
        edits = {}
        for _, row in group.iterrows():
            chosen = ({wh: max(0, float(row['调整后_'+wh])+values[wh]) for wh in WAREHOUSES}
                      if mode == '整体偏移' else values)
            edits[str(row['SKU'])] = normalize_ratios(chosen)
        st.session_state.manual_edits.update(edits)
        st.session_state.edit_error = ''
        st.session_state.calculation_revision += 1
    except (ValueError, KeyError) as exc:
        st.session_state.edit_error = str(exc)

def clear_manual_edits():
    st.session_state.manual_edits = {}
    st.session_state.edit_error = ''
    st.session_state.calculation_revision += 1

st.title("📦 分仓占比计算引擎")
st.markdown(
    "上传历史出单数据 → 调节参数 → 计算各仓库发货占比 → 导出结果\n\n"
    "✅ 四仓占比合计恒为 100% | ✅ 最大余额法保证落货量整数精确 | ✅ 自动体检防静默失效"
)

_col_title, _col_dl = st.columns([4, 1])
with _col_dl:
    st.download_button(
        "📄 下载说明",
        data=GUIDE_MD.encode("utf-8-sig"),
        file_name="分仓占比计算引擎_使用说明.md",
        mime="text/markdown",
        use_container_width=True,
    )


def apply_warehouse_reduction(engine, df_results, monthly_threshold, ratio_threshold):
    """减仓优化：对运算SKU×仓点判断是否减仓，被减的占比等比分配给其他仓，归一化到100%。
    修改SKU层的「调整后_」列，页面随后从生效结果重算汇总。
    返回 (df_results_modified, reduction_summary_dict)
    """
    df_raw = engine.df_raw
    latest_month_seq = int(df_raw["月份序号_py"].max())

    sku_stats = {}
    for sku, group in df_raw.groupby("运算SKU_py"):
        wh_totals = {wh: int(group[wh].sum()) for wh in WAREHOUSES}
        grand_total = sum(wh_totals.values())
        if grand_total == 0:
            continue
        has_orders = group[WAREHOUSES].sum(axis=1) > 0
        if not has_orders.any():
            continue
        first_month_seq = int(group.loc[has_orders, "月份序号_py"].min())
        age_months = latest_month_seq - first_month_seq + 1
        for wh in WAREHOUSES:
            wh_total = wh_totals[wh]
            if wh_total == 0:
                continue
            monthly_avg = wh_total / age_months
            ratio = wh_total / grand_total
            if monthly_avg < monthly_threshold and ratio < ratio_threshold:
                if sku not in sku_stats:
                    sku_stats[sku] = {"reduced": set(), "age": age_months}
                sku_stats[sku]["reduced"].add(wh)

    df = df_results.copy()
    reduction_flags = {}

    for sku, stats in sku_stats.items():
        reduced_whs = stats["reduced"]
        if len(reduced_whs) >= len(WAREHOUSES):
            continue
        mask = df["SKU"].astype(str) == str(sku)
        if not mask.any():
            continue
        adj_cols = {wh: f"调整后_{wh}" for wh in WAREHOUSES}
        current = {wh: float(df.loc[mask, adj_cols[wh]].iloc[0]) for wh in WAREHOUSES}
        reduced_share = sum(current[wh] for wh in reduced_whs)
        for wh in reduced_whs:
            df.loc[mask, adj_cols[wh]] = 0.0
        remaining_whs = [wh for wh in WAREHOUSES if wh not in reduced_whs]
        remaining_total = sum(current[wh] for wh in remaining_whs)
        if remaining_total > 0:
            for wh in remaining_whs:
                new_val = current[wh] + reduced_share * (current[wh] / remaining_total)
                df.loc[mask, adj_cols[wh]] = new_val
        else:
            for wh in remaining_whs:
                df.loc[mask, adj_cols[wh]] = reduced_share / len(remaining_whs)
        adj_total = sum(float(df.loc[mask, adj_cols[wh]].iloc[0]) for wh in WAREHOUSES)
        if adj_total > 0:
            for wh in WAREHOUSES:
                df.loc[mask, adj_cols[wh]] = float(df.loc[mask, adj_cols[wh]].iloc[0]) / adj_total
        if "调整后合计" in df.columns:
            df.loc[mask, "调整后合计"] = 1.0
        reduction_flags[sku] = list(reduced_whs)

    df["是否减仓"] = ""
    for sku, whs in reduction_flags.items():
        mask = df["SKU"].astype(str) == str(sku)
        df.loc[mask, "是否减仓"] = f"是-{','.join(whs)}"

    n_skus = len(reduction_flags)
    n_slots = sum(len(whs) for whs in reduction_flags.values())
    summary = {"n_reduced_skus": n_skus, "n_reduced_slots": n_slots,
               "reduction_flags": reduction_flags}
    return df, summary


def compute_aggregate_ratios(df_sku):
    """按 一级分类 / 室内外 / SPU / 全公司 聚合分仓占比（按单量加权平均）。"""
    wh_cols = {}
    for wh in WAREHOUSES:
        for cand in (f"调整后_{wh}", f"最终_{wh}"):
            if cand in df_sku.columns:
                wh_cols[wh] = cand
                break
    valid_whs = [wh for wh in WAREHOUSES if wh in wh_cols]
    if not valid_whs:
        st.warning("⚠️ 引擎输出中未找到仓库占比列，可能无SKU通过计算。请检查数据或参数设置。")
        return {}

    weight_col = "目标期单量" if "目标期单量" in df_sku.columns else None
    df_w = df_sku.copy()
    if weight_col:
        df_w["_w"] = df_w[weight_col].clip(lower=0)
    else:
        df_w["_w"] = 1.0

    agg = {}
    for level in ["一级分类", "室内外", "SPU"]:
        if level not in df_w.columns:
            continue
        rows = []
        for label, group in df_w.groupby(level):
            w = group["_w"].values
            w_sum = w.sum()
            if w_sum > 0:
                vals = {wh: float(np.average(group[wh_cols[wh]].values, weights=w)) for wh in valid_whs}
            else:
                vals = {wh: float(group[wh_cols[wh]].mean()) for wh in valid_whs}
            row = {level: label, "SKU数": len(group)}
            row.update({f"占比_{wh}": vals[wh] for wh in valid_whs})
            rows.append(row)
        g = pd.DataFrame(rows)
        tot = sum(g[f"占比_{wh}"] for wh in valid_whs)
        for wh in valid_whs:
            g[f"占比_{wh}"] = g[f"占比_{wh}"] / tot
        agg[level] = g

    w = df_w["_w"].values
    w_sum = w.sum()
    if w_sum > 0:
        overall = {wh: float(np.average(df_w[wh_cols[wh]].values, weights=w)) for wh in valid_whs}
    else:
        overall = {wh: float(df_w[wh_cols[wh]].mean()) for wh in valid_whs}
    tot = sum(overall.values())
    agg["全公司"] = pd.DataFrame([{
        "层级": "全公司", "SKU数": len(df_w),
        **{f"占比_{wh}": overall[wh] / tot for wh in valid_whs}
    }])
    return agg


# ==========================================================
# 侧边栏：参数面板
# ==========================================================
st.sidebar.title("计算参数")


def eff(label, desc, required=True):
    """参数生效状态标注。"""
    tag = "🟢 生效" if required else "⚪ 视条件"
    st.sidebar.caption(f"{tag} · {label}：{desc}")


# ---------- 目标发货月份 ----------
st.sidebar.subheader("目标发货月份")
st.sidebar.caption("支持跨年（如2026年12月→2027年3月）。")

_y_min, _y_max = 2024, 2030
if st.session_state.df_raw is not None and "年" in st.session_state.df_raw.columns:
    _years = pd.to_numeric(st.session_state.df_raw["年"], errors="coerce").dropna()
    if len(_years) > 0:
        _y_min = min(2027, max(2020, int(_years.min())))
        _y_max = max(2027, min(2035, int(_years.max()) + 2))
_ym_options = {f"{y}年{m}月": (y, m) for y in range(_y_min, _y_max + 1) for m in range(1, 13)}
_ym_labels = list(_ym_options.keys())
col_ys, col_ye = st.sidebar.columns(2)
with col_ys:
    _start_label = st.selectbox("起始年月", _ym_labels,
                                index=_ym_labels.index("2027年1月"), key="tsym")
with col_ye:
    _end_label = st.selectbox("结束年月", _ym_labels,
                              index=_ym_labels.index("2027年3月"), key="teym")
target_start_year, target_start_month = _ym_options[_start_label]
target_end_year, target_end_month = _ym_options[_end_label]

target_start_seq = int(target_start_year) * 12 + int(target_start_month)
target_end_seq = int(target_end_year) * 12 + int(target_end_month)

if target_start_seq > target_end_seq:
    st.sidebar.warning("起始年月晚于结束年月，已自动交换。")
    target_start_seq, target_end_seq = target_end_seq, target_start_seq
    target_start_year, target_end_year = target_end_year, target_start_year
    target_start_month, target_end_month = target_end_month, target_start_month

anchor = (target_start_seq + target_end_seq) // 2
anchor_year = (anchor - 1) // 12
anchor_month = (anchor - 1) % 12 + 1

target_months_set = set()
s = target_start_seq
while s <= target_end_seq:
    target_months_set.add((s - 1) % 12 + 1)
    s += 1

eff("目标发货月份",
    f"锚点={anchor_year}年{anchor_month}月，"
    f"目标期：{target_start_year}年{target_start_month}月→{target_end_year}年{target_end_month}月"
    f"（{len(target_months_set)}个月份）。")
st.sidebar.caption("强季节自身与两类基准分别设置相邻月；弱季节自身使用全部历史。")
if target_end_seq - target_start_seq + 1 > 12:
    st.sidebar.error("目标期最多选择连续12个月，请缩短范围。")
    st.stop()
recommendation = recommend_settings(target_start_seq, target_end_seq)

# ---------- 时间衰减 ----------
with st.sidebar.expander("时间衰减加权", expanded=True):
    st.caption("同月用λ_same，非同月用λ×月份相似度（同月1.0/相邻0.6/隔2月0.3/隔3月+0.1）。")

    lambda_val = st.slider(
        "非同月衰减速度 λ", 0.50, 1.00, 0.95, 0.01,
        help="非同月数据时间衰减率。0.80=每月衰减20%。"
    )
    lambda_same = st.slider(
        "同月跨年衰减速度 λ_same", 0.80, 1.00, 0.95, 0.01,
        help="同月跨年衰减率。0.95=去年保留95%。"
    )
    st.caption(
        f"同月：去年{lambda_same:.0%}，前年{lambda_same**2:.0%} | 非同月：1月前{lambda_val:.0%}×相似度，6月前{lambda_val**6:.0%}×相似度"
    )

# ---------- 季节适用品类 ----------
_cats_all, _default_cats = get_seasonal_defaults(st.session_state.df_raw)
seasonal_cats = _default_cats

# ---------- 趋势因子 ----------
with st.sidebar.expander("趋势因子 α", expanded=False):
    st.caption("去年vs前年同期占比差，叠加到最终占比。")

    alpha_trend = st.slider(
        "趋势因子 α", 0.0, 1.0, 0.0, 0.05,
        help="趋势差×α叠加到最终占比。0=关闭，0.3=默认，1.0=激进。"
    )
    trend_cap = st.slider(
        "单仓调整上限", 0.0, 0.20, 0.05, 0.01,
        help="单仓趋势调整幅度上限，防异常月份带偏。"
    )
    trend_min_orders = st.slider(
        "趋势单量门槛", 10, 100, 50, 5,
        help="去年+前年同期总单量低于此值则跳过趋势调整，避免噪声。"
    )
    if alpha_trend == 0:
        st.caption("⚪ α=0，趋势调整已关闭")
    else:
        st.caption(f"🟢 >100单用α={alpha_trend:.1f}，{trend_min_orders}-{100}单用α/2，<{trend_min_orders}单跳过")

    trend_recent_lo = target_start_seq - 12
    trend_recent_hi = target_end_seq - 12
    trend_far_lo = target_start_seq - 24
    trend_far_hi = target_end_seq - 24
    _tr_y = (trend_recent_lo - 1) // 12
    _tr_m = (trend_recent_lo - 1) % 12 + 1
    _tr_y2 = (trend_recent_hi - 1) // 12
    _tr_m2 = (trend_recent_hi - 1) % 12 + 1
    _tf_y = (trend_far_lo - 1) // 12
    _tf_m = (trend_far_lo - 1) % 12 + 1
    _tf_y2 = (trend_far_hi - 1) // 12
    _tf_m2 = (trend_far_hi - 1) % 12 + 1
    st.caption(
        f"📅 趋势对比窗口：\n"
        f"近期（去年同期）= {_tr_y}年{_tr_m}月 至 {_tr_y2}年{_tr_m2}月\n"
        f"远期（前年同期）= {_tf_y}年{_tf_m}月 至 {_tf_y2}年{_tf_m2}月"
    )

# ---------- 新品与基准 ----------
with st.sidebar.expander("新品与基准", expanded=False):
    st.caption("新品判定与自身/基准混合比例。基准自动计算。")

    new_product_threshold = st.slider(
        "新品阈值（月）", 1, 12, 2,
        help="历史出单月数≤此值视为新品，完全用基准占比。"
    )
    new_product_min_orders = st.slider(
        "新品订单量门槛", 1, 100, 20,
        help="强季节用严格目标月累计单量；弱季节用实际采用的全部历史样本单量。"
    )
    st.caption(
        f"新品：历史月数≤{new_product_threshold}，或对应样本单量<{new_product_min_orders}。强季节看严格目标月，弱季节看自身历史样本。"
    )

    k_val = st.slider(
        "收缩强度 k", 1, 20, 8,
        help="自身权重=n_eff/(n_eff+k)，n_eff=有效样本量（见下方「有效样本口径」）。k越大越信基准，越小越信自身。"
    )
    _est_n = target_end_seq - target_start_seq + 1
    st.caption(
        f"k={k_val}：n_eff 由月数与单量共同决定（下方可调）。"
        f"如 n_eff=9 → 自身权重 {9/(9+k_val):.0%}，基准 {k_val/(9+k_val):.0%}"
    )

    col_a1, col_a2 = st.columns(2)
    with col_a1:
        a_min = st.slider("权重下限", 0.0, 0.5, 0.0, 0.05,
                          help="自身数据最低权重。0=新品完全用基准。")
    with col_a2:
        a_max = st.slider("权重上限", 0.5, 1.0, 0.85, 0.05,
                          help="自身数据最高权重。0.85=最多85%用自身。")

    k_cat = st.slider(
        "品类层最小等效观测数", 3, 50, 12,
        help="基准贝叶斯收缩参数。子层权重=n/(n+k_cat)。k_cat越大越保守，数据少时更快拉向父层。"
    )
    st.caption(
        f"k_cat={int(k_cat)}：n={int(k_cat)}时各占50%，n大偏向子层，n小偏向父层。"
    )


# ---------- 分组取样与目标期推荐 ----------
with st.sidebar.expander('强弱季节取样与推荐', expanded=True):
    st.markdown('**' + recommendation['title'] + '**')
    st.caption(recommendation['note'])
    st.caption('自动方式只控制下方分组系数和相邻月设置；时间衰减等参数仍可在其他分组修改。')
    follow_recommendations = st.checkbox('自动采用目标期推荐', value=True, key='follow_recommendations', help='取消勾选后可手动调整；更换目标期会保留手动选择。')
    if follow_recommendations:
        for key, value in recommendation['settings'].items():
            st.session_state[key] = value
    if st.button('应用本期推荐', disabled=follow_recommendations, use_container_width=True):
        for key, value in recommendation['settings'].items():
            st.session_state[key] = value
        st.session_state._apply_policy_checkboxes = True
    for key, value in recommendation['settings'].items():
        if key not in st.session_state:
            st.session_state[key] = value
    if follow_recommendations or st.session_state.get('_apply_policy_checkboxes', False):
        st.session_state.self_neighbor_strong = bool(st.session_state.self_same_month_window_strong)
        st.session_state.benchmark_neighbor_strong = bool(st.session_state.benchmark_same_month_window_strong)
        st.session_state.benchmark_neighbor_weak = bool(st.session_state.benchmark_same_month_window_weak)
        st.session_state._apply_policy_checkboxes = False
    st.session_state.setdefault('self_neighbor_strong', bool(st.session_state.self_same_month_window_strong))
    st.session_state.setdefault('benchmark_neighbor_strong', bool(st.session_state.benchmark_same_month_window_strong))
    st.session_state.setdefault('benchmark_neighbor_weak', bool(st.session_state.benchmark_same_month_window_weak))
    st.markdown('**强季节**')
    orders_per_equiv_strong = st.number_input('强季节：每N单折算1份证据', min_value=1.0, max_value=2000.0, step=25.0, key='orders_per_equiv_strong', disabled=follow_recommendations)
    self_window_strong = st.checkbox('强季节：自身纳入相邻月', key='self_neighbor_strong', disabled=follow_recommendations)
    benchmark_window_strong = st.checkbox('强季节：基准纳入相邻月', key='benchmark_neighbor_strong', disabled=follow_recommendations)
    st.markdown('**弱季节**')
    orders_per_equiv_weak = st.number_input('弱季节：每N单折算1份证据', min_value=1.0, max_value=2000.0, step=25.0, key='orders_per_equiv_weak', disabled=follow_recommendations)
    st.caption('自身占比固定使用全部历史，不需要相邻月扩样开关。')
    benchmark_window_weak = st.checkbox('弱季节：基准纳入相邻月', key='benchmark_neighbor_weak', disabled=follow_recommendations)
    n_months_cap = st.number_input('每月折算上限', min_value=1.0, max_value=10.0, value=3.0, step=0.5)
    st.caption('有效证据取“样本月数×每月上限”和“自身样本单量÷对应系数”中的较小值；系数越大越保守。')
    benchmark_recency = st.checkbox('基准按年加权', value=False)
    recency_lambda = st.slider('基准近年衰减率', 0.40, 1.00, 0.80, 0.05, disabled=not benchmark_recency)

# ==========================================================
# 主区域 1：上传数据
# ==========================================================
st.subheader("1. 上传数据")

col_upload, col_sample, col_tpl = st.columns([3, 1, 1])
REQUIRED_COLS = ["源SKU", "SPU", "室内外", "一级分类", "年", "月",
                 "美西", "美东", "美南GA", "美南TX"]

with col_upload:
    uploaded_file = st.file_uploader(
        "上传原始出单数据 (CSV 或 Excel)", type=["csv", "xlsx", "xls"],
        help="必须包含列：" + "、".join(REQUIRED_COLS)
    )
with col_sample:
    use_sample = st.button("使用示例数据", help="用内置数据演示完整流程")
with col_tpl:
    tpl_csv = pd.DataFrame(columns=REQUIRED_COLS).to_csv(index=False).encode("utf-8-sig")
    st.download_button("下载模板", data=tpl_csv, file_name="原始数据模板.csv", mime="text/csv")

if uploaded_file is None:
    st.session_state.pop('last_seen_upload', None)
_upload_token = hashlib.sha256(uploaded_file.getvalue()).hexdigest() if uploaded_file is not None else None
if use_sample:
    _sample = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'engine_data', 'sheet2_raw.csv')
    if os.path.exists(_sample):
        st.session_state.df_raw = validate_history(read_csv_auto(_sample))
        st.session_state.data_source = '内置示例数据'
        st.session_state.last_seen_upload = _upload_token
        clear_stale_results()
        st.success(f'已加载示例数据，共 {len(st.session_state.df_raw):,} 行。')
    else:
        st.warning('示例数据文件不存在，请上传数据。')
elif uploaded_file is not None and _upload_token != st.session_state.get('last_seen_upload'):
    try:
        _bytes = uploaded_file.getvalue()
        if uploaded_file.name.lower().endswith('.csv'):
            try:
                _df = pd.read_csv(io.BytesIO(_bytes), encoding='utf-8-sig', dtype=str)
            except UnicodeDecodeError:
                _df = pd.read_csv(io.BytesIO(_bytes), encoding='gbk', dtype=str)
        else:
            _df = pd.read_excel(io.BytesIO(_bytes), dtype=str)
        _df.columns = [str(c).strip() for c in _df.columns]
        st.session_state.df_raw = validate_history(_df)
        st.session_state.data_source = uploaded_file.name
        st.session_state.last_seen_upload = _upload_token
        clear_stale_results()
        st.success(f'上传成功，共 {len(_df):,} 行。')
    except Exception as exc:
        st.error(f'读取失败：{exc}')
        st.stop()

if st.session_state.df_raw is not None:
    _d = st.session_state.df_raw
    with st.expander("数据体检 + 预览", expanded=False):
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("总行数", f"{len(_d):,}")
        c2.metric("SKU 数", f"{_d['源SKU'].nunique():,}")
        c3.metric("品类数", f"{_d['一级分类'].nunique()}")
        _ym = f"{int(_d['年'].min())}-{int(_d['月'].min()):02d} ~ {int(_d['年'].max())}-{int(_d['月'].max()):02d}"
        c4.metric("时间跨度", _ym)

        _dup = _d.duplicated(subset=["源SKU", "年", "月"], keep=False).sum()
        if _dup:
            st.warning(f"检测到 {_dup} 行「同SKU+同年+同月」重复记录，会影响计算结果，建议先去重")
        else:
            st.caption("✓ 无「同SKU+同年+同月」重复记录")

        _zero = int((_d[["美西", "美东", "美南GA", "美南TX"]].sum(axis=1) == 0).sum())
        if _zero:
            st.caption(f"注意：{_zero} 行四仓发货量全为 0，这些行不参与加权")

        _bad_months = _d.loc[~pd.to_numeric(_d["月"], errors="coerce").between(1, 12)]
        if len(_bad_months) > 0:
            st.warning(f"⚠️ 检测到 {len(_bad_months)} 行月份不在 1-12 范围内，请检查数据")
        else:
            st.caption("✓ 月份均在 1-12 范围内")

        _neg = _d.loc[(_d[["美西", "美东", "美南GA", "美南TX"]] < 0).any(axis=1)]
        if len(_neg) > 0:
            st.warning(f"⚠️ 检测到 {len(_neg)} 行发货量为负数，请检查数据")
        else:
            st.caption("✓ 发货量无负数")

        _empty_sku = _d.loc[_d["源SKU"].isna() | (_d["源SKU"].astype(str).str.strip() == "")]
        if len(_empty_sku) > 0:
            st.warning(f"⚠️ 检测到 {len(_empty_sku)} 行源SKU为空，请检查数据")
        else:
            st.caption("✓ 源SKU无空值")

        _bad_years = _d.loc[~pd.to_numeric(_d["年"], errors="coerce").between(2020, 2035)]
        if len(_bad_years) > 0:
            st.warning(f"⚠️ 检测到 {len(_bad_years)} 行年份不在 2020-2035 范围内，请检查数据")
        else:
            st.caption("✓ 年份均在合理范围内")

        c_a, c_b, c_c = st.columns([2, 2, 6])
        c_a.download_button(
            "下载原始数据 CSV",
            data=_d.to_csv(index=False).encode("utf-8-sig"),
            file_name="原始出单点数据.csv", mime="text/csv",
            use_container_width=True)
        _xl_bytes = io.BytesIO()
        with pd.ExcelWriter(_xl_bytes, engine="openpyxl") as _w:
            _d.to_excel(_w, index=False, sheet_name="出单点数据")
        c_b.download_button(
            "下载原始数据 Excel",
            data=_xl_bytes.getvalue(),
            file_name="原始出单点数据.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True)

        st.dataframe(_d, use_container_width=True, height=420)

with st.expander("混用SKU映射（可选）", expanded=False):
    st.caption("不上传也能算：未映射的 SKU 自动取「-」前部分合并")
    mix_file = st.file_uploader("上传映射表（源SKU / 相似SKU）",
                                type=["csv", "xlsx", "xls"], key="mix_upload")
    if mix_file is not None:
        _mix_token = hashlib.sha256(mix_file.getvalue()).hexdigest()
        if _mix_token != st.session_state.get('mix_file_token'):
            try:
                _mix_bytes = mix_file.getvalue()
                if mix_file.name.lower().endswith('.csv'):
                    try:
                        mix_df = pd.read_csv(io.BytesIO(_mix_bytes), encoding='utf-8-sig', dtype=str)
                    except UnicodeDecodeError:
                        mix_df = pd.read_csv(io.BytesIO(_mix_bytes), encoding='gbk', dtype=str)
                else:
                    mix_df = pd.read_excel(io.BytesIO(_mix_bytes), dtype=str)
                mix_df.columns = [str(c).strip() for c in mix_df.columns]
                if not {'源SKU','相似SKU'}.issubset(mix_df.columns):
                    raise ValueError('映射表列名需为 源SKU / 相似SKU。')
                mix_df = mix_df[['源SKU','相似SKU']].fillna('').apply(lambda col: col.str.strip())
                if mix_df.eq('').any().any():
                    raise ValueError('映射表的源SKU和相似SKU均不能为空。')
                if (mix_df.groupby('源SKU')['相似SKU'].nunique() > 1).any():
                    raise ValueError('同一源SKU不能同时映射到不同目标。')
                st.session_state.mix_mapping = dict(zip(mix_df['源SKU'], mix_df['相似SKU']))
                st.session_state.mix_file_token = _mix_token
                clear_stale_results()
            except Exception as exc:
                st.error(f'映射表读取失败：{exc}')
                st.stop()
        st.caption(f'当前使用上传映射，共 {len(st.session_state.mix_mapping)} 条。')
    elif st.session_state.get('mix_file_token'):
        st.session_state.pop('mix_mapping', None)
        st.session_state.pop('mix_file_token', None)
        clear_stale_results()


# ==========================================================
# 主区域 2：开始计算
# ==========================================================
st.subheader("2. 开始计算")

if st.session_state.df_raw is None:
    st.info("请先上传数据，或点击「使用示例数据」")
else:
    with st.container(border=True):
        st.markdown("#### ⚙️ 计算选项")

        if "一级分类" in st.session_state.df_raw.columns:
            with st.expander("🌿 季节适用品类", expanded=True):
                col_s1, col_s2 = st.columns([1, 2])
                with col_s1:
                    cat_shift_thresh = st.slider(
                        "品类层偏移阈值%", 5, 40, 15, 1,
                        format="%d%%",
                        help="品类层偏移量≥此值→默认勾选强季节；SKU数据不足时也用此阈值",
                        key="cat_shift_slider"
                    )
                with col_s2:
                    cat_shift_f = cat_shift_thresh / 100.0
                    _cats_all, _ = get_seasonal_defaults(st.session_state.df_raw)
                    _seasonal_history = st.session_state.df_raw.loc[st.session_state.df_raw["年"] * 12 + st.session_state.df_raw["月"] < target_start_seq]
                    _default_cats, _shifts = compute_seasonal_shifts_preview(
                        _seasonal_history, target_months_set, cat_shift_f
                    )
                    _shifts_sorted = sorted(_shifts.items(), key=lambda x: -x[1])
                    _shifts_display = " | ".join(
                        f"{c}: {s*100:.0f}%" for c, s in _shifts_sorted
                    )
                    st.caption(f"各品类偏移量：{_shifts_display}")
                    st.caption("偏移≥阈值→自动勾选，可手动增减")
                    seasonal_cats = st.multiselect(
                        "选择品类",
                        options=_cats_all,
                        default=_default_cats if _default_cats else [],
                        key=f"seasonal_cats_main_{target_start_seq}_{target_end_seq}_{cat_shift_thresh}_{st.session_state.get('last_seen_upload', 'sample')}",
                        label_visibility="collapsed",
                    )
        else:
            seasonal_cats = []
            cat_shift_f = 0.15
            cat_shift_thresh = 15

        with st.expander("🔍 SKU级分仓偏移检测", expanded=False):
            st.caption("偏移大→分仓随季节变化→强季节，偏移小→分仓稳定→弱季节。数据不足时回退到SPU→品类层")
            col_c1, col_c2 = st.columns(2)
            with col_c1:
                shift_high = st.slider(
                    "强季节偏移阈值（≥此值）%", 5, 50, 20, 1,
                    format="%d%%",
                    help="SKU/SPU层偏移量≥此值→强季节（需目标期和非目标期各≥50单）"
                )
            with col_c2:
                shift_low = st.slider(
                    "弱季节偏移阈值（≤此值）%", 1, 30, 10, 1,
                    format="%d%%",
                    help="SKU/SPU层偏移量≤此值→弱季节（需目标期和非目标期各≥50单）"
                )
            shift_high_f = shift_high / 100.0
            shift_low_f = shift_low / 100.0
            st.caption(f"偏移≥{shift_high}%→强 | ≤{shift_low}%→弱 | 中间→回退品类层（≥{cat_shift_thresh}%）")

        with st.expander("📦 减仓优化", expanded=False):
            col_r1, col_r2 = st.columns(2)
            with col_r1:
                reduction_monthly_threshold = st.number_input(
                    "月均单量上限", min_value=1, value=3, step=1,
                    help="月均低于此值的仓点会被减仓"
                )
            with col_r2:
                reduction_ratio_threshold = st.slider(
                    "占比上限%", 1, 20, 5, 1, format="%d%%",
                    help="占比低于此值的仓点会被减仓"
                )
            reduction_ratio_f = reduction_ratio_threshold / 100.0
            st.caption(f"月均<{reduction_monthly_threshold}单且占比<{reduction_ratio_threshold}%的仓点按比例均分到其他仓")
            reduction_on = st.checkbox("启用减仓优化", value=False)

    current_params = {
        'anchor': anchor, 'target_start': target_start_month, 'target_end': target_end_month,
        'target_start_seq': target_start_seq, 'target_end_seq': target_end_seq,
        'lambda': lambda_val, 'lambda_same_month': lambda_same, 'k': k_val,
        'a_min': a_min, 'a_max': a_max, 'alpha_trend': alpha_trend,
        'trend_cap': trend_cap, 'trend_min_orders': trend_min_orders,
        'new_product_threshold': new_product_threshold, 'new_product_min_orders': new_product_min_orders,
        'k_cat': float(k_cat), 'seasonal_categories': sorted(seasonal_cats),
        'shift_threshold_high': shift_high_f, 'shift_threshold_low': shift_low_f,
        'cat_shift_threshold': cat_shift_f,
        'self_same_month_window_strong': int(self_window_strong),
        'benchmark_same_month_window_strong': int(benchmark_window_strong),
        'benchmark_same_month_window_weak': int(benchmark_window_weak),
        'orders_per_equiv_strong': float(orders_per_equiv_strong),
        'orders_per_equiv_weak': float(orders_per_equiv_weak), 'n_months_cap': float(n_months_cap),
        'benchmark_recency': bool(benchmark_recency), 'benchmark_recency_lambda': float(recency_lambda),
        'reduction_on': reduction_on, 'reduction_monthly': reduction_monthly_threshold,
        'reduction_ratio': reduction_ratio_f,
        'data_signature': hashlib.sha256(pd.util.hash_pandas_object(st.session_state.df_raw, index=True).values.tobytes()).hexdigest(),
        'mapping_signature': st.session_state.get('mix_file_token', '内置映射'),
    }

    if st.button("🚀 开始计算", type="primary", use_container_width=True):
        try:
            engine = AllocationEngine()
            engine.df_raw = st.session_state.df_raw.copy()

            if "mix_mapping" in st.session_state:
                engine.mix_mapping = st.session_state.mix_mapping

            engine.params.update(current_params)
            engine.new_product_threshold = int(new_product_threshold)
            engine.k_cat = float(k_cat)
            engine.seasonal_categories = seasonal_cats
            engine.shift_threshold_high = float(shift_high_f)
            engine.shift_threshold_low = float(shift_low_f)
            engine.cat_shift_threshold = float(cat_shift_f)
            # 趋势窗口显式注入（与界面显示值一致），避免 params.json 硬编码窗口
            # 冻结——否则改目标期后界面窗口更新而引擎仍用旧窗口
            engine.trend_recent = (trend_recent_lo, trend_recent_hi)
            engine.trend_far = (trend_far_lo, trend_far_hi)

            with st.status("计算中...", expanded=True) as status:
                # 月份匹配口径：目标期是未来年月，历史数据只能按"月份"对齐（同月）。
                # 若按年月序列区间打标，未来目标期落在数据范围之外，
                # 会导致基准样本为空、四仓基准退化为 25%×4
                engine.df_raw["在目标期"] = engine.df_raw["月"].astype(int).isin(target_months_set).astype(int)

                st.write("步骤1/5：SKU映射...")
                engine.step1_sku_mapping()
                st.write("步骤2/5：时间衰减加权...")
                engine.step2_decay_weight()
                st.write("步骤3/5：自身占比计算（含季节品类分支）...")
                engine.step3_self_ratio()
                st.write("步骤4/5：基准占比计算...")
                engine.step4_benchmark()
                st.write("步骤5/5：最终占比合并 & 减仓自检...")
                df_results = engine.step5_final_ratio(demand_qty=1)

                if df_results.empty:
                    st.session_state.df_results = None
                    st.warning("目标期之前没有可用历史，未生成结果，请检查目标期或上传数据。")
                    status.update(label="计算完成（0个SKU）", state="complete")
                    st.stop()

                drop_cols = [c for c in df_results.columns if c.startswith("落货量")]
                df_results = df_results.drop(columns=drop_cols)


                if reduction_on:
                    df_results, reduction_summary = apply_warehouse_reduction(
                        engine, df_results,
                        float(reduction_monthly_threshold),
                        float(reduction_ratio_f)
                    )
                    st.session_state.reduction_summary = reduction_summary
                else:
                    df_results["是否减仓"] = ""
                    st.session_state.reduction_summary = None

                st.session_state.df_results = df_results
                st.session_state.engine = engine
                st.session_state.checks = engine.self_check(df_results)
                st.session_state.edited_ratios = None
                st.session_state.batch_edits = {}
                st.session_state.manual_edits = {}
                st.session_state.edit_error = ''
                st.session_state.calculation_revision += 1
                st.session_state.calc_params = current_params.copy()
                st.session_state.calculation_mode = '自动推荐' if follow_recommendations else '手动设置'
                st.session_state.calculation_recommendation = recommendation["note"]


                n_msg = f"完成！共 {len(df_results)} 个运算SKU"
                if reduction_on and reduction_summary["n_reduced_skus"] > 0:
                    n_msg += f"（减仓: {reduction_summary['n_reduced_skus']}个SKU, {reduction_summary['n_reduced_slots']}个仓位）"
                status.update(label=n_msg, state="complete")
        except Exception as e:
            st.error(f"计算失败: {e}")
            with st.expander("查看详细错误信息", expanded=False):
                st.exception(e)


# ==========================================================
# 主区域 3：结果展示
# ==========================================================
if st.session_state.df_results is not None:
    df_r = effective_results(st.session_state.df_results, st.session_state.manual_edits)
    ADJ = [f'调整后_{wh}' for wh in WAREHOUSES]
    FIN = [f'最终_{wh}' for wh in WAREHOUSES]
    saved_params = st.session_state.get('calc_params', {})
    changed_params = [key for key, value in current_params.items() if saved_params.get(key) != value]
    stale_results = bool(changed_params)
    if stale_results:
        st.warning('设置或目标期已改变，下方保留上次结果。请重新计算后再微调或导出。')
    st.session_state.agg_results = compute_aggregate_ratios(df_r)
    st.session_state.checks = st.session_state.engine.self_check(df_r)
    conflicts = df_r['归属说明'].str.contains('多SPU', na=False) if '归属说明' in df_r else pd.Series(False, index=df_r.index)
    if conflicts.any():
        st.caption(f'{int(conflicts.sum())} 个合并SKU存在不同SPU记录，已采用固定归属规则，详情见结果中的“归属说明”，请核对主数据。')
    st.subheader("3. 计算结果")

    checks = st.session_state.get("checks", [])
    if checks:
        bad = [c for c in checks if not c[1]]
        with st.expander("🔍 自动体检", expanded=bool(bad)):
            for name, ok, msg in checks:
                (st.success if ok else st.warning)(f"{'✓' if ok else '⚠'} **{name}** — {msg}")

    reduction_summary = st.session_state.get("reduction_summary")
    if reduction_on and reduction_summary and reduction_summary["n_reduced_skus"] > 0:
        with st.expander(f"📦 减仓优化（{reduction_summary['n_reduced_skus']}个SKU, {reduction_summary['n_reduced_slots']}个仓位）", expanded=False):
            st.caption("减仓后的占比已同步到当前汇总、图表与导出。")

    _weights = df_r["目标期单量"].values if "目标期单量" in df_r.columns else None
    _w_sum = float(_weights.sum()) if _weights is not None and _weights.sum() > 0 else 0

    col_k1 = st.columns(5)
    col_k1[0].metric("运算SKU 总数", f"{len(df_r):,}")
    for i, wh in enumerate(WAREHOUSES):
        if _w_sum > 0:
            adj_val = float(np.average(df_r[ADJ[i]].values, weights=_weights))
        else:
            adj_val = float(df_r[ADJ[i]].mean())
        base_val = (float(np.average(df_r[f"基准_{wh}"], weights=_weights)) if _w_sum > 0
                    else float(df_r[f"基准_{wh}"].mean())) if f"基准_{wh}" in df_r.columns else 0.25
        delta_val = adj_val - base_val
        col_k1[i + 1].metric(
            f"{wh} 平均占比", f"{adj_val:.1%}",
            delta=f"{delta_val:+.1%}", delta_color="inverse"
        )

    st.caption("📊 平均占比按各SKU目标期出单量加权计算（大单量SKU话语权更大）" if _w_sum > 0 else "📊 平均占比为简单平均（无单量数据时回退）")

    # --- SKU 级表格 ---
    st.markdown("**SKU 级分仓占比**")
    col_f1, col_f2 = st.columns([1, 3])
    with col_f1:
        sku_filter = st.selectbox("查看单个SKU", ["全部"] + sorted(df_r["SKU"].astype(str)))
    with col_f2:
        cat_filter = st.multiselect("按品类筛选", sorted(df_r["一级分类"].dropna().unique()))

    df_show = df_r.copy()
    if sku_filter != "全部":
        df_show = df_show[df_show["SKU"].astype(str) == sku_filter]
    if cat_filter:
        df_show = df_show[df_show["一级分类"].isin(cat_filter)]

    base_cols = ["SKU", "SPU", "一级分类", "室内外", "历史月数", "自身样本月数",
                 "自身样本单量", "有效样本n", "目标期单量", "新品判定单量", "是否新品",
                 "季节类型", "单量折算系数", "自身取样范围", "基准取样范围", "归属说明",
                 "收缩权重_a", "季节偏移量", "季节性来源", "基准层级", "基准观测数"]
    base_cols = [c for c in base_cols if c in df_show.columns]

    metric_tabs = st.tabs(["调整后占比", "最终占比", "自身占比", "基准占比", "趋势差", "计算路径"])
    metric_groups = [
        ("调整后", [f"调整后_{wh}" for wh in WAREHOUSES] + ["是否减仓"], False),
        ("最终", [f"最终_{wh}" for wh in WAREHOUSES], False),
        ("自身", [f"自身_{wh}" for wh in WAREHOUSES], False),
        ("基准", [f"基准_{wh}" for wh in WAREHOUSES], False),
        ("趋势差", [f"趋势差_{wh}" for wh in WAREHOUSES], True),
    ]

    for tab, (prefix, cols, is_trend) in zip(metric_tabs[:5], metric_groups):
        tab_cols = base_cols + [c for c in cols if c in df_show.columns]
        fmt = {}
        if "收缩权重_a" in tab_cols:
            fmt["收缩权重_a"] = "{:.3f}"
        if "有效样本n" in tab_cols:
            fmt["有效样本n"] = "{:.1f}"
        if "基准观测数" in tab_cols:
            fmt["基准观测数"] = "{:.0f}"
        if "季节偏移量" in tab_cols:
            fmt["季节偏移量"] = "{:.0%}"
        for c in tab_cols:
            if c.startswith("趋势差"):
                fmt[c] = "{:+.2%}"
            elif c.split("_")[0] in ("自身", "基准", "最终", "调整后"):
                fmt[c] = "{:.2%}"
        tab.dataframe(
            df_show[tab_cols].style.format(fmt),
            use_container_width=True, height=400
        )

    path_tab = metric_tabs[5]
    if len(df_show) > 0:
        _path_sku = path_tab.selectbox("选择SKU查看计算路径", sorted(df_show["SKU"].astype(str)),
                                       key="path_sku_sel")
        if _path_sku:
            _row = df_show[df_show["SKU"].astype(str) == _path_sku].iloc[0]
            _pc1, _pc2 = path_tab.columns(2)
            with _pc1:
                path_tab.markdown("**基本信息**")
                path_tab.markdown(f"""
                - SKU：{_row['SKU']}
                - SPU：{_row.get('SPU', '—')}
                - 一级分类：{_row.get('一级分类', '—')}
                - 室内外：{_row.get('室内外', '—')}
                - 历史月数：{_row.get('历史月数', '—')}
                - 自身样本月数：{_row.get('自身样本月数', '—')}
                - 自身样本单量：{_row.get('自身样本单量', '—')}
                - 有效样本n：{_row.get('有效样本n', '—')}
                - 目标期单量：{_row.get('目标期单量', '—')}
                - 新品判定单量：{_row.get('新品判定单量', '—')}
                - 季节类型：{_row.get('季节类型', '—')}
                - 单量折算系数：{_row.get('单量折算系数', '—')}
                - 自身取样：{_row.get('自身取样范围', '—')}
                - 基准取样：{_row.get('基准取样范围', '—')}
                - 是否新品：{_row.get('是否新品', '—')}
                - 季节偏移量：{_row.get('季节偏移量', 0):.0%}
                - 季节性来源：{_row.get('季节性来源', '—')}
                """)
            with _pc2:
                path_tab.markdown("**计算参数**")
                path_tab.markdown(f"""
                - 收缩权重 a = n_eff/(n_eff+k)：{_row.get('收缩权重_a', 0):.3f}
                - 基准层级：{_row.get('基准层级', '—')}
                - 基准观测数：{_row.get('基准观测数', '—'):.0f}
                - 基准父层：{_row.get('基准父层', '—')}
                - 趋势α：{_row.get('趋势alpha', 0):.2f}
                - 是否减仓：{_row.get('是否减仓', '否')}
                """)

            path_tab.markdown("**四仓占比明细**")
            _path_df = pd.DataFrame([
                {"仓库": wh,
                 "自身占比": _row.get(f"自身_{wh}", 0),
                 "基准占比": _row.get(f"基准_{wh}", 0),
                 "最终占比": _row.get(f"最终_{wh}", 0),
                 "趋势差": _row.get(f"趋势差_{wh}", 0),
                 "调整后占比": _row.get(f"调整后_{wh}", 0)}
                for wh in WAREHOUSES
            ])
            path_tab.dataframe(
                _path_df.style.format({
                    "自身占比": "{:.2%}", "基准占比": "{:.2%}",
                    "最终占比": "{:.2%}", "趋势差": "{:+.2%}",
                    "调整后占比": "{:.2%}"
                }),
                use_container_width=True, hide_index=True
            )

    # --- 聚合层级 ---
    agg_results = st.session_state.get("agg_results", {})
    if agg_results:
        st.markdown("**聚合层级分仓占比**（按单量加权平均）")
        tabs = st.tabs(["一级分类", "室内外", "SPU", "全公司"])
        for i, level in enumerate(["一级分类", "室内外", "SPU", "全公司"]):
            if level in agg_results:
                tabs[i].dataframe(
                    agg_results[level].style.format(
                        {f"占比_{wh}": "{:.2%}" for wh in WAREHOUSES}
                    ), use_container_width=True
                )
                if level in ("一级分类", "室内外") and len(agg_results[level]) > 0:
                    _agg_df = agg_results[level]
                    _label_col = _agg_df.columns[0] if _agg_df.columns[0] != "index" else _agg_df.columns[1]
                    fig_agg = go.Figure()
                    for wh in WAREHOUSES:
                        fig_agg.add_trace(go.Bar(
                            x=_agg_df[_label_col].astype(str),
                            y=_agg_df[f"占比_{wh}"],
                            name=wh, marker_color=WH_COLORS[wh]
                        ))
                    fig_agg.update_layout(
                        barmode="stack", title=f"{level}聚合分仓占比",
                        xaxis_title=level, yaxis_title="占比",
                        yaxis=dict(tickformat=".0%", range=[0, 1]),
                        font=FONT, height=350
                    )
                    tabs[i].plotly_chart(fig_agg, use_container_width=True)


    # ======================================================
    # 主区域 4：占比微调（锁定合计 100%）
    # ======================================================
    with st.expander('4. 占比微调（保存后同步到所有图表和导出）', expanded=False):
        if st.session_state.get('edit_error'):
            st.error(st.session_state.edit_error)
        if stale_results:
            st.info('请先重新计算，再保存微调。')
        tune_mode = st.radio('微调模式', ['单个SKU微调','批量微调'], horizontal=True, key='tune_mode')
        if tune_mode == '单个SKU微调':
            adj_sku = st.selectbox('选择要微调的SKU', sorted(df_r['SKU'].astype(str)), key='tune_sku')
            row = df_r.loc[df_r['SKU'].astype(str) == adj_sku].iloc[0]
            base = {wh: float(row['调整后_'+wh]) for wh in WAREHOUSES}
            st.caption('输入百分比，点击保存后生效；未保存的输入不影响结果和导出。自动补足会保留改动最大的仓，其余仓按原比例补齐。')
            with st.form('single_adjust_form'):
                columns = st.columns(4)
                for col, wh in zip(columns, WAREHOUSES):
                    col.number_input(wh+' (%)', min_value=0., max_value=100., value=float(base[wh]*100), step=.1, format='%.2f', key=f'tune_{st.session_state.calculation_revision}_{adj_sku}_{wh}')
                f1, f2, f3 = st.columns(3)
                f1.form_submit_button('保存该SKU调整', on_click=save_single_edit, args=(adj_sku,'save'), disabled=stale_results)
                f2.form_submit_button('自动补足并保存', on_click=save_single_edit, args=(adj_sku,'auto'), disabled=stale_results)
                f3.form_submit_button('恢复该SKU计算值', on_click=save_single_edit, args=(adj_sku,'reset'), disabled=stale_results)
            qty = st.number_input('该SKU发运批量（件）', min_value=1, value=1000, step=100, key=f'qty_{adj_sku}')
            alloc = AllocationEngine._allocate_integer(base, int(qty))
            exp_df = pd.DataFrame([{'SKU':adj_sku,'仓库':wh,'占比':base[wh],'落货量':alloc[wh]} for wh in WAREHOUSES])
            st.dataframe(exp_df, hide_index=True, use_container_width=True)
            st.download_button('下载该SKU调整结果 CSV', data=exp_df.to_csv(index=False).encode('utf-8-sig'), file_name=f'分仓占比_{adj_sku}.csv', mime='text/csv', disabled=stale_results)
        else:
            batch_level = st.selectbox('选择批量维度', ['一级分类','SPU','室内外'], key='batch_level')
            batch_options = sorted(df_r[batch_level].fillna('').astype(str).unique())
            batch_target = st.selectbox('选择'+batch_level, batch_options, key='batch_target')
            batch_mode = st.radio('调整方式', ['整体偏移','直接设定占比'], horizontal=True, key='batch_mode')
            with st.form('batch_adjust_form'):
                cols = st.columns(4)
                for col, wh in zip(cols, WAREHOUSES):
                    if batch_mode == '整体偏移':
                        col.number_input(wh+'增减（百分点）', min_value=-100.,max_value=100.,value=0.,step=1.,key='bdelta_'+wh)
                    else:
                        col.number_input(wh+'占比 (%)',min_value=0.,max_value=100.,value=25.,step=1.,key='bval_'+wh)
                st.caption('整体偏移四仓合计须为0；直接设定四仓合计须为100%。无效合计不会保存。扣减后低于0的仓按0处理，其余按比例补足100%。')
                st.form_submit_button('保存批量调整',on_click=save_batch_edit,args=(batch_level,batch_target,batch_mode),disabled=stale_results)
        st.button('清除全部手动调整',on_click=clear_manual_edits,disabled=stale_results or not st.session_state.manual_edits)
        st.caption(f'当前已保存 {len(st.session_state.manual_edits)} 个SKU的手动调整；总表、汇总、图表和下载均使用这些生效占比。')

    # ======================================================
    # 可视化
    # ======================================================
    st.subheader("5. 可视化")

    vis_tab1, vis_tab2 = st.tabs(["单SKU占比", "全SKU堆叠图"])

    with vis_tab1:
        chart_sku = st.selectbox("选择SKU", sorted(df_r["SKU"].astype(str)),
                                 key="chart_sku")
        if chart_sku:
            row = df_r[df_r["SKU"].astype(str) == chart_sku].iloc[0]
            _chart_base = {wh: row[f"调整后_{wh}"] for wh in WAREHOUSES}
            pie_data = pd.DataFrame({
                "仓库": WAREHOUSES,
                "占比": [_chart_base[wh] for wh in WAREHOUSES],
            })
            fig = px.pie(pie_data, values="占比", names="仓库",
                         title=f"{chart_sku} 分仓占比", color="仓库",
                         color_discrete_map=WH_COLORS)
            fig.update_layout(font=FONT)
            fig.update_traces(textposition="inside", textinfo="label+percent")
            st.plotly_chart(fig, use_container_width=True)

    with vis_tab2:
        search_sku = st.text_input("搜索SKU（留空显示全部）", key="stack_search")
        df_stack = df_r.copy()
        if search_sku.strip():
            df_stack = df_stack[df_stack["SKU"].astype(str).str.contains(search_sku.strip(), case=False, na=False, regex=False)]

        _page_size = 30
        _total_pages = max(1, (len(df_stack) + _page_size - 1) // _page_size)
        _cur_page = st.session_state.get("stack_page", 1)
        _new_page = st.selectbox("页码", list(range(1, _total_pages + 1)),
                                 index=min(max(0, _cur_page - 1), _total_pages - 1), key="stack_page_sel")
        st.session_state.stack_page = _new_page
        st.caption(f"第 {_new_page} / {_total_pages} 页（共 {len(df_stack)} 个SKU）")

        _start = (_new_page - 1) * _page_size
        _end = _start + _page_size
        df_page = df_stack.iloc[_start:_end]

        if len(df_page) > 0:
            fig_stack = go.Figure()
            for wh in WAREHOUSES:
                fig_stack.add_trace(go.Bar(
                    x=df_page["SKU"].astype(str), y=df_page[ADJ[WAREHOUSES.index(wh)]],
                    name=wh, marker_color=WH_COLORS[wh]
                ))
            fig_stack.update_layout(barmode="stack", title=f"各SKU分仓占比（第{_new_page}页，本页{len(df_page)}个）",
                                    xaxis_title="SKU", yaxis_title="占比",
                                    yaxis=dict(tickformat=".0%", range=[0, 1]),
                                    font=FONT, height=450)
            st.plotly_chart(fig_stack, use_container_width=True)
        else:
            st.info("未找到匹配的SKU。")

    # ======================================================
    # 导出
    # ======================================================
    st.subheader("6. 导出结果")
    export_settings = dict(st.session_state.get("calc_params", {}))
    export_settings["数据来源"] = st.session_state.get("data_source", "上传数据")
    export_settings["分组取样设置方式"] = st.session_state.get("calculation_mode", "")
    export_settings["手动调整SKU数"] = len(st.session_state.manual_edits)
    export_settings["基准证据单位"] = "运算SKU×年月去重"
    export_settings["推荐依据"] = st.session_state.get("calculation_recommendation", "")
    used = st.session_state.engine.df_raw
    if len(used):
        cutoff_seq = int(used["月份序号_py"].max())
        export_settings["实际历史截止"] = f"{(cutoff_seq-1)//12}年{(cutoff_seq-1)%12+1}月"
    config_df = pd.DataFrame([{"设置": key, "取值": json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)} for key,value in export_settings.items()])
    c_e1, c_e2, c_e3, c_e4 = st.columns(4)
    with c_e1:
        out = io.BytesIO()
        with pd.ExcelWriter(out, engine="openpyxl") as w:
            df_r.to_excel(w, index=False, sheet_name="SKU级占比")
            config_df.to_excel(w, index=False, sheet_name="计算设置")
            for lv in ["一级分类", "室内外", "SPU", "全公司"]:
                if lv in agg_results:
                    agg_results[lv].to_excel(w, index=False, sheet_name=lv)
        st.download_button("下载 Excel（含聚合）", data=out.getvalue(),
                           file_name="分仓占比结果.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           use_container_width=True, disabled=stale_results)
    with c_e2:
        st.download_button("下载 CSV（SKU级）",
                           data=df_r.to_csv(index=False).encode("utf-8-sig"),
                           file_name="分仓占比结果_SKU级.csv", mime="text/csv",
                           use_container_width=True, disabled=stale_results)
    with c_e3:
        _all_agg_dfs = []
        for lv in ["一级分类", "室内外", "SPU", "全公司"]:
            if lv in agg_results:
                _t = agg_results[lv].copy()
                if "层级" not in _t.columns:
                    _t.insert(0, "层级", lv)
                _all_agg_dfs.append(_t)
        if _all_agg_dfs:
            _all_agg = pd.concat(_all_agg_dfs, ignore_index=True)
            st.download_button("下载 CSV（全层级聚合）",
                               data=_all_agg.to_csv(index=False).encode("utf-8-sig"),
                               file_name="分仓占比结果_全层级聚合.csv", mime="text/csv",
                               use_container_width=True, disabled=stale_results)
    with c_e4:
        if "一级分类" in agg_results:
            st.download_button("下载 CSV（一级分类）",
                               data=agg_results["一级分类"].to_csv(index=False).encode("utf-8-sig"),
                               file_name="分仓占比结果_一级分类.csv", mime="text/csv",
                               use_container_width=True, disabled=stale_results)

    st.download_button("下载本次计算设置", data=config_df.to_csv(index=False).encode("utf-8-sig"), file_name="分仓计算设置.csv", mime="text/csv", disabled=stale_results)
