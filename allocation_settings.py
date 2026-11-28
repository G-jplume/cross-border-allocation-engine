"""Target-period recommendations and shared validation for the allocation app."""
import numpy as np
import pandas as pd

WAREHOUSES = ['美西', '美东', '美南GA', '美南TX']
REQUIRED_COLUMNS = ['源SKU','SPU','室内外','一级分类','年','月',*WAREHOUSES]
SAMPLING_KEYS = ('orders_per_equiv_strong','orders_per_equiv_weak','self_same_month_window_strong','benchmark_same_month_window_strong','benchmark_same_month_window_weak')

def target_months(start_seq, end_seq):
    start_seq, end_seq = int(start_seq), int(end_seq)
    if not 1 <= end_seq-start_seq+1 <= 12:
        raise ValueError('目标期请选连续的1至12个月，结束月份不能早于开始月份。')
    return [(seq-1)%12+1 for seq in range(start_seq,end_seq+1)]

def recommend_settings(start_seq, end_seq):
    months = target_months(start_seq,end_seq)
    width = len(months)
    settings = dict(orders_per_equiv_strong=200.,orders_per_equiv_weak=200.,self_same_month_window_strong=1,benchmark_same_month_window_strong=1,benchmark_same_month_window_weak=1)
    if months == [1,2,3]:
        settings['benchmark_same_month_window_weak'] = 0
        title = '1—3月针对性推荐'
        note = '强季节自身和基准纳入相邻月；弱季节基准只用1—3月。关闭弱季节基准相邻月来自2026年同季诊断，仅有一个冬季的充分对照。'
    elif width == 1:
        title = '单月推荐'
        note = '强季节自身和基准、弱季节基准均纳入相邻月。单月不能套用整个1—3月的关闭规则。单月检验覆盖2026年1—10月。'
        if months[0] in (11,12):
            note += ' 11、12月尚无2026年对照，请把本设置视为暂定起点。'
    elif width == 6:
        title = '半年暂定推荐'
        note = '200作为保守起点，相邻月暂开。仅完整检验了2026年上半年，下半年和跨年半年尚未同等验证；逐月发货计划宜按月计算。'
    elif width == 3:
        title = '三个月推荐'
        note = '两类均先用200，强季节自身与两类基准纳入相邻月。弱季节没有稳定证据要求单独换成100；1—3月的特殊设置不套用到其他季度。'
    else:
        title = '通用暂定起点'
        note = f'此前未单独校准连续{width}个月；暂用200和相邻月，可切换手动设置。本推荐不是该跨度的最优值证明。'
    return dict(settings=settings,title=title,note=note,months=months,width=width)

def window_label(window):
    return {0:'仅目标月',1:'目标月及相邻月',2:'目标月及前后两月'}[int(window)]

def validate_history(data):
    if data.empty:
        raise ValueError('文件中没有订单记录，请上传非空数据。')
    missing = [c for c in REQUIRED_COLUMNS if c not in data.columns]
    if missing:
        raise ValueError('缺少必需列：'+'、'.join(missing))
    df = data.copy()
    for col in ['源SKU','SPU','室内外','一级分类']:
        df[col] = df[col].fillna('').astype(str).str.strip()
    if df['源SKU'].eq('').any():
        raise ValueError('源SKU不能为空，请修正后重新上传。')
    for col in ['年','月',*WAREHOUSES]:
        val = pd.to_numeric(df[col],errors='coerce')
        if not np.isfinite(val.to_numpy(dtype=float)).all():
            raise ValueError(f'“{col}”包含空值或无效数字。')
        if not np.equal(val,np.floor(val)).all():
            raise ValueError(f'“{col}”必须为整数。')
        if col in WAREHOUSES and (val<0).any():
            raise ValueError('各仓订单量不能为负数。')
        df[col] = val.astype('int64')
    if not df['月'].between(1,12).all() or not df['年'].between(2020,2100).all():
        raise ValueError('年份须在2020—2100之间，月份须在1—12之间。')
    return df

def normalize_ratios(values):
    a = np.array([values[w] for w in WAREHOUSES],dtype=float)
    if not np.isfinite(a).all() or (a<0).any() or a.sum()<=0:
        raise ValueError('四仓占比须为非负有效数字，且不能全部为0。')
    a /= a.sum()
    return dict(zip(WAREHOUSES,a))

def effective_results(base, edits):
    result = base.copy()
    result['是否手动调整'] = ''
    for sku, values in edits.items():
        mask = result['SKU'].astype(str).eq(str(sku))
        if not mask.any():
            continue
        values = normalize_ratios(values)
        for wh in WAREHOUSES:
            result.loc[mask,'调整后_'+wh] = values[wh]
        result.loc[mask,'调整后合计'] = 1.
        result.loc[mask,'是否手动调整'] = '是'
    return result
