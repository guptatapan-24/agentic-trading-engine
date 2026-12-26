import {lazy, Suspense} from 'react'
import {Navigate, Route, Routes, useLocation} from 'react-router-dom'
import {Skeleton} from '../components/ui'
import {AppShell} from '../layouts/AppShell'
import {NotFoundPage} from './NotFoundPage'
import {RequireAuth} from '../features/auth/RequireAuth'
import {LoginPage} from '../features/auth/LoginPage'

const DashboardPage = lazy(() => import('../features/dashboard/DashboardPage').then((module) => ({default: module.DashboardPage})))
const OrdersActivityPage = lazy(() => import('../features/orders/OrdersActivityPage').then((module) => ({default: module.OrdersActivityPage})))
const PortfolioPage = lazy(() => import('../features/portfolio/PortfolioPage').then((module) => ({default: module.PortfolioPage})))
const PortfolioBuilderPage = lazy(() => import('../features/portfolio-builder/PortfolioBuilderPage').then((module) => ({default: module.PortfolioBuilderPage})))
const CreateStrategyPage = lazy(() => import('../features/strategies/CreateStrategyPage').then((module) => ({default: module.CreateStrategyPage})))
const StrategiesPage = lazy(() => import('../features/strategies/StrategiesPage').then((module) => ({default: module.StrategiesPage})))
const StrategyDetailPage = lazy(() => import('../features/strategies/StrategyDetailPage').then((module) => ({default: module.StrategyDetailPage})))
const InsightsPage = lazy(() => import('../features/insights/InsightsPage').then((module) => ({default: module.InsightsPage})))
const EpisodesPage = lazy(() => import('../features/intelligence/EpisodesPage').then((module) => ({default: module.EpisodesPage})))
const LearningPage = lazy(() => import('../features/intelligence/LearningPage').then((module) => ({default: module.LearningPage})))
const LivePage = lazy(() => import('../features/intelligence/LivePage').then((module) => ({default: module.LivePage})))
const SessionsPage = lazy(() => import('../features/intelligence/SessionsPage').then((module) => ({default: module.SessionsPage})))
const AdminPage = lazy(() => import('../features/intelligence/AdminPage').then((module) => ({default: module.AdminPage})))
const ReportPage = lazy(() => import('../features/intelligence/ReportPage').then((module) => ({default: module.ReportPage})))
const ScorecardPage = lazy(() => import('../features/scorecard/ScorecardPage').then((module) => ({default: module.ScorecardPage})))
const BenchmarkPage = lazy(() => import('../features/benchmark/BenchmarkPage').then((module) => ({default: module.BenchmarkPage})))
const StrategyEnginePage = lazy(() => import('../features/strategy-engine/StrategyEnginePage').then((module) => ({default: module.StrategyEnginePage})))
const SystemPage = lazy(() => import('../features/system/SystemPage').then((module) => ({default: module.SystemPage})))
const BrokerSessionsPage = lazy(() => import('../features/broker-sessions/BrokerSessionsPage').then((module) => ({default: module.BrokerSessionsPage})))
const AgentsPage = lazy(() => import('../features/agents/AgentsPage').then((module) => ({default: module.AgentsPage})))
const BrokerConsolePage = lazy(() => import('../features/broker-console/BrokerConsolePage').then((module) => ({default: module.BrokerConsolePage})))

/** Keeps the query string (e.g. ?zerodha_login=ok&session=…) when the old IBKR path is used. */
function LegacySessionsRedirect() {
  const location = useLocation()
  return <Navigate to={{pathname: '/broker-sessions', search: location.search}} replace />
}

export function AppRoutes() {
  return <Suspense fallback={<Skeleton lines={6} height={420} />}><Routes><Route path="login" element={<LoginPage />} /><Route element={<RequireAuth><AppShell /></RequireAuth>}><Route index element={<Navigate to="/dashboard" replace />} /><Route path="dashboard" element={<DashboardPage />} /><Route path="strategies" element={<StrategiesPage />} /><Route path="strategies/new" element={<CreateStrategyPage />} /><Route path="strategies/:strategyId" element={<StrategyDetailPage />} /><Route path="portfolio-builder" element={<PortfolioBuilderPage />} /><Route path="portfolio" element={<PortfolioPage />} /><Route path="strategy-engine" element={<StrategyEnginePage />} /><Route path="trading/strategy-engine" element={<Navigate to="/strategy-engine" replace />} /><Route path="scorecard" element={<ScorecardPage />} /><Route path="trading/scorecard" element={<Navigate to="/scorecard" replace />} /><Route path="weekly-cagr" element={<BenchmarkPage />} /><Route path="activity" element={<OrdersActivityPage />} /><Route path="broker-sessions" element={<BrokerSessionsPage />} /><Route path="ibkr-sessions" element={<LegacySessionsRedirect />} /><Route path="broker-console" element={<BrokerConsolePage />} /><Route path="intelligence" element={<Navigate to="/intelligence/insights" replace />} /><Route path="intelligence/insights" element={<InsightsPage />} /><Route path="intelligence/episodes" element={<EpisodesPage />} /><Route path="intelligence/episodes/:episodeId/report" element={<ReportPage />} /><Route path="intelligence/live" element={<LivePage />} /><Route path="intelligence/sessions" element={<SessionsPage />} /><Route path="intelligence/learning" element={<LearningPage />} /><Route path="intelligence/admin" element={<AdminPage />} /><Route path="agents" element={<AgentsPage />} /><Route path="system" element={<SystemPage />} /><Route path="*" element={<NotFoundPage />} /></Route></Routes></Suspense>
}
