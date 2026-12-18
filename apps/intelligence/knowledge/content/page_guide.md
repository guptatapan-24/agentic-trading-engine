<!-- Page guide: one card per screen. Every link is checked against the website's routes by the tests. -->

## page-dashboard | Dashboard page | home page, overview, main screen, start page
The first screen after login: portfolios, broker sessions, profit and loss, and recent activity at a glance.
Link: /dashboard

## page-strategies | Strategies page | strategy list, my strategies, all strategies, running strategies
Lists every strategy you have set up, with its state, mode, last signal and profit or loss. Open one to see its details.
Link: /strategies

## page-create-strategy | Create Strategy page | new strategy, add a strategy, set up a strategy, start a strategy
A five-step form to set up a strategy: instrument, strategy type, settings and risk profile, portfolio and mode, then a review. Nothing is saved before the last step.
Link: /strategies/new

## page-strategy-detail | Strategy details page | strategy overview tab, ledger tab, chart tab, configuration tab, decision ledger
Everything about one strategy. Open it from the Strategies page.

Tabs: Overview (live figures and the latest entry decision), Ledger (every decision with its reason), Chart (price with entries and exits), Activity (orders and fills), Backtest (test it on past days), Configuration (settings and their history) and Advanced (technical records).
Link: /strategies

## page-portfolio-builder | Portfolio Builder page | build portfolio, goal portfolio
Build a stock portfolio from a goal and a risk level, look at the proposal, and apply it.
Link: /portfolio-builder

## page-portfolio | Portfolio page | holdings, positions page, my positions, open positions, allocation
Shows the positions, cash, allocation and profit or loss of the selected portfolio.
Link: /portfolio

## page-strategy-engine | Strategy Engine page | regime screen, opportunities screen
Shows the market regime, the strategy library and today's opportunities of the earlier strategy engine.
Link: /strategy-engine

## page-scorecard | Strategy Scorecard page | scorecard screen, performance grades, strategy performance page
Daily grades for every strategy: return, drawdown, Sharpe, win rate, costs, and how far each number can be trusted.
Link: /scorecard

## page-weekly-cagr | Weekly CAGR page | weekly return page, compare with nifty, benchmark page
Compares the weekly and yearly growth of our strategies with the market.
Link: /weekly-cagr

## page-activity | Orders & Activity page | orders page, order history, fills, trades list, manual order, cancel order
Every order and fill with its status and reason. A manual order can be placed or cancelled here; it passes the same risk checks.
Link: /activity

## page-broker-sessions | Broker Sessions page | connect zerodha, broker login page, sessions screen
Create and manage the connection to the broker. The daily Login with Zerodha button is here.
Link: /broker-sessions

## page-broker-console | Broker Console page | paper account page, account balance, cash and margin page, add capital, reset account
The paper account: cash, margin, available funds, profit and loss, charges and every cash entry. Virtual money can be added or the account reset here.
Link: /broker-console

## page-insights | Insights page | insights screen, morning insight, week ahead, strategy outlook, ideas page, today's ideas, our track record
The first page of Intelligence: the main point of today, what needs attention, the market, a rough range for the week, how each strategy fits, at most two ideas, and how often our forecasts were right.
Link: /intelligence/insights

## page-intelligence-today | Intelligence: Today page | daily report, today's report, what happened today, day summary
What happened in a trading day: what went well, what went badly and why, and the news that mattered. It can be downloaded.
Link: /intelligence/sessions

## page-intelligence-trades | Intelligence: Trades page | trade reviews, trade reviews page, past trades, closed trades, trade history, episodes
Every trade from entry to exit, with its result, verdict and explanation. Each one opens a full report.
Link: /intelligence/episodes

## page-intelligence-live | Intelligence: Live page | open trades monitor, live alerts, watch open trade
Open trades as they run: current result, distance to the sold strikes and alerts.
Link: /intelligence/live

## page-intelligence-learning | Intelligence: Learning page | lessons page, weekly review page, what the system learned
Lessons, performance by strategy, weekly reviews and experiments, with the number of trades behind each one.
Link: /intelligence/learning

## page-system | System page | system health, status page, is everything working, data status, ingestion status
Shows whether every part of the system is working, and whether last night's option data arrived.
Link: /system
