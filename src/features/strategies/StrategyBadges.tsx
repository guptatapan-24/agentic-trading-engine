import type {StrategyInstance, StrategyTimelineItem} from '../../api/types'
import {StatusBadge} from '../../components/ui'
import {positionTagLabel, workflowStage} from './bandView'

/** An option structure that is entered, held or exited is tagged by what it is (the backend's `position_tag`) instead
 * of LONG. The state itself stays LONG in the data: the engine only evaluates an instance in an evaluated state. Any
 * other state (PAUSED, ERROR, ...) is still shown, with the tag beside it. */
export function StateBadge({strategy}: {strategy: Pick<StrategyInstance, 'state' | 'position_tag'>}) {
  const tag = positionTagLabel(strategy.position_tag)
  if (!tag) return <StatusBadge status={strategy.state} />
  const badge = <span title={`A multi-leg structure is open (state ${strategy.state})`}><StatusBadge status={tag} tone="info" /></span>
  return strategy.state === 'LONG' ? badge : <><StatusBadge status={strategy.state} />{badge}</>
}

/** A finished workflow's last stage is labelled as the final stage, with that stage's own status, so a COMPLETED
 * workflow is not read as "FILL PROGRESS" still in progress. */
export function WorkflowStage({workflow, timeline}: {workflow: StrategyInstance['execution_workflow']; timeline: StrategyTimelineItem[]}) {
  const stage = workflowStage(workflow, timeline)
  return <div><span>{stage.label}</span><strong>{stage.value}{stage.status && <> <StatusBadge status={stage.status} /></>}</strong></div>
}
