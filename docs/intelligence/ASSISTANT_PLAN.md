# Intelligence v2: final plan

Status: **approved by the CEO on 17 December 2026**, including sending trading data to DeepSeek. Build progress is in `PROGRESS.md`.

**Provider change (17 December 2026):** the company is moving from the QCH gateway to REM AI (`https://ai.remplatforms.com/v1/chat/completions`, OpenAI-compatible, one model named `remai`). By the CEO's instruction this switch is the **last step** of the build. Everything before it must stay independent of the provider. Before the switch, check: JSON answers, tool calls, streaming, input size, rate limits, cost reporting, and where REM AI sends and keeps data. The DeepSeek approval above does not by itself cover a different provider. The key is set only as a server setting, never in a file. Where this plan says QCH or names a DeepSeek model, read it as "until the switch".

## 1. What we are building

Today the intelligence layer explains trades after they close. Version 2 turns it into one system that knows our platform, our history and the current market, and tells us what matters.

| # | Feature | What you get |
|---|---|---|
| 1 | **Knowledge base** | Organised knowledge about our system, strategies, market history and lessons |
| 2 | **Morning insight** | Every trading morning: the market, our positions, a rough week ahead and ideas |
| 3 | **Forecasts and ML** | "How much could this strategy make?", answered as a range. ML trains in the background and unlocks itself when it is good enough |
| 4 | **Strategy ideas** | "This market suits X, and you don't have one", with a button to create it |
| 5 | **Chatbot** | Ask anything about the past, present or possible future, and open the right page |
| 6 | **Teach** | Give it our trading knowledge; it saves rules and tests ideas |
| 7 | **Knowledge Keeper and admin panel** | One agent that keeps the knowledge clean, and one panel to monitor the AI |

**Everyone who logs in gets features 1 to 6.** The admin account only adds monitoring.

**We add to the existing intelligence layer and do not rebuild it.** Trade reviews, lessons, live monitor, reports and the daily brief keep working as they do today.

The chatbot is only one way in. Features 1 to 4 work without it.

### Rules that do not change

- It never places or cancels orders, and never changes a strategy. A person does that on the normal page.
- **Code calculates every number. The AI only chooses, explains and words them.**
- If AI fails, trading and every normal page keep working.
- If data is missing or old, it says so. It never fills the gap with a guess.

---

## 2. What the review found

Checked in the code on 17 December 2026. The live database was not read.

### What we can reuse

| Already built | Used for |
|---|---|
| Trade reviews, trade story, lessons, what-if checks | "Why did it win or lose?" |
| Backtest with real charges, about 15 months of option history (from 3 Sep 2025, growing every day) | Past performance and forecasts |
| Nightly replay (backtest compared with live) | How far a backtest can be trusted |
| Scorecard and Weekly CAGR against NIFTY | Track record and growth |
| Pre-open daily brief (events, news, open positions) | Base of the morning insight |
| Strategy and market-type matrix in Strategy Engine | Which strategy suits which market |
| `master_doc/content`: 13 chapters, about 32,000 words | Source for the system guide |
| AI connection with lookups and streaming | Chatbot |
| Number checking (`grounding.py`) | Stops invented figures |

### Problems that shape this plan

| # | Finding | Effect |
|---|---|---|
| 1 | **The Strategy Engine's market type ("regime") needs IBKR.** Our own documentation says it is not available on Zerodha | We must work out the market type from our own data (section 4) |
| 2 | **The Backtest page needs an existing option strategy**, but the replay code underneath does not | We can test new ideas, and study past results, without creating strategies. Options only, as far back as our history goes |
| 3 | **There are few closed trades** | Forecasts must lean on backtests and show wide ranges |
| 4 | **Chat calls skip the AI budget and cost log** | Fix before any chat is switched on |
| 5 | **$5.97 of $7.66 (9-17 Dec) is under model names our settings do not use** | Find the source first. See section 9 |
| 6 | **Everyone shares the same data and access** | Kept as it is. We only add an admin panel |
| 7 | **Project rules ask for company approval before trading data goes to DeepSeek** | Given by the CEO on 17 December 2026 |

---

## 3. The whole system

