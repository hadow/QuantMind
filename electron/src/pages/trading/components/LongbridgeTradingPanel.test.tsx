import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { LongbridgeTradingPanel } from './LongbridgeTradingPanel';

afterEach(() => vi.unstubAllGlobals());

it('默认展示模拟账户，信号可填入委托，实盘须单独确认', async () => {
  const orderCalls: Record<string, unknown>[] = [];
  const fetcher = vi.fn(async (url: string, init: RequestInit) => {
    if (url.includes('/quote?')) {
      return { ok: true, json: async () => ({
        symbol: 'BRK.B.US', last_price: 123.45, pre_close: 120, as_of: '2026-11-27T17:00:00Z',
      }) };
    }
    if (url.endsWith('/orders/')) {
      orderCalls.push(JSON.parse(String(init.body)));
      return { ok: true, json: async () => ({ order_id: 'local-id', status: 'submitted' }) };
    }
    return { ok: true, json: async () => ({
      account: { total_asset: 1000, available_cash: 800, positions: {} },
      selected: true, live_enabled: true, portfolios: [{ id: 3, name: '美元组合' }], orders: [],
      signals: [{ symbol: 'BRK.B.US', signal_side: 'BUY', fusion_score: 2.5, trade_date: '2026-11-27' }],
    }) };
  });
  vi.stubGlobal('fetch', fetcher);
  render(<LongbridgeTradingPanel revision={0} />);
  expect(fetcher.mock.calls[0][0]).toContain('mode=SHADOW');
  fireEvent.click(await screen.findByRole('button', { name: '填入委托' }));
  expect(screen.getByLabelText('美股代码')).toHaveValue('BRK.B.US');
  fireEvent.click(screen.getByRole('button', { name: '查询长桥行情' }));
  fireEvent.click(await screen.findByRole('button', { name: '用作限价' }));
  fireEvent.click(screen.getByRole('button', { name: '模拟买入' }));
  await waitFor(() => expect(orderCalls).toHaveLength(1));
  expect(orderCalls[0]).toMatchObject({ broker: 'longbridge', trading_mode: 'SHADOW',
    portfolio_id: 3, symbol: 'BRK.B.US', side: 'buy', price: 123.45, quantity: 1 });

  await waitFor(() => expect(screen.getByRole('radio', { name: '实盘' })).toBeEnabled());
  fireEvent.click(screen.getByRole('radio', { name: '实盘' }));
  await waitFor(() => expect(screen.getByRole('button', { name: '实盘买入' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: '实盘买入' }));
  const dialog = await screen.findByRole('dialog');
  expect(orderCalls).toHaveLength(1);
  fireEvent.click(within(dialog).getByRole('button', { name: '提交实盘委托' }));
  await waitFor(() => expect(orderCalls).toHaveLength(2));
  expect(orderCalls[1]).toMatchObject({ broker: 'longbridge', trading_mode: 'REAL' });
}, 15000);
