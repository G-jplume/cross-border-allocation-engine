# 跨境电商分仓占比计算引擎

根据历史出单数据，计算美西、美东、美南GA、美南TX的SKU分仓占比和整数分货量。

## v7

- 强弱季节独立单量系数，默认200。
- 强季节自身、强季节基准、弱季节基准分别控制相邻月；弱季节自身固定全部历史。
- 按连续1至12个月的目标期给推荐，支持跨年和手动覆盖，明确未充分检验的范围。
- 仅整个1—3月默认关闭弱季节基准相邻月；不套用到只选1月。
- 新品口径与强弱季节取样一致，基准证据按运算SKU×年月去重，结果及整数分货有非负与合计检查。
- 合并SKU归属采用固定规则并输出提示，历史预测排除目标开始以后的数据。
- 上传不重复清空结果；保存的单个或批量微调同步图表、汇总、导出；过期结果阻止导出。

推荐是此前样本的起点，不是每个商品和所有跨度的精确最优值。详见[当前使用说明](guide.md)；历史DOCX不是v7说明。

## 运行

    pip install -r requirements.txt
    streamlit run app.py

支持CSV（UTF-8/GBK）或Excel，也可使用内置示例数据。

## 测试

    python -m unittest discover -s tests -v

覆盖分组独立性、推荐与手动模式、日期和数据截止、排序与拆行稳定性、异常输入、负占比边界、上传保留、微调及Excel/CSV一致性。

## 计算调用

    from allocation_engine import AllocationEngine
    from allocation_settings import recommend_settings

    start, end = 2027 * 12 + 1, 2027 * 12 + 3
    engine = AllocationEngine()
    engine.load_data()
    engine.params.update(recommend_settings(start, end)['settings'])
    engine.params.update(target_start_seq=start, target_end_seq=end, anchor=(start + end) // 2)
    engine.step1_sku_mapping()
    engine.step2_decay_weight()
    engine.step3_self_ratio()
    engine.step4_benchmark()
    result = engine.step5_final_ratio(demand_qty=1000)

allocation_settings.py负责推荐、输入检查及手动调整覆盖。
orders_per_equiv_strong/weak分别控制两类系数；self_same_month_window_strong控制强季节自身窗口，benchmark_same_month_window_strong/weak分别控制两类基准窗口。0为严格目标月，1为含相邻月。单量系数不改变新品20单门槛。