```mermaid
flowchart TB
    subgraph SRC["Our data"]
        A1["Orders, positions, broker"]
        A2["Strategies and signals"]
        A3["Scorecard, CAGR, backtests"]
        A4["Option history, news, events"]
        A5["Trade reviews, lessons"]
    end
    subgraph KB["Knowledge base (organised, refreshed by code)"]
        K1["System guide"]
        K2["Page guide"]
        K3["Strategy cards"]
        K4["Market memory"]
        K5["Lessons and house rules"]
    end
    subgraph CALC["Calculators (no AI)"]
        C1["Market type"]
        C2["Forecast"]
        C3["Strategy fit"]
        C4["Why no trade?"]
        C5["ML models, locked until proven"]
    end
    CB["Assistant and context builder: only what is needed, within a size limit"]
    KK["Knowledge Keeper agent: cleans, updates, archives"]
    AI["AI model through the QCH gateway"]
    CHK["Checker: numbers, sources, wording"]
    subgraph OUT["What you see"]
        O1["Morning insight"]
        O2["Chatbot"]
        O3["Trade reviews"]
        O4["Admin panel"]
    end
    SRC --> KB
    KK --> KB
    KK -- "activity" --> O4
    SRC --> CALC
    SRC -- "live lookups" --> CB
    KB --> CB
    CALC --> CB
    CB --> AI --> CHK
    CHK --> O1
    CHK --> O2
    CHK --> O3
    AI -- "cost log" --> O4
```

The important part is the **context builder**. The AI never receives a dump of the database. It gets a small, labelled pack made for that one question.

---

## 4. Knowledge base

### Two kinds of information, kept apart

| Kind | Examples | How the AI gets it |
|---|---|---|
| **Stable knowledge** | What an Iron Condor is, what TQS means, our rules | Read from the knowledge base |
| **Live facts** | Positions, P&L, broker status | Looked up at that moment, never stored as knowledge |

Mixing them is how assistants end up quoting yesterday's position as today's.

### The five shelves

| Shelf | Contents | Built from | Refreshed |
|---|---|---|---|
| **System guide** | How each part works, in plain words, plus the meaning of every term | `master_doc/content`, `METRICS.md`, the screen glossary | With each release |
| **Page guide** | Every page, what it shows, its link | Website routes | With each release |
| **Strategy cards** | One page per strategy: purpose, settings, track record, backtest, CAGR, fit by market type, known problems, lessons | Database | Nightly, and after a trade closes |
| **Market memory** | One row per trading day: trend, volatility, IV rank, events, market type, how our strategies did | Nightly option history, news, session records | Nightly |
| **Lessons and house rules** | Tested lessons, our rules, background facts | Learning system, Teach | Immediately |

**Every card has** a title, a short summary, details, a source, an "as of" time and a size. The summary is used first; details are added only if needed.

**Leave out:** passwords, keys, account numbers, security setup, server details, and documentation that no longer matches the code. The master document also describes retired IBKR parts, so each chapter is reviewed before it goes in.

**How it finds the right card:** by strategy, page or term name first, then weighted word search over the cards. The material is small and well named, so we do not need a vector database now. We add one only if the test questions show search is missing things.

### It knows every trade, without reading every trade

An AI can read only so much at once. Give it 500 trades and it forgets some and mixes up others. So it works in three levels:

| Level | Contents | When used |
|---|---|---|
| **1. Summary** | One card per strategy: all its trades added up by code, plus what they show | Most questions |
| **2. Trade line** | One short line per trade: dates, result, reason, market type, grade | "Show my losing trades in November" |
| **3. Full trade** | The complete story, legs, review and lessons | "Why did this one lose?" |

Code searches, counts and adds up **all** trades in the database. The AI receives the answer, not the pile. The thousandth trade is as easy to find as the first.

### Clean data first

Before a trade or a market day enters the knowledge base, code checks it:

| Check | If it fails |
|---|---|
| Profit and loss matches the fills | Kept out and reported |
| Duplicate trade or news story | Merged |
| Result estimated because a closing fill is missing | Marked "estimated", left out of forecasts |
| Delayed prices, manual orders, missing inputs | Tagged, and counted at lower weight |
| Paper, live and backtest results | Always kept apart |
| Different currencies | Never added together |

### Keeping it clean automatically

The **Knowledge Keeper** agent runs every night after the data load.

| Information | What happens over time |
|---|---|
| Trades, reviews and lessons | **Never deleted.** Always searchable |
| Daily market rows | Kept in full. Older months also get a summary |
| News | Important items linked to trades are kept. The rest expire after 120 days, as today |
| Deleted or unused strategies | Moved to the archive, out of normal answers |
| Cards that no longer match the system | Rebuilt from the source |
| Rejected or outdated lessons | Archived with the reason |
| Two items that disagree | Flagged in the admin panel |

