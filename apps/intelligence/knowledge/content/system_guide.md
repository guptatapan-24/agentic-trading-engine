<!-- The assistant's system guide. Written from master_doc and checked against the code on 18 December 2026.
     One card per "## key | Title | other names". First paragraph = summary. "Link:" is optional.
     Never put in: passwords, keys, account numbers, server addresses, security setup. Numbers quoted here are checked by
     tests/intelligence/test_knowledge_content.py; change a number in the code and that test tells you to change it here. -->

## system-overview | What this system does | trading engine, finflock, platform, terminal, about the system
Finflock is an automated trading terminal. It watches live market prices, decides when a strategy should trade, checks the risk, sends the orders to the broker, and then records and reviews every result.

It mainly trades NIFTY index options through Zerodha. Today it trades in paper mode: prices are live and real, money is virtual. A trade passes through eight steps: live price, finished price bar, strategy decision, planned orders, risk checks, broker, fill, and booking. After that the Scorecard grades it and the Intelligence pages explain it.

## trade-journey | How a trade happens, step by step | life of a trade, order flow, from signal to order, how trades are placed
A trade goes from price to decision to risk check to broker. Every step is stored, so the reason for any trade can be looked up later.

1. Live prices arrive and are built into bars.
2. When a bar finishes, the strategy looks at it and decides: enter, exit or do nothing.
3. The wishes of all strategies in a portfolio are added together, so opposite wishes cancel out.
4. Each planned order gets a size and passes the risk checks.
5. Protective option legs are sent first; the legs that are sold follow only once the protection is at least 95% filled.
6. The broker fills the order, the result is booked, and the books are compared with the broker every minute.

## paper-trading | Paper trading | virtual money, demo account, finflock broker, simulated orders, is this real money
Paper trading uses live Zerodha prices but virtual money. No real order reaches the exchange.

Zerodha has no paper account, so we built one, called FinFlock Broker. It fills orders against the live order book after a short delay, charges the same fees as Zerodha, blocks margin like Zerodha, and rejects the orders Zerodha would reject. That keeps paper results honest, although real fills can still differ.
Link: /broker-console

## live-trading | Trading with real money | go live, live mode, real orders
Real-money trading is designed but locked. Nothing in this terminal can place a real order today.

Three separate locks must all be opened first: a master switch on the server, a session in live mode, and the live order component itself, which currently refuses every order. Before that, weeks of stable paper results and the exchange's rules for algorithmic trading have to be in place.

## zerodha-login | The daily Zerodha login | kite login, waiting for login, token expired, connect broker, login every morning, session disconnected
Zerodha ends every login at about 6 in the morning, so someone has to log in once each trading day. Until then nothing trades.

Open Broker Sessions, press Login with Zerodha, and enter the password and code on Zerodha's own page. Our servers never see them. The session then shows Connected, and strategies that are switched on continue with the next finished bar. Nothing has to be restarted.
Link: /broker-sessions

## market-hours | Market hours and the trading day | when does trading start, timetable, schedule of the day, open and close time
The market trades from 09:15 to 15:30 IST, Monday to Friday, except exchange holidays.

- About 06:00: yesterday's Zerodha login expires.
- Before 09:15: log in to Zerodha and check the System page.
- 09:15: strategies start looking at live bars.
- 14:30 on the day before expiry, and 14:45 on expiry day: time rules may close option trades.
- 15:30: the market closes, unfilled day orders are cancelled, and expiring options are settled.
- After the close: the Scorecard and trade reviews are made.
- 22:00: the night's option data is loaded.

## strategy-types | Which strategies exist | list of strategies, strategy library, available strategies, kinds of strategy
There are option strategies, which we mainly trade, and stock strategies.

Option strategies: Iron Condor, Iron Butterfly, Put Credit Spread, Call Credit Spread, Delta Put Credit Spread, Cash-Secured Put, Long ATM Straddle and Calendar Call. The RPS Auto Selector compares four of them and picks the best.
Stock strategies: SMA Crossover, RSI Mean Reversion, Donchian Breakout, Volatility Target Momentum and Fixed Weight Rebalance.
Link: /strategies

## iron-condor | Iron Condor | IC, condor, four legs
An Iron Condor earns money when NIFTY stays inside a range until expiry. The loss is limited.

It sells a put below the market and a call above it, and buys a further put and call as protection. You receive a premium at the start. If NIFTY ends between the two sold strikes, most of it is kept. If NIFTY moves far in either direction, the trade loses, up to a known maximum. It suits calm, sideways markets and expensive options.

## iron-butterfly | Iron Butterfly | IB, butterfly
An Iron Butterfly earns most when NIFTY ends very close to today's price. The loss is limited.

