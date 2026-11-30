import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { SERVICE_URLS } from '../config/services';
import { authService } from '../features/auth/services/authService';
import { useAppSelector } from '../store';
import { getSessionGeneration } from '../store/sessionBoundary';

export type LongbridgeAccountMode = 'SHADOW' | 'REAL';
export interface BrokerSnapshot {
  source: 'longbridge';
  mode: LongbridgeAccountMode;
  modes: LongbridgeAccountMode[];
  updated_at: string;
  account: {
    total_asset: number | null;
    cash: number | null;
    available_cash: number | null;
    frozen_cash?: number | null;
    market_value?: number | null;
    positions: Record<string, { name: string; volume: number; available_volume: number | null; cost: number | null }>;
  } | null;
  indices: { symbol: string; name: string; price: number | null; change_pct: number | null; as_of: string | null }[];
  executions: { trade_id: string; order_id: string; symbol: string; side: 'buy' | 'sell' | null;
    quantity: number; price: number; executed_at: string }[];
  valuation?: { us_market_value: number | null; change_from_prev_close: number | null; unrealized_pnl: number | null } | null;
  errors: Partial<Record<'account' | 'indices' | 'today' | 'history' | 'valuation', string>>;
}
type Dashboard = BrokerSnapshot | { source: 'local'; reason: string };

async function loadDashboard(base: string, mode: LongbridgeAccountMode | undefined, trading: boolean, signal: AbortSignal): Promise<Dashboard> {
  const params = new URLSearchParams();
  if (mode) params.set('mode', mode);
  if (trading) params.set('view', 'trading');
  const url = `${base}/api/v1/broker-config/longbridge/dashboard${params.size ? `?${params}` : ''}`;
  const response = await fetch(url, {
    signal, cache: 'no-store', headers: { Authorization: `Bearer ${authService.getAccessToken()}` },
  });
  if (response.status === 403) return { source: 'local', reason: '当前登录账户无权查看此长桥账户' };
  if (response.status === 404) throw new Error('当前 QuantMind 后端尚未提供长桥账户数据接口，请更新后端。');
  if (trading && response.status === 409) {
    return { source: 'local', reason: mode === 'SHADOW'
      ? '未配置可用的长桥模拟账户。可在美股券商设置保存模拟 Token，或选择长桥实盘只读查看。'
      : '未配置可用的长桥实盘账户。请在美股券商设置中核对实盘 Token。' };
  }
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail;
    throw new Error(typeof detail === 'string' ? detail : `读取长桥数据失败（HTTP ${response.status}）`);
  }
  const data = await response.json().catch(() => null);
  if (data?.source !== 'longbridge' && data?.source !== 'local') {
    throw new Error('当前服务器未返回长桥首页数据，请检查 QuantMind 后端地址和版本。');
  }
  if (data.source === 'longbridge' && mode && data.mode !== mode) {
    throw new Error('长桥返回的账户类型与所选账户不一致，请刷新并检查券商配置。');
  }
  return data;
}

export function useLongbridgeDashboard(enabled: boolean, tradingMode?: LongbridgeAccountMode) {
  const user = useAppSelector(state => state.auth.user);
  const tenant = authService.getTenantId();
  const session = getSessionGeneration();
  const base = SERVICE_URLS.API_GATEWAY;
  const [choice, setChoice] = useState<{ session: number; mode?: LongbridgeAccountMode }>();
  const mode = tradingMode ?? (choice?.session === session ? choice.mode : undefined);
  const query = useQuery({
    queryKey: ['longbridge-dashboard', base, tenant, user?.id, session, mode ?? 'auto', tradingMode ? 'trading' : 'home'],
    queryFn: ({ signal }) => loadDashboard(base, mode, !!tradingMode, signal),
    enabled: enabled && !!user,
    retry: false, staleTime: 0, gcTime: 0, refetchInterval: 30_000,
  });
  return {
    data: query.isError ? undefined : query.data,
    error: query.error?.message,
    fetching: query.isFetching,
    mode,
    select: (next?: LongbridgeAccountMode) => setChoice({ session, mode: next }),
    refresh: () => void query.refetch(),
  };
}

export type LongbridgeDashboardState = ReturnType<typeof useLongbridgeDashboard>;
