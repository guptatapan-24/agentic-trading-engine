// One-line plain meanings for the terms used on the intelligence pages (REDESIGN_PLAN.md §8).
export const GLOSSARY: Record<string, string> = {
  'RPS': 'Entry score (0–100): is option premium rich, and is the price likely to stay in range? It must reach the entry floor.',
  'TQS': 'Trade quality score: a checklist score for how good the setup is.',
  'IV score': 'Are options expensive compared with their own history? High is good for selling.',
  'IV rank': 'Where today\'s implied volatility sits between its low and high of the past year.',
  'IV percentile': 'The share of days in the past year when implied volatility was lower than today.',
  'IV/RV': 'Implied volatility compared with actual volatility; above 1 means options are pricey.',
  'POP': 'Chance of profit: the model\'s probability that the trade ends in profit.',
  'Expected net P&L': 'The average result the model expected after costs.',
  'Breach up': 'The chance NIFTY crosses your sold call before expiry.',
  'Breach down': 'The chance NIFTY crosses your sold put before expiry.',
  'Decision band': 'The model\'s own recommendation (NO TRADE, WATCH or a sized band) and its size multiplier.',
  'Size multiplier': 'How much of the normal size the model recommended; 0 means it advised not to trade.',
  'Max profit': 'The best case for the structure held.',
  'Max loss': 'The worst case for the structure held.',
  'Slippage': 'How much worse (or better) the fill was than the expected price (100 bps = 1%).',
  'Cost bps': 'Brokerage and fees as a share of the trade (100 bps = 1%).',
  'Giveback': 'How much of the peak profit was later given back.',
  'Soft exit': 'An exit the strategy suggests but does not force.',
  'Short strike': 'A strike you sold; the trade is at risk if the price crosses it.',
  'DTE': 'Days to expiry.',
  'Mark P&L': 'What the open trade is worth now at current prices; not yet realised.',
  'Realised P&L': 'Profit or loss locked in by closed legs.',
  'Brier score': 'How far predicted chances were from what happened: 0 is perfect, 0.25 is a coin flip.',
  'q-value': 'The chance the pattern is luck, corrected for testing many ideas at once. Lower is better.',
  'Posterior': 'How likely the lesson is true given the trades so far (0 to 1).',
  'CUSUM': 'A running sum that raises an alarm when results drift away from their usual level.',
  'Bootstrap interval': 'The likely range for the true value, from resampling the trades.',
  'n': 'Number of trades behind the number. Small n means the number is mostly noise.',
  'Margin': 'How far above (+) or below (−) the required bar the score was.',
}

// Extra spellings that map to the canonical term.
const ALIASES: Record<string, string> = {
  'entry score': 'RPS', 'trade quality': 'TQS', 'iv pctile': 'IV percentile', 'iv/hv': 'IV/RV',
  'chance of profit': 'POP', 'probability of profit': 'POP', 'expected p&l': 'Expected net P&L', 'net ev': 'Expected net P&L',
  'days to expiry': 'DTE', 'days left': 'DTE', 'band': 'Decision band', 'size': 'Size multiplier', 'cost': 'Cost bps', 'costs': 'Cost bps',
  'brier': 'Brier score', 'q': 'q-value', 'interval': 'Bootstrap interval', 'p&l now': 'Mark P&L', 'open mark p&l': 'Mark P&L',
  'realized p&l': 'Realised P&L',
}

const escape = (value: string) => value.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&')

const ORDERED = [
  ...Object.keys(GLOSSARY).map((term) => [term, term] as const),
  ...Object.entries(ALIASES),
].filter(([phrase]) => phrase.length > 2)  // 'n' and 'q' match only exactly, never inside a longer label
  .sort((a, b) => b[0].length - a[0].length)

/** The glossary term a label refers to, e.g. "Entry score (RPS)" gives "RPS". */
export function findTerm(label?: string | null): string | null {
  if (!label) return null
  const lower = label.trim().toLowerCase()
  const exact = Object.keys(GLOSSARY).find((term) => term.toLowerCase() === lower) ?? ALIASES[lower]
  if (exact) return exact
  for (const [phrase, term] of ORDERED) {
    if (new RegExp(`(^|[^a-z0-9])${escape(phrase.toLowerCase())}($|[^a-z0-9])`).test(lower)) return term
  }
  return null
}

export function meaning(term?: string | null): string | null {
  const key = findTerm(term)
  return key ? GLOSSARY[key] : null
}
