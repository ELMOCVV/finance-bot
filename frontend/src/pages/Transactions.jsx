import { useState, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchTransactions } from '../api/queries'
import { SkeletonList } from '../components/Skeleton'

const TX_ICONS  = { expense: '➖', income: '➕', transfer: '🔄', debt_payment: '💳' }
const TX_LABELS = { expense: 'Расход', income: 'Доход', transfer: 'Перевод', debt_payment: 'Долг' }
const TX_SIGNS  = { expense: '-', income: '+', debt_payment: '-' }
const FILTERS = [
  { key: '', label: 'Все' },
  { key: 'expense', label: 'Расход' },
  { key: 'income', label: 'Доход' },
  { key: 'transfer', label: 'Перевод' },
]
const PERIODS = [
  { key: 'today', label: 'Сегодня' },
  { key: 'week', label: '7 дней' },
  { key: 'month', label: 'Этот месяц' },
  { key: 'prev', label: 'Прошлый месяц' },
  { key: '30', label: '30 дней' },
  { key: 'custom', label: 'Свой период' },
]
// Бэкенд отдаёт максимум 2000 за запрос — для личных трат за период хватает
const MAX_TXNS = 2000

// Даты в БД хранятся в UTC без таймзоны
function parseDate(s) {
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(s) ? s : `${s}Z`)
}

function toInputDate(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

// Наивная UTC-строка для бэкенда (колонка date без таймзоны)
function toApiDate(d) {
  return d.toISOString().slice(0, 19)
}

function periodRange(key, custom) {
  const now = new Date()
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const endOfToday = new Date(today.getFullYear(), today.getMonth(), today.getDate() + 1, 0, 0, 0, -1)
  switch (key) {
    case 'today': return [today, endOfToday]
    case 'week':  return [new Date(today.getFullYear(), today.getMonth(), today.getDate() - 6), endOfToday]
    case '30':    return [new Date(today.getFullYear(), today.getMonth(), today.getDate() - 29), endOfToday]
    case 'month': return [new Date(now.getFullYear(), now.getMonth(), 1), endOfToday]
    case 'prev':  return [
      new Date(now.getFullYear(), now.getMonth() - 1, 1),
      new Date(now.getFullYear(), now.getMonth(), 1, 0, 0, 0, -1),
    ]
    default: {
      const [fy, fm, fd] = custom.from.split('-').map(Number)
      const [ty, tm, td] = custom.to.split('-').map(Number)
      return [new Date(fy, fm - 1, fd), new Date(ty, tm - 1, td + 1, 0, 0, 0, -1)]
    }
  }
}

function fmtDay(d) {
  return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long', year: 'numeric' })
}

function fmtShort(d) {
  return d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric' })
}

function fmtTime(d) {
  return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
}

function fmtMoney(n) {
  return n.toLocaleString('ru-RU', { maximumFractionDigits: 2 })
}

function uah(tx) {
  return tx.amount_uah || tx.amount
}

function groupByDate(txns) {
  const groups = {}
  for (const tx of txns) {
    const key = toInputDate(parseDate(tx.date))
    if (!groups[key]) groups[key] = []
    groups[key].push(tx)
  }
  return Object.entries(groups).sort(([a], [b]) => b.localeCompare(a))
}

function totals(txns) {
  const t = { expense: 0, income: 0, byCategory: {} }
  for (const tx of txns) {
    if (tx.type === 'expense' || tx.type === 'debt_payment') {
      t.expense += uah(tx)
      const cat = tx.category_name || 'Без категории'
      t.byCategory[cat] = (t.byCategory[cat] || 0) + uah(tx)
    } else if (tx.type === 'income') {
      t.income += uah(tx)
    }
  }
  return t
}

// Текст для вставки в чат с Claude: сводка + одна строка на операцию
function buildExport(txns, from, to) {
  const t = totals(txns)
  const lines = [
    `Мои транзакции за ${fmtShort(from)} — ${fmtShort(to)} (${txns.length} шт.)`,
    `Расходы: ${fmtMoney(t.expense)} UAH, доходы: ${fmtMoney(t.income)} UAH`,
    '',
    'Расходы по категориям:',
    ...Object.entries(t.byCategory)
      .sort(([, a], [, b]) => b - a)
      .map(([cat, sum]) => `- ${cat}: ${fmtMoney(sum)} UAH`),
    '',
    'Дата | Тип | Сумма | Категория | Описание | Счёт',
  ]
  for (const tx of [...txns].reverse()) {
    const d = parseDate(tx.date)
    const amount = tx.currency !== 'UAH'
      ? `${fmtMoney(tx.amount)} ${tx.currency} (${fmtMoney(uah(tx))} UAH)`
      : `${fmtMoney(tx.amount)} UAH`
    const desc = [tx.description, tx.merchant && tx.merchant !== tx.description ? tx.merchant : null]
      .filter(Boolean).join(' / ')
    const account = [tx.account_name, tx.card].filter(Boolean).join(', ')
    lines.push([
      `${fmtShort(d)} ${fmtTime(d)}`,
      TX_LABELS[tx.type] || tx.type,
      `${TX_SIGNS[tx.type] || ''}${amount}`,
      tx.category_name || '—',
      desc || '—',
      account || '—',
    ].join(' | ') + (tx.status === 'pending' ? ' (не подтверждена)' : ''))
  }
  return lines.join('\n')
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    // Фоллбек для webview, где Clipboard API недоступен
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    ta.setSelectionRange(0, text.length)
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  }
}

