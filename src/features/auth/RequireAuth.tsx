import {useEffect, type ReactNode} from 'react'
import {useQuery, useQueryClient} from '@tanstack/react-query'
import {Navigate, useLocation} from 'react-router-dom'
import {Skeleton} from '../../components/ui'
import {AUTH_REQUIRED_EVENT, authSessionQuery} from './session'

/** Shows the workspace only to a logged-in account; everyone else goes to /login. */
export function RequireAuth({children}: {children: ReactNode}) {
  const location = useLocation()
  const queryClient = useQueryClient()
  const session = useQuery(authSessionQuery())

  useEffect(() => {
    const onAuthRequired = () => void queryClient.invalidateQueries({queryKey: ['auth-session']})
    window.addEventListener(AUTH_REQUIRED_EVENT, onAuthRequired)
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, onAuthRequired)
  }, [queryClient])

  if (session.isPending) return <div className="auth-loading"><Skeleton lines={4} height={240} /></div>
  if (!session.data?.is_authenticated) {
    const from = `${location.pathname}${location.search}`
    return <Navigate to="/login" replace state={{from}} />
  }
  return <>{children}</>
}
