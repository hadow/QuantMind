import React from 'react';
import { configureStore } from '@reduxjs/toolkit';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import auth, { setUser } from '../../store/slices/authSlice';
import ui, { setMarket } from '../../store/slices/uiSlice';
import { ModuleGrid } from '../layout/ModuleGrid';

vi.mock('../layout/HeaderBar', () => ({ HeaderBar: () => null }));
vi.mock('../layout/MarketWeatherBackground', () => ({
  MarketWeatherBackground: ({ indexChanges }: { indexChanges?: number[] }) =>
    <span>{indexChanges?.join(',')}</span>,
}));
vi.mock('./FundOverviewCard', () => ({ FundOverviewCard: () => <p>本地模拟资金</p> }));
vi.mock('./TradeRecordsCard', () => ({ TradeRecordsCard: () => <p>本地模拟交易</p> }));
vi.mock('./IntelligenceChartsCard', () => ({ default: () => <p>本地模拟图表</p> }));
vi.mock('./MarketOverviewCard', () => ({ MarketOverviewCard: () => <p>平台行情</p> }));
vi.mock('./StrategyMonitorCard', () => ({ StrategyMonitorCard: () => null }));
vi.mock('./NotificationQuickCard', () => ({ NotificationQuickCard: () => null }));
afterEach(() => vi.unstubAllGlobals());

const snapshot = {
  source: 'longbridge', mode: 'SHADOW', modes: ['SHADOW', 'REAL'],
  updated_at: '2026-11-27T16:10:00Z', errors: {},
  account: { total_asset: 5678.9, available_cash: 2700, cash: 3000,
    positions: { 'BRK.B.US': { name: '示例持仓', volume: 2.5, available_volume: 2, cost: 395 } } },
  indices: [{ symbol: 'SPX.US', name: '标普 500', price: 6000, change_pct: 2.3, as_of: '2026-11-27T16:00:00Z' }],
  executions: [{ order_id: 'outside', trade_id: 'fill', symbol: 'AAPL.US', side: 'buy',
    quantity: 1.2, price: 210, executed_at: '2026-11-27T16:08:00Z' }],
};

function renderHome(market: 'CN' | 'US' = 'US') {
  const store = configureStore({ reducer: { auth, ui } });
  store.dispatch(setMarket(market));
  store.dispatch(setUser({ id: 'owner', username: 'owner', email: 'owner@example.test',
    is_admin: true, is_active: true, created_at: '', updated_at: '' }));
  const modules = ['market', 'fund', 'trade', 'charts'].map(id => ({ id, component: id }));
  render(<Provider store={store}><QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <ModuleGrid modules={modules} onLayoutChange={() => {}} />
  </MemoryRouter></QueryClientProvider></Provider>);
}

it('用一次只读请求显示长桥资金、持仓、成交和指数，切换账户时清除旧数据', async () => {
  let finishLive!: (value: Response) => void;
  const fetcher = vi.fn((url: string) => url.endsWith('mode=REAL')
    ? new Promise<Response>(resolve => { finishLive = resolve; })
    : Promise.resolve(Response.json(snapshot)));
  vi.stubGlobal('fetch', fetcher);
  renderHome();
  await waitFor(() => {
    for (const label of ['$5,678.90', '示例持仓', 'AAPL.US', '标普 500', '+2.30%']) {
      expect(screen.getByText(label)).toBeVisible();
    }
  });
  expect(fetcher.mock.calls).toHaveLength(1);
  expect(fetcher.mock.calls[0][0]).toMatch(/\/broker-config\/longbridge\/dashboard$/);
  fireEvent.change(screen.getByRole('combobox', { name: '查看账户' }), { target: { value: 'REAL' } });
  await waitFor(() => expect(fetcher.mock.calls).toHaveLength(2));
  expect(screen.queryByText('$5,678.90')).toBeNull();
  finishLive(Response.json({ ...snapshot, mode: 'REAL', account: null, executions: [], indices: [],
    errors: { account: '账户暂不可用', indices: '行情权限不足' } }));
  expect(await screen.findByText(/行情权限不足/)).toBeVisible();
  expect(screen.queryByText('本地模拟资金')).toBeNull();
  expect(screen.queryByText('AAPL.US')).toBeNull();
});

it('长桥未关联时说明原因，保留本地模拟首页', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ source: 'local', reason: '请保存长桥凭证' })));
  renderHome();
  expect(await screen.findByText(/请保存长桥凭证/)).toBeVisible();
  await waitFor(() => expect(screen.getByText('本地模拟资金')).toBeVisible());
  expect(screen.getByText('平台行情')).toBeVisible();
});

it('旧后端缺少接口时显示更新提示', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 404 })));
  renderHome();
  expect(await screen.findByRole('alert')).toHaveTextContent('请更新后端');
  expect(screen.queryByText('本地模拟资金')).toBeNull();
});

it('A 股首页沿用原有数据源', async () => {
  const fetcher = vi.fn();
  vi.stubGlobal('fetch', fetcher);
  renderHome('CN');
  await waitFor(() => expect(screen.getByText('本地模拟资金')).toBeVisible());
  expect(screen.getByText('本地模拟图表')).toBeVisible();
  expect(fetcher).not.toHaveBeenCalled();
});
