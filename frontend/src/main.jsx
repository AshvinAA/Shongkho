import React, { Suspense, lazy } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, RouterProvider } from 'react-router-dom'
import { AuthProvider } from './context/AuthContext.jsx'
import App from './App.jsx'
import ProtectedRoute from './components/ProtectedRoute.jsx'
import { RoleGate } from './components/RoleGate.jsx'
import ErrorBoundary from './components/ErrorBoundary.jsx'
import PageLoading from './components/PageLoading.jsx'

// Each page is its own chunk: opening the till must not download the
// charting library that only the Analytics page uses.
const pageCode = {
  '/login': () => import('./pages/Login.jsx'),
  '/register': () => import('./pages/Register.jsx'),
  '/': () => import('./pages/Dashboard.jsx'),
  '/pos': () => import('./pages/POS.jsx'),
  '/inventory': () => import('./pages/Inventory.jsx'),
  '/sales': () => import('./pages/Sales.jsx'),
  '/customers': () => import('./pages/Customers.jsx'),
  '/staff': () => import('./pages/Staff.jsx'),
  '/chat': () => import('./pages/Chat.jsx'),
  '/profile': () => import('./pages/Profile.jsx'),
  '/analytics': () => import('./pages/Analytics.jsx'),
  '/protik': () => import('./pages/Protik.jsx'),
}
const Login = lazy(pageCode['/login'])
const Register = lazy(pageCode['/register'])
const Dashboard = lazy(pageCode['/'])
const POS = lazy(pageCode['/pos'])
const Inventory = lazy(pageCode['/inventory'])
const Sales = lazy(pageCode['/sales'])
const Customers = lazy(pageCode['/customers'])
const Staff = lazy(pageCode['/staff'])
const Chat = lazy(pageCode['/chat'])
const Profile = lazy(pageCode['/profile'])
const Analytics = lazy(pageCode['/analytics'])
const Protik = lazy(pageCode['/protik'])

import './styles.css'
import './styles.ui.css'

// After a deploy, a tab left open asks for chunk files that no longer
// exist. Reload once to pick up the new build (at most once a minute, so a
// real outage shows the error page instead of looping).
window.addEventListener('vite:preloadError', (event) => {
  try {
    const last = Number(sessionStorage.getItem('shongkho.chunkReload')) || 0
    if (Date.now() - last < 60000) return
    sessionStorage.setItem('shongkho.chunkReload', String(Date.now()))
  } catch {
    return
  }
  event.preventDefault()
  window.location.reload()
})

// Fetch the opened page's code now, while the session check is still on its
// way, instead of starting the download after it. A failure is not handled
// here: rendering the page asks again and reports it.
pageCode[window.location.pathname.replace(/\/+$/, '') || '/']?.().catch(() => {})

const router = createBrowserRouter([
  {
    path: '/login',
    element: (
      <ErrorBoundary>
        <Suspense fallback={<PageLoading />}>
          <Login />
        </Suspense>
      </ErrorBoundary>
    ),
  },
  {
    path: '/register',
    element: (
      <ErrorBoundary>
        <Suspense fallback={<PageLoading />}>
          <Register />
        </Suspense>
      </ErrorBoundary>
    ),
  },
  {
    path: '/',
    element: (
      <ProtectedRoute>
        <ErrorBoundary>
          <App />
        </ErrorBoundary>
      </ProtectedRoute>
    ),
    children: [
      { index: true, element: <Dashboard /> },
      { path: 'pos', element: <POS /> },
      { path: 'inventory', element: <Inventory /> },
      { path: 'sales', element: <Sales /> },
      {
        path: 'analytics',
        element: (
          <RoleGate allowedRoles={['owner']} fallback={<p className="muted">Owners only.</p>}>
            <Analytics />
          </RoleGate>
        ),
      },
      {
        path: 'protik',
        element: (
          <RoleGate allowedRoles={['owner']} fallback={<p className="muted">Protik is for owners.</p>}>
            <Protik />
          </RoleGate>
        ),
      },
      { path: 'customers', element: <Customers /> },
      { path: 'chat', element: <Chat /> },
      { path: 'profile', element: <Profile /> },
      {
        path: 'staff',
        element: (
          <RoleGate allowedRoles={['owner']} fallback={<p className="muted">Owners only.</p>}>
            <Staff />
          </RoleGate>
        ),
      },
    ],
  },
  { path: '*', element: <NotFound /> },
])

function NotFound() {
  return (
    <div style={{ padding: '2rem', textAlign: 'center' }}>
      <h1>404</h1>
      <p className="muted">Page not found.</p>
    </div>
  )
}

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <AuthProvider>
      <RouterProvider router={router} />
    </AuthProvider>
  </React.StrictMode>,
)
