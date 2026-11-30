import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Input, InputNumber, Modal, Radio, Select, Space, Table, message } from 'antd';
import { SERVICE_URLS } from '../../../config/services';
import { authService } from '../../../features/auth/services/authService';
import { normalizeSymbol } from '../../../utils/portfolioUtils';

type Mode = 'SHADOW' | 'REAL';
type Side = 'buy' | 'sell';
interface Signal {
  run_id: string; trade_date: string; symbol: string; fusion_score: number; signal_side: string;
}
interface Order {
  order_id: string; exchange_order_id: string | null; symbol: string; side: Side; status: string; quantity: number;
  filled_quantity: number; average_price: number | null; remarks: string | null;
}
interface Position { name: string; volume: number; available_volume: number | null; cost: number | null }
interface Quote { symbol: string; last_price: number; pre_close: number; as_of: string }
interface Workspace {
  account: { total_asset: number | null; available_cash: number | null; positions: Record<string, Position> } | null;
  account_error: string | null; live_enabled: boolean; selected: boolean;
  portfolios: { id: number; name: string }[]; signals: Signal[]; orders: Order[];
}

const api = `${SERVICE_URLS.API_GATEWAY}/api/v1`;
const usd = new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'USD' });
const statuses: Record<string, string> = {
  pending: '待提交', submitted: '已提交', partially_filled: '部分成交', filled: '已成交',
  rejected: '已拒绝', expired: '已过期', cancelled: '已撤单',
};
const open = (o: Order) => ['submitted', 'partially_filled', 'pending'].includes(o.status);
const orderStatus = (o: Order) => o.status === 'submitted' && !o.exchange_order_id
  ? '核对柜台回执中' : statuses[o.status] || o.status;

async function request<T>(path: string, method = 'GET', body?: object): Promise<T> {
  const response = await fetch(`${api}${path}`, {
    method,
    headers: { Authorization: `Bearer ${authService.getAccessToken()}`, 'Content-Type': 'application/json' },
    body: body && JSON.stringify(body),
  });
  const value = await response.json();
  if (!response.ok) {
    const reason = value.detail;
    const violations = reason?.violations?.map((v: { message: string }) => v.message).join('，');
    throw new Error(typeof reason === 'string' ? reason : violations || reason?.message || `HTTP ${response.status}`);
  }
  return value;
}

