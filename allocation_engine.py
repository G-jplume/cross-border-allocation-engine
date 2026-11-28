"""
分仓占比计算引擎 - 分仓占比计算核心
纯Python实现计算链路，与v6 Excel结果对比验证。

计算链路（5步）:
1. 运算SKU映射       (VLOOKUP + TEXTBEFORE fallback)
2. 时间衰减加权       (w = λ^|anchor - month_seq|, 含月份相似度)
3. 自身占比 (含季节品类分支 + SKU级分仓偏移分层检测, SUMIFS by 运算SKU / SUMIFS total)
4. 基准占比           (SPU → 一级分类 → 室内外 → 全公司 回退 + 品类层贝叶斯收缩)
5. 最终占比           (a×自身 + (1-a)×基准) + 趋势调整(α, 上限cap) + 归一化 + 落货量

参数生效层级说明:
┌────────────────────┬──────────────┬──────────────────────────────┐
│ 参数               │ 作用层级     │ 说明                          │
├────────────────────┼──────────────┼──────────────────────────────┤
│ lambda 衰减速度    │ 原始数据加权 │ 全局，所有品类                │
│ seasonal_* 季节因子│ 原始数据加权 │ 仅适用品类，与衰减相乘        │
│ shift 偏移量阈值   │ 自身占比     │ SKU级自动检测强/弱季节        │
│ alpha_trend 趋势α  │ 最终占比     │ 归一化前叠加趋势差            │
│ trend_cap 调整上限 │ 最终占比     │ 单仓趋势调整幅度上限          │
│ k 收缩强度         │ SKU 层混合   │ 自身 vs 基准                  │
│ k_cat 观测数       │ 基准层混合   │ 子层 vs 父层                  │
└────────────────────┴──────────────┴──────────────────────────────┘
"""
import pandas as pd
import numpy as np
import json
import os
from allocation_settings import validate_history, target_months, window_label

ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ENGINE_DIR, "engine_data")

WAREHOUSES = ["美西", "美东", "美南GA", "美南TX"]


