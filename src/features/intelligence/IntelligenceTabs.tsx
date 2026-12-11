import {NavLink} from 'react-router-dom'

// Sub-navigation shared by the intelligence pages (one sidebar item, several views). Routes are unchanged:
// "Today" is the former Sessions page and "Trades" the former Trade episodes page.
export function IntelligenceTabs() {
  const link = ({isActive}: {isActive: boolean}) => (isActive ? 'active' : '')
  return <div className="tabs" role="tablist" aria-label="Intelligence views">
    <NavLink to="/intelligence/sessions" className={link} role="tab">Today</NavLink>
    <NavLink to="/intelligence/episodes" className={link} role="tab">Trades</NavLink>
    <NavLink to="/intelligence/live" className={link} role="tab">Live</NavLink>
    <NavLink to="/intelligence/learning" className={link} role="tab">Learning</NavLink>
  </div>
}
