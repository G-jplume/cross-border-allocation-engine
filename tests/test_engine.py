import contextlib,io,tempfile,unittest
from pathlib import Path
import numpy as np
import pandas as pd
from allocation_engine import AllocationEngine,WAREHOUSES
from allocation_settings import recommend_settings,validate_history,effective_results,target_months

def fixture():
    rows=[]
    shape={'S':{1:[400,20,20,20],2:[350,20,20,20],3:[300,20,20,20],4:[20,300,20,20],6:[20,200,200,200],7:[20,200,200,200],12:[20,20,300,20]},'W':{m:[20,30,30,20]for m in [1,2,3,4,6,7,12]}}
    for sku,months in shape.items():
        for year in [2024,2025,2026]:
            for month,qty in months.items():rows.append({'源SKU':sku,'SPU':sku,'室内外':'室内','一级分类':'测试','年':year,'月':month,**dict(zip(WAREHOUSES,qty))})
    for month,n in [(8,10),(9,10),(10,9)]:rows.append({'源SKU':'N-V2','SPU':'W','室内外':'室内','一级分类':'测试','年':2026,'月':month,**dict(zip(WAREHOUSES,[n//4,n//4,n//4,n-3*(n//4)]))})
    return pd.DataFrame(rows)

def calculate(data=None,**params):
    e=AllocationEngine();e.df_raw=fixture()if data is None else data.copy();e.mix_mapping={};e.seasonal_categories=[]
    e.params.update(dict(target_start_seq=2027*12+1,target_end_seq=2027*12+3,anchor=2027*12+2,target_start=1,target_end=3,lambda_same_month=.95,k=8,alpha_trend=0,self_same_month_window_strong=1,benchmark_same_month_window_strong=1,benchmark_same_month_window_weak=0,orders_per_equiv_strong=200,orders_per_equiv_weak=200));e.params.update(params)
    with contextlib.redirect_stdout(io.StringIO()):
        e.step1_sku_mapping();e.step2_decay_weight();e.step3_self_ratio();e.step4_benchmark();r=e.step5_final_ratio(1000)
    return e,r.set_index('SKU')

class Recommendations(unittest.TestCase):
    def test_recommendation_scopes(self):
        jan=2027*12+1
        self.assertEqual(recommend_settings(jan,jan)['settings']['benchmark_same_month_window_weak'],1)
        self.assertEqual(recommend_settings(jan,jan+2)['settings']['benchmark_same_month_window_weak'],0)
        self.assertEqual(recommend_settings(jan,jan+5)['settings']['benchmark_same_month_window_weak'],1)
        self.assertIn('跨年半年',recommend_settings(2026*12+11,2027*12+4)['note'])
        self.assertIn('未单独校准',recommend_settings(jan,jan+3)['note'])
        self.assertIn('尚无',recommend_settings(2027*12+11,2027*12+11)['note'])
    def test_cross_year_and_invalid_span(self):
        self.assertEqual(target_months(2026*12+11,2027*12+2),[11,12,1,2])
        self.assertEqual(len(target_months(2027*12+1,2027*12+12)),12)
        with self.assertRaises(ValueError):target_months(2027*12+1,2028*12+1)

class EngineTests(unittest.TestCase):
    def test_gate_and_output(self):
        e,r=calculate();self.assertTrue(e.sku_weighted['S']['is_seasonal']);self.assertFalse(e.sku_weighted['W']['is_seasonal'])
        self.assertEqual(r.loc['N','目标期单量'],0);self.assertEqual(r.loc['N','新品判定单量'],29);self.assertEqual(r.loc['N','是否新品'],'否')
        self.assertAlmostEqual(r.loc['N','收缩权重_a'],(29/200)/(29/200+8))
        self.assertTrue(np.allclose(r['调整后合计'],1));self.assertTrue((r[[f'落货量_{w}'for w in WAREHOUSES]].sum(axis=1)==1000).all())
    def test_group_coefficients_independent(self):
        _,a=calculate();_,b=calculate(orders_per_equiv_strong=30);_,c=calculate(orders_per_equiv_weak=30)
        cols=['调整后_'+w for w in WAREHOUSES]
        np.testing.assert_allclose(a.loc[['W','N'],cols].to_numpy(float),b.loc[['W','N'],cols].to_numpy(float))
        np.testing.assert_allclose(a.loc[['S'],cols].to_numpy(float),c.loc[['S'],cols].to_numpy(float))
        self.assertNotAlmostEqual(a.loc['S','收缩权重_a'],b.loc['S','收缩权重_a']);self.assertNotAlmostEqual(a.loc['W','收缩权重_a'],c.loc['W','收缩权重_a'])
    def test_self_and_benchmark_independent(self):
        _,a=calculate();_,b=calculate(self_same_month_window_strong=0);_,c=calculate(benchmark_same_month_window_strong=0);_,d=calculate(benchmark_same_month_window_weak=1)
        own=['自身_'+w for w in WAREHOUSES];bm=['基准_'+w for w in WAREHOUSES];adj=['调整后_'+w for w in WAREHOUSES]
        np.testing.assert_allclose(a[bm].to_numpy(float),b[bm].to_numpy(float));self.assertGreater(np.max(abs(a.loc['S',own].to_numpy(float)-b.loc['S',own].to_numpy(float))),1e-3)
        np.testing.assert_allclose(a[own].to_numpy(float),c[own].to_numpy(float));np.testing.assert_allclose(a.loc[['W','N'],adj].to_numpy(float),c.loc[['W','N'],adj].to_numpy(float))
        np.testing.assert_allclose(a.loc[['S'],adj].to_numpy(float),d.loc[['S'],adj].to_numpy(float));np.testing.assert_allclose(a[own].to_numpy(float),d[own].to_numpy(float))
    def test_reordering_and_split_rows_do_not_change_results(self):
        data=fixture();extra=data[data['源SKU']=='W'].iloc[:2].copy();extra['源SKU']='N-other';extra['SPU']='OTHER';data=pd.concat([data,extra],ignore_index=True)
        _,a=calculate(data);_,b=calculate(data.sample(frac=1,random_state=3));cols=['调整后_'+w for w in WAREHOUSES];np.testing.assert_allclose(a[cols].sort_index().to_numpy(float),b[cols].sort_index().to_numpy(float),atol=1e-12)
        lo=data.copy();hi=data.copy();lo[WAREHOUSES]=np.floor(data[WAREHOUSES]/2).astype(int);hi[WAREHOUSES]=data[WAREHOUSES]-lo[WAREHOUSES]
        _,c=calculate(pd.concat([lo,hi],ignore_index=True));np.testing.assert_allclose(a[cols].sort_index().to_numpy(float),c[cols].sort_index().to_numpy(float),atol=1e-12)
    def test_future_records_excluded(self):
        data=fixture();future=data.iloc[:1].copy();future['年']=2027;future['月']=1;future[WAREHOUSES]=100000
        _,a=calculate(data);e,b=calculate(pd.concat([data,future]));self.assertLess((e.df_raw['年']*12+e.df_raw['月']).max(),2027*12+1)
        np.testing.assert_allclose(a[['调整后_'+w for w in WAREHOUSES]].to_numpy(float),b[['调整后_'+w for w in WAREHOUSES]].to_numpy(float))
    def test_december_year_decay(self):
        e,_=calculate(target_start_seq=2027*12+12,target_end_seq=2027*12+12,anchor=2027*12+12,target_start=12,target_end=12)
        dec=e.df_raw.loc[(e.df_raw['年']==2026)&(e.df_raw['月']==12),'衰减权重_py'];np.testing.assert_allclose(dec,.95)
    def test_bad_input_rejected(self):
        for col,value in [('美西',-1),('美东',np.inf),('月',13),('年',2026.5),('源SKU','')]:
            data=fixture();data[col]=data[col].astype(object);data.loc[data.index[0],col]=value
            with self.assertRaises(ValueError):validate_history(data)
        with self.assertRaises(ValueError):calculate(orders_per_equiv_strong=0)
    def test_negative_trend_and_integer_guard(self):
        rows=[]
        for y,m,qty in [(2025,1,[1,0,0,0]),(2026,1,[0,100,0,0]),(2026,5,[0,100,0,0])]:rows.append({'源SKU':'X','SPU':'X','室内外':'室内','一级分类':'测试','年':y,'月':m,**dict(zip(WAREHOUSES,qty))})
        e,r=calculate(pd.DataFrame(rows),alpha_trend=.3);self.assertTrue((r[['调整后_'+w for w in WAREHOUSES]]>=0).all().all());self.assertTrue(all(ok for _,ok,_ in e.self_check(r.reset_index())))
        for qty in [0,1,7,1000]:self.assertEqual(sum(e._allocate_integer(dict(zip(WAREHOUSES,[.1,.2,.3,.4])),qty).values()),qty)
        with self.assertRaises(ValueError):e._allocate_integer(dict(zip(WAREHOUSES,[.1,.1,.1,.1])),100)
    def test_manual_overlay_does_not_mutate_base(self):
        _,r=calculate();r=r.reset_index();original=r.copy(deep=True);edited=effective_results(r,{'W':dict(zip(WAREHOUSES,[.5,.2,.2,.1]))});pd.testing.assert_frame_equal(r,original)
        self.assertAlmostEqual(edited.loc[edited.SKU=='W','调整后_美西'].iloc[0],.5)

if __name__=='__main__':unittest.main()
