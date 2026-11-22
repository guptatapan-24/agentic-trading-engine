import {queryOptions} from '@tanstack/react-query'
import {request} from '../../api/client'

export interface AuthSession {
  is_authenticated: boolean
  is_admin: boolean
  username: string
}

/** Fired by the API client when the backend answers 401 AUTHENTICATION_REQUIRED. */
export const AUTH_REQUIRED_EVENT = 'finflock:auth-required'

export const authSessionQuery = () => queryOptions({
  queryKey: ['auth-session'],
  queryFn: () => request<AuthSession>('auth/session/'),
  staleTime: 60_000,
  retry: 1,
})

export function logIn(username: string, password: string) {
  return request<AuthSession>('auth/session/', {method: 'POST', body: JSON.stringify({username, password})})
}

export function signUp(username: string, email: string, password: string) {
  return request<AuthSession>('auth/signup/', {method: 'POST', body: JSON.stringify({username, email, password})})
}

export function logOut() {
  return request<AuthSession>('auth/session/', {method: 'DELETE'})
}