export function LongbridgeTradingPanel({ revision }: { revision: number }) {
  const [mode, setMode] = useState<Mode>('SHADOW');
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [symbol, setSymbol] = useState('');
  const [side, setSide] = useState<Side>('buy');
  const [kind, setKind] = useState<'limit' | 'market'>('limit');
  const [qty, setQty] = useState<number | null>(1);
  const [price, setPrice] = useState<number | null>(null);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [quoting, setQuoting] = useState(false);
  const quoteRequest = useRef(0);
  const [portfolioId, setPortfolioId] = useState<number>();
  const [confirming, setConfirming] = useState(false);
  const sequence = useRef(0);
  const intent = useRef({ key: '', id: '' });
  const sending = useRef(false);
  const env = mode === 'REAL' ? '实盘' : '模拟';
  const path = '/broker-config/longbridge';

  useEffect(() => {
    setQuote(null);
    setQuoting(false);
    return () => { quoteRequest.current += 1; };
  }, [mode, symbol, revision]);

  const loadQuote = async () => {
    const current = ++quoteRequest.current;
    setQuoting(true);
    try {
      const params = new URLSearchParams({ symbol: normalizeSymbol(symbol), mode });
      const data = await request<Quote>(`${path}/quote?${params}`);
      if (current === quoteRequest.current) setQuote(data);
    } catch (e) {
      if (current === quoteRequest.current) { setQuote(null); message.error((e as Error).message); }
    } finally {
      if (current === quoteRequest.current) setQuoting(false);
    }
  };

  const refresh = useCallback(async () => {
    const current = ++sequence.current;
    try {
      const data = await request<Workspace>(`${path}/workspace?mode=${mode}`);
      if (sequence.current === current) {
        setWorkspace(data); setError('');
        setPortfolioId(old => data.portfolios.some(p => p.id === old) ? old : data.portfolios[0]?.id);
      }
    } catch (e) {
      if (sequence.current === current) { setError((e as Error).message); setWorkspace(null); }
    }
  }, [mode]);

  useEffect(() => {
    setWorkspace(null); setConfirming(false);
    void refresh();
    return () => { sequence.current += 1; };
  }, [refresh, revision]);

  const hasOpenOrders = workspace?.orders.some(open);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh();
    }, hasOpenOrders ? 10000 : 60000);
    return () => window.clearInterval(timer);
  }, [hasOpenOrders, refresh]);

  const act = async (action: () => Promise<void>) => {
    if (sending.current) return;
    sending.current = true; setBusy(true);
    try { await action(); }
    catch (e) { message.error((e as Error).message); }
    finally { sending.current = false; setBusy(false); void refresh(); }
  };

  const submit = () => act(async () => {
    setConfirming(false);
    const payload = { broker: 'longbridge', trading_mode: mode, portfolio_id: portfolioId,
      symbol: normalizeSymbol(symbol), side, order_type: kind, quantity: qty, price: kind === 'limit' ? price : null };
    const key = JSON.stringify(payload);
    if (key !== intent.current.key) {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      intent.current = { key, id: Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('') };
    }
    const order = await request<Order>('/orders/', 'POST', { ...payload, client_order_id: intent.current.id });
    intent.current = { key: '', id: '' };
    if (order.status === 'rejected') message.error(order.remarks || '长桥拒单');
    else message.info(`${env}委托：${orderStatus(order)}`);
  });

  const ready = Boolean(workspace?.account && workspace.selected && portfolioId && symbol.trim() &&
    qty && qty > 0 && Number.isInteger(qty) && (kind === 'market' || (price && price > 0)) &&
    (mode === 'SHADOW' || workspace.live_enabled));

  return <section className="space-y-4 rounded-2xl border border-gray-200 p-4">
    <div className="flex items-center justify-between gap-3">
      <h3 className="font-bold">长桥美股交易</h3>
      <Space wrap>
        <Radio.Group value={mode} disabled={busy} onChange={e => { setWorkspace(null); setMode(e.target.value); }}>
          <Radio.Button value="SHADOW">券商模拟</Radio.Button><Radio.Button value="REAL">实盘</Radio.Button>
        </Radio.Group>
        <Button onClick={() => void refresh()}>刷新</Button>
      </Space>
    </div>
    {error && <Alert type="error" showIcon message={error} />}
    {workspace?.account_error && <Alert type="warning" showIcon message={workspace.account_error} />}
    {workspace && !workspace.selected && <Alert type="info" message="请先在美股券商通道中选择长桥。" />}
    {mode === 'REAL' && workspace && !workspace.live_enabled &&
      <Alert type="info" message="当前仅可查询实盘账户。实盘下单需服务端启用 ENABLE_REAL_TRADING。" />}
    {workspace?.account && <>
      <div className="flex flex-wrap gap-6">
        <span>{env}账户总资产 <b>{workspace.account.total_asset == null ? '—' : usd.format(workspace.account.total_asset)}</b></span>
        <span>美元可用现金 <b>{workspace.account.available_cash == null ? '—' : usd.format(workspace.account.available_cash)}</b></span>
      </div>
      <Table size="small" rowKey="symbol" pagination={false} locale={{ emptyText: '暂无美股持仓' }}
        dataSource={Object.entries(workspace.account.positions).map(([s, p]) => ({ symbol: s, ...p }))}
        columns={[{ title: '持仓', dataIndex: 'symbol' }, { title: '名称', dataIndex: 'name' },
          { title: '股数', dataIndex: 'volume' }, { title: '可卖', dataIndex: 'available_volume', render: value => value ?? '—' },
          { title: '成本价', render: (_, p) => p.cost == null ? '—' : usd.format(p.cost) }]} />
    </>}
    <div className="flex items-center justify-between">
      <h4 className="font-semibold">美股信号雷达 {workspace?.signals[0]?.trade_date}</h4>
      <Button size="small" disabled={busy || !workspace?.account} onClick={() => void act(async () => {
        const result = await request<{ count: number }>(`${path}/watchlist?mode=${mode}`, 'POST');
        if (result.count) message.success(`${result.count} 只标的已同步至 QuantMind US`);
        else message.info('当前没有可同步的美股选股结果');
      })}>同步长桥自选</Button>
    </div>
    <Table size="small" rowKey="symbol" pagination={{ pageSize: 5, hideOnSinglePage: true }}
      dataSource={workspace?.signals || []} locale={{ emptyText: '暂无美股模型信号' }}
      columns={[{ title: '标的', dataIndex: 'symbol' }, { title: '评分', dataIndex: 'fusion_score',
        render: (v: number) => v?.toFixed(3) }, { title: '信号', dataIndex: 'signal_side',
          render: (v: string) => v === 'BUY' ? '买入' : '卖出' },
        { title: '', render: (_, s) => <Button size="small" onClick={() => {
          setSymbol(s.symbol); setPrice(null); setSide(s.signal_side?.toLowerCase() === 'sell' ? 'sell' : 'buy');
        }}>填入委托</Button> }]} />
    <h4 className="font-semibold">{env}委托</h4>
    <Space wrap>
      <Select aria-label="归属组合" placeholder="选择归属组合" value={portfolioId} onChange={setPortfolioId}
        style={{ minWidth: 125 }} options={workspace?.portfolios.map(p => ({ value: p.id, label: p.name }))} />
      <Input aria-label="美股代码" placeholder="AAPL.US" value={symbol} onChange={e => setSymbol(e.target.value)}
        style={{ width: 120 }} />
      <Button aria-label="查询长桥行情" loading={quoting} disabled={!workspace?.account || !symbol.trim()} onClick={() => void loadQuote()}>查价</Button>
      <Select aria-label="方向" value={side} onChange={setSide} options={[{ value: 'buy', label: '买入' }, { value: 'sell', label: '卖出' }]} />
      <label>股数 <InputNumber<number> aria-label="股数" min={1} precision={0} value={qty} onChange={setQty} /></label>
      <Select aria-label="委托类型" value={kind} onChange={setKind}
        options={[{ value: 'limit', label: '限价' }, { value: 'market', label: '市价' }]} />
      {kind === 'limit' && <InputNumber<number> aria-label="美元限价" placeholder="限价 USD" value={price} onChange={setPrice} />}
      <Button type="primary" danger={mode === 'REAL'} disabled={!ready || busy}
        onClick={() => mode === 'REAL' ? setConfirming(true) : void submit()}>{env}{side === 'buy' ? '买入' : '卖出'}</Button>
    </Space>
    {quote && <div className="flex flex-wrap items-center gap-3 text-sm">
      <span>{quote.symbol} 最新价 <b>{usd.format(quote.last_price)}</b>，昨收 {usd.format(quote.pre_close)}</span>
      <time dateTime={quote.as_of}>{new Date(quote.as_of).toLocaleString()}</time>
      {kind === 'limit' && quote.last_price > 0 && <Button size="small" onClick={() => setPrice(quote.last_price)}>用作限价</Button>}
    </div>}
    <Modal open={confirming} title="确认长桥实盘委托" onCancel={() => setConfirming(false)}
      okText="提交实盘委托" cancelText="返回" okButtonProps={{ danger: true, disabled: !ready }} onOk={() => void submit()}>
      {side === 'buy' ? '买入' : '卖出'} {normalizeSymbol(symbol)} × {qty} 股，{kind === 'market' ? '市价' : `限价 ${price} USD`}，常规交易时段当日有效。
    </Modal>
    <Table size="small" rowKey="order_id" pagination={{ pageSize: 5, hideOnSinglePage: true }}
      dataSource={workspace?.orders || []} locale={{ emptyText: '暂无该账户的长桥委托' }}
      columns={[{ title: '标的', dataIndex: 'symbol' }, { title: '方向', render: (_, o) => o.side === 'buy' ? '买入' : '卖出' },
        { title: '成交 / 委托', render: (_, o) => `${o.filled_quantity} / ${o.quantity}` },
        { title: '成交均价', render: (_, o) => o.average_price ?? '—' },
        { title: '状态', render: (_, o) => <span title={[o.exchange_order_id || o.order_id, o.remarks].filter(Boolean).join(' · ')}>{orderStatus(o)}</span> },
        { title: '', render: (_, o) => open(o) && <Button size="small" disabled={busy} onClick={() => void act(async () => {
          await request(`/orders/${o.order_id}/cancel`, 'POST', { order_id: o.order_id });
          message.success('已提交撤单请求');
        })}>撤单</Button> }]} />
  </section>;
}