**How information gets in:** news, market data, trades and results are already collected by normal code, without AI. Code checks them and files them in the right place. The Knowledge Keeper is the only agent that maintains the knowledge base, so there is one owner and one set of rules.

Rules written in code do the cleaning. The AI is used only for judgement, once a night: short summaries, and spotting items that overlap or disagree. It can archive, never delete, and only inside the knowledge base: **original trading records are never touched**. Every action is listed in the admin panel and can be undone.

### Market type without IBKR

A new calculator labels each trading day using data we already store every night: NIFTY trend, realised volatility, IV rank, term structure and scheduled events.

- It produces the label, its confidence, and the numbers behind it.
- It can label past days too, as far back as our history goes, which forecasts need.
- It is based on the previous session. During the day it adds the live index move when a broker session is connected.
- It is kept separate from the Strategy Engine's own regime and never controls trading.

---

## 5. Forecasts

Nobody can know this. We can give an honest range based on what the strategy did in similar markets, then **keep score of how accurate we were**.

### The starting method (works from day one)

1. Collect the strategy's results: live, paper and backtest, kept separate and labelled. To get enough history, we replay all 8 option strategy types over all of our own data.
2. Give more weight to days similar to today: volatility, IV rank, trend and events.
3. Replay thousands of possible weeks from those results, keeping winning and losing streaks together.
4. Report the range after charges, and the largest possible loss for defined-risk trades.
5. For trades already open, also show what happens if NIFTY moves up or down by set amounts.

### What you see

> **Iron Condor, next 5 sessions** *(example numbers, not a real forecast)*
> Likely range: **-₹4,200 to +₹3,100**. Middle: **+₹900**.
> Chance of ending positive: **61%**. Largest possible loss: **₹9,800**.
> Based on 34 backtest trades and 5 paper trades, 12 of them in similar markets.
> Confidence: **Low**. There are not enough paper trades yet.

### Honesty rules