class AllocationEngine:
    """分仓占比计算引擎"""

    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = data_dir
        self.params = self._load_params()
        self.new_product_threshold = 2
        self.mix_mapping = self._load_mix_mapping()
        self.df_raw = None
        self.sku_weighted = None
        self.sku_benchmarks = None
        # 品类层最小等效观测数（贝叶斯收缩虚拟样本量）
        self.k_cat = float(self.params.get("k_cat", 12.0))
        # 季节适用品类（None 表示使用 params 里的默认值）
        self.seasonal_categories = None
        # 分仓偏移量阈值（替代集中度）
        self.shift_threshold_high = float(self.params.get("shift_threshold_high", 0.20))
        self.shift_threshold_low = float(self.params.get("shift_threshold_low", 0.10))
        self.cat_shift_threshold = float(self.params.get("cat_shift_threshold", 0.15))
        self.shift_min_orders = int(self.params.get("shift_min_orders", 50))
        # 趋势窗口（None 表示按 anchor 自动推导）
        self.trend_recent = None
        self.trend_far = None

    # 默认参数（文件不存在时使用）
    # 注意：anchor 语义 = 目标期中点（与 app.py 的 (start+end)//2 一致），
    # 趋势窗口自动推导、时间衰减都以此为基准。
    DEFAULT_PARAMS = {
        "anchor": 24326, "lambda": 0.95, "k": 8.0,
        "a_min": 0.0, "a_max": 0.85,
        "target_start": 1, "target_end": 3,
        "alpha_trend": 0.0, "trend_cap": 0.05,
        "trend_min_orders": 50,
        "recent_start": None, "recent_end": None,
        "far_start": None, "far_end": None,
        "seasonal_categories": [],
        "lambda_same_month": 0.95,
        "new_product_min_orders": 20,
        "k_cat": 12.0,
        "shift_threshold_high": 0.20,
        "shift_threshold_low": 0.10,
        "cat_shift_threshold": 0.15,
        "shift_min_orders": 50,
        # 同月样本窗口：0=仅目标月(严格同月)，1=含相邻月(相似度0.6)，2=含隔2月(0.3)
        "same_month_window": 1,
        "self_same_month_window_strong": None,
        "benchmark_same_month_window_strong": None,
        "benchmark_same_month_window_weak": None,
        "orders_per_equiv_strong": None,
        "orders_per_equiv_weak": None,
        "target_start_seq": None, "target_end_seq": None,
        # 有效样本量折算：n_eff = min(月数×n_months_cap, 单量/orders_per_equiv)
        "n_months_cap": 3.0,
        "orders_per_equiv": 200.0,
        # 基准层近三年加权：按年差 λ^年差 衰减，让最近年份主导
        "benchmark_recency": False,
        "benchmark_recency_lambda": 0.80,
    }

    def _load_params(self):
        path = os.path.join(self.data_dir, "params.json")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                p = json.load(f)
            merged = dict(self.DEFAULT_PARAMS)
            merged.update(p)
            return merged
        return dict(self.DEFAULT_PARAMS)

    def _load_mix_mapping(self):
        path = os.path.join(self.data_dir, "mix_sku_mapping.json")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                mapping_list = json.load(f)
            return {item["源SKU"]: item["相似SKU"] for item in mapping_list}
        return {}

    def load_data(self):
        self.df_raw = pd.read_csv(
            os.path.join(self.data_dir, "sheet2_raw.csv"),
            encoding="utf-8-sig",
            dtype={"源SKU": str, "SPU": str, "室内外": str, "一级分类": str, "运算SKU": str}
        )
        print(f"Loaded {len(self.df_raw)} rows from Sheet2")
        return self.df_raw

    # =========================================================
    # 辅助：目标期 / 季节窗口 / 趋势窗口
    # =========================================================
    def _get_seasonal_categories(self):
        """返回季节适用的品类列表。优先用外部注入，其次用 params 配置。"""
        if self.seasonal_categories is not None:
            return list(self.seasonal_categories)
        raw = self.params.get("seasonal_categories", "")
        if isinstance(raw, (list, tuple)):
            return [str(c) for c in raw]
        return [c.strip() for c in str(raw).split(",") if c.strip()]

    def _get_anchor_month(self):
        anchor = int(self.params["anchor"])
        return (anchor - 1) % 12 + 1

    def _get_target_months(self):
        """目标期包含的月份列表（1-12），支持跨年。

        优先从 params 的 target_start/target_end 计算，
        兜底：从"在目标期"列提取，再兜底：返回锚点月份。
        """
        start_seq, end_seq = self.params.get("target_start_seq"), self.params.get("target_end_seq")
        if start_seq is not None and end_seq is not None:
            return target_months(start_seq, end_seq)
        ts = self.params.get("target_start")
        te = self.params.get("target_end")
        if ts and te:
            ts, te = int(ts), int(te)
            if ts <= te:
                return list(range(ts, te + 1))
            else:
                # 跨年：如 11→2 = [11,12,1,2]
                return list(range(ts, 13)) + list(range(1, te + 1))
        if self.df_raw is not None and "在目标期" in self.df_raw.columns:
            tm = sorted(self.df_raw.loc[self.df_raw["在目标期"] == 1, "月"].dropna().unique())
            if len(tm) > 0:
                return [int(m) for m in tm]
        return [self._get_anchor_month()]

    def _resolve_trend_windows(self):
        """推导趋势的近期/远期月份序号区间。

        优先级：外部显式注入（app.py 按目标期平移注入）> params 配置 > 自动推导。
        自动推导：anchor 为目标期中点（与 app.py 口径一致），先还原目标期区间：
          目标期 = [anchor - (w-1)//2, anchor - (w-1)//2 + w - 1]，w=目标期月数
          近期 = 目标期向前平移 1 年
          远期 = 目标期向前平移 2 年
        返回 (recent_lo, recent_hi, far_lo, far_hi) 或 None。
        """
        if self.trend_recent is not None and self.trend_far is not None:
            return (*self.trend_recent, *self.trend_far)

        rs, re_ = self.params.get("recent_start"), self.params.get("recent_end")
        fs, fe = self.params.get("far_start"), self.params.get("far_end")
        if rs and re_ and fs and fe:
            return int(rs), int(re_), int(fs), int(fe)

        # 自动推导：anchor 中点语义（与 app.py 一致），不能用"在目标期"列的
        # 序号 min/max——月份匹配口径下该列横跨多年同月，min/max 会得到错误区间
        months = self._get_target_months()
        if not months:
            return None
        anchor = int(self.params["anchor"])
        width = len(months)
        half = (width - 1) // 2
        target_lo = anchor - half
        target_hi = target_lo + width - 1

        recent_lo, recent_hi = target_lo - 12, target_hi - 12
        far_lo, far_hi = target_lo - 24, target_hi - 24
        return recent_lo, recent_hi, far_lo, far_hi

    # =========================================================
    # 辅助：月份相似度 / 样本窗口 / 有效样本量
    # =========================================================
    @staticmethod
    def _month_similarity(m, target_months):
        """月份相似度：同月=1.0，相邻月=0.6，隔2月=0.3，其余=0.1（环形距离）。"""
        m = int(m)
        best = 0.1
        for tm in target_months:
            d = abs(m - tm)
            d = min(d, 12 - d)
            if d == 0:
                return 1.0
            elif d == 1:
                best = max(best, 0.6)
            elif d == 2:
                best = max(best, 0.3)
        return best

    def _sample_similarity(self, df):
        """返回每行相对目标期的月份相似度（已计算过则直接复用）。"""
        if "样本相似度_py" in df.columns:
            return df["样本相似度_py"]
        target_months = self._get_target_months()
        return df["月"].apply(lambda m: self._month_similarity(m, target_months))

    def _same_window_weight(self, df, window=None):
        """目标期样本窗口权重（窗口外=0），窗口宽度由 same_month_window 控制。

        0=仅目标月(相似度1.0)；1=含相邻月(≥0.6)；2=含隔2月(≥0.3)。
        返回的权重即月份相似度本身，与 Step2 衰减口径一致，不重复打折。
        """
        sim = self._sample_similarity(df)
        window = int(self.params.get("same_month_window", 1) if window is None else window)
        if window not in (0, 1, 2):
            raise ValueError("相邻月窗口只能为0、1或2。")
        threshold = {0: 0.99, 1: 0.55, 2: 0.25}.get(window, 0.0)
        return sim.where(sim >= threshold, 0.0)

    def _sampling_window(self, layer, is_seasonal):
        key = ("self_same_month_window_strong" if layer == "self" else
               "benchmark_same_month_window_strong" if is_seasonal else "benchmark_same_month_window_weak")
        value = self.params.get(key)
        return int(self.params.get("same_month_window", 1) if value is None else value)

    def _orders_equiv(self, is_seasonal):
        key = "orders_per_equiv_strong" if is_seasonal else "orders_per_equiv_weak"
        value = self.params.get(key)
        value = float(self.params.get("orders_per_equiv", 200) if value is None else value)
        if not np.isfinite(value) or value <= 0:
            raise ValueError("单量折算系数必须大于0。")
        return value

    def _effective_n(self, months, orders, is_seasonal=None):
        """有效独立观测数 = min(结构上限, 单量上限)。

        月数只是结构样本量：同一个月内多个变体/多笔订单高度相关，
        不能当作独立观测；单量才代表信息量。两者取小：
          结构上限 = 月数 × n_months_cap（默认3，一个月最多折算3个等效观测）
          单量上限 = 订单量 / orders_per_equiv（默认200，强弱季节分别设置）
        """
        cap = float(self.params.get("n_months_cap", 3.0) or 0.0)
        if not np.isfinite(cap) or cap <= 0:
            raise ValueError("每月折算上限必须大于0。")
        per = self._orders_equiv(bool(is_seasonal))
        struct_n = max(0.0, float(months)) * cap
        volume_n = max(0.0, float(orders)) / per if per > 0 else float("inf")
        return min(struct_n, volume_n)


    # =========================================================
    # Step 1: 运算SKU映射
    # =========================================================
    def step1_sku_mapping(self):
        df = validate_history(self.df_raw)
        start_seq = self.params.get("target_start_seq")
        if start_seq is not None:
            self._get_target_months()
            df = df.loc[df["年"] * 12 + df["月"] < int(start_seq)].copy()
        if not 0 <= self.shift_threshold_low < self.shift_threshold_high <= 2:
            raise ValueError("强季节偏移阈值必须大于弱季节阈值。")

        def map_sku(src_sku):
            src = str(src_sku).strip()
            if src in self.mix_mapping:
                value = str(self.mix_mapping[src]).strip()
                if not value or value.lower() == "nan":
                    raise ValueError(f"SKU {src} 的映射目标不能为空。")
                return value
            if "-" in src:
                return src.split("-")[0]
            return src

        df["运算SKU_py"] = df["源SKU"].apply(map_sku)
        df = self._normalize_sku_metadata(df)

        if "运算SKU" in df.columns:
            mismatches = df[df["运算SKU_py"] != df["运算SKU"]]
            print(f"  Step1: {len(df)} rows, mismatches vs Excel: {len(mismatches)}")
        self.df_raw = df
        return df

    @staticmethod
    def _normalize_sku_metadata(df):
        """Choose stable metadata for merged SKUs and retain visible provenance."""
        df = df.copy()
        df['原始SPU'] = df['SPU']
        known_spus = sorted(set(df['SPU']) - {''}, key=lambda s: (-len(s), s))
        info = {}
        for sku, group in df.groupby('运算SKU_py', sort=True):
            candidates = sorted(set(group['SPU']) - {''})
            note = '源数据一致'
            if len(candidates) > 1:
                matches = [spu for spu in known_spus if str(sku).startswith(spu)]
                if matches:
                    chosen = matches[0]
                    note = '多SPU，按运算SKU编号匹配；请核对主数据'
                else:
                    totals = group.assign(_n=group[WAREHOUSES].sum(axis=1)).groupby('SPU')['_n'].sum()
                    chosen = sorted(candidates, key=lambda s: (-totals.get(s, 0), s))[0]
                    note = '多SPU，按历史单量最多归属；请核对主数据'
            else:
                chosen = candidates[0] if candidates else ''
            source = group.loc[group['SPU'] == chosen]
            if source.empty:
                source = group
            values = {'SPU': chosen, '归属说明': note}
            for col in ['一级分类', '室内外']:
                totals = source.assign(_n=source[WAREHOUSES].sum(axis=1)).groupby(col)['_n'].sum()
                options = sorted(set(source[col]) - {''})
                values[col] = sorted(options, key=lambda s: (-totals.get(s, 0), s))[0] if options else ''
            info[sku] = values
        for col in ['SPU', '一级分类', '室内外', '归属说明']:
            df[col] = df['运算SKU_py'].map(lambda sku: info[sku][col])
        return df

    # =========================================================
    # Step 2: 时间衰减加权
    # 优化：建议1 - 按品类分组，强季节品类限制目标期，弱季节品类放开全部月份
    # 优化：建议2 - 同月跨年用 λ_same_month (0.95)，非同月用 λ (0.85)
    # =========================================================
    def step2_decay_weight(self):
        df = self.df_raw.copy()
        anchor = self.params["anchor"]
        lambda_val = self.params["lambda"]
        lambda_same = float(self.params.get("lambda_same_month", 0.95))
        if not all(np.isfinite(x) and 0 < x <= 1 for x in (lambda_val, lambda_same)):
            raise ValueError("时间衰减系数须大于0且不超过1。")
        cats = self._get_seasonal_categories()

        df["月份序号_py"] = df["年"] * 12 + df["月"]
        dist = anchor - df["月份序号_py"]

        # 判断是否为同月（月份编号在目标期月份列表中）
        target_months = self._get_target_months()
        target_months_set = set(target_months)
        is_same_month = df["月"].astype(int).isin(target_months_set)

        # 月份相似度权重：同月=1.0，相邻月=0.6，隔2月=0.3，隔3月以上=0.1
        month_sim = df["月"].apply(lambda m: self._month_similarity(m, target_months))
        df["样本相似度_py"] = month_sim

        # 判断是否为强季节品类
        is_seasonal_cat = df["一级分类"].isin(cats) if "一级分类" in df.columns else pd.Series(False, index=df.index)

        # 时间衰减 × 月份相似度（所有品类统一公式，品类分支在 step3 实现）
        # 同月 → λ_same^年差 × 1.0（年语义：去年同月=λ_same，前年同月=λ_same²）
        # 非同月 → λ^月差 × month_sim（月语义：每早一个月乘一次 λ）
        years_ago = ((int(anchor) - 1) // 12 - df["年"].astype(int)).clip(lower=0)
        time_decay = np.where(
            is_same_month,
            lambda_same ** years_ago,
            lambda_val ** dist.clip(lower=0)
        )
        decay_weight = time_decay * month_sim
        df["衰减权重_py"] = decay_weight

        if "在目标期" in df.columns:
            df["在目标期_py"] = df["在目标期"]

        n_seasonal_same = int((is_seasonal_cat & is_same_month & (decay_weight > 0)).sum())
        n_seasonal_fallback = int((is_seasonal_cat & ~is_same_month & (decay_weight > 0)).sum())
        n_weak_open = int((~is_seasonal_cat & ~is_same_month & (decay_weight > 0)).sum())
        print(f"  Step2: strong-season same-month={n_seasonal_same} (λ_same={lambda_same}), "
              f"strong-season fallback={n_seasonal_fallback} (λ={lambda_val}), "
              f"weak-season rows={n_weak_open} (λ={lambda_val})")

        self.df_raw = df
        return df

    def _compute_ratios(self, group_rows):
        wh_sums = {wh: group_rows[wh].sum() for wh in WAREHOUSES}
        total = sum(wh_sums.values())
        if total == 0:
            return None, 0
        return {wh: wh_sums[wh] / total for wh in WAREHOUSES}, int(total)

    def _calc_shift(self, ratios_a, ratios_b):
        if ratios_a is None or ratios_b is None:
            return 0.0
        return sum(abs(ratios_a.get(wh, 0) - ratios_b.get(wh, 0)) for wh in WAREHOUSES)

    def compute_seasonal_shifts(self):
        """计算品类/SPU/SKU三层的分仓偏移量，用于季节性判定。

        偏移量 = 目标期四仓占比 vs 非目标期四仓占比的差异（绝对值之和）。
        品类层偏移量≥阈值→默认强季节，SKU层通过分层回退判定。
        """
        df = self.df_raw
        target_months = set(self._get_target_months())
        df = df.copy()
        df["_is_target"] = df["月"].astype(int).isin(target_months)
        in_target = df[df["_is_target"]]
        out_target = df[~df["_is_target"]]

        cat_in = {}
        cat_out = {}
        for label, group in in_target.groupby("一级分类"):
            r, n = self._compute_ratios(group)
            cat_in[label] = (r, n)
        for label, group in out_target.groupby("一级分类"):
            r, n = self._compute_ratios(group)
            cat_out[label] = (r, n)

        self._cat_shifts = {}
        for label in set(list(cat_in.keys()) + list(cat_out.keys())):
            r_in, n_in = cat_in.get(label, (None, 0))
            r_out, n_out = cat_out.get(label, (None, 0))
            shift = self._calc_shift(r_in, r_out)
            self._cat_shifts[label] = {"shift": shift, "n_in": n_in, "n_out": n_out,
                                       "r_in": r_in, "r_out": r_out}

        spu_in = {}
        spu_out = {}
        for label, group in in_target.groupby("SPU"):
            r, n = self._compute_ratios(group)
            spu_in[label] = (r, n)
        for label, group in out_target.groupby("SPU"):
            r, n = self._compute_ratios(group)
            spu_out[label] = (r, n)

        self._spu_shifts = {}
        for label in set(list(spu_in.keys()) + list(spu_out.keys())):
            r_in, n_in = spu_in.get(label, (None, 0))
            r_out, n_out = spu_out.get(label, (None, 0))
            shift = self._calc_shift(r_in, r_out)
            self._spu_shifts[label] = {"shift": shift, "n_in": n_in, "n_out": n_out}

        self._sku_shifts = {}
        for sku, group in df.groupby("运算SKU_py"):
            sku_in = group[group["_is_target"]]
            sku_out = group[~group["_is_target"]]
            r_in, n_in = self._compute_ratios(sku_in)
            r_out, n_out = self._compute_ratios(sku_out)
            shift = self._calc_shift(r_in, r_out)
            self._sku_shifts[sku] = {"shift": shift, "n_in": n_in, "n_out": n_out}

        auto_cats = [c for c, d in self._cat_shifts.items()
                     if d["shift"] >= self.cat_shift_threshold]
        return auto_cats

    def get_default_seasonal_cats(self):
        """基于分仓偏移量自动推荐强季节品类。"""
        if not hasattr(self, "_cat_shifts") or not self._cat_shifts:
            return self._get_seasonal_categories()
        return [c for c, d in sorted(self._cat_shifts.items(), key=lambda x: -x[1]["shift"])
                if d["shift"] >= self.cat_shift_threshold]

    def _determine_sku_seasonality(self, sku, all_rows, cats):
        """SKU级分层检测：SKU→SPU→品类→弱季节。"""
        high = self.shift_threshold_high
        low = self.shift_threshold_low
        min_orders = self.shift_min_orders

        sku_data = self._sku_shifts.get(sku, {})
        sku_shift = sku_data.get("shift", 0)
        n_in = sku_data.get("n_in", 0)
        n_out = sku_data.get("n_out", 0)

        if n_in >= min_orders and n_out >= min_orders:
            if sku_shift >= high:
                return True, f"SKU偏移{sku_shift:.0%}≥{high:.0%}", sku_shift
            elif sku_shift <= low:
                return False, f"SKU偏移{sku_shift:.0%}≤{low:.0%}", sku_shift

        spu_val = str(all_rows.iloc[0]["SPU"]).strip() if "SPU" in all_rows.columns and len(all_rows) > 0 else None
        if spu_val:
            spu_data = self._spu_shifts.get(spu_val, {})
            spu_shift = spu_data.get("shift", 0)
            s_n_in = spu_data.get("n_in", 0)
            s_n_out = spu_data.get("n_out", 0)
            if s_n_in >= min_orders and s_n_out >= min_orders:
                if spu_shift >= high:
                    return True, f"SPU偏移{spu_shift:.0%}≥{high:.0%}", spu_shift
                elif spu_shift <= low:
                    return False, f"SPU偏移{spu_shift:.0%}≤{low:.0%}", spu_shift

        cat_val = str(all_rows.iloc[0]["一级分类"]).strip() if "一级分类" in all_rows.columns and len(all_rows) > 0 else None
        if cat_val:
            cat_data = self._cat_shifts.get(cat_val, {})
            cat_shift = cat_data.get("shift", 0)
            c_n_in = cat_data.get("n_in", 0)
            c_n_out = cat_data.get("n_out", 0)
            if cat_shift >= self.cat_shift_threshold:
                return True, f"品类偏移{cat_shift:.0%}≥{self.cat_shift_threshold:.0%}", cat_shift
            elif cat_shift <= low:
                return False, f"品类偏移{cat_shift:.0%}≤{low:.0%}", cat_shift

        cat_is_seasonal = cat_val in cats if cat_val else False
        if cat_is_seasonal:
            return True, "品类勾选", 0.0
        return False, "弱季节（数据不足）", 0.0

    def _add_weighted_cols(self):
        """加权列 = 衰减权重 × 原始量。"""
        df = self.df_raw
        for wh in WAREHOUSES:
            df[f"加权_{wh}_py"] = df["衰减权重_py"] * df[wh]
        df["加权合计_py"] = df["衰减权重_py"] * df[WAREHOUSES].sum(axis=1)
        self.df_raw = df
        return df

    def step3_self_ratio(self):
        df = self._add_weighted_cols()
        target_months = self._get_target_months()
        cats = self._get_seasonal_categories()

        target_months_set = set(target_months)
        # 目标期样本窗口：默认仅目标月；开启窗口后纳入相邻/隔2月（相似度作为权重）
        window_w = self._same_window_weight(df, self._sampling_window("self", True))
        same_month_df = df[window_w > 0].copy()
        # 严格目标月用于目标期单量展示及强季节新品门槛。
        strict_df = df[df["月"].astype(int).isin(target_months_set)]
        all_grouped = dict(tuple(df.groupby("运算SKU_py")))
        same_groups = dict(tuple(same_month_df.groupby("运算SKU_py")))
        strict_groups = dict(tuple(strict_df.groupby("运算SKU_py")))

        self.compute_seasonal_shifts()

        sku_weighted = {}
        n_strong_same = 0
        n_strong_fallback = 0
        n_weak_all = 0

        # 月数口径统一为"有出单的真实月份数"（去重年月），不用记录条数——
        # 多变体 SKU 一个月有多条记录，条数会虚增月数，进而虚增自身权重 a
        def _months_with_orders(rows):
            if len(rows) == 0:
                return 0
            has_orders = rows[WAREHOUSES].sum(axis=1) > 0
            return int(rows.loc[has_orders, "月份序号_py"].nunique())

        for sku, all_rows in all_grouped.items():
            same_rows = same_groups.get(sku, pd.DataFrame())
            same_total = same_rows["加权合计_py"].sum() if len(same_rows) > 0 else 0

            is_seasonal, seasonality_source, shift_val = self._determine_sku_seasonality(sku, all_rows, cats)

            if is_seasonal:
                if same_total > 0:
                    group = same_rows
                    n_strong_same += 1
                    used_months = _months_with_orders(same_rows)
                else:
                    fallback_total = all_rows["加权合计_py"].sum()
                    if fallback_total > 0:
                        group = all_rows
                        n_strong_fallback += 1
                        used_months = _months_with_orders(all_rows)
                    else:
                        continue
            else:
                fallback_total = all_rows["加权合计_py"].sum()
                if fallback_total > 0:
                    group = all_rows
                    n_weak_all += 1
                    used_months = _months_with_orders(all_rows)
                else:
                    continue

            total = group["加权合计_py"].sum()
            wh_sums = {wh: group[f"加权_{wh}_py"].sum() for wh in WAREHOUSES}
            # 目标期单量保留严格目标月含义；弱季节新品门槛另用self_orders。
            strict_rows = strict_groups.get(sku, pd.DataFrame())
            raw_total = int(strict_rows[WAREHOUSES].sum(axis=1).sum()) if len(strict_rows) > 0 else 0
            # 自身样本的真实订单量（参与 n_eff 折算，让高单量SKU获得更高信任度）
            self_orders = int(group[WAREHOUSES].sum(axis=1).sum())
            sku_weighted[sku] = {
                "total": total,
                "raw_total": raw_total,
                "self_orders": self_orders,
                "self_sample_label": (window_label(self._sampling_window("self", True)) if is_seasonal and same_total > 0
                                      else "全部历史回退（缺少同季样本）" if is_seasonal else "全部历史"),
                "wh_sums": wh_sums,
                "self_ratios": {wh: wh_sums[wh] / total for wh in WAREHOUSES},
                "used_months": used_months,
                "is_seasonal": is_seasonal,
                "shift": shift_val,
                "seasonality_source": seasonality_source,
            }

        for sku in sku_weighted:
            all_rows = all_grouped[sku]
            sku_weighted[sku]["history_months"] = _months_with_orders(all_rows)
            same_rows = same_groups.get(sku, pd.DataFrame())
            sku_weighted[sku]["target_months"] = _months_with_orders(same_rows)

        print(f"  Step3: {len(sku_weighted)} SKUs "
              f"(strong-seasonal same-month: {n_strong_same}, "
              f"strong-seasonal fallback: {n_strong_fallback}, "
              f"weak-seasonal all-months: {n_weak_all}, "
              f"target months: {target_months})")
        self.sku_weighted = sku_weighted
        return sku_weighted

    # =========================================================
    # Step 4: 基准占比（含品类层贝叶斯收缩）
    # =========================================================
    def _shrink(self, child_ratios, child_n, parent_ratios, k_cat):
        """贝叶斯收缩：child_n/(child_n+k)×子层 + k/(child_n+k)×父层。

        k_cat 即"最小等效观测数"——把父层均值的可信度折算成 k_cat 个虚拟观测。
        k_cat 越大越保守（子层样本少时被拉向父层）。
        """
        if child_n <= 0:
            return dict(parent_ratios)
        w = child_n / (child_n + k_cat)
        return {wh: w * child_ratios.get(wh, 0.0) + (1 - w) * parent_ratios.get(wh, 0.0)
                for wh in WAREHOUSES}

    def _benchmark_for_window(self, window):
        k_cat = float(self.k_cat)

        # 目标期样本窗口（与 step3 同口径）：默认仅同月，开启窗口后纳入邻近月
        w = self._same_window_weight(self.df_raw, window)
        # 基准层近三年加权（可选）：按年差 λ^年差 衰减，让最近年份主导
        if bool(self.params.get("benchmark_recency", False)):
            rec_lambda = float(self.params.get("benchmark_recency_lambda", 0.8) or 0.0)
            anchor = int(self.params["anchor"])
            years_ago = ((anchor - 1) // 12 - self.df_raw["年"].astype(int)).clip(lower=0)
            w = w * (rec_lambda ** years_ago)

        all_target = self.df_raw[w > 0].copy()
        all_target["_bm_w"] = w[w > 0]
        bm_w_total = float(all_target.loc[all_target[WAREHOUSES].sum(axis=1) > 0]
                           .drop_duplicates(["运算SKU_py", "月份序号_py"])["_bm_w"].sum())

        if len(all_target) == 0:
            overall_total = 0.0
            overall_ratios = {wh: 0.25 for wh in WAREHOUSES}
        else:
            overall_total = float((all_target[WAREHOUSES].sum(axis=1) * all_target["_bm_w"]).sum())
            overall_ratios = ({wh: float((all_target[wh] * all_target["_bm_w"]).sum()) / overall_total
                               for wh in WAREHOUSES}
                              if overall_total > 0 else {wh: 0.25 for wh in WAREHOUSES})

        df = self.df_raw
        df_by_sku = dict(tuple(df.groupby("运算SKU_py")))
        sku_info = {}
        for sku in self.sku_weighted:
            if sku not in df_by_sku:
                continue
            rows = df_by_sku[sku]
            sku_info[sku] = {
                "SPU": rows["SPU"].iloc[0],
                "归属说明": rows["归属说明"].iloc[0],
                "一级分类": rows["一级分类"].iloc[0],
                "室内外": rows["室内外"].iloc[0],
            }

        def compute_group_obs(group_col):
            """按分组的加权观测占比 + 有效观测数（权重=窗口相似度×近年衰减）。"""
            bm = {}
            for label, group in all_target.groupby(group_col):
                gw = group["_bm_w"]
                wh_sums = {wh: float((group[wh] * gw).sum()) for wh in WAREHOUSES}
                total = sum(wh_sums.values())
                if total == 0:
                    continue
                bm[label] = {
                    "观测数": float(group.loc[group[WAREHOUSES].sum(axis=1) > 0]
                                   .drop_duplicates(["运算SKU_py", "月份序号_py"])["_bm_w"].sum()),
                    "观测占比": {wh: wh_sums[wh] / total for wh in WAREHOUSES},
                }
            return bm

        spu_obs = compute_group_obs("SPU")
        cat_obs = compute_group_obs("一级分类")
        indoor_obs = compute_group_obs("室内外")

        # --- 建立收缩后的基准表（全部从导入数据动态计算） ---
        # 一级分类基准 = shrink(品类观测, n, 全公司)
        cat_shrunk = {}
        for label, o in cat_obs.items():
            cat_shrunk[label] = {
                "观测数": o["观测数"],
                "基准": self._shrink(o["观测占比"], o["观测数"], overall_ratios, k_cat),
            }
        # 室内外基准 = shrink(室内外观测, n, 全公司)
        indoor_shrunk = {}
        for label, o in indoor_obs.items():
            indoor_shrunk[label] = {
                "观测数": o["观测数"],
                "基准": self._shrink(o["观测占比"], o["观测数"], overall_ratios, k_cat),
            }
        # SPU 基准 = shrink(SPU观测, n, 所属一级分类收缩后基准)
        spu_to_cat = {}
        for label, group in all_target.groupby("SPU"):
            if len(group) > 0:
                spu_to_cat[label] = group["一级分类"].iloc[0]
        spu_shrunk = {}
        for label, o in spu_obs.items():
            pc = spu_to_cat.get(label)
            parent = cat_shrunk.get(pc, {}).get("基准", overall_ratios) if pc else overall_ratios
            spu_shrunk[label] = {
                "观测数": o["观测数"],
                "基准": self._shrink(o["观测占比"], o["观测数"], parent, k_cat),
                "父层": pc or "全公司",
            }

        sku_benchmarks = {}
        for sku, info in sku_info.items():
            spu = info["SPU"]
            cat1 = info["一级分类"]
            indoor = info["室内外"]
            used_level = "全公司"
            bm_ratios = dict(overall_ratios)
            bm_n = bm_w_total
            bm_parent = "—"

            if spu and spu in spu_shrunk:
                bm_ratios = spu_shrunk[spu]["基准"]
                bm_n = spu_shrunk[spu]["观测数"]
                bm_parent = spu_shrunk[spu]["父层"]
                used_level = "SPU"
            elif cat1 and cat1 in cat_shrunk:
                bm_ratios = cat_shrunk[cat1]["基准"]
                bm_n = cat_shrunk[cat1]["观测数"]
                bm_parent = "全公司"
                used_level = "一级分类"
            elif indoor and indoor in indoor_shrunk:
                bm_ratios = indoor_shrunk[indoor]["基准"]
                bm_n = indoor_shrunk[indoor]["观测数"]
                bm_parent = "全公司"
                used_level = "室内外"

            sku_benchmarks[sku] = {
                "benchmark": bm_ratios,
                "level": used_level,
                "info": info,
                "benchmark_n": bm_n,
                "benchmark_parent": bm_parent,
                "sample_window": window,
            }

        print(f"  Step4: window={window}, computed benchmarks for {len(sku_benchmarks)} SKUs "
              f"(k_cat={k_cat:g} 品类层收缩)")
        self.sku_benchmarks = sku_benchmarks
        self._cat_shrunk = cat_shrunk
        self._spu_shrunk = spu_shrunk
        self._indoor_shrunk = indoor_shrunk
        return sku_benchmarks

    # =========================================================
    # Step 5: 趋势调整 + 最终占比
    # 优化：建议4 - 趋势因子改用原始单量占比（不加衰减权重和季节因子）
    # 新品门槛：强季节用严格目标月，弱季节用自身样本。
    # =========================================================
    def step4_benchmark(self):
        """Build each reference table from the complete pool, then choose by SKU type."""
        windows = {self._sampling_window("benchmark", True), self._sampling_window("benchmark", False)}
        tables = {window: self._benchmark_for_window(window) for window in sorted(windows)}
        self.sku_benchmarks = {
            sku: tables[self._sampling_window("benchmark", sw["is_seasonal"])][sku]
            for sku, sw in self.sku_weighted.items()
        }
        return self.sku_benchmarks

    def step5_final_ratio(self, demand_qty=1, apply_trend=True):
        k = self.params["k"]
        a_min = self.params["a_min"]
        a_max = self.params["a_max"]
        if not np.isfinite(k) or k <= 0 or not 0 <= a_min <= a_max <= 1:
            raise ValueError("收缩强度须大于0，自身权重上下限须在0至1之间。")
        new_threshold = self.new_product_threshold
        min_orders = int(self.params.get("new_product_min_orders", 20))
        alpha = float(self.params.get("alpha_trend", 0.3) or 0.0)
        cap = float(self.params.get("trend_cap", 0.05) or 0.0)
        trend_min_orders = int(self.params.get("trend_min_orders", 50))

        df = self.df_raw
        windows = self._resolve_trend_windows() if apply_trend and alpha > 0 else None
        trend_used = windows is not None

        if trend_used:
            r_lo, r_hi, f_lo, f_hi = windows
            print(f"  Step5: trend windows recent=[{r_lo},{r_hi}] far=[{f_lo},{f_hi}] "
                  f"α={alpha} cap=±{cap} min_orders={trend_min_orders} (raw data, dynamic α)")
        else:
            print(f"  Step5: trend disabled (α={alpha})")

        # 预先按 运算SKU 建索引，避免循环里反复切片
        df_by_sku = dict(tuple(df.groupby("运算SKU_py")))

        results = []
        for sku in self.sku_weighted:
            sw = self.sku_weighted[sku]
            sb = self.sku_benchmarks.get(
                sku,
                {"benchmark": {wh: 0.25 for wh in WAREHOUSES}, "level": "全公司", "info": {}}
            )

            n_months = sw.get("used_months", sw["target_months"])
            # 有效样本量：月数(结构)与单量(信息量)取小，避免"30个月但只有20单"被过度信任
            n_eff = self._effective_n(n_months, sw.get("self_orders", 0), sw["is_seasonal"])
            history = sw["history_months"]
            target_orders = int(sw.get("raw_total", sw.get("total", 0)))

            # 月数去重年月；新品单量与强/弱季节各自认可的样本口径一致。
            new_gate_orders = target_orders if sw["is_seasonal"] else sw["self_orders"]
            is_new = (history <= new_threshold) or (new_gate_orders < min_orders)

            if is_new:
                a = 0.0
            else:
                a_raw = n_eff / (n_eff + k) if (n_eff + k) > 0 else 0
                a = min(a_max, max(a_min, a_raw))

            final = {wh: a * sw["self_ratios"][wh] + (1 - a) * sb["benchmark"][wh]
                     for wh in WAREHOUSES}

            # 归一化（保证四仓合计 = 1）
            total_final = sum(final.values())
            if total_final > 0:
                final = {wh: v / total_final for wh, v in final.items()}

            # --- 趋势调整（用原始单量占比，加单量门槛+动态α） ---
            trend_diff = {wh: 0.0 for wh in WAREHOUSES}
            adjusted = dict(final)
            trend_alpha = 0.0  # 动态α，按数据量调整
            if trend_used and sku in df_by_sku:
                g = df_by_sku[sku]
                rec = g[g["月份序号_py"].between(r_lo, r_hi)]
                far = g[g["月份序号_py"].between(f_lo, f_hi)]
                # 用原始仓点量而非加权量
                rec_total = rec[WAREHOUSES].sum(axis=1).sum() if len(rec) else 0
                far_total = far[WAREHOUSES].sum(axis=1).sum() if len(far) else 0
                trend_total = rec_total + far_total
                # 单量门槛：去年+前年同期总单量 < 门槛 → 跳过趋势
                # 同时确保近期和远期各有数据，避免除零
                if trend_total >= trend_min_orders and rec_total > 0 and far_total > 0:
                    # 动态α：>100单用原始α，门槛-100单用α/2，<门槛不生效
                    if trend_total >= 100:
                        trend_alpha = alpha
                    else:
                        trend_alpha = alpha * 0.5
                    for wh in WAREHOUSES:
                        rr = rec[wh].sum() / rec_total
                        fr = far[wh].sum() / far_total
                        d = rr - fr
                        trend_diff[wh] = d
                        adjusted[wh] = final[wh] + trend_alpha * max(-cap, min(cap, d))
                    adj_total = sum(adjusted.values())
                    if adj_total > 0:
                        adjusted = {wh: v / adj_total for wh, v in adjusted.items()}

            # --- 落货量：最大余额法，整数合计精确等于需求量 ---
            if not all(np.isfinite(v) for v in adjusted.values()):
                raise ValueError("计算结果包含无效占比，请检查输入。")
            adjusted = {wh: max(0.0, float(v)) for wh, v in adjusted.items()}
            safe_total = sum(adjusted.values())
            adjusted = ({wh: v / safe_total for wh, v in adjusted.items()}
                        if safe_total > 0 else {wh: 0.25 for wh in WAREHOUSES})
            allocation = self._allocate_integer(adjusted, demand_qty)

            results.append({
                "SKU": sku,
                "SPU": sb["info"].get("SPU", ""),
                "归属说明": sb["info"].get("归属说明", ""),
                "室内外": sb["info"].get("室内外", ""),
                "一级分类": sb["info"].get("一级分类", ""),
                "历史月数": sw["history_months"],
                "自身样本月数": sw.get("used_months", sw["target_months"]),
                "自身样本单量": sw.get("self_orders", 0),
                "有效样本n": round(float(n_eff), 2),
                "目标期单量": target_orders,
                "新品判定单量": new_gate_orders,
                "季节类型": "强季节" if sw["is_seasonal"] else "弱季节",
                "单量折算系数": self._orders_equiv(sw["is_seasonal"]),
                "自身取样范围": sw["self_sample_label"],
                "基准取样范围": window_label(sb.get("sample_window", 0)),
                "是否新品": "是" if is_new else "否",
                "收缩权重_a": a,
                "趋势alpha": trend_alpha,
                "季节偏移量": sw.get("shift", 0.0),
                "季节性来源": sw.get("seasonality_source", ""),
                "基准层级": sb["level"],
                "基准观测数": sb.get("benchmark_n", ""),
                "基准父层": sb.get("benchmark_parent", ""),
                "自身_美西": sw["self_ratios"]["美西"],
                "自身_美东": sw["self_ratios"]["美东"],
                "自身_美南GA": sw["self_ratios"]["美南GA"],
                "自身_美南TX": sw["self_ratios"]["美南TX"],
                "基准_美西": sb["benchmark"]["美西"],
                "基准_美东": sb["benchmark"]["美东"],
                "基准_美南GA": sb["benchmark"]["美南GA"],
                "基准_美南TX": sb["benchmark"]["美南TX"],
                "最终_美西": final["美西"],
                "最终_美东": final["美东"],
                "最终_美南GA": final["美南GA"],
                "最终_美南TX": final["美南TX"],
                "趋势差_美西": trend_diff["美西"],
                "趋势差_美东": trend_diff["美东"],
                "趋势差_美南GA": trend_diff["美南GA"],
                "趋势差_美南TX": trend_diff["美南TX"],
                "调整后_美西": adjusted["美西"],
                "调整后_美东": adjusted["美东"],
                "调整后_美南GA": adjusted["美南GA"],
                "调整后_美南TX": adjusted["美南TX"],
                "调整后合计": sum(adjusted.values()),
                "落货量_美西": allocation["美西"],
                "落货量_美东": allocation["美东"],
                "落货量_美南GA": allocation["美南GA"],
                "落货量_美南TX": allocation["美南TX"],
            })

        df_results = pd.DataFrame(results)
        n_new = int((df_results["是否新品"] == "是").sum()) if "是否新品" in df_results.columns else 0
        print(f"  Step5: computed final ratios for {len(df_results)} SKUs "
              f"(new products: {n_new}, min_orders={min_orders})")
        return df_results

    @staticmethod
    def _allocate_integer(ratios, qty):
        """最大余额法：按占比分配整数，保证合计精确等于 qty。"""
        if not np.isfinite(qty) or qty < 0 or int(qty) != qty:
            raise ValueError("发运批量必须为非负整数。")
        values = np.array([ratios.get(wh, 0.0) for wh in WAREHOUSES], dtype=float)
        if not np.isfinite(values).all() or (values < 0).any() or not np.isclose(values.sum(), 1.0, atol=1e-9, rtol=0):
            raise ValueError("分货占比须非负且合计100%。")
        values /= values.sum()
        ratios = dict(zip(WAREHOUSES, values))
        qty = int(qty)
        if qty == 0:
            return {wh: 0 for wh in WAREHOUSES}
        raw = {wh: ratios.get(wh, 0.0) * qty for wh in WAREHOUSES}
        floor = {wh: int(np.floor(raw[wh])) for wh in WAREHOUSES}
        remainder = qty - sum(floor.values())
        if remainder > 0:
            # 按小数部分从大到小补足
            order = sorted(WAREHOUSES, key=lambda w: (raw[w] - floor[w]), reverse=True)
            for i in range(remainder):
                floor[order[i % len(order)]] += 1
        return floor

    # =========================================================
    # 自检：环形距离 / 占比合计 / 参数生效
    # =========================================================
    def self_check(self, df_results=None):
        """返回自检结果列表 [(项目, 状态, 说明)]。

        覆盖四个易错点：
        1. 四仓占比合计是否恒为 100%
        2. 趋势因子 α 是否真正生效
        3. 季节品类分支是否生效（强季节用同月、弱季节用全部）
        4. 基准层级是否退化（全公司占比过高 = 基准样本为空的信号）
        """
        checks = []

        if df_results is not None and len(df_results):
            for col, label in [("最终", "最终占比"), ("调整后", "调整后占比")]:
                cols = [f"{col}_{wh}" for wh in WAREHOUSES]
                if all(c in df_results.columns for c in cols):
                    tot = df_results[cols].sum(axis=1)
                    dev = (tot - 1.0).abs().max()
                    vals = df_results[cols].to_numpy(dtype=float)
                    ok = dev < 1e-9 and np.isfinite(vals).all() and (vals >= 0).all() and (vals <= 1).all()
                    checks.append((f"{label}四仓合计=100%", ok,
                                   f"最大偏差 {dev:.2e}"))

        # 基准层级退化检测：基准按月份匹配口径取数，若大量SKU退到"全公司"且
        # 基准占比恰为 0.25×4，说明目标期样本为空（常见于口径错配）
        if df_results is not None and len(df_results) and "基准层级" in df_results.columns:
            lvl = df_results["基准层级"].value_counts().to_dict()
            n_company = int(lvl.get("全公司", 0))
            share = n_company / len(df_results)
            bm_cols = [f"基准_{wh}" for wh in WAREHOUSES]
            is_quarter = False
            if all(c in df_results.columns for c in bm_cols):
                is_quarter = bool(((df_results[bm_cols] - 0.25).abs() < 1e-9).all(axis=1).all())
            degraded = share > 0.9 and is_quarter
            detail = ", ".join(f"{k}={v}" for k, v in sorted(lvl.items(), key=lambda x: -x[1]))
            checks.append(("基准层级未退化", not degraded,
                           f"层级分布: {detail}"
                           + ("；⚠ 超90% SKU 退到全公司且基准=25%×4，目标期基准样本为空，请检查「在目标期」口径"
                              if degraded else "")))

        if self.sku_weighted:
            n_strong = sum(1 for sw in self.sku_weighted.values() if sw.get("is_seasonal"))
            n_weak = len(self.sku_weighted) - n_strong
            n_sku = sum(1 for sw in self.sku_weighted.values() if "SKU偏移" in sw.get("seasonality_source", ""))
            n_spu = sum(1 for sw in self.sku_weighted.values() if "SPU偏移" in sw.get("seasonality_source", ""))
            n_cat = sum(1 for sw in self.sku_weighted.values() if "品类偏移" in sw.get("seasonality_source", ""))
            n_cat_sel = sum(1 for sw in self.sku_weighted.values() if sw.get("seasonality_source") == "品类勾选")
            n_fallback = sum(1 for sw in self.sku_weighted.values() if "数据不足" in sw.get("seasonality_source", ""))
            cats = self._get_seasonal_categories()
            cat_shifts = getattr(self, "_cat_shifts", {})
            shift_info = ", ".join(f"{c}={d['shift']:.0%}" for c, d in sorted(cat_shifts.items(), key=lambda x: -x[1]["shift"])[:5])
            checks.append(("季节性判定生效", n_strong > 0 or n_weak > 0,
                           f"强季节SKU: {n_strong} 个（按自身窗口取样）, 弱季节SKU: {n_weak} 个（用全部月份加权）\n"
                           f"  判定来源：SKU偏移={n_sku}, SPU偏移={n_spu}, 品类偏移={n_cat}, 品类勾选={n_cat_sel}, 数据不足={n_fallback}\n"
                           f"  偏移量阈值: SKU/SPU层 强≥{self.shift_threshold_high:.0%}/弱≤{self.shift_threshold_low:.0%}, 品类层≥{self.cat_shift_threshold:.0%}, 最小单量={self.shift_min_orders}\n"
                           f"  品类偏移: {shift_info}\n"
                           f"  适用品类: {cats}"))

        alpha = float(self.params.get("alpha_trend", 0) or 0)
        if df_results is not None and len(df_results) and "趋势差_美西" in df_results.columns:
            if alpha <= 0:
                checks.append(("趋势因子 α", True, "α=0，已按预期关闭"))
            else:
                nz = int((df_results[[f"趋势差_{w}" for w in WAREHOUSES]]
                          .abs().sum(axis=1) > 0).sum())
                checks.append(("趋势因子 α 生效", nz > 0,
                               f"{nz}/{len(df_results)} 个SKU取到趋势差（α={alpha}）"
                               if nz > 0 else
                               f"0 个SKU取到趋势差！历史数据不足以覆盖去年同期，趋势因子未生效"))

        return checks

    # =========================================================
    # 验证（与 Excel 结果对比）
    # =========================================================
    def verify(self, df_py):
        df_xl = pd.read_csv(
            os.path.join(self.data_dir, "sheet5_results.csv"),
            encoding="utf-8-sig",
            dtype={"SKU": str}
        )
        df_py["SKU"] = df_py["SKU"].astype(str)
        df_xl["SKU"] = df_xl["SKU"].astype(str)
        merged = df_py.merge(df_xl, left_on="SKU", right_on="SKU", suffixes=("_py", "_xl"))

        print(f"\n{'='*60}")
        print(f"VERIFICATION: {len(merged)} SKUs matched")
        print(f"{'='*60}\n")

        metrics = [
            ("自身_美西", "自身_美西_J"),
            ("基准_美西", "基准_美西_N"),
            ("最终_美西", "最终_美西_R"),
            ("最终_美东", "最终_美东_S"),
            ("最终_美南GA", "最终_美南GA_T"),
            ("最终_美南TX", "最终_美南TX_U"),
            ("收缩权重_a", "收缩权重_I"),
        ]

        all_pass = True
        for py_col, xl_col in metrics:
            if py_col not in merged.columns or xl_col not in merged.columns:
                print(f"  {py_col} vs {xl_col}: COLUMN NOT FOUND")
                continue
            diff = (merged[py_col] - merged[xl_col]).abs()
            max_diff = diff.max()
            mean_diff = diff.mean()
            count_match = (diff < 0.001).sum()
            status = "PASS" if max_diff < 0.001 else "FAIL"
            if status == "FAIL":
                all_pass = False
            print(f"  {py_col} vs {xl_col}: max_diff={max_diff:.6f}, mean={mean_diff:.6f}, "
                  f"match={count_match}/{len(merged)} [{status}]")
            if status == "FAIL":
                worst = merged.loc[diff.idxmax()]
                print(f"    Worst: SKU={worst['SKU']}, Python={worst[py_col]:.6f}, "
                      f"Excel={worst[xl_col]:.6f}")

        print(f"\n  Sample (first 5 SKUs):")
        print(f"  {'SKU':>20} {'Py_美西':>10} {'Xl_美西':>10} {'Diff':>10}")
        for _, row in merged.head().iterrows():
            d = row.get("最终_美西", 0) - row.get("最终_美西_R", 0)
            print(f"  {row['SKU']:>20} {row.get('最终_美西',0):>10.6f} "
                  f"{row.get('最终_美西_R',0):>10.6f} {d:>10.6f}")

        return all_pass


def main():
    print("=" * 60)
    print("分仓占比计算引擎")
    print("=" * 60)

    engine = AllocationEngine()
    engine.load_data()

    # 设置在目标期列（独立运行时需要，Streamlit 在 app.py 中设置）
    ts = int(engine.params.get("target_start", 1))
    te = int(engine.params.get("target_end", 3))
    engine.df_raw["在目标期"] = engine.df_raw.apply(
        lambda row: 1 if ts <= int(row["月"]) <= te or
        (ts > te and (int(row["月"]) >= ts or int(row["月"]) <= te))
        else 0, axis=1
    )

    print("\n--- Step 1: 运算SKU映射 ---")
    engine.step1_sku_mapping()

    print("\n--- Step 2: 时间衰减加权 ---")
    engine.step2_decay_weight()

    print("\n--- Step 3: 自身占比 ---")
    engine.step3_self_ratio()

    print("\n--- Step 4: 基准占比 ---")
    engine.step4_benchmark()

    print("\n--- Step 5: 最终占比 ---")
    df_results = engine.step5_final_ratio()

    print("\n--- 自检 ---")
    for name, ok, msg in engine.self_check(df_results):
        print(f"  [{'OK' if ok else '!!'}] {name}: {msg}")

    reference_path = os.path.join(engine.data_dir, 'sheet5_results.csv')
    if os.path.exists(reference_path):
        print('\n--- 与已有参考结果比较 ---')
        engine.verify(df_results)
    else:
        print('\n未提供旧版Excel参考结果，已完成当前计算与有效性自检。')


if __name__ == "__main__":
    main()
