import React from 'react';
import { configureStore } from '@reduxjs/toolkit';
import { fireEvent, render, screen } from '@testing-library/react';
import { Provider } from 'react-redux';
import { afterEach, expect, it, vi } from 'vitest';
import auth, { setUser } from '../../../store/slices/authSlice';
import ui, { setMarket } from '../../../store/slices/uiSlice';
import SettingsCenter from './SettingsCenter';

afterEach(() => vi.unstubAllGlobals());

function renderSettings(market: 'CN' | 'US', isAdmin: boolean) {
  const store = configureStore({ reducer: { auth, ui } });
  store.dispatch(setMarket(market));
  store.dispatch(setUser({
    id: 'user1', username: 'user1', email: 'user1@example.test',
    is_active: true, is_admin: isAdmin, created_at: '', updated_at: '',
  }));
  const fetcher = vi.fn(async (url: string) => {
    let data;
    if (url.includes('/workspace?')) data = { orders: [], portfolios: [], signals: [] };
    else if (url.includes('/broker-config-status?')) data = { brokers: [] };
    else if (url.endsWith('/broker-config/longbridge')) data = { fields: { region: 'HK' } };
    else if (url.endsWith('/api-keys/init')) data = { access_key: 'qm-test' };
    else throw new Error(`Unexpected request: ${url}`);
    return { ok: true, json: async () => data };
  });
  vi.stubGlobal('fetch', fetcher);
  render(<Provider store={store}><SettingsCenter userId="user1" isActive /></Provider>);
  return { store, fetcher };
}

it('A 股管理员从交易设置打开长桥表单，配置目标为美股', async () => {
  const { store, fetcher } = renderSettings('CN', true);
  fireEvent.click(screen.getByRole('button', { name: '美股券商（长桥等）' }));
  expect(await screen.findByText('香港')).toBeVisible();
  expect(screen.getByLabelText('长桥账户开户地区')).toHaveAttribute('role', 'combobox');
  for (const label of ['App Key', 'App Secret', '模拟账户 Access Token', '实盘账户 Access Token']) {
    expect(screen.getByLabelText(label)).toHaveAttribute('type', 'password');
  }
  expect(fetcher.mock.calls.some(([url]) => url.endsWith('/broker-config-status?market=US'))).toBe(true);
  expect(fetcher.mock.calls.some(([url]) => url.includes('/workspace?'))).toBe(false);
  expect(store.getState().ui.currentMarket).toBe('CN');
}, 15000);

it('美股管理员打开设置即看到长桥，仍可切回 QuantMind 接入凭证', async () => {
  const { fetcher } = renderSettings('US', true);
  expect(await screen.findByText('香港')).toBeVisible();
  expect(screen.getByLabelText('App Key')).toBeVisible();
  expect(screen.getByText('长桥美股交易')).toBeVisible();
  expect(fetcher.mock.calls.some(([url]) => url.endsWith('/api-keys/init'))).toBe(false);
  fireEvent.click(screen.getByText('QuantMind 接入凭证 / API 密钥'));
  expect(await screen.findByText('qm-test')).toBeVisible();
}, 15000);

it('普通用户看到管理员权限提示，不加载券商凭证和账户', async () => {
  const { fetcher } = renderSettings('CN', false);
  expect(await screen.findByText('qm-test')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: '美股券商（长桥等）' }));
  expect(screen.getByRole('status')).toHaveTextContent('使用 QuantMind 管理员账户登录');
  expect(screen.queryByLabelText('App Key')).toBeNull();
  expect(fetcher.mock.calls.some(([url]) => url.includes('/broker-config'))).toBe(false);
});
