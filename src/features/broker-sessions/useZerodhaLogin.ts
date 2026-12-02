import {useMutation} from '@tanstack/react-query'
import {brokerSessionCommands} from '../../api/queries'

/** Browser navigation, behind an object so tests can observe it (jsdom cannot navigate). */
export const browserNavigation = {
  assign: (url: string) => window.location.assign(url),
}

/** Asks the Backend for the Kite login URL of a session and sends the browser there. */
export function useZerodhaLogin() {
  return useMutation({
    mutationFn: async (sessionId: string) => {
      const {login_url: loginUrl} = await brokerSessionCommands.zerodhaLoginUrl(sessionId)
      if (!/^https:\/\//i.test(loginUrl || '')) throw new Error('The Backend returned an invalid Zerodha login URL.')
      browserNavigation.assign(loginUrl)
      return loginUrl
    },
  })
}
