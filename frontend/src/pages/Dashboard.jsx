import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { HandCoins, TriangleAlert } from 'lucide-react'
import { useAuth } from '../context/AuthContext.jsx'
import { RoleGate } from '../components/RoleGate.jsx'
import Avatar from '../components/Avatar.jsx'
import * as productsApi from '../api/products.js'
import * as salesApi from '../api/sales.js'
import * as employeesApi from '../api/employees.js'
import * as staffApi from '../api/staff.js'
import { fmtMoney, fmtDate, fmtDateTime, todayISO } from '../utils/format.js'

const LOW_STOCK_THRESHOLD = 5

/**
 * Owner-only metrics. Rendered through RoleGate as a COMPONENT (not inline
 * JSX) so `stats.performance` etc. are only evaluated when this actually
 * renders — inline JSX would evaluate eagerly and crash for employees,
 * whose stats never include the owner-only fields.
 */
function OwnerMetrics({ stats }) {
  return (
    <>
      <div className="stat-grid">
        <div className="card stat-card">
          <div className="stat-label">Today's Revenue</div>
          <div className="stat-value">{fmtMoney(stats.daily?.total_revenue)}</div>
          <div className="stat-sub muted">{stats.daily?.total_transactions ?? 0} transactions today</div>
        </div>
        <div className="card stat-card">
          <div className="stat-label">Today's Profit</div>
          <div className="stat-value">{fmtMoney(stats.daily?.total_profit)}</div>
          <div className="stat-sub muted">Across all staff</div>
        </div>
        <div className="card stat-card">
          <div className="stat-label">30-Day Revenue</div>
          <div className="stat-value">{fmtMoney(stats.monthly?.total_revenue)}</div>
          <div className="stat-sub muted">{stats.monthly?.total_transactions ?? 0} transactions</div>
        </div>
        <div className={`card stat-card ${stats.lowStock.length > 0 ? 'stat-warning' : ''}`}>
          <div className="stat-label">Low Stock</div>
          <div className="stat-value">{stats.lowStock.length}</div>
          <div className="stat-sub muted">
            {stats.lowStock.length > 0 ? (
              <Link to="/inventory">Restock needed →</Link>
            ) : (
              'All products healthy'
            )}
          </div>
        </div>
      </div>

      <div className="dashboard-columns">
        <div className="card">
          <div className="card-title">Top Performers (All Time)</div>
          {stats.performance?.length === 0 ? (
            <p className="muted">No employees registered yet. <Link to="/staff">Add staff →</Link></p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th>Employee</th>
                  <th>Sales</th>
                  <th>Revenue</th>
                  <th>Profit</th>
                </tr>
              </thead>
              <tbody>
                {(stats.performance ?? []).map((p) => (
                  <tr key={p.employee_id}>
                    <td>
                      <span className="table-person">
                        <Avatar user={{ name: p.employee_name }} size="xs" />
                        {p.employee_name}
                      </span>
                    </td>
                    <td>{p.total_sales}</td>
                    <td>{fmtMoney(p.total_revenue)}</td>
                    <td>{fmtMoney(p.total_profit)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        <div className="card">
          <div className="card-title">Low Stock Alert (≤ {LOW_STOCK_THRESHOLD})</div>
          {stats.lowStock.length === 0 ? (
            <p className="muted">Everything is well stocked.</p>
          ) : (
            <ul className="low-stock-list">
              {stats.lowStock.slice(0, 8).map((p) => (
                <li key={p.product_id}>
                  <span className="table-person">
                    <Avatar product={p} size="xs" />
                    {p.product_name}
                  </span>
                  <span className={`stock-chip ${p.stock_quantity === 0 ? 'stock-out' : 'stock-low'}`}>
                    {p.stock_quantity === 0 ? 'Out of stock' : `${p.stock_quantity} left`}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </>
  )
}

/**
 * Commission card — the payout policy the owner set and what it is
 * worth right now, computed live from this employee's own sales.
 * Rendered inside EmployeeMetrics (employee-only).
 */
function MyCommissionCard({ commission }) {
  if (!commission) return null
  if (!commission.active) {
    return (
      <div className="card commission-card">
        <div className="card-title"><HandCoins size={16} aria-hidden="true" /> My Commission</div>
        <p className="muted m-0">
          No commission policy yet — ask the owner to set one. You keep your
          monthly salary either way.
        </p>
      </div>
    )
  }
  return (
    <div className="card commission-card">
      <div className="card-title"><HandCoins size={16} aria-hidden="true" /> My Commission</div>
      <div className="stat-grid mb-2">
        <div className="card stat-card">
          <div className="stat-label">This month</div>
          <div className="stat-value">{fmtMoney(commission.month_commission)}</div>
          <div className="stat-sub muted">
            {commission.rate}% of {commission.basis === 'profit' ? 'your profit' : 'your revenue'}
            {' '}({fmtMoney(commission.basis === 'profit' ? commission.month_profit : commission.month_revenue)})
          </div>
        </div>
        <div className="card stat-card">
          <div className="stat-label">All-time</div>
          <div className="stat-value">{fmtMoney(commission.all_time_commission)}</div>
          <div className="stat-sub muted">
            on {fmtMoney(commission.basis === 'profit' ? commission.all_time_profit : commission.all_time_revenue)} generated
          </div>
        </div>
      </div>
      <p className="muted m-0 text-sm">
        Policy: {commission.rate}% of the {commission.basis} you generate · updates
        live as you sell.
      </p>
    </div>
  )
}

/**
 * Warnings card — the employee sees every formal warning and its reason.
 * Transparency on both sides: the owner issues, the staff can read.
 */
function MyWarningsCard({ warnings }) {
  if (!warnings || warnings.length === 0) return null
  return (
    <div className="card warn-card">
      <div className="card-title"><TriangleAlert size={15} aria-hidden="true" /> Warnings on record ({warnings.length})</div>
      <ul className="warn-list">
        {warnings.map((w) => (
          <li key={w.id} className="warn-item">
            <div className="warn-item-head">
              <strong>{fmtDateTime(w.created_at)}</strong>
              <span className="muted">by {w.issued_by_name || 'the owner'}</span>
            </div>
            <p className="warn-reason">{w.reason}</p>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** "My Store" card — where this employee works, who they work for, pay details. */
function MyStoreCard({ store }) {
  return (
    <div className="card store-card">
      <div className="card-title">🏬 My Store</div>
      <div className="store-card-body">
        <div className="store-owner">
          <Avatar user={{ name: store.owner_name, photo: store.owner_photo }} size="lg" />
          <div>
            <div className="store-name">{store.store_name || 'Store'}</div>
            <div className="muted">
              Owner: <strong>{store.owner_name || '—'}</strong>
            </div>
            {store.owner_phone && (
              <div className="muted">📞 {store.owner_phone}</div>
            )}
          </div>
        </div>

        <dl className="store-facts">
          <div className="store-fact">
            <dt>My Position</dt>
            <dd>{store.my_position || '—'}</dd>
          </div>
          <div className="store-fact">
            <dt>Monthly Salary</dt>
            <dd>{store.my_salary != null ? fmtMoney(store.my_salary) : '—'}</dd>
          </div>
          <div className="store-fact">
            <dt>Joined On</dt>
            <dd>{fmtDate(store.date_appointed)}</dd>
          </div>
          <div className="store-fact">
            <dt>Team Size</dt>
            <dd>{store.colleagues + 1} {store.colleagues === 0 ? 'person' : 'people'}</dd>
          </div>
        </dl>
      </div>
    </div>
  )
}

/** Employee-only view — same eager-evaluation rationale as OwnerMetrics. */
function EmployeeMetrics({ stats }) {
  return (
    <>
      {stats.myStore && <MyStoreCard store={stats.myStore} />}

      <MyCommissionCard commission={stats.myCommission} />
      <MyWarningsCard warnings={stats.myWarnings} />

      <div className="stat-grid">
        <div className="card stat-card">
          <div className="stat-label">My Sales Today</div>
          <div className="stat-value">{stats.todaysSales.length}</div>
          <div className="stat-sub muted">Transactions you processed</div>
        </div>
        <div className="card stat-card">
          <div className="stat-label">My Revenue Today</div>
          <div className="stat-value">{fmtMoney(stats.todayRevenue)}</div>
          <div className="stat-sub muted">Keep it up! 💪</div>
        </div>
        <div className="card stat-card">
          <div className="stat-label">All-Time Sales</div>
          <div className="stat-value">{stats.allTime?.total_sales ?? 0}</div>
          <div className="stat-sub muted">{fmtMoney(stats.allTime?.total_revenue)} earned for the store</div>
        </div>
        <div className={`card stat-card ${stats.lowStock.length > 0 ? 'stat-warning' : ''}`}>
          <div className="stat-label">Low Stock Items</div>
          <div className="stat-value">{stats.lowStock.length}</div>
          <div className="stat-sub muted">Tell the owner before they run out</div>
        </div>
      </div>

      <div className="dashboard-columns">
        <div className="card">
          <div className="card-title">Your Recent Transactions</div>
          {stats.todaysSales.length === 0 ? (
            <p className="muted">No sales today yet — <Link to="/pos">open the POS</Link> to start ringing up customers.</p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th>Txn #</th>
                  <th>Time</th>
                  <th>Payment</th>
                  <th>Total</th>
                </tr>
              </thead>
              <tbody>
                {stats.todaysSales.slice(0, 8).map((s) => (
                  <tr key={s.transaction_id}>
                    <td>#{s.transaction_id}</td>
                    <td>{String(s.time).slice(0, 5)}</td>
                    <td>{s.payment_method}</td>
                    <td>{fmtMoney(s.total_revenue)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        <div className="card">
          <div className="card-title">Low Stock To Watch (≤ {LOW_STOCK_THRESHOLD})</div>
          {stats.lowStock.length === 0 ? (
            <p className="muted">Shelves are fully stocked.</p>
          ) : (
            <ul className="low-stock-list">
              {stats.lowStock.slice(0, 8).map((p) => (
                <li key={p.product_id}>
                  <span className="table-person">
                    <Avatar product={p} size="xs" />
                    {p.product_name}
                  </span>
                  <span className={`stock-chip ${p.stock_quantity === 0 ? 'stock-out' : 'stock-low'}`}>
                    {p.stock_quantity === 0 ? 'Out of stock' : `${p.stock_quantity} left`}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </>
  )
}

/** Landing page with summary statistics, tailored per role. */
export default function Dashboard() {
  const { user } = useAuth()
  const role = user?.role
  const [stats, setStats] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    let cancelled = false

    async function load() {
      setError(null)
      try {
        // Everything a role needs goes out at once, so the page waits for
        // the slowest request instead of for their sum.
        const isOwner = role === 'owner'
        const isEmployee = role === 'employee'
        const none = Promise.resolve(null)
        const [
          products, daily, monthly, performance,
          sales, myStore, allTime, myCommission, myWarnings,
        ] = await Promise.all([
          productsApi.listProducts({ limit: 1000 }),
          isOwner ? salesApi.getSalesReport('daily') : none,
          isOwner ? salesApi.getSalesReport('monthly') : none,
          isOwner ? employeesApi.getPerformance({ limit: 100 }) : none,
          isEmployee ? salesApi.listSales({ limit: 200 }) : none,
          isEmployee ? employeesApi.getMyStore().catch(() => null) : none,
          isEmployee ? employeesApi.getMyAllTimePerformance().catch(() => null) : none,
          isEmployee ? staffApi.getMyCommission().catch(() => null) : none,
          isEmployee ? staffApi.getMyWarnings().catch(() => []) : none,
        ])
        if (!Array.isArray(products) || (isEmployee && !Array.isArray(sales))) {
          throw new Error('Unexpected server response while loading the dashboard.')
        }

        const result = {
          lowStock: products
            .filter((p) => p.stock_quantity <= LOW_STOCK_THRESHOLD)
            .sort((a, b) => a.stock_quantity - b.stock_quantity),
        }

        if (isOwner) {
          result.daily = daily
          result.monthly = monthly
          result.performance = Array.isArray(performance)
            ? performance.sort((a, b) => b.total_revenue - a.total_revenue).slice(0, 5)
            : []
        }

        if (isEmployee) {
          const today = todayISO()
          result.todaysSales = sales.filter((s) => String(s.date).slice(0, 10) === today)
          result.todayRevenue = result.todaysSales.reduce(
            (sum, s) => sum + (Number(s.total_revenue) || 0), 0)
          result.myStore = myStore
          result.allTime = allTime
          result.myCommission = myCommission
          result.myWarnings = Array.isArray(myWarnings) ? myWarnings : []
        }

        if (!cancelled) setStats(result)
      } catch (err) {
        if (!cancelled) setError(err.message)
      }
    }

    load()
    return () => {
      cancelled = true
    }
  }, [role])

  if (error) {
    return (
      <div className="page">
        <div className="alert alert-error" role="alert">
          {error}
        </div>
      </div>
    )
  }

  if (!stats) {
    return (
      <div className="page page-loading" role="status">
        <div className="spinner" />
        <p className="muted">Loading dashboard…</p>
      </div>
    )
  }

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Welcome back, {user?.name?.split(' ')[0]} 👋</h1>
          <p className="muted">
            {user?.role === 'owner' ? 'Store owner view' : 'Employee view'} ·{' '}
            {new Date().toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' })}
          </p>
        </div>
        <Link to="/pos" className="btn">
          🛒 Open POS
        </Link>
      </div>

      {/* ------------------------------------------------ */}
      {/* OWNER METRICS                                     */}
      {/* ------------------------------------------------ */}
      <RoleGate allowedRoles={['owner']}>
        <OwnerMetrics stats={stats} />
      </RoleGate>

      {/* ------------------------------------------------ */}
      {/* EMPLOYEE VIEW                                     */}
      {/* ------------------------------------------------ */}
      <RoleGate allowedRoles={['employee']}>
        <EmployeeMetrics stats={stats} />
      </RoleGate>
    </div>
  )
}
