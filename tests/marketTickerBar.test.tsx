import {render, screen} from '@testing-library/react'
import {describe, expect, test} from 'vitest'
import type {Position} from '../src/api/types'
import {MarketTickerBar} from '../src/components/terminal/MarketTickerBar'

function position(symbol: string, quantity: string): Position {
  return {
    id: Math.floor(Math.random() * 1e6), portfolio_id: 1, portfolio: 'Paper', account_id: 'Z1', instrument_id: 1,
    symbol, asset_class: 'OPT', currency: 'INR', quantity, average_cost: '10', market_price: '10',
    market_value: '0', updated_at: '2026-12-24T10:00:00+05:30',
  }
}

describe('MarketTickerBar held list', () => {
  test('lists open positions only, not closed or expired ones', () => {
    render(<MarketTickerBar account={null} portfolio={null} positions={[
      position('NIFTY26D0825800CE', '0'), position('NIFTY26DEC25400PE', '-65'), position('NIFTY26DEC25300CE', '65'),
      position('NIFTY26D1526150CE', '0.0000'),
    ]} />)
    expect(screen.getByText('NIFTY26DEC25400PE / NIFTY26DEC25300CE')).toBeInTheDocument()
  })

  test('says no positions when everything is closed', () => {
    render(<MarketTickerBar account={null} portfolio={null} positions={[position('NIFTY26D2225800PE', '0')]} />)
    expect(screen.getByText('No positions')).toBeInTheDocument()
  })
})
