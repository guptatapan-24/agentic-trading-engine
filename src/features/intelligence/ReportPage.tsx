import {useState} from 'react'
import {useQuery} from '@tanstack/react-query'
import {Link, useParams} from 'react-router-dom'
import {API_BASE_URL, ApiError} from '../../api/client'
import {EmptyState, ErrorState, PageHeader, Skeleton, TerminalPanel} from '../../components/ui'
import {intelligenceQueries} from './queries'
import type {ReportBlock} from './types'

function Block({block}: {block: ReportBlock}) {
  if (block.type === 'text') return <p>{block.text}</p>
  if (block.type === 'list') return <ul>{block.items.map((item, index) => <li key={index}>{item}</li>)}</ul>
  if (block.type === 'kv') return <dl className="detail-list">{block.rows.map((row) => <div key={row.label}><dt>{row.label}</dt><dd>{row.value}</dd></div>)}</dl>
  if (!block.rows.length) return <EmptyState title="Nothing to show" />
  return <div className="data-table-wrap"><table className="data-table">
    <thead><tr>{block.columns.map((column) => <th key={column}>{column}</th>)}</tr></thead>
    <tbody>{block.rows.map((row, index) => <tr key={index}>{row.map((cell, cellIndex) => <td key={cellIndex}>{String(cell)}</td>)}</tr>)}</tbody>
  </table></div>
}

export function ReportPage() {
  const {episodeId} = useParams()
  const id = Number(episodeId)
  const report = useQuery(intelligenceQueries.report(Number.isFinite(id) ? id : null))
  const [downloadError, setDownloadError] = useState<string | null>(null)

  async function downloadMarkdown() {
    setDownloadError(null)
    try {
      const response = await fetch(`${API_BASE_URL}/intelligence/episodes/${id}/report?format=markdown`, {credentials: 'include'})
      if (!response.ok) throw new Error(`Download failed (${response.status})`)
      const url = URL.createObjectURL(new Blob([await response.text()], {type: 'text/markdown'}))
      const link = document.createElement('a')
      link.href = url
      link.download = `trade-report-${id}.md`
      link.click()
      URL.revokeObjectURL(url)
    } catch (error) {
      setDownloadError(error instanceof Error ? error.message : 'Download failed')
    }
  }

  const denied = report.error instanceof ApiError && (report.error.status === 401 || report.error.status === 403)
  return <>
    <PageHeader eyebrow="Intelligence / Report" title={report.data?.title ?? 'Trade report'} description="Facts, parameters, predicted versus actual, and the checked model commentary for one trade."
      actions={<><Link className="button-secondary" to="/intelligence/episodes">Back to episodes</Link><button className="button-secondary" onClick={() => void downloadMarkdown()} disabled={!report.data}>Download Markdown</button></>} />
    {downloadError && <ErrorState title="Could not download" error={new Error(downloadError)} compact />}
    {denied && <ErrorState title="Staff sign-in required" error={new Error('The intelligence API is staff-only.')} />}
    {report.isError && !denied && <ErrorState title="Could not load the report" error={report.error} onRetry={() => void report.refetch()} />}
    {report.isLoading && <Skeleton lines={8} height={360} />}
    {report.data?.sections.map((section) => <TerminalPanel key={section.id} id={`intelligence-report-${section.id}`} title={section.title}>
      {section.blocks.map((block, index) => <Block key={index} block={block} />)}
    </TerminalPanel>)}
  </>
}