It sells a put and a call at the current price and buys protection on both sides. The premium is larger than an Iron Condor's, but the range in which it earns is narrower, so it wins less often.

## put-credit-spread | Put Credit Spread | PCS, bull put spread, sell put spread
A Put Credit Spread earns when NIFTY stays above a level. The loss is limited.

It sells a put below the market and buys a lower put as protection. It suits rising or steady markets and loses if NIFTY falls well below the sold strike.

## call-credit-spread | Call Credit Spread | CCS, bear call spread, sell call spread
A Call Credit Spread earns when NIFTY stays below a level. The loss is limited.

It sells a call above the market and buys a higher call as protection. It suits falling or steady markets and loses if NIFTY rises well above the sold strike.

## delta-put-credit-spread | Delta Put Credit Spread | delta spread, delta pcs, delta put
A Put Credit Spread that chooses its sold strike by delta, a measure of how likely the strike is to be reached, instead of by a fixed distance.

By default it sells the put with a delta near 0.20 and buys protection 100 points lower.

## cash-secured-put | Cash-Secured Put | CSP, sell put, naked put
A Cash-Secured Put sells a put and keeps enough cash aside to cover it. It earns the premium if NIFTY stays above the strike.

There is no protective leg, so a large fall can cost much more than the premium received.

## long-straddle | Long ATM Straddle | straddle, buy straddle, buy call and put
A Long Straddle buys a call and a put at the current price. It earns when NIFTY makes a big move in either direction.

The most it can lose is the premium paid. It loses when the market stays quiet, because both options lose value every day. It suits moments when options are cheap and a big move is expected.

## calendar-call | Calendar Call | calendar spread, time spread
A Calendar Call sells a near-expiry call and buys a later-expiry call at the same strike. It earns from the near option losing value faster, when NIFTY stays near the strike.

## auto-selector | RPS Auto Selector | options auto selector, automatic strategy selection, which strategy picks itself
The Auto Selector prices four structures on every check and takes the best one that passes all rules, or takes none.

It compares Iron Condor, Iron Butterfly, Put Credit Spread and Call Credit Spread. It first asks whether the market is likely to stay in a range and whether options are expensive enough to sell. Then it ranks the structures by expected result after costs compared with their largest loss.

## entry-rules | When does an option strategy enter a trade | entry conditions, why did it enter, entry decision, entry gates, entry checks
An option strategy enters only when several checks agree: NIFTY is likely to stay in range, options are expensive enough, the chance of ending beyond the break-even is acceptable, and the expected result after costs is not below its limit.

The order is: entry score (RPS), IV score, breach chance, then the checks on each structure: limited loss, expected result, largest loss, enough trading in the options, good data, and a real premium. The first check that fails stops the trade and is stored as the reason. The strategy's Overview tab shows every check as passed, refused or not reached.

## rps | RPS, the entry score | range probability score, entry score, range score, rps score, rps floor
RPS is a score from 0 to 100 for how likely NIFTY is to stay inside a range. A strategy needs at least its entry floor before it looks further.

It combines eight factors: distance from support and resistance, where open positions are concentrated, the expected move, volume, recent volatility, trend strength, how tight the price band is, and distance from the average. A factor that cannot be measured is left out and the rest are re-weighted; it is never guessed.

## iv-score | IV score | implied volatility score, are options expensive, volatility score
The IV score, 0 to 100, says whether options are expensive enough to be worth selling.

It blends five things: where implied volatility stands in its past year (rank and percentile), implied against actual volatility, the difference between near and later expiries, and the difference between puts and calls. This needs a year of option history, which the nightly data load provides.

## breach-probability | Breach chance | probability of breach, breach probability, chance of crossing the strike
The breach chance is the probability that NIFTY ends, at expiry, beyond the point where the trade starts to lose money.

It comes from 10,000 simulated endings using today's volatility. It looks at where NIFTY settles, not at whether it touches the level on the way, because the strategy holds towards expiry.

## pop-ev | Chance of profit and expected result | POP, EV, expected value, probability of profit, win probability
POP is the model's chance that a trade ends in profit. EV is the average result the model expects after costs.

A high chance of profit does not make a trade good by itself: many small wins can be wiped out by one large loss. The expected result uses how much NIFTY has actually been moving, so it shows whether the premium is really worth the risk.

## tqs | TQS, the trade quality score | trade quality, quality score, decision band, watch band
TQS is a score from 0 to 100 that ranks the structures that passed the safety checks.

It combines range, volatility, expected result, chance of profit, liquidity and cost. From it comes a band: full, half, watch or no trade. The band is advice only: it is recorded but does not block a trade or change its size.

