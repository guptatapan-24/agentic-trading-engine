import {expect, test} from 'vitest'
import type {StrategyInstance} from '../src/api/types'
import {canFlatten} from '../src/features/strategies/strategyActions'

const strategy = (current_target: string | null, attributed_quantity: string) =>
  ({current_target, attributed_quantity} as unknown as StrategyInstance)

test('an option strategy holding legs can be flattened although its weight target is zero', () => {
  expect(canFlatten(strategy('0', '4'))).toBe(true)
  expect(canFlatten(strategy(null, '2'))).toBe(true)
})

test('flatten stays off for a strategy that holds nothing and targets nothing', () => {
  expect(canFlatten(strategy('0', '0'))).toBe(false)
  expect(canFlatten(strategy(null, '0'))).toBe(false)
  expect(canFlatten(strategy('0.10', '0'))).toBe(true)
})
