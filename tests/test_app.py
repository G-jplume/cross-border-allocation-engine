import contextlib,io,logging,unittest
from unittest.mock import patch
import numpy as np
import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest
from pathlib import Path
from test_engine import fixture
logging.disable(logging.CRITICAL)
APP=Path(__file__).resolve().parents[1]/'app.py'

class Uploaded(io.BytesIO):
    def __init__(self,data,name='orders.csv'):
        super().__init__(data);self.name=name

class PageTests(unittest.TestCase):
    def run_page(self,app):
        with contextlib.redirect_stdout(io.StringIO()):app.run(timeout=60)
        self.assertFalse(list(app.exception),[e.message for e in app.exception]);return app
    def new_page(self,with_data=False):
        app=self.run_page(AppTest.from_file(str(APP),default_timeout=60))
        if with_data:app.session_state.df_raw=fixture();self.run_page(app)
        return app
    def click(self,app,label):
        next(b for b in app.button if b.label==label).click();return self.run_page(app)
    def calculate(self,app):
        self.click(app,'🚀 开始计算');self.assertIsNotNone(app.session_state.df_results,[e.value for e in app.error]);return app
    def test_recommendation_switching_and_manual_retention(self):
        app=self.new_page();self.assertFalse(app.checkbox(key='benchmark_neighbor_weak').value)
        app.selectbox(key='teym').set_value('2027年1月');self.run_page(app);self.assertTrue(app.checkbox(key='benchmark_neighbor_weak').value)
        app.selectbox(key='teym').set_value('2027年6月');self.run_page(app);self.assertTrue(any('半年暂定推荐'in v.value for v in app.markdown))
        app.checkbox(key='follow_recommendations').uncheck();self.run_page(app)
        app.number_input(key='orders_per_equiv_strong').set_value(75.);app.number_input(key='orders_per_equiv_weak').set_value(100.);app.checkbox(key='benchmark_neighbor_weak').uncheck();self.run_page(app)
        app.selectbox(key='teym').set_value('2027年1月');self.run_page(app)
        self.assertEqual(app.number_input(key='orders_per_equiv_strong').value,75.);self.assertEqual(app.number_input(key='orders_per_equiv_weak').value,100.);self.assertFalse(app.checkbox(key='benchmark_neighbor_weak').value)
        self.click(app,'应用本期推荐');self.assertTrue(app.checkbox(key='benchmark_neighbor_weak').value);self.assertEqual(app.number_input(key='orders_per_equiv_strong').value,200.)
        app.selectbox(key='tsym').set_value('2026年11月');app.selectbox(key='teym').set_value('2027年2月');self.run_page(app)
        app.selectbox(key='teym').set_value('2028年1月');self.run_page(app);self.assertTrue(any('12个月'in v.value for v in app.error))
    def test_upload_persists_and_gbk_fallback(self):
        payload=Uploaded(fixture().to_csv(index=False).encode('gbk'))
        def uploader(*args,**kwargs):return None if kwargs.get('key')=='mix_upload'else payload
        with patch.object(st,'file_uploader',side_effect=uploader):
            app=self.new_page();self.calculate(app);before=app.session_state.df_results.copy();self.run_page(app)
            pd.testing.assert_frame_equal(before,app.session_state.df_results)
            app.selectbox(key='chart_sku').set_value('W');self.run_page(app);self.assertIsNotNone(app.session_state.df_results)
    def test_manual_results_export_and_isolation(self):
        downloads={};real=st.download_button
        def capture(label,*args,**kwargs):
            downloads[label]=kwargs;return real(label,*args,**kwargs)
        with patch.object(st,'download_button',side_effect=capture):
            app=self.calculate(self.new_page(True));original=app.session_state.df_results.copy();app.selectbox(key='tune_sku').set_value('W');self.run_page(app)
            revision=app.session_state.calculation_revision
            for wh,value in zip(['美西','美东','美南GA','美南TX'],[50.,20.,20.,10.]):app.number_input(key=f'tune_{revision}_W_{wh}').set_value(value)
            self.click(app,'保存该SKU调整');self.assertIn('W',app.session_state.manual_edits)
            exported=pd.read_csv(io.BytesIO(downloads['下载 CSV（SKU级）']['data']));row=exported.loc[exported.SKU=='W'].iloc[0];self.assertAlmostEqual(row['调整后_美西'],.5)
            pd.testing.assert_frame_equal(original,app.session_state.df_results)
            app.selectbox(key='tune_sku').set_value('S');self.run_page(app);self.assertNotIn('S',app.session_state.manual_edits)
            app.selectbox(key='tune_sku').set_value('W');self.run_page(app);self.click(app,'恢复该SKU计算值');self.assertNotIn('W',app.session_state.manual_edits)
            app.number_input(key=f'tune_{revision}_W_美西').set_value(70.);self.click(app,'自动补足并保存');self.assertAlmostEqual(sum(app.session_state.manual_edits['W'].values()),1)
            excel=pd.read_excel(io.BytesIO(downloads['下载 Excel（含聚合）']['data']),sheet_name=None);self.assertIn('计算设置',excel);self.assertAlmostEqual(excel['SKU级占比'].loc[excel['SKU级占比'].SKU=='W','调整后_美西'].iloc[0],.7)
    def test_batch_rejects_invalid_and_syncs_all_exports(self):
        downloads={};real=st.download_button
        def capture(label,*args,**kwargs):downloads[label]=kwargs;return real(label,*args,**kwargs)
        with patch.object(st,'download_button',side_effect=capture):
            app=self.calculate(self.new_page(True));app.radio(key='tune_mode').set_value('批量微调');self.run_page(app);app.radio(key='batch_mode').set_value('直接设定占比');self.run_page(app)
            for wh in ['美西','美东','美南GA','美南TX']:app.number_input(key='bval_'+wh).set_value(10.)
            self.click(app,'保存批量调整');self.assertFalse(app.session_state.manual_edits);self.assertTrue(app.session_state.edit_error)
            for wh,value in zip(['美西','美东','美南GA','美南TX'],[50.,20.,20.,10.]):app.number_input(key='bval_'+wh).set_value(value)
            self.click(app,'保存批量调整');self.assertEqual(len(app.session_state.manual_edits),3)
            exported=pd.read_csv(io.BytesIO(downloads['下载 CSV（SKU级）']['data']));np.testing.assert_allclose(exported['调整后_美西'],.5)
            excel=pd.read_excel(io.BytesIO(downloads['下载 Excel（含聚合）']['data']),sheet_name=None);np.testing.assert_allclose(excel['全公司']['占比_美西'],.5)
            self.click(app,'清除全部手动调整');self.assertFalse(app.session_state.manual_edits)
    def test_parameter_change_warns_and_blocks_stale_export(self):
        downloads={};real=st.download_button
        def capture(label,*args,**kwargs):downloads[label]=kwargs;return real(label,*args,**kwargs)
        with patch.object(st,'download_button',side_effect=capture):
            app=self.calculate(self.new_page(True));app.checkbox(key='follow_recommendations').uncheck();self.run_page(app)
            app.number_input(key='orders_per_equiv_strong').set_value(100.);self.run_page(app)
            self.assertTrue(any('请重新计算'in v.value for v in app.warning));self.assertTrue(downloads['下载 CSV（SKU级）']['disabled'])
            self.calculate(app);self.assertEqual(app.session_state.calc_params['orders_per_equiv_strong'],100.);self.assertFalse(downloads['下载 CSV（SKU级）']['disabled'])

    def test_empty_upload_and_text_identifiers(self):
        payload=Uploaded(fixture().head(0).to_csv(index=False).encode('utf-8-sig'))
        with patch.object(st,'file_uploader',side_effect=lambda *a,**kw: None if kw.get('key')=='mix_upload'else payload):
            app=self.new_page();self.assertTrue(any('没有订单'in e.value for e in app.error))
        data=fixture();data.loc[data.index[0],'源SKU']='0001';data=data.rename(columns={'源SKU':' 源SKU '});payload=Uploaded(data.to_csv(index=False).encode('utf-8-sig'))
        with patch.object(st,'file_uploader',side_effect=lambda *a,**kw: None if kw.get('key')=='mix_upload'else payload):
            app=self.new_page();self.assertEqual(app.session_state.df_raw['源SKU'].iloc[0],'0001')
    def test_historical_target_without_history_is_friendly(self):
        app=self.new_page(True);app.selectbox(key='tsym').set_value('2024年1月');app.selectbox(key='teym').set_value('2024年3月');self.run_page(app);self.click(app,'🚀 开始计算');self.assertIsNone(app.session_state.df_results);self.assertTrue(any('没有可用历史'in w.value for w in app.warning))

if __name__=='__main__':unittest.main()
