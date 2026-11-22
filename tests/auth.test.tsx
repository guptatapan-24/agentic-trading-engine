import {render, screen, waitFor} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import App from '../src/App'
import {queryClient} from '../src/app/queryClient'

let authenticated = false
let calls: Array<{path: string; method: string; body: Record<string, unknown>}> = []

function apiPath(input: string) {
  const url = new URL(input, 'http://localhost')
  return (url.pathname.split('/api/v1/')[1] || '').replace(/\/$/, '')
}

const envelope = (data: unknown, status = 200, error: unknown = null) =>
  ({ok: status < 400, status, json: async () => ({ok: error === null, data: error === null ? data : null, error, meta: {}})}) as Response

beforeEach(() => {
  authenticated = false
  calls = []
  queryClient.clear()
  window.history.replaceState({}, '', '/strategy-engine')
  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = apiPath(String(input))
    const method = init?.method || 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : {}
    calls.push({path, method, body})
    if (path === 'auth/session' && method === 'GET') return envelope({is_authenticated: authenticated, is_admin: false, username: authenticated ? 'desk' : ''})
    if (path === 'auth/session' && method === 'POST') {
      if (body.password !== 'Station-Pass-2026') return envelope(null, 401, {code: 'AUTHENTICATION_FAILED', message: 'Invalid username or password', details: {}})
      authenticated = true
      return envelope({is_authenticated: true, is_admin: false, username: body.username})
    }
    if (path === 'auth/signup' && method === 'POST') {
      if (String(body.password).length < 8) return envelope(null, 400, {code: 'INVALID_SIGNUP', message: 'Please fix the highlighted fields', details: {password: ['This password is too short.']}})
      authenticated = true
      return envelope({is_authenticated: true, is_admin: false, username: body.username}, 201)
    }
    if (path === 'auth/session' && method === 'DELETE') {
      authenticated = false
      return envelope({is_authenticated: false, is_admin: false, username: ''})
    }
    if (!authenticated) return envelope(null, 401, {code: 'AUTHENTICATION_REQUIRED', message: 'Log in', details: {}})
    return envelope([])
  }))
})

test('an anonymous visitor sees the login page with the station features', async () => {
  render(<App />)
  expect(await screen.findByRole('heading', {name: 'Finflock Trading Station'})).toBeInTheDocument()
  expect(screen.getByRole('heading', {name: 'Welcome back'})).toBeInTheDocument()
  for (const feature of ['Strategy Engine', 'Profit Engine', 'Macro Regime', 'Intelligence Layer', 'Risk & Exit Gate', 'IBKR Execution']) {
    expect(screen.getByRole('heading', {name: feature})).toBeInTheDocument()
  }
  expect(window.location.pathname).toBe('/login')
})

test('a wrong password shows the backend message and stays on login', async () => {
  render(<App />)
  await userEvent.type(await screen.findByLabelText('Username'), 'desk')
  await userEvent.type(screen.getByLabelText('Password'), 'wrong-pass')
  await userEvent.click(screen.getByRole('button', {name: 'Log in'}))
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid username or password')
  expect(window.location.pathname).toBe('/login')
})

test('logging in returns to the page the visitor asked for', async () => {
  render(<App />)
  await userEvent.type(await screen.findByLabelText('Username'), 'desk')
  await userEvent.type(screen.getByLabelText('Password'), 'Station-Pass-2026')
  await userEvent.click(screen.getByRole('button', {name: 'Log in'}))
  await waitFor(() => expect(window.location.pathname).toBe('/strategy-engine'))
  expect(calls.some((call) => call.path === 'auth/session' && call.method === 'POST' && call.body.username === 'desk')).toBe(true)
  expect(await screen.findByRole('button', {name: 'Log out'})).toBeInTheDocument()
})

test('sign-up checks matching passwords and shows field errors from the backend', async () => {
  render(<App />)
  await userEvent.click(await screen.findByRole('tab', {name: 'Sign up'}))
  await userEvent.type(screen.getByLabelText('Username'), 'newdesk')
  await userEvent.type(screen.getByLabelText('Password'), 'short')
  await userEvent.type(screen.getByLabelText('Confirm password'), 'other')
  await userEvent.click(screen.getByRole('button', {name: 'Create account'}))
  expect(await screen.findByRole('alert')).toHaveTextContent('The two passwords do not match.')
  expect(calls.some((call) => call.path === 'auth/signup')).toBe(false)

  await userEvent.clear(screen.getByLabelText('Confirm password'))
  await userEvent.type(screen.getByLabelText('Confirm password'), 'short')
  await userEvent.click(screen.getByRole('button', {name: 'Create account'}))
  expect(await screen.findByText('This password is too short.')).toBeInTheDocument()
})

test('log out returns to the login page', async () => {
  authenticated = true
  window.history.replaceState({}, '', '/dashboard')
  render(<App />)
  await userEvent.click(await screen.findByRole('button', {name: 'Log out'}))
  await waitFor(() => expect(window.location.pathname).toBe('/login'))
  expect(calls.some((call) => call.path === 'auth/session' && call.method === 'DELETE')).toBe(true)
})
