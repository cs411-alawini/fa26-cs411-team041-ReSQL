# Project Video Script — Traffic Safety Risk Analyzer

**Target length:** ~15 minutes. **Audience:** potential users and investors, *not* the teaching
staff. The stage says explicitly: **no code, no infrastructure, no schema diagrams.** Nobody
pitching this product would show a `CREATE TABLE`.

Four speakers, roughly 3–4 minutes each. Record in one screen-share with the browser full
screen; dark mode reads better on video than light.

---

## ⚠️ Read this before you record

**Do not demonstrate the risk score by switching the weather to Snow.** The score will go
*down*, and on camera that looks like a bug.

It is not a bug. The score is the expected number of fatal crashes in a place under conditions
like these, and almost nobody drives in snow: our data has 49,666 fatal crashes in dry daylight
and 553 in snow at night. Fewer people driving means fewer crashes expected, even though each
mile is more dangerous. The model has no traffic-volume data, so it cannot divide by exposure.

**So:** the score ranks *places against each other within one condition*. That is the thing the
model was validated on and the thing the route recommender uses. It is not a way to compare
conditions against each other.

Demo it the right way — **hold the condition fixed and compare two routes.** That is the
product anyway.

If a TA asks "why is snow safer?", the answer is one sentence: *"That's exposure — the score is
expected crashes, not crashes per mile, and we don't have traffic volume data. It's the first
limitation in our model write-up."* Knowing this makes you look good. Being surprised by it on
camera does not.

---

## Pre-flight checklist (do this 30 minutes before recording)

- [ ] MySQL running, Flask API running, Vite running. Load `http://localhost:5173` once and
      click through every page so nothing is cold.
- [ ] Browser zoom at 100%, window maximised, **bookmarks bar and any extensions hidden**.
- [ ] Close the terminal, your editor, Slack, email. Nothing but the browser on screen.
- [ ] Two accounts ready and **already signed in on two browser profiles** so you never type a
      password on camera:
      - a normal user with 2–3 saved locations and at least one subscription
      - an admin
- [ ] A spam batch seeded for the moderation demo: one author, three reports in the same area,
      two of them downvoted to −2 by other accounts.
- [ ] Decide your demo route and run it once. **Chicago downtown → O'Hare, Snow, Night** gives
      fastest risk 13.65 vs safest 6.63 — risk roughly halves for two extra minutes. That
      contrast is your best single moment; do not discover on camera that your route is boring.
- [ ] Mute notifications. One Slack popup and you re-record.

---

## 0:00 – 1:30 · The problem — *Praveen*

Do not open the app yet. Talk over a map or a title card.

> Around 40,000 people die on US roads every year. Most of those crashes are not random. An
> on-ramp gets dangerous when it snows. A rural highway gets dangerous after dark. An
> intersection gets dangerous in heavy rain.
>
> And here is the thing: all of that is already written down. The federal government publishes
> every fatal crash — where it happened, when, what the weather was, what kind of road. NOAA
> publishes what the weather was doing that day at twenty thousand stations.
>
> But they are two separate datasets that nobody joins. So when you open a maps app, it will
> route you by travel time and it will never tell you that the two minutes you saved go
> through the worst stretch of road in the county on a night like tonight.
>
> That is what we built. Traffic Safety Risk Analyzer.

**Tone:** calm, specific, no adjectives. The numbers do the work.

---

## 1:30 – 3:00 · What it knows — *Praveen*

Now open the app on the **Search** page with a state loaded, so there are dots on a map behind
you while you talk.

> We joined every fatal crash in the United States for 2022, 2023 and 2024 — a hundred and
> thirteen thousand of them — to the nearest weather station's reading for that exact day.
> Twelve million weather readings, twenty-one thousand stations. Ninety-nine point nine percent
> of crashes have the weather attached.
>
> Then we cut the country into a grid and asked, for each square and each kind of condition —
> rain at night, snow in daylight, clear and dry — how dangerous is this place, really?

Click one crash dot. The detail panel opens.

> Every single one of these is a real crash. Here is the date, the weather the police recorded,
> what the nearest station measured that day, the road type, how many vehicles.

**Do not say** "FARS", "GHCN", "schema", "join". Say "crash records" and "weather readings".

---

## 3:00 – 7:30 · The core product: safest route — *Saravanan*

This is the longest section because it is the product. Go to **Route Analyzer** (the home page).

**3:00 — set it up.** Type the start and destination. Set Time of Day → Night, Weather → Snow.

> Let us say it is snowing and I am driving from downtown Chicago to O'Hare tonight.

**3:40 — analyze.** Click Analyze route. Let the map draw. **Pause. Say nothing for two
seconds** and let the viewer see two different lines.

> Two ways to get there. Your maps app would give you the top one — thirty-six kilometres,
> fifty-eight minutes, the fastest.
>
> The second one is eight kilometres longer and gets you there two minutes later. And it has
> about half the risk.
>
> Two minutes. That is the whole pitch.