| Situation | What it does |
|---|---|
| Fewer than 8 trades in total | No amount. It says what is missing |
| 8 to 29 trades | Range shown, marked **Low confidence** |
| Mostly backtest | Says so, and shows whether nightly replay matched live |
| Less than 90 days of results | No yearly figure or CAGR forecast (the Scorecard's existing rule) |
| 90 to 349 days | Yearly figure marked as low data (also the existing rule) |
| Asked "will it make money?" | Gives chances, never a promise |

The 8 and 29 limits are starting values, reviewed after the first month.

### Keeping score

Each morning forecast is saved and compared with what happened. The page shows, for example, "Our range was right 7 of the last 10 weeks." If the forecast does not beat a simple "same as the long-run average" guess, the page says so and forecasts are marked experimental.

### Machine learning: trains in the background, unlocks itself

ML is built as part of this version and runs in the backend from the start. **Nobody sees an ML result until it has earned it.** Then it unlocks by itself and tells us.

**Where thousands of examples come from.** Our own trades will not reach thousands soon: one entry per expiry gives only a few trades a month for each strategy. So each night the backend replays the 8 option strategy types, with different settings, over all of our option history. Our real trades are then the exam, not the textbook.

**It unlocks only when all five are true:**

| # | Condition | Starting value |
|---|---|---|
| 1 | Enough examples | 5,000 replayed trades |
| 2 | Enough different market weeks | 100 independent weeks |
| 3 | Enough real trades | 60 closed paper or live trades, over at least 8 weeks |
| 4 | Better than the simple method on weeks it has never seen, after charges | Clear improvement, adjusted for the number of versions tried |
| 5 | Still better while running silently beside the simple method | 8 weeks, which may overlap with number 3 |

The second condition matters as much as the first. Trades in the same week share the same market, so 5,000 trades from a few weeks would teach very little.

**Correction, 18 December 2026:** our history starts on 3 September 2025, so it holds about 66 weeks, not the two years assumed earlier. Condition 2 can be met around August 2027, or sooner if we add older history.

**One to two months of trading may satisfy number 3, depending on how many strategies run.** It may take longer, and a model that never beats the simple method never unlocks.

**What everyone sees:**

| State | Display |
|---|---|
| Locked | "Advanced predictions are learning", with progress for each condition |
| Unlocked | "ML is now active", with how it performed against the simple method |
| Got worse | It locks itself again, returns to the simple method, and says so |

**The models:** volatility first, because it is easier to predict than direction and decides whether an Iron Condor stays in its range. Then the chance of profit and the likely range. Simple models first, and gradient boosting only if it wins. No deep learning.

**Safety:** new data is added nightly and models retrain weekly, at low priority, outside market hours and in a separate process. ML improves forecasts and ideas. It never places, sizes or stops a trade.

### Outside data

| Source | Use |
|---|---|
| NIFTY and India VIX daily history | Longer view of volatility. NIFTY closes already come through the broker; VIX to be confirmed |
| News and event calendar | Already collected |
| Cboe iron condor, butterfly and put-write indices | A sanity check only, because they are US market. Licence to be checked |
| NSE files | Only after NSE's usage terms are confirmed |

We found no open dataset we would trust that says which strategy works in which Indian market. Our own replays are the better source.

---

## 6. Strategy ideas

Each morning, code compares **today's market type** with **the strategies we have**.

| It finds | It suggests |
|---|---|
| A strategy suits this market and we don't have it | "Consider creating X" |
| A running strategy does not suit this market | "Review X before the open" |
| A strategy is getting worse (existing decay monitor) | "Check X", with the evidence |
| A setting looks wrong across enough trades | Links to the existing suggestion |

Each idea shows **why**, **what could go wrong**, **evidence**, and a **Create** button that opens the Create Strategy page with the fields filled in. You check it and press Create. Nothing starts by itself.

**Limits:**
- Only strategy types the engine can trade are suggested. It does not invent new ones.
- Each idea comes with a backtest of that strategy type over our history, run without creating anything. Options only.
- At most two ideas a day. "Nothing to change today" is a valid answer.

---

## 7. Morning insight

Ready at **08:30 IST** on trading days and refreshed at **09:05**, before the 09:15 open.

**Where it appears:** a pop-up the first time you open the terminal that day, then a slim bar at the top of the Dashboard. Close it and it stays closed until the next day.

| Section | Contents |
|---|---|
| **In one line** | The main thing to know today |
| **Market now** | Market type, volatility, what changed since yesterday |
| **Needs attention** | Broker not logged in, trades near expiry, risky events, system problems |
| **Our strategies** | Each one: suits today or not, with its week-ahead range |
| **Week ahead** | Rough outlook for 5 sessions, with events that could change it |
| **Ideas** | At most two |
| **Yesterday** | Result, and whether our last forecast was right |

- Code prepares all the facts. **One** AI request writes the wording.
- If AI is unavailable, the same page appears with plain prepared text.
- If the Zerodha login has not been done, positions are shown as of the last update, with that time.
- If last night's data did not arrive, the market section says so instead of using old data silently.
- "Ask about this" on any section opens the chatbot on that topic.

---

## 8. Chatbot

### What it can answer

| Type | Example | Where the answer comes from |
|---|---|---|
| **Now** | "What are we holding?" "Is the broker connected?" | Live lookups |
| **Past** | "Why did the last Iron Condor lose?" | Trade review and story |
| **Performance** | "Are we beating NIFTY?" | Scorecard, Weekly CAGR |
| **Why nothing happened** | "Why no trade today?" | Check chain: data, signal, gates, risk, order, broker |
| **Future** | "What could this make next week?" | Forecast calculator |
| **What if** | "How would it have done since June?" | A saved backtest, or opens the Backtest tab for you to run one |
| **Ideas** | "What suits this market?" | Strategy fit |
| **How it works** | "What is TQS?" | System guide |
| **Go there** | "Open the CAGR page" | Page guide |

If a question is outside our system, it says so instead of guessing.

### How one question is handled

```mermaid
sequenceDiagram
    participant U as You
    participant C as Chat (assistant-ui)
    participant D as Django agent
    participant T as Lookups and calculators
    participant L as AI model
    U->>C: Question, with the current page
    C->>D: Question and recent messages
    D->>L: Question, rules, list of lookups
    L-->>D: "I need these lookups"
    D->>T: Run them (read-only, up to 3 rounds)
    T-->>D: Small labelled facts with times
    D->>L: Facts and relevant knowledge cards
    L-->>D: Answer with its sources
    D->>D: Check every number and link
    D-->>C: Checked answer, cards, Open button
```

### Memory: remembers the chat, saves nothing

- It remembers the conversation while the terminal is open, including when you move between pages. "Why did *that one* lose?" works.
- **Refresh, close the tab, log out or press New chat: it is gone.** Messages are never written to our database or logs.
- We still record cost, time, model and success for each request, **without any text**. Otherwise the budget cannot work.
- Long chats keep the last 6 messages, plus a short note of the strategy, trade and dates being discussed.
- Figures are looked up again for each question, so an old number is not repeated as current.
- The AI provider still receives each question while answering it. Not saving chats on our side does not change that.

What you deliberately teach it **is** saved, but only after you press Confirm.

This differs from the current project rules. Section 11 lists every rule that approval would change.

### Opening pages

- "Show me" or "open" goes straight there. Otherwise you get an **Open** button.
- Only links from our page guide are allowed, so it cannot invent one.
- The chat stays open while the page changes.
- The Backtest tab already opens by link. We add links for one order, one position, one backtest result, and backtest dates filled in.

### Backtests: you run them, it explains them

The assistant never starts a backtest.

1. You ask, "How would this have done since June?"
2. If a matching result exists, it answers from that, with its date.
3. If not, it opens the strategy's **Backtest tab** with the dates filled in. You press Run.
4. When the run finishes, the chat shows "Backtest ready" with an **Explain this result** button.
5. It explains the profit, the worst fall, what drove the result, and how it compares with live trades and NIFTY.

The nightly replays that teach the ML are separate. They run in the background and never appear as your backtests.

### It should never get stuck

| Situation | What you see |
|---|---|
| Working | What it is doing: "Checking your positions" |
| A lookup is slow or fails | It answers with the rest and says what is missing |
| The question is unclear | It picks the most likely meaning and says so, or offers two or three choices |
| The AI service is down | The facts themselves, as cards, without the AI wording |
| Taking too long | A time limit, then a partial answer with **Try again** |
| Any answer | Two or three useful follow-up questions |
| Any time | Stop, retry and New chat always work |

### How it looks

assistant-ui supplies the chat behaviour. The design is ours, in the terminal's own colours and font.

- **Answer first:** one clear sentence, then a visual, then short detail. No walls of text.
- **Visual cards** instead of text tables:

| Question about | Card |
|---|---|
| Positions | Position card with profit, distance to the risk levels and days left |
| A trade | Payoff picture, entry and exit, and the reasons that helped or hurt |
| Performance | Growth line against NIFTY |
| Forecast | Range bar: low, middle and high |
| Why no trade | Step-by-step path showing where it stopped |
| Broker and system | Status lights |
| Ideas | Idea card with evidence and Create button |

- **Two sizes:** a side panel beside any page, and a full page for longer analysis.
- **Calm design:** generous spacing, few borders, and green and red only for profit and loss.
- Charts can be hovered, and clicking one opens the full page.
- Works on small screens and with a keyboard.

You approve the mock-up of the chat, Insights and morning pop-up together, so they look like one product.

### Teaching it

You write a sentence. It shows what it understood and you choose:

| Saved as | What happens |
|---|---|
| **House rule** | Shown as a reminder before activation and in the morning insight |
| **Idea to test** | Checked against past and future trades by the existing lesson statistics. Only possible if it can be expressed with data we record |
| **Background fact** | Added as context, with your name and the date |

Anyone can add one. It is saved with your name, and can be edited or retired. Our opinion never counts as proof.

### One agent, one assistant

| Part | Uses AI? | Job |
|---|---|---|
| **Knowledge Keeper** | Once a night | Keeps the knowledge base complete, current and clean |
| **Assistant** (the chatbot) | When you ask | Finds the facts, explains them, opens pages |
| Morning insight | One request each morning | Words the prepared facts |
| Trade reviewer | As today | Unchanged |
| Market, strategy, forecast and checking | **No**, plain code | Calculates everything |

There is no separate market agent, because news and market data are already collected without AI. Fewer agents means lower cost, faster answers and fewer places to go wrong.

---

## 9. Models and cost

**Quality first.** We use the best model available to us, and save tokens only where quality does not drop.

### Which model does what

This follows how the intelligence layer already works.

| Job | Model |
|---|---|
| Trade reviews, weekly reviews, daily summary | `v4-pro`, as today |
| Morning insight | `v4-pro` |
| Chat answers that need analysis | `v4-pro` |
| Understanding the question, choosing lookups, simple status answers | `v4-flash`, for speed |
| News sorting, live commentary | `v4-flash`, as today |

`v4-pro` has taken up to 214 seconds on very large inputs. That is fine for a review but not for a chat. Small, focused packs are what make the best model usable here, and we measure it before release. New models can be added by changing a setting.

### Savings that do not reduce quality

| Change | Why it is safe |
|---|---|
| Trace the `deepseek/...` usage: 188 requests and $5.97 of $7.66 | It may not be ours. Replace the key either way |
| Drop empty fields and limits for settings that did not matter | The AI gets the same useful facts with less noise |
| Put the fixed text first in every prompt | The provider can reuse it at a lower price |
| Reuse "Explain so far" for 5 minutes unless something important changed | Same answer, no second charge |
| Skip the AI for obvious news noise | Simple rules already exist |
| Let code do all searching, counting and cleaning | No tokens at all |

### Size of one request

Small packs are for accuracy as much as cost.

| Part | Target (tokens) |
|---|---|
| Rules and lookup list | 1,500 |
| Knowledge cards | 2,000 |
| Facts | 4,000 |
| Recent conversation | 1,500 |
| **Total** | **about 9,000** |

A deep question may use more.

### Expected cost

Estimates from 9-17 December averages: `v4-pro` about $2.40 and `v4-flash` about $0.60 per million tokens.

| Item | Estimate |
|---|---|
| Analysis question | $0.03 to $0.05 |
| Simple question | about $0.01 |
| 30 mixed questions a day | about $0.60 to $1.20 |
| Morning insight and Knowledge Keeper | about $0.05 to $0.10 a day |
| Trade reviews | as today |
| ML training and replays | $0, no AI model used |

**Budget:** no limit in normal use. A safety stop remains, so that a bug cannot spend without end: a warning at $5 a day and a stop at $10. Today's limit is $2, which this would exceed on busy days, so the server setting must be raised when chat goes live.

### Last check before release

- [ ] Every AI request, including chat, appears in our cost log with its job name
- [ ] Our daily total matches the gateway within 5%
- [ ] No unexplained model names
- [ ] Trade reviews are never delayed by chat
- [ ] A repeated click does not create a second charge

---

## 10. Screens

One application and one kind of login, as today. Screens show plain answers. Formulas, model names, tokens, prompts and error codes stay out of them.

### Insights

A new first page under Intelligence, also reached from the morning bar:

1. **Today in one sentence**
2. **Market picture:** calm or volatile, trending or sideways, and what changed
3. **Strategy outlook:** one card each, with suitability, week-ahead range and confidence
4. **Top findings:** at most three, most important first
5. **Ideas:** at most two, each with its evidence
6. **Our track record:** how often past forecasts were right
7. **ML progress:** what it has learned and what it still needs

Every card has a **Why?** link with plain reasons, and **Ask about this**, which opens the chat.

It uses the terminal's existing colours and font, with one main message per card and clear loading, empty and "not enough data" states. You approve a mock-up before it is built.

### Admin panel

For **monitoring only**. Everything else is open to everyone. A **Sign in as admin** button at the top of the Intelligence pages opens one extra page:

| Section | Answers the question |
|---|---|
| **Usage** | How many questions and AI requests, and for what? |
| **Cost** | What did we spend today and this month, by job and by model? |
| **AI health** | Is it working, how fast is it, what failed? |
| **Answer quality** | How many answers were rejected, and what did users mark as wrong? |
| **Knowledge base** | Is it up to date, what was archived, what disagrees? |
| **ML training** | Last run, examples collected, conditions met, results |
| **Forecast record** | How often were we right? |
| **Data health** | Did last night's data arrive, and is anything missing? |

Questions themselves are not shown, because chats are not saved. The only action is **Undo** for something the Knowledge Keeper archived. Later it can also manage users, models and limits.

**Sign-in:** this is separate from the normal login and exists only inside Intelligence. You log in to the terminal as usual, then press **Sign in as admin**. It ends when you sign out of admin, log out of the terminal, or after 8 hours. It gives no extra trading rights.

On your own computer the username is `admin` and the password `admin123`. On the hosted site the password comes from a server setting and must be different, because that site is on the public internet. Without that setting, admin sign-in stays off there. Repeated wrong passwords are slowed down.

### What the regulations allow

Read on 17 December 2026 from the rule texts listed below. This is our reading, not legal advice.

| What we do | Allowed? | Why |
|---|---|---|
| Use forecasts, ideas and reviews **inside our own team** | **Yes, on our reading** | "Internal communications that are not given to current or prospective clients" are not a research report (Research Analysts Regulations, 2(1)(w)(v)). Registration applies to providing services to others for payment |
| Describe the general market or NIFTY trend | **Yes** | General trends, broad index discussion and market commentary are excluded from "research report" |
| Run our own algorithm | **Yes, with conditions** | Register it with the exchange through the broker if it passes the order-per-second limit. It may be used for self, spouse, dependent children and dependent parents, not other investors |
| Tell **outside customers** to buy, sell or use a strategy, for payment | **Not without registration** | Buy/sell recommendations, trading calls and model portfolios are "research services"; personal advice falls under the Investment Advisers rules |
| Offer customers an algorithm whose logic is hidden | **Not without registration** | The provider must register as a Research Analyst and keep a detailed report on each algorithm |
| Show past or expected algorithm returns to the **public or customers** | **Avoid** | Brokers may not do this, or be associated with a platform that does. It could cost us our broker connection |
| Promise or guarantee returns | **Never** | Treated as mis-selling |

**What this means for the build:**
- Forecasts, track record and ideas are marked **"Internal research. Not investment advice."**
- No public page, marketing or shared link shows returns or forecasts.
- Sign-up is open today, so anyone who finds the site can see all of this. **Close sign-up, or approve each account, before forecasts go live on the hosted site.**
- If we trade other people's money, or outside people start using it, stop and speak to a compliance adviser first.

Sources: [SEBI algo trading circular, 4 Feb 2025](https://www.sebi.gov.in/sebi_data/attachdocs/feb-2025/1738665456458.pdf) · [timeline circular, 30 Sep 2025](https://www.sebi.gov.in/sebi_data/attachdocs/sep-2025/1759232056254.pdf) (applies to all brokers from 1 April 2026) · [SEBI returns circular, 2 Sep 2022, attached to the NSE circular](https://archives.nseindia.com/content/circulars/COMP53555.pdf) · [Research Analysts Regulations, amended to 10 Oct 2026](https://caalley.com/acts_reg/sebiacts/reg/1792127227860.pdf) (third-party copy) · [SEBI Investment Advisers FAQ](https://www.sebi.gov.in/sebi_data/attachdocs/1424862077270.pdf) (older document).

Not confirmed: the current order-per-second limit, and whether SEBI has issued final AI rules. We found only a 2025 draft.

---

## 11. Technical design

For the developer. Everything stays in `apps/intelligence/` unless noted.

| Part | Where |
|---|---|
| Knowledge cards and search | `knowledge/` (sources, builder, search) |
| Context builder | `services/context_pack.py` |
| Market type | `services/market_day.py`, reading `index_chain_feature` and `index_underlying_candle` with the existing read-only connection |
| Forecast and scoring | `services/forecast.py`, `services/forecast_score.py` |
| Backtest studies | `services/studies.py`, calling the existing `replay()` with a `ReplayConfig`; no strategy is created and no backtest code changes |
| Agents | `assistant/agent.py`, `knowledge/keeper.py` |
| Data checks | `knowledge/quality.py` |
| ML | `ml/` (examples, models, tests on unseen weeks, unlock rules), run by its own low-priority worker. Adds `scikit-learn`; LightGBM only if it wins |
| Admin sign-in | `views_admin.py`: checks the admin name and password from the environment and marks the current session as admin. No Django user is created. The `admin123` default works only when `DEBUG` is on |
| Insights screen | `Frontend/src/features/insights/` |
| Strategy fit and ideas | `services/strategy_fit.py` |
| Morning insight | `services/morning.py`, extending `daily_brief.py` |
| "Why no trade?" | `services/why_no_trade.py`, using stored signals, the decision ledger and readiness |
| Lookups and answer checks | `assistant/tools.py`, `assistant/checks.py` |
| Cost log for chat | `llm/runner.py`: a chat path with the same budget checks, storing no text |
| Chat window | `Frontend/src/features/assistant/`, mounted in `AppShell` so it survives page changes |

**New tables:** `intel_knowledge_card`, `intel_market_day`, `intel_forecast`, `intel_morning_insight`, `intel_operator_rule`, `intel_study_trade`, `intel_agent_run`, `intel_ml_model`. **No chat tables.**

**Switches, all off by default:** `INTELLIGENCE_KNOWLEDGE_ENABLED`, `INTELLIGENCE_FORECAST_ENABLED`, `INTELLIGENCE_ML_ENABLED`, `INTELLIGENCE_MORNING_ENABLED`, `INTELLIGENCE_CHAT_ENABLED`, `INTELLIGENCE_DAILY_BUDGET_USD` (exists, to be raised).

**Points to prove early:**

| Risk | Check |
|---|---|
| Streaming through Django ASGI and the QCH proxy may arrive all at once | Use an async generator and test on hosting. Fallback: send complete checked blocks |
| The model may need its "thinking" text returned between lookups, and our client drops it | Test a 3-step question on the real gateway with made-up data |
| assistant-ui is below version 1.0 | Fix the exact version; keep our cards as plain React components |
| Chat history comes from the browser and could be altered | Treat it as untrusted text; never take figures or permissions from it |
| News or notes may contain instructions aimed at the AI | Pass as quoted data only, with tests for each source |
| Heavy reading could slow trading | Read-only, time limits, stored summaries, work done in the intelligence queue |

**Rules kept from `CLAUDE.md`:** advisory only (R1), fails safely (R2), code computes numbers (R3), no money summed across currencies (R5), no secrets in prompts (R8), no interference with trading (R16), checked answers (R20), shared budget (R22).

**Rules in `CLAUDE.md` that approving this plan changes:**

| Current rule | New rule |
|---|---|
| Phase 12 uses CopilotKit | assistant-ui |
| Phase 12 and R17 store chat threads and record chat turns | Chats are never saved; only cost and status |
| R7: no admin check on intelligence endpoints (owner's decision) | Unchanged, except for the admin monitoring page |
| R14: no model training | Forecast models may be trained on our own data under the unlock rules in section 5. The AI chat model is still not trained |
| R20: the assistant has no write tools | Unchanged. It saves a lesson only when you press Confirm |

R15 also requires a live check with real data before each phase is finished. Sending trading data to DeepSeek was approved by the project owner on 17 December 2026.

---

## 12. Build order

| Phase | What | Finished when |
|---|---|---|
| **0. Clean start** | Trace unexplained AI usage, log every AI request, check past trades for data problems, admin account | Our total matches the gateway; a data quality report you have seen |
| **1. Knowledge base** | Five shelves, all trades at three levels, market type, search, Knowledge Keeper | 30 test questions find the right card at least 27 times; every closed trade can be found |
| **2. Forecasts, ideas, ML engine** | Replays, ranges, strategy fit, scoring. ML starts learning in the background | Tested on past weeks it has not seen, with results shown to you |
| **3. Design and screens** | Mock-up of all screens, then Insights, morning insight, admin panel | Mock-up approved; five trading mornings on time and correct |
| **4. Chatbot** | Full chat with visual cards, page opening, backtest handover | Passes the 50-question test below |
| **5. Teach and follow up** | Your rules and ideas, idea scoreboard, heads-up messages | A taught rule appears at the right moment |
| **6. Final tuning** | Token savings, speed, polish | Same quality, lower waste |
| **When ready: ML unlocks** | By itself, under section 5 | All five conditions met |

Each phase is tested locally first, switched off by default, and shown to you before the next. **Nothing is pushed or deployed without your approval.**

### The 50-question test

Real questions, with answers we have checked by hand: 10 about now, 10 past, 10 performance, 10 future, 5 how it works, 5 that it should refuse or say "I don't know".

| Must reach | Target |
|---|---|
| Wrong numbers | **0** |
| Correct page opened | 100% |
| Useful answer, judged by you | at least 90% |
| Says "I don't know" when it should | 5 of 5 |
| Simple answer | under 5 seconds |
| Analysis answer | under 20 seconds, with progress shown |

---

## 13. What it will not do

- Predict the market or guarantee profit
- Place orders, change settings or start a strategy
- Explain something the system never recorded
- Give precise forecasts from a handful of trades, or show an ML result before it unlocks
- Work without the AI provider, except for prepared text and normal pages

---

## 14. Additions that make it stronger

| Addition | Why |
|---|---|
| **Idea scoreboard** | Records every idea and later shows whether it would have worked. Otherwise nobody knows if the AI's advice is any good |
| **Heads-up messages** | The existing live alerts appear in the chat with an explanation, so you don't have to ask first |
| **"This is wrong" button** | One press saves that single answer so we can fix the cause. Nothing else is saved |
| **What changed?** | "What changed since yesterday?" across trades, market, settings and system |

## 15. Decisions

**Decided on 17 December 2026:** ML trains in the background and unlocks itself · one agent, the Knowledge Keeper · best model for analysis · all features open to everyone · admin sign-in inside Intelligence, for monitoring only · backtests run by people on the Backtest tab · chats never saved · assistant-ui · trading data may go to DeepSeek.

| # | Still open | My recommendation |
|---|---|---|
| 1 | Close open sign-up on the hosted site? | Yes, before forecasts go live there |
| 2 | Safety stop at $10 a day? | Yes |
