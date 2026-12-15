# Job Search Agent

A weekly agent that finds the roles you describe, scores each one against a
rubric you write, checks the posting is really still open, and
files every match as a GitHub Issue for you to accept or reject. Your decisions
feed back into the next run.

It runs in GitHub Actions on your own copy of this repo. You bring an Anthropic
API key. Nothing is ever applied for or sent on your behalf: the agent finds
and drafts, you act.

## Read this first

**It ships as an empty box.** You get the search machinery and none of the
targeting. Until you fill in config it hunts nothing in particular and filters
nothing out. Everything that describes you lives in files you write:

| You supply | Where | If you leave it blank |
|---|---|---|
| Who you are, your background, what you want next | `config/profile.yaml` (copy it from `config/profile.example.yaml`) | Required. The run skips itself until this file exists. |
| The job titles you want | `targeting.titles` in the profile | Web search looks for whatever your `aspirations` describe. |
| Which titles from a company board get scored | `targeting.title_filter` | No filter. Every posting on every board is scored, which costs more. |
| Product areas or sectors you want | `targeting.domains` in the profile | Search leans on the `aspirations` text you wrote. |
| Countries you will work in | `targeting.countries` | No country filter. Every location is eligible. |
| Places you prefer | `targeting.preferred_locations` | Nothing is labelled out of scope. |
| How a role is scored, and what disqualifies it | `scoring.rubric` in the profile | Required. There is no built-in rubric, so the run stops until you write one. See [Your scoring rubric](#your-scoring-rubric). |
| The score a role needs to reach you | `search.min_relevance_score` | 0: every scored role is surfaced, best first, up to `max_results_per_run`. |
| Companies whose boards get read directly | `config/boards.yaml` | Ships empty. Discovery uses web search alone, which is the flakier half. |
| Search angles | `search.angles` in the profile | Three generic, title-led angles. |
| Roles you already applied to | `already_applied` in the profile | Nothing extra is suppressed. |
| Your outreach voice | `_GOLD_EXAMPLE` in `src/job_agent/linkedin.py` | A fictional example. Drafts sound generic until you replace it. |

**No search logic is built in.** Level, function, industry, location, comp:
none of it is decided by the code. What counts as the right job comes from
your profile, the titles you search for, the title filter for board reads,
and the scoring rubric, and you are expected to keep changing those as you
see results (see [Refine after every run](#refine-after-every-run)). The
example profile is filled in for a fictional product leader so you can see
each setting in use. The run refuses to start until you have replaced it.

**Privacy.** Your profile holds your name, contact details, resume and salary
expectations, and each run commits your application history to `data/` in your
copy of the repo. Your copy must be **private**. `config/profile.yaml` is
gitignored so you can't commit it by accident; once your copy is private, add
it on purpose with `git add -f config/profile.yaml`. Private first, profile
second. Deleting a file later does not remove it from git history.

**Your own API key, and your own bill.** This repo contains no API key and
never will. Every workflow reads `ANTHROPIC_API_KEY` from the secrets of the
repo it runs in, and GitHub never copies secrets into a repo made from a
template. So your copy does nothing that costs money until you add your own
key in step 4, and every run after that is billed to your Anthropic account.
None of the workflows run in the shared template itself.

**Cost.** Roughly **$2 to $4 of Anthropic API credit per weekly run** once you
have a real board list, plus Anthropic's web-search fees. Each run prints its
own cost estimate at the end of the log.

**As-is.** MIT licensed, no warranty. It can miss roles, misjudge them, and
surface postings that have just closed. Check every role yourself before you
apply.

## Setup (about 20 minutes)

### 1. Make your own private copy

Click **Use this template → Create a new repository**, and choose **Private**.

Don't fork. GitHub doesn't let a fork of a public repository be private, and
your copy will hold your profile and application history.

### 2. Write your profile

On your machine:

```bash
git clone https://github.com/YOU/YOUR-COPY.git && cd YOUR-COPY
cp config/profile.example.yaml config/profile.yaml
# edit config/profile.yaml: replace every part of the fictional Jane Doe
git add -f config/profile.yaml
git commit -m "Add my profile"
git push
```

Or in the browser: **Add file → Create new file**, name it
`config/profile.yaml`, paste in the contents of `config/profile.example.yaml`,
edit, and commit. (The browser ignores `.gitignore`, so no `-f` is needed.)

The example explains every field. The ones that matter most are `background`,
`aspirations`, the `targeting:` block and the `scoring:` rubric. Be specific:
the scorer reads all of it. Your first rubric does not need to be right. It
needs to exist, and you will tune it once you see what it scores.

### 3. Add the companies you want watched (strongly recommended)

Greenhouse, Lever and Ashby publish free public APIs listing every open job on
a company's board. Reading them directly is free, can't be rate-limited and
can't invent a URL. It is the reliable half of discovery, and it only covers
the companies you list.

Each company is listed by its *board slug*, which is in the URL of any of its
postings. Open one live posting on the company's careers page, copy the URL,
and run:

```bash
python scripts/add_board.py "https://job-boards.greenhouse.io/acme/jobs/1234567" --add
```

It reads the slug out of the URL and adds it to `config/boards.yaml`. You can
pass several URLs at once. It tells you plainly when a URL is on an ATS it
can't read (Workday, SmartRecruiters, iCIMS and others). Those companies are
still found by web search.

When a company hosts its careers page on its own domain (`?gh_jid=` in the
URL), the slug isn't in the URL at all. The script then prints a guess marked
**UNVERIFIED** and won't add it for you. Check it before adding it by hand.

Commit `config/boards.yaml` when you're done. The **Board audit** workflow runs
on every change to that file and probes each slug against all three ATSs. Its
report tells you which slugs work, which are filed under the wrong ATS and
which resolve nowhere. Fix from the report, not by guessing: a wrong slug looks
exactly like a company with no openings.

### 4. Add your API key

Create a key in your own Anthropic account at console.anthropic.com, and set a
monthly spend limit there while you're at it. Then, in your copy: **Settings →
Secrets and variables → Actions → New repository secret**. Name
`ANTHROPIC_API_KEY`, value your `sk-ant-…` key.

Until the secret exists, each run stops at a one-token preflight check and
opens an issue saying the key is missing or unusable. Nothing is spent.

If you make your copy public, only you and your collaborators can trigger the
workflows that use the key. Commenting on an issue doesn't count unless the
commenter has write access.

### 5. Run it once by hand

Repo → **Actions → Job search → Run workflow**. A run takes anywhere from a few
minutes to about an hour, depending on how many boards and angles you have.
Read the log: it lists every scored role with its score per rubric component,
every role disqualified and on which must-have, and the run's cost. This is
what you tune from.

### 6. Schedule it

Either of these works.

**Do nothing.** The **Watchdog** workflow runs daily on GitHub's own scheduler.
When a Monday run is overdue, it runs the job itself. With no further setup you
get one run a week, usually on Monday afternoon UTC.

**On time, every time.** GitHub's scheduler is often late, so for a run at a
fixed time, have an external scheduler (cron-job.org works) call the
`workflow_dispatch` API with a personal access token. The exact request is at
the top of `.github/workflows/job-search.yml`. If you choose a day or hour other
than Monday 13:00 UTC, change `SCHEDULE_WEEKDAY` and `SCHEDULE_HOUR` in
`scripts/check_missed.py` to match, or the watchdog will misfire. If the token
ever expires, the watchdog notices the missed week, opens an issue saying so,
and runs the job itself.

## Using it week to week

Each match arrives as its own issue: score, how the score was reached, why,
the location, and the company's own apply link. For each one, apply or don't,
then **comment and close the issue**:

- `Applied`
- `Rejected, reason: <why, in your own words>`

The next run reads those comments and feeds them into search and scoring.
Decided roles never come back. Commenting `Applied` also triggers the
**LinkedIn outreach** workflow, which looks for the likely hiring manager and a
recruiter at that company and posts draft messages on the issue for you to send
yourself.

A **Job Search Monitor** issue gets a heartbeat comment after every run,
including empty ones. An empty week is an honest result: nothing cleared the
bar.

## How a role gets through

1. **Discover.** Read every board in `config/boards.yaml`, then run the
   web-search angles for companies not on the list. Web search often returns
   job-board links; a second pass resolves those to the employer's own posting.
2. **Filter.** Board reads keep only titles that pass your
   `targeting.title_filter` (all of them if you set none). Drop roles
   outside `targeting.countries` if you set any. Drop roles you already applied
   to, and anything seen in the last six months (matched on company and title
   *and* on the ATS's own posting id, so a retitled posting doesn't sneak back).
3. **Score.** The model scores each role against your rubric, 20 roles per
   call, and returns each component separately so every score can be
   checked. The total is the sum of the parts, out of 100.
4. **Gate.** A 0 on any component you marked `must_have` disqualifies a role
   whatever its total, because a weighted sum lets a role bank points
   elsewhere while being wrong on the thing that matters. Then
   `search.min_relevance_score` applies. There is no backfill below the bar.
5. **Verify.** Check each survivor is still open, using the ATS's own API first
   and a model reading the posting second. A role is dropped only on a positive
   sign it is dead. One that can't be checked is kept, and its issue says so.
6. **File.** One issue per role.

## Your scoring rubric

The rubric is how a role earns its score, and it is entirely yours. It lives
in your profile under `scoring.rubric`. Score on whatever decides a job for
you: level, function, product area, location, comp, company stage, team size,
anything you can describe. Each component has:

- `key`: a short name, shown in every score breakdown
- `points`: how much it is worth. All points add up to 100, so
  `search.min_relevance_score` means the same thing whatever you choose.
- `guidance`: what full marks and zero look like, in plain words. `{titles}`,
  `{domains}` and `{preferred}` pull in what you wrote under `targeting:`.
- `must_have` (optional): when `true`, a 0 here drops the role whatever its
  total. Use it for the things nothing else should make up for.

The template ships no rubric and no fallback. With no rubric, or a malformed
one, the run stops before anything is spent and says what to fix.
`config/profile.example.yaml` has a complete worked example for a fictional
person to start from.

## Refine after every run

The first version of your search will be wrong in ways you can only see from
its results. Treat every run as a chance to tighten it.

1. **Read the log.** Every scored role is printed with its score per
   component, and every disqualified role with the must-have it failed.
2. **Decide on the issues.** Comment `Applied` or `Rejected, reason: ...` and
   close each one. The next run reads these and avoids roles like the ones you
   rejected.
3. **Change the logic when a pattern repeats.** A few examples:
   - Good roles scoring low: find the component that marked them down and
     rewrite its guidance, or move points away from it.
   - Bad roles scoring high: add the missing criterion as a component, or
     make an existing one a `must_have`.
   - Board reads full of irrelevant titles: tighten `targeting.title_filter`.
   - Web search missing roles you know are open: broaden `targeting.titles`
     or add `search.angles`.
   - Too many or too few roles reaching you: set or move
     `search.min_relevance_score`. Leave it at 0 for the first runs to see
     where real matches land.
4. **Commit the profile change.** The next run uses it.

## Workflows

| Workflow | When | What |
|---|---|---|
| Job search | Manually, or from your external scheduler | The weekly run |
| Watchdog | Daily | Runs the job itself if a scheduled week was missed |
| Board audit | On any change to `config/boards.yaml`, and monthly | Probes every slug against all three ATSs |
| LinkedIn outreach | When you comment `Applied` | Drafts outreach on that issue |
| Discovery diagnostic | Manually | Discovery and verification with no filters, to tell "nothing out there" from "something broken". Costs about as much as a normal run. |
| Discovery smoke test | Manually | Times one or more search angles after a tuning change |
| Auto-fix | Off by default | After a failed run, has Claude diagnose it and open a fix PR. It spends API credit, so it only runs if you add a repository variable `AUTOFIX` set to `true` and install the Claude GitHub App. |
| CI | Every push | Runs the tests |

## Configuration reference

Environment variables (Actions secrets, or `.env` locally; see `.env.example`):

| Variable | Default | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | none | Required |
| `JOB_AGENT_MODEL` | `claude-sonnet-4-6` | Any Claude model id |
| `HEALTHCHECK_URL` | unset | Optional dead-man's-switch ping, for when GitHub itself is down |
| `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_TO` | unset | Optional email digest, mostly for local runs |

Profile tuning (`search:` in the profile): `min_relevance_score`,
`max_results_per_run`, `angles`, and `angles_per_run` (how many search angles
each run uses; they rotate, so the full set is covered every few runs).

## Run it locally instead

The same pipeline runs on a laptop, with an interactive step at the end that
opens each application in a browser, pre-fills it from your CV, and leaves the
submit button to you.

```bash
pip install -r requirements.txt
playwright install chromium
cp .env.example .env                                 # add ANTHROPIC_API_KEY
cp config/profile.example.yaml config/profile.yaml   # then edit it

python cli.py run --dry-run     # discover and score only, no actions
python cli.py run               # discover, then approve, pre-fill and draft outreach
python cli.py list              # what you've applied to
bash scripts/install_cron.sh    # optional: a dry run every Mon and Thu at 09:00 local
```

Local state lives in `data/` (gitignored).

## Privacy and safety

- Your profile and the roles being scored are sent to the Anthropic API. The
  agent also reads public job boards. Nothing about you goes anywhere else.
- The agent never submits an application or sends a message. That is always
  your own final action.
- LinkedIn is never automated. The agent drafts; you copy, paste and send.

## Tests

```bash
pip install pytest
pytest -q
```

The tests run offline: every HTTP call and model call is mocked.

## Limitations

- Coverage is only as good as your board list. Web search finds more, but it
  loses angles to rate limits and sometimes returns URLs that don't exist.
  Every role is verified before it is filed, but a role that was never found is
  never reported.
- Workday, SmartRecruiters and other ATSs without a public board API can't be
  read directly.
- Only `US` has a built-in location vocabulary for the country filter. Any
  other country code filters nothing rather than guessing. To add one, see
  `is_in_allowed_countries` in `src/job_agent/pipeline.py`.
- Pre-fill in the local apply step is best-effort. Unusual forms, logins and
  CAPTCHAs need you.
- Contact finding returns nothing rather than guess, and flags anyone it can't
  confirm is still at the company.

## Contributing

Issues and pull requests are welcome. Two ground rules:

- **No real personal data, and no real company names, in code, comments, tests
  or fixtures.** Use invented people and companies. A real board slug in a
  fixture counts too: it reveals somebody's watchlist.
- **Keep the "why" comments.** Much of this code exists because something
  specific went wrong: a scheduler token that expired silently, most of a board
  list filed under the wrong ATS, a scoring call that returned nothing once the
  batch grew. Those comments are what stop the bugs coming back.

## License

MIT. See [LICENSE](LICENSE).
