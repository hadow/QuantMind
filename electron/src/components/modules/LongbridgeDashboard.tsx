import React from 'react';
import { Link } from 'react-router-dom';
import { Card } from '../common/Card';
import type { BrokerSnapshot, LongbridgeAccountMode, LongbridgeDashboardState } from '../../hooks/useLongbridgeDashboard';

type CardKind = 'market' | 'fund' | 'trade' | 'charts';
const modeNames: Record<LongbridgeAccountMode, string> = { SHADOW: '券商模拟', REAL: '实盘' };
const eastern = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'America/New_York', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
export const formatLongbridgeTime = (value: string | null) => value ? eastern.format(new Date(value)) : '—';
const dollars = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const money = (value: number | null) => value == null ? '—' : dollars.format(value);
const amount = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 8 });
const number = (value: number | null) => value == null ? '—' : amount.format(value);

export function LongbridgeSourceBar({ state }: { state: LongbridgeDashboardState }) {
  const { data, error, fetching, select } = state;
  return (
    <div className="mx-6 mb-2 flex flex-wrap items-center gap-x-4 gap-y-1 rounded-xl border border-slate-200 bg-white px-4 py-2 text-xs text-slate-600">
      {error ? <span role="alert">{error}</span> : data?.source === 'local' ? (
        <span>QuantMind 本地模拟 · {data.reason}</span>
      ) : data?.source === 'longbridge' ? (
        <>
          <strong className="text-slate-800">长桥证券</strong>
          <label>查看账户{' '}
            <select className="rounded border px-2 py-1" value={data.mode}
              onChange={event => select(event.target.value as LongbridgeAccountMode)}>
              {data.modes.map(mode => <option key={mode} value={mode}>{modeNames[mode]}</option>)}
            </select>
          </label>
          <span>更新于 {formatLongbridgeTime(data.updated_at)} 美东</span>
        </>
      ) : <span>正在读取长桥账户与行情…</span>}
      {error && state.mode && <button type="button" onClick={() => select()}>重新选择可用账户</button>}
      <Link to="/trading" state={{ openBrokerSettings: true }} className="ml-auto text-indigo-700">美股券商设置</Link>
      <button type="button" onClick={state.refresh} disabled={fetching} className="text-indigo-700 disabled:opacity-50">
        {fetching ? '刷新中' : '刷新首页'}
      </button>
    </div>
  );
}

const titles: Record<CardKind, string> = {
  market: '美股大盘 · 长桥', fund: '账户资金 · 长桥', trade: '美股成交 · 长桥', charts: '美股持仓 · 长桥',
};
export function isBrokerCard(id: string): id is CardKind {
  return Object.prototype.hasOwnProperty.call(titles, id);
}

function DataTable({ columns, children }: { columns: string[]; children: React.ReactNode }) {
  return <div className="min-h-0 overflow-auto">
    <table className="w-full text-left text-xs tabular-nums">
      <thead className="sticky top-0 bg-white text-slate-500"><tr>
        {columns.map(label => <th key={label} scope="col" className="whitespace-nowrap py-2 pr-2">{label}</th>)}
      </tr></thead>
      <tbody className="divide-y divide-slate-100 text-slate-800 [&_td]:py-2 [&_td]:pr-2">{children}</tbody>
    </table>
  </div>;
}

function BrokerData({ kind, data }: { kind: CardKind; data: BrokerSnapshot }) {
  const { account, errors } = data;
  if (kind === 'market') {
    if (errors.indices) return <p role="alert">指数行情暂不可用。{errors.indices}</p>;
    return <>
      <DataTable columns={['指数', '最新点位', '涨跌幅', '美东时间']}>
        {data.indices.map(row => <tr key={row.symbol}>
          <td>{row.name}</td><td>{row.price === null ? '暂无报价' : number(row.price)}</td>
          <td>{row.change_pct === null ? '—' : `${row.change_pct > 0 ? '+' : ''}${row.change_pct.toFixed(2)}%`}</td>
          <td>{formatLongbridgeTime(row.as_of)}</td>
        </tr>)}
      </DataTable>
      {data.indices.some(row => row.price === null) && (
        <p className="text-xs text-slate-500">长桥未返回部分指数的报价，可在长桥 OpenAPI 查看行情权限。</p>
      )}
    </>;
  }
  if (kind === 'trade') {
    return <>
      <p className="text-xs text-slate-500">近 30 天，最近 30 笔</p>
      {errors.today && <p role="alert">当日成交暂不可用。{errors.today}</p>}
      {errors.history && <p role="alert">历史成交暂不可用。{errors.history}</p>}
      {data.executions.length > 0 ? (
        <DataTable columns={['美东时间', '代码', '方向', '数量', '成交价 (USD)']}>
          {data.executions.map(fill => <tr key={`${fill.order_id}-${fill.trade_id}`}>
            <td>{formatLongbridgeTime(fill.executed_at)}</td><td>{fill.symbol}</td>
            <td>{fill.side === 'buy' ? '买入' : fill.side === 'sell' ? '卖出' : '—'}</td>
            <td>{number(fill.quantity)}</td><td>{number(fill.price)}</td>
          </tr>)}
        </DataTable>
      ) : !errors.today && !errors.history && <p>近 30 天没有美股成交</p>}
    </>;
  }
  if (!account) return <p role="alert">账户数据暂不可用。{errors.account}</p>;
  if (kind === 'fund') {
    return <>
      <p className="text-xs text-slate-500">账户净资产（折合美元）</p>
      <strong className="break-all text-3xl font-bold tabular-nums text-slate-900">{money(account.total_asset)}</strong>
      <dl className="space-y-3 pt-3">
        <div className="flex justify-between"><dt>现金总额（折合美元）</dt><dd>{money(account.cash)}</dd></div>
        <div className="flex justify-between"><dt>美元可用现金</dt><dd>{money(account.available_cash)}</dd></div>
      </dl>
    </>;
  }
  const positions = Object.entries(account.positions);
  if (!positions.length) return <p>当前账户没有美股持仓</p>;
  return <DataTable columns={['代码 / 名称', '持有数量', '可用数量', '成本 (USD)']}>
    {positions.map(([symbol, pos]) => <tr key={symbol}>
      <td>{symbol}<div className="text-slate-500">{pos.name}</div></td>
      <td>{number(pos.volume)}</td><td>{number(pos.available_volume)}</td><td>{number(pos.cost)}</td>
    </tr>)}
  </DataTable>;
}

export function LongbridgeDashboardCard({ kind, state }: { kind: CardKind; state: LongbridgeDashboardState }) {
  return <Card title={titles[kind]} background={kind} height="100%">
    <div className="flex h-full min-h-0 flex-col gap-2 overflow-auto text-sm text-slate-700">
      {state.data?.source === 'longbridge' ? <BrokerData kind={kind} data={state.data} />
        : <p>{state.error ? '暂时无法读取长桥数据' : '读取中…'}</p>}
    </div>
  </Card>;
}