function TxDetails({ tx }) {
  const d = parseDate(tx.date)
  const rows = [
    ['Дата', `${fmtDay(d)}, ${fmtTime(d)}`],
    ['Сумма', `${fmtMoney(tx.amount)} ${tx.currency}`],
    tx.currency !== 'UAH' && ['В гривнах', `${fmtMoney(uah(tx))} UAH`],
    ['Категория', tx.category_name ? `${tx.category_icon || ''} ${tx.category_name}`.trim() : '—'],
    ['Счёт', tx.account_name || '—'],
    tx.merchant && ['Продавец', tx.merchant],
    tx.card && ['Карта', tx.card],
    tx.status === 'pending' && ['Статус', 'Ждёт подтверждения'],
  ].filter(Boolean)
  return (
    <div className="tx-details">
      {rows.map(([k, v]) => (
        <div key={k} className="tx-details-row">
          <span>{k}</span><span>{v}</span>
        </div>
      ))}
    </div>
  )
}

export default function Transactions({ userId }) {
  const [filter, setFilter] = useState('')
  const [search, setSearch] = useState('')
  const [period, setPeriod] = useState('month')
  const [custom, setCustom] = useState(() => {
    const now = new Date()
    return { from: toInputDate(new Date(now.getFullYear(), now.getMonth(), 1)), to: toInputDate(now) }
  })
  const [openId, setOpenId] = useState(null)
  const [copied, setCopied] = useState(null)

  const [from, to] = useMemo(() => periodRange(period, custom), [period, custom])
  const rangeValid = from <= to

  const { data, isLoading, isError } = useQuery({
    queryKey: ['transactions', userId, filter, from.getTime(), to.getTime()],
    queryFn: () => fetchTransactions(userId, {
      ...(filter ? { type: filter } : {}),
      date_from: toApiDate(from),
      date_to: toApiDate(to),
      limit: MAX_TXNS,
    }),
    enabled: rangeValid,
    staleTime: 60_000,
  })

  const filtered = useMemo(() => {
    const txns = data || []
    if (!search.trim()) return txns
    const q = search.toLowerCase()
    return txns.filter((tx) =>
      [tx.description, tx.merchant, tx.category_name, tx.account_name]
        .some((v) => (v || '').toLowerCase().includes(q)))
  }, [data, search])

  const groups = useMemo(() => groupByDate(filtered), [filtered])
  const sum = useMemo(() => totals(filtered), [filtered])

  const onCopy = async () => {
    const ok = await copyText(buildExport(filtered, from, to))
    setCopied(ok ? 'ok' : 'fail')
    window.Telegram?.WebApp?.HapticFeedback?.notificationOccurred?.(ok ? 'success' : 'error')
    setTimeout(() => setCopied(null), 2000)
  }

  return (
    <div>
      <div className="page-header">
        <div className="page-title">Транзакции</div>
      </div>

      <div className="filter-row">
        {PERIODS.map((p) => (
          <button
            key={p.key}
            className={`chip${period === p.key ? ' active' : ''}`}
            onClick={() => setPeriod(p.key)}
          >
            {p.label}
          </button>
        ))}
      </div>

      {period === 'custom' && (
        <div className="date-range">
          <label>
            <span>С</span>
            <input
              type="date"
              className="search-input"
              value={custom.from}
              max={custom.to}
              onChange={(e) => e.target.value && setCustom((c) => ({ ...c, from: e.target.value }))}
            />
          </label>
          <label>
            <span>По</span>
            <input
              type="date"
              className="search-input"
              value={custom.to}
              min={custom.from}
              onChange={(e) => e.target.value && setCustom((c) => ({ ...c, to: e.target.value }))}
            />
          </label>
        </div>
      )}

      <div className="filter-row">
        {FILTERS.map((f) => (
          <button
            key={f.key}
            className={`chip${filter === f.key ? ' active' : ''}`}
            onClick={() => setFilter(f.key)}
          >
            {f.label}
          </button>
        ))}
      </div>

      <div className="search-wrap">
        <input
          className="search-input"
          type="text"
          placeholder="Поиск: описание, продавец, категория..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>

      {!rangeValid ? (
        <div className="error-msg">Дата «с» позже даты «по»</div>
      ) : isLoading ? (
        <SkeletonList rows={6} />
      ) : isError ? (
        <div className="error-msg">Ошибка загрузки транзакций</div>
      ) : (
        <>
          <div className="period-summary">
            <div className="period-summary-dates">
              {fmtShort(from)} — {fmtShort(to)} · {filtered.length} шт.
            </div>
            <div className="period-summary-totals">
              <span className="tx-amount expense">-{fmtMoney(sum.expense)} ₴</span>
              <span className="tx-amount income">+{fmtMoney(sum.income)} ₴</span>
            </div>
            <button className="btn primary full" onClick={onCopy} disabled={filtered.length === 0}>
              {copied === 'ok' ? '✅ Скопировано' : copied === 'fail' ? '❌ Не удалось скопировать' : '📋 Скопировать для Claude'}
            </button>
            {data?.length === MAX_TXNS && (
              <div className="tx-meta">Показаны последние {MAX_TXNS} — сузь период, чтобы увидеть все</div>
            )}
          </div>

          {groups.length === 0 ? (
            <div className="empty-state">
              <div className="empty-icon">💸</div>
              <div className="empty-text">
                {search ? 'Ничего не найдено' : 'За этот период транзакций нет'}
              </div>
            </div>
          ) : (
            groups.map(([day, txns]) => (
              <div key={day} className="date-group">
                <div className="date-heading">{fmtDay(parseDate(txns[0].date))}</div>
                {txns.map((tx) => (
                  <div key={tx.id} className="tx-card" onClick={() => setOpenId(openId === tx.id ? null : tx.id)}>
                    <div className="tx-item">
                      <div className={`tx-icon ${tx.type}`}>
                        {tx.category_icon || TX_ICONS[tx.type] || '💸'}
                      </div>
                      <div className="tx-body">
                        <div className="tx-desc">{tx.description || tx.merchant || TX_LABELS[tx.type] || 'Транзакция'}</div>
                        <div className="tx-meta">
                          {[tx.category_name, fmtTime(parseDate(tx.date)),
                            tx.currency !== 'UAH' && `${fmtMoney(tx.amount)} ${tx.currency}`]
                            .filter(Boolean).join(' · ')}
                        </div>
                      </div>
                      <div className={`tx-amount ${tx.type}`}>
                        {TX_SIGNS[tx.type] || ''}{fmtMoney(uah(tx))} ₴
                      </div>
                    </div>
                    {openId === tx.id && <TxDetails tx={tx} />}
                  </div>
                ))}
              </div>
            ))
          )}
        </>
      )}
    </div>
  )
}
