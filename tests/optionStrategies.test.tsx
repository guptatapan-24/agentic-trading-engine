import {render, screen} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'

import type {StrategyInstance} from '../src/api/types'
import {OptionExecutionPanel} from '../src/features/strategies/StrategyDetailPage'


test('renders the audited automatic option structure and exact IBKR legs', () => {
  const strategy = {
    option_execution: {
      model_version: 'rps-v2-daily-atr075',
      selection_provider: 'IBKR',
      status: 'ENTRY_PENDING',
      selected_strategy: 'IRON_CONDOR',
      entry_score: '78.25',
      entry_score_scale: '100',
      entry_score_weights: {distance_sr: '18', oi_structure: '17'},
      entry_score_components: {distance_sr: '100', oi_structure: null},
      observed_at: '2026-09-01T09:30:00Z',
      expiration: '2026-09-24',
      atr_reference: '22000',
      atr_value: '1000',
      atr_multiplier: '0.75',
      atr_support: '21250',
      atr_resistance: '22750',
      oi_support: '21400',
      oi_resistance: '22600',
      spot: '22000',
      candidate_rankings: [],
      legs: [{
        instrument_id: 71,
        symbol: 'NIFTY26SEP21300PE',
        conid: 930001,
        role: 'long_put',
        side: 'BUY',
        quantity: '1',
        right: 'P',
        strike: '21300',
        expiration: '2026-09-24',
        multiplier: '50',
        dhan_oi: 5000,
      }],
    },
  } as unknown as StrategyInstance

  render(<MemoryRouter><OptionExecutionPanel strategy={strategy} /></MemoryRouter>)

  expect(screen.getByText('Automatic option execution')).toBeInTheDocument()
  expect(screen.getByText('IRON CONDOR')).toBeInTheDocument()
  expect(screen.getByText('78.25 / 100')).toBeInTheDocument()
  // The boundary is the prior completed *daily* close, not a weekly one, and
  // the multiplier is read from the payload rather than written into the copy.
  expect(screen.getByText('Prior completed daily close ± 0.75 × Wilder ATR(14)')).toBeInTheDocument()
  expect(screen.getByText(/IBKR conId 930001/)).toHaveTextContent('OI 5000')
  expect(screen.getByLabelText('Selected option legs')).toHaveTextContent('long put')
  // A factor with no reading is reported as unmeasurable; scoring it zero
  // would quietly dock every candidate the same amount.
  expect(screen.getByText('RPS factors')).toBeInTheDocument()
  expect(screen.getByText('not measurable')).toBeInTheDocument()
})


test('shows which gate refused the entry and on what number', () => {
  const strategy = {
    option_execution: {
      model_version: 'rps-v2-daily-atr075',
      status: 'FLAT',
      selected_strategy: null,
      entry_score: '66.36',
      entry_score_scale: '100',
      entry_score_weights: {distance_sr: '18'},
      entry_signal: {
        entry_allowed: false,
        score: '40.99',
        iv_rank: '10.26',
        iv_percentile: '21.43',
        iv_rank_source: 'RPS_WARMUP',
        reasons: ['IV score 40.99 below 60.00'],
      },
      selection_evidence: {
        reason: 'No structure passed the approved range/IV/breach entry gate',
        unavailable_inputs: ['event_risk'],
        rankings: [
          {strategy_key: 'IRON_CONDOR', eligible: false, rejection_reason: 'IV score 40.99 below 60.00', pop: '0.72'},
          {strategy_key: 'PUT_CREDIT_SPREAD', eligible: false, rejection_reason: 'IV score 40.99 below 60.00'},
        ],
      },
      atr_multiplier: '0.75',
      candidate_rankings: [],
      legs: [],
    },
  } as unknown as StrategyInstance

  render(<MemoryRouter><OptionExecutionPanel strategy={strategy} /></MemoryRouter>)

  expect(screen.getByText('Entry gate')).toBeInTheDocument()
  expect(screen.getAllByText('IV score 40.99 below 60.00').length).toBeGreaterThan(0)
  expect(screen.getByText('Candidate structures')).toBeInTheDocument()
  expect(screen.getByText('IRON CONDOR')).toBeInTheDocument()
  expect(screen.getByText(/event_risk/)).toBeInTheDocument()
})


test('renders the pre-entry option state without pretending boundaries exist', () => {
  const strategy = {
    option_execution: {
      model_version: null,
      status: 'WAITING_FOR_OPTION_QUOTES',
      readiness_reason: 'Selected contracts are waiting for fresh executable IBKR quotes',
      selected_strategy: null,
      entry_score: null,
      entry_score_scale: '100',
      entry_score_weights: {atr_range: '50', oi_structure: '50'},
      observed_at: null,
      expiration: null,
      atr_reference: null,
      atr_value: null,
      atr_multiplier: '0.75',
      atr_support: null,
      atr_resistance: null,
      oi_support: null,
      oi_resistance: null,
      spot: null,
      candidate_rankings: [],
      legs: [],
    },
  } as unknown as StrategyInstance

  render(<MemoryRouter><OptionExecutionPanel strategy={strategy} /></MemoryRouter>)

  expect(screen.getByText('Waiting for entry')).toBeInTheDocument()
  expect(screen.getByText('Selected contracts are waiting for fresh executable IBKR quotes')).toBeInTheDocument()
  expect(screen.getByText('No contracts selected yet')).toBeInTheDocument()
  expect(screen.getByText('Not selected')).toBeInTheDocument()
})