## risk-profiles | Risk profiles | conservative, neutral, aggressive, risk profile, which profile
A risk profile sets three entry limits: the entry score floor, the IV score limit and the quality limit. It does not change the exits or the number of lots.

There are three: Conservative, Neutral and Aggressive. Conservative asks for the most expensive options, Aggressive for the least. The entry score floor is 35 for Conservative and Aggressive, and 38 for Neutral.
Link: /strategies/new

## exit-rules | When does an option trade close | exits, stop loss, profit lock, take profit, exit gate, why did it exit, giveback
Option trades that receive a premium are held towards expiry, but close early to lock in profit or stop a large loss.

In order:
- Expiry day at 14:45: close.
- Stop loss: the loss reaches half of the largest possible loss.
- Profit lock: 90% of the premium has been earned.
- The day before expiry, after 14:30: 80% has been earned.
- Giveback: after earning at least 70%, 35 points of it have been given back.
Old or frozen prices postpone the decision, unless NIFTY has moved far beyond a sold strike.

## no-trade-reasons | Why is there no trade | why didn't it trade, no entry, strategy not trading, not entering, no signal, gate failed
The usual reason is that one entry check did not pass, and doing nothing was the correct decision. The strategy's Ledger tab shows the reason for every check it made.

Common causes:
- No Zerodha login today, or the session is disconnected.
- The strategy is switched off, paused or still warming up.
- The entry score, IV score or breach chance missed its limit.
- The expected result after costs was too low.
- Last night's option data is missing.
- A kill switch is on, or our books and the broker's disagree.

## strategy-states | What the strategy states mean | warming up, flat, entry pending, paused, blocked, error, killed, disabled, waiting for live bar
A state shows what a strategy is doing now.

- Disabled: switched off.
- Activating, Subscribing, Warming up: getting ready and loading past prices.
- Ready, waiting for live bar: prepared, waiting for the next finished bar.
- Flat: running, with no position.
- Entry pending or Exit pending: orders are being worked.
- Long or Short: holding a position.
- Paused: no new trades until resumed.
- Flatten requested: closing its position.
- Killed: stopped by a kill switch.
- Blocked or Error: something needs attention; the strategy page shows the reason.

## risk-checks | Checks before every order | pre-trade risk, risk management, order rejected by risk, kill switch, position size
Every order is sized and then checked before it leaves. A check can allow it, make it smaller or refuse it.

Size: six limits are calculated and the smallest wins, including risk per trade, share of the portfolio, cash and how much the instrument trades. Checks: kill switch, broker connected, fresh price, our books match the broker, valid lot size, sold options are covered, and enough cash. A kill switch stops new orders for everything, one account, one portfolio, one strategy or one instrument.

## order-rejected | Why was an order rejected | rejected order, rejection, ffp, stale quote, insufficient funds, market closed, lot size, freeze quantity
The broker refuses orders that Zerodha would also refuse, and the Orders & Activity page shows the reason.

- Market closed: outside 09:15 to 15:30, a weekend or a holiday.
- Stale quote: no fresh price in the last 10 seconds.
- Insufficient funds: not enough free margin or cash.
- Lot size: not a whole number of lots.
- Freeze quantity: larger than the exchange allows in one order.
- Tick size or circuit limit: the price is not allowed.
Link: /activity

## margin | Margin | funds blocked, margin used, available funds, collateral, why is money blocked
Margin is money the broker sets aside while a trade is open. It is released when the trade closes.

For options we ask Zerodha's own calculator about the whole position, so protective legs lower the amount. Available funds are cash minus blocked margin.
Link: /broker-console

## charges | Fees and charges | brokerage, STT, GST, costs, commission, how much are the fees
Every order pays Zerodha's real charges: brokerage, securities transaction tax (STT), exchange fee, SEBI fee, GST and stamp duty.

Options brokerage is a flat ₹20 per executed order. STT applies when selling. Four-leg trades pay for eight orders from start to finish, so costs matter: the strategies subtract them before accepting a trade.

## expiry | Expiry and settlement | expiry day, options expire, settlement, weekly expiry
On expiry day an option ends. It is worth the amount by which it is in the money, or nothing.

Our strategies normally close at 14:45 on expiry day. A leg still open at the close is settled from NIFTY's closing price. If that closing price was never recorded, the trade's result is marked as incomplete.

## reconciliation | Do our books match the broker | reconciliation, mismatch, break, positions differ
Every minute the system compares its own positions and fills with the broker's. If they differ, new orders in that portfolio stop until it is resolved.

## data-delay | Are prices live or delayed | delayed data, real time, stale price, paper delayed data
Zerodha prices are live. Older paper trades made through IBKR used prices about 15 minutes late; those trades carry a delayed-data mark and count for less when the system learns.

