import type {ReactNode} from 'react'
import Tooltip from '@mui/material/Tooltip'
import {GLOSSARY, findTerm} from './glossary'
import './intelligence.css'

/** A term with a hover / focus tooltip giving its one-line meaning. Renders plain text when the term is unknown. */
export function Term({term, children}: {term: string; children?: ReactNode}) {
  const key = findTerm(term)
  const content = children ?? term
  if (!key) return <>{content}</>
  return <Tooltip title={GLOSSARY[key]} arrow enterTouchDelay={0}>
    <span className="intel-term" tabIndex={0} data-term={key}>{content}</span>
  </Tooltip>
}