**4:30 — open the risk summary.** Walk the Risk Factors panel.

> This is not a vague safety rating. We can tell you *why*. Here is how many crashes happened
> along this route in these conditions, how many at this time of day, what kind of road it is,
> how many involved speeding.

**5:30 — the charts.** Show Risk over time: by month and by hour.

> And here is when this route goes bad. Not in the abstract — on this route, by month and by
> hour of the day.

**6:30 — the honest part.** Change Time of Day to Afternoon and re-analyze, keeping the weather
fixed. Point at the two routes still ranking differently.

> Change the time and the picture changes. The ranking of the two routes is what we are
> confident about: when we tested the model on a year it had never seen, three quarters of that
> year's fatal crashes fell inside the ten percent of places we had ranked most dangerous.

**Do not** say "gradient boosting", "Poisson", "Spearman". Say "we tested it on a year it had
never seen" and give the one number.

---

## 7:30 – 10:00 · Finding things — *Adithyaa*

Go to **Search crashes**.

**7:30 — keyword search.** Type `rain` into the Keyword box and press Go.

> One box. It searches everything we have text for.
>
> It found counties — Lorain, Grainger, Audrain. It found the weather conditions themselves —
> plain rain, and freezing rain, which are very different things. And it found what people in
> the app have actually written about rain, with how many reports said the same thing.

Click **Lorain, Ohio**.

> And a search result is not a dead end. Click a place and it becomes a filter.

Hit Search. Show the result: 65 fatal crashes, 68 people killed.

**8:45 — the filters.** Narrow by weather, time of day, road type, season.

> From here you can ask anything. Crashes on minor arterials, in the dark, in winter.

**9:15 — who this is for.** Show the breakdown charts.

> This is the part a city planner or an insurer cares about. Not one route — the pattern. Which
> months, which hours, which kinds of road in their county.

---

## 10:00 – 13:00 · The community layer — *Vinay*

Go to **Reports**, signed in as a normal user.

**10:00 — report something.** Click the map, type a reason, submit.

> The crash data is official, and it is a year behind. Tonight's black ice is not in it. So
> users can report what they see, and a report raises the risk of that area for thirty days.

**10:45 — voting.** Switch to the other signed-in profile, confirm or flag someone's report.

> Which immediately raises the question: what stops someone making things up? Other users vote.
> A report that gets flagged more than it gets confirmed stops counting toward risk.

**11:30 — moderation (switch to the admin profile).** Set a spam report to Removed.

> And we have admins. Watch this.

Point at the banner.

> I removed one report, and it removed two more — the same person's other reports in that same
> area that the community had already voted down. Spam arrives in batches, so moderation works
> in batches.

Click **History** on the report.

> And every change is on the record. Who changed it, from what, to what, when.

**12:15 — saved locations and alerts.** Go to Saved → Alerts & subscriptions.

> Last piece. Save the places you actually go — home, work, your kid's school. Subscribe, set a
> threshold, and when the risk at one of them moves by more than that, you hear about it.

Click **Check my subscriptions now** and show an alert appearing.

---

## 13:00 – 14:30 · Where this goes — *all four, or one closer*

Be honest here. It plays better than overselling and it is what the report says.

> Two things we would build next.
>
> Right now we score an area about eleven kilometres across. That is enough to say "this part of
> your drive is the dangerous part". It is not enough to say "this ramp". Scoring individual
> roads instead of squares is the single biggest improvement available to us.
>
> And we score fatal crashes, because that is what is published with exact coordinates. A road
> that injures people every week and has never killed anyone looks safe to us. Getting
> all-severity data in is the other half.

---

## 14:30 – 15:00 · Close

> Every piece of this was already public. The crashes, the weather, all of it. It just lived in
> different places and nobody put it together.
>
> We put it together, and now it can tell you which two minutes are worth it.

---

## Things that will cost you marks

| Don't | Do |
|---|---|
| Show a terminal, an editor, SQL, or the ER diagram | Stay in the browser the whole time |
| Say "stored procedure", "trigger", "FULLTEXT index" | Say what it does for the user |
| Demo the weather dropdown to show risk changing | Hold conditions fixed, compare two routes |
| Read filter labels aloud ("here is the Weather dropdown") | Say why you are setting it |
| Apologise for the UI | Say nothing about the UI |
| Run over 17 minutes | Rehearse once with a timer |

## Recording notes

- Record at 1920×1080. Zoom the browser to 110% if text looks small in playback.
- One take per section is fine — cut them together. Do not try to nail fifteen minutes live.
- Have the route already analyzed once before you record that section; a cold OSRM call can
  take a few seconds and dead air is worse than a re-run.
- If something errors on camera, keep talking and move on. Do not debug on video.