## nightly-data | The nightly option data | nfo ingestion, night job, data up to date, ingestion behind, iv history
Each weekday night the system loads the day's one-minute prices of NSE index options. The IV score, the market type and backtests all depend on it.

Loading starts at 22:00 IST. If the file arrives late it keeps looking until 01:30. The System page shows whether last night arrived. If a night is missing, the IV score uses older data until the gap is filled.
Link: /system

## strategy-scorecard | Strategy Scorecard and its measures | scorecard, grades, sharpe, sortino, calmar, drawdown, profit factor, win rate
The Scorecard grades every strategy after each trading day with thirteen measures, and says whether there is enough data to trust each one.

- Sharpe: return compared with how much results swing. Higher is better; above 2 deserves a second look.
- Max drawdown: the largest fall from a high point.
- Profit factor: money won divided by money lost. Above 1.5 is healthy, below 1.2 is a warning.
- Cost drag: the share of gross profit eaten by fees.
A measure is rated only when there is enough data; for trade measures that is 20 closed trades.
Link: /scorecard

## cagr | CAGR, the yearly return | annual return, yearly return, compounded return, annualised
CAGR is the steady yearly return that would lead to the same result. It is only meaningful with about a year of results.

With fewer than 90 days it is not shown. From 90 to 349 days it is marked as low data, because a few good weeks stretched to a year look far better than they are. Absolute return, the plain gain so far, is always shown.
Link: /weekly-cagr

## backtest | Backtests | test a strategy on past data, replay, historical test, run a backtest
A backtest replays a strategy over past days using the same decision code as live trading, with realistic prices and fees.

It is for option strategies and uses one-minute option data from September 2025 onwards. Open a strategy, choose the Backtest tab, pick the dates and run it. A good backtest is not a promise: the past may not repeat, and only a limited number of market situations are covered.

## strategy-engine-v2 | Strategy Engine page | market regime engine, strategy engine v2, regime page, opportunities
The Strategy Engine page first asks what kind of market it is, then shows which strategies suit it. It was built for the earlier broker, IBKR, and does not trade through Zerodha.

## intelligence | What the Intelligence pages do | intelligence layer, ai review, trade review
Intelligence explains finished trades, watches open ones and learns from results. It only advises: it never places, changes or stops a trade.

Code calculates every number. The AI explains them and is checked: an explanation with a number that is not in our records is rejected.
Link: /intelligence/sessions

## lessons | How the system learns | learning, hypothesis, supported, established, refuted lesson, what did we learn
A lesson is a statement about our trades that can be tested, such as a condition after which trades did worse. Every new closed trade tests it again.

It starts as a hypothesis. With enough trades that agree, and after a check that it is not luck, it becomes supported, later established. If results turn against it, it is refuted. Few trades mean slow learning, and that is correct: paper trades count half.
Link: /intelligence/learning

## verdicts | What the trade verdicts mean | good trade, lucky win, unlucky loss, bad trade, process grade
A verdict judges the decision separately from the result.

- Good trade: sound decision, profit.
- Unlucky loss: sound decision, loss.
- Lucky win: weak decision, profit anyway.
- Bad trade: weak decision, loss.
A lucky win is a warning, not a success: the same decision will probably lose next time.

## market-type | Market type | regime, trending or sideways, volatile, calm market, market condition
Each trading day gets a market type from its prices: uptrend, downtrend, range, quiet range or high volatility. If the signs disagree it is called unclear.

It is calculated after the close from NIFTY's daily prices and volatility, and is used to compare how strategies did in similar markets. It never controls trading.

## portfolio-goals | Building a portfolio from a goal | portfolio construction, timeframe and risk level, asset allocation
The Portfolio Builder turns a goal, a time horizon and a risk level from 1 to 5, into a mix of stocks and cash.

Short horizons and low risk levels keep more cash. Higher risk levels allow more in one stock. It proposes a plan; nothing is bought until you apply it.
Link: /portfolio-builder

## assistant | The Assistant (chatbot) | chatbot, chat, ask a question, what can you do, help, copilot
The Assistant answers questions about our own trading system in plain words, from our records, and opens pages for you. Open it with the Ask button at the bottom right of any page.

It can tell you what we hold now, whether the broker is connected, why a strategy did or did not trade, how past trades went, how our strategies compare with NIFTY, what a strategy might make over the next days (as a range, not a prediction), which strategy type suited which market, and what a term means. It looks up the facts again for every question and shows them as cards next to the answer. It cannot place orders, change settings, start strategies or run backtests: for a backtest it opens the strategy's Backtest tab with the dates filled in, you press Run, and then it explains the result. Conversations are kept only in your browser while the page is open and are never saved. Not investment advice.
