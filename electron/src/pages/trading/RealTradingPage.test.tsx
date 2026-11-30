import { configureStore } from '@reduxjs/toolkit';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import auth, { setUser } from '../../store/slices/authSlice';
import ui, { setMarket } from '../../store/slices/uiSlice';
import { authService } from '../../features/auth/services/authService';
import RealTradingPage from './RealTradingPage';

const runtime = vi.hoisted(() => ({
  getStatus: vi.fn().mockRejectedValue({ response: { status: 503 } }),
  getRuntimeAccount: vi.fn().mockResolvedValue(null),
}));
vi.mock('../../services/realTradingService', () => ({ realTradingService: runtime }));
vi.mock('../../hooks/useTradeWebSocket', () => ({ useTradeWebSocket: () => {} }));
vi.mock('./tabs/StrategyConsole/TopologyConsole', () => ({ default: () => <div>本地模拟策略</div> }));
vi.mock('./tabs/PositionMonitor', () => ({ default: () => <div>本地持仓</div> }));
vi.mock('./tabs/TradingHistory', () => ({ default: () => <div>本地委托</div> }));
vi.mock('./tabs/SettingsCenter', () => ({ default: () => <div>券商配置表单</div> }));
vi.mock('./tabs/ManualTaskPage', () => ({ default: () => null }));
vi.mock('./tabs/PersonalCenter', () => ({ default: () => null }));
vi.mock('./tabs/RiskControl', () => ({ default: () => null }));
vi.mock('./tabs/ReplayPage', () => ({ default: () => null }));
vi.mock('./components/LiveTradeConfigWizard', () => ({ default: () => null }));

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.clearAllMocks(); });

function snapshot(mode = 'SHADOW') {
  return { source: 'longbridge', mode, modes: ['SHADOW', 'REAL'], updated_at: '2026-11-27T17:00:00Z',
    account: { total_asset: mode === 'SHADOW' ? 5678.9 : 9182.34, available_cash: 3500, cash: 3917,
      market_value: 1761.9, frozen_cash: 40, positions: { 'BRK.B.US': { name: '示例持仓', volume: 2.5, available_volume: 2, cost: 410 } } },
    valuation: { change_from_prev_close: -15, unrealized_pnl: 180 }, indices: [], errors: {},
    executions: [{ order_id: 'external', trade_id: 'fill', symbol: 'AAPL.US', side: 'buy', quantity: 0.5, price: 105, executed_at: '2026-11-27T16:30:00Z' }] };
}
function mount(market: 'US' | 'CN', respond: (url: URL) => Response) {
  const fetcher = vi.fn(async (url: string) => respond(new URL(url, 'http://fixture.test')));
  vi.stubGlobal('fetch', fetcher);
  vi.spyOn(authService, 'getAccessToken').mockReturnValue('fixture');
  const store = configureStore({ reducer: { auth, ui } });
  store.dispatch(setUser({ id: 'owner', username: 'owner', email: 'owner@example.test', is_admin: true,
    is_active: true, created_at: '', updated_at: '' }));
  store.dispatch(setMarket(market));
  render(<Provider store={store}><QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <RealTradingPage />
  </MemoryRouter></QueryClientProvider></Provider>);
  return fetcher;
}

it('策略服务离线时仍展示长桥模拟资金、持仓与成交，并可切回本地委托', async () => {
  const api = mount('US', () => Response.json(snapshot()));
  expect(await screen.findByText('5,678.90')).toBeVisible();
  expect(screen.getByText('3,500.00')).toBeVisible();
  expect(screen.getByText('1,761.90')).toBeVisible();
  expect(screen.getByText('-15.00')).toBeVisible();
  expect(screen.getByText('+180.00')).toBeVisible();
  expect(api.mock.calls.every(([url]) => url.includes('mode=SHADOW'))).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: '持仓监控' }));
  await waitFor(() => expect(screen.getByText('示例持仓')).toBeVisible());
  fireEvent.click(screen.getByRole('button', { name: '交易记录' }));
  await waitFor(() => expect(screen.getByText('AAPL.US')).toBeVisible());
  expect(runtime.getRuntimeAccount).not.toHaveBeenCalled();
  fireEvent.change(screen.getByRole('combobox', { name: '账户数据来源' }), { target: { value: 'local' } });
  expect(await screen.findByText('本地委托')).toBeVisible();
  expect(screen.queryByText('5,678.90')).toBeNull();
});

it('仅配置实盘时说明原因，用户选择实盘只读后才显示实盘余额', async () => {
  const api = mount('US', url => url.searchParams.get('mode') === 'REAL'
    ? Response.json(snapshot('REAL')) : Response.json({ detail: '所选账户未配置' }, { status: 409 }));
  expect(await screen.findByText(/未配置可用的长桥模拟账户/)).toBeVisible();
  expect(api.mock.calls.some(([url]) => url.includes('mode=REAL'))).toBe(false);
  fireEvent.change(screen.getByRole('combobox', { name: '账户数据来源' }), { target: { value: 'REAL' } });
  expect(await screen.findByText('9,182.34')).toBeVisible();
  expect(screen.getByRole('heading', { name: '长桥实盘账户（只读）' })).toBeVisible();
  expect(screen.getByText('本地模拟策略')).toBeVisible();
});

it('A 股仪表盘沿用本地模拟账户', async () => {
  const api = mount('CN', () => Response.error());
  fireEvent.click(screen.getByRole('button', { name: '持仓监控' }));
  expect(await screen.findByText('本地持仓')).toBeVisible();
  expect(api).not.toHaveBeenCalled();
});

it('未关联长桥时即使策略离线也能读取本地模拟账户', async () => {
  runtime.getRuntimeAccount.mockResolvedValueOnce({ total_asset: 2500, available_cash: 1000, cash: 1000,
    market_value: 1500, positions: {} });
  mount('US', () => Response.json({ source: 'local', reason: '请保存长桥凭证' }));
  expect(await screen.findByText('请保存长桥凭证')).toBeVisible();
  expect((await screen.findAllByText('2,500.00')).length).toBeGreaterThan(0);
  expect(screen.getByRole('combobox', { name: '账户数据来源' })).toHaveValue('local');
});

it('模拟请求收到实盘返回时隐藏账户金额，并提供重试', async () => {
  mount('US', () => Response.json(snapshot('REAL')));
  expect(await screen.findByRole('alert')).toHaveTextContent('账户类型与所选账户不一致');
  expect(screen.queryByText('9,182.34')).toBeNull();
  expect(runtime.getRuntimeAccount).not.toHaveBeenCalled();
});
