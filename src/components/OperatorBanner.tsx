import {useQuery} from '@tanstack/react-query'
import {AlertTriangle, OctagonAlert} from 'lucide-react'
import {Link} from 'react-router-dom'
import {queries} from '../api/queries'

// Alerts the operator must act on. CRITICAL cannot be dismissed; it clears when the backend stops reporting it.
export function OperatorBanner() {
  const alerts = useQuery(queries.operatorAlerts())
  const items = alerts.data ?? []
  if (!items.length) return null
  const critical = items.filter((item) => item.severity === 'CRITICAL')
  const warnings = items.filter((item) => item.severity !== 'CRITICAL')
  const render = (list: typeof items, level: 'critical' | 'warning') => list.length > 0 && (
    <div className={`operator-banner operator-banner-${level}`} role={level === 'critical' ? 'alert' : 'status'}>
      {level === 'critical' ? <OctagonAlert size={16} aria-hidden /> : <AlertTriangle size={16} aria-hidden />}
      <ul>
        {list.map((item) => (
          <li key={item.code}>
            <strong>{item.title}</strong> <span>{item.detail}</span>
            {item.code === 'BROKER_LOGIN_REQUIRED' && <> <Link to="/broker-sessions">Open Broker Sessions</Link></>}
          </li>
        ))}
      </ul>
    </div>
  )
  return <div className="operator-banners">{render(critical, 'critical')}{render(warnings, 'warning')}</div>
}
