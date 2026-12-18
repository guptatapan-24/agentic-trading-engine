import {useQuery} from '@tanstack/react-query'
import {NavLink} from 'react-router-dom'
import {adminQueries} from './admin'
import {AdminSignIn} from './AdminSignIn'
import './intelligence.css'

// Sub-navigation shared by the intelligence pages (one sidebar item, several views). Routes are unchanged:
// "Today" is the former Sessions page and "Trades" the former Trade episodes page.
export function IntelligenceTabs() {
  const admin = useQuery(adminQueries.status())
  const link = ({isActive}: {isActive: boolean}) => (isActive ? 'active' : '')
  return <div className="intel-tabs-row">
    <div className="tabs" role="tablist" aria-label="Intelligence views">
      <NavLink to="/intelligence/insights" className={link} role="tab">Insights</NavLink>
      <NavLink to="/intelligence/sessions" className={link} role="tab">Today</NavLink>
      <NavLink to="/intelligence/episodes" className={link} role="tab">Trades</NavLink>
      <NavLink to="/intelligence/live" className={link} role="tab">Live</NavLink>
      <NavLink to="/intelligence/learning" className={link} role="tab">Learning</NavLink>
      {admin.data?.signed_in && <NavLink to="/intelligence/admin" className={link} role="tab">Monitoring</NavLink>}
    </div>
    <AdminSignIn />
  </div>
}
