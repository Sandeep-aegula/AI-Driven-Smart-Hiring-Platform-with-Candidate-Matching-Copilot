# AI Interview — Demo Script

The AI interview asks **5 questions, one at a time**, and scores each spoken answer on
relevance, correctness, job relevance, skill demonstration and completeness before
deciding PASS/FAIL.

For the **Backend** and **Frontend** openings the questions are now **pinned** — the same
five, in the same order, every run. Every other job still gets adaptive AI-generated
questions, so nothing else in the platform changed.

Pinned in `backend/scripts/services/ai_interview_question_bank.py`. Matching is on the job
title, so any job whose title contains "backend" or "frontend" gets the matching set.

Speak the answers out loud — the browser transcribes them. Roughly 30–45 seconds each is
plenty; the scorer rewards a concrete example and a clear outcome far more than length.

---

## Backend Engineer (Python/FastAPI)

**Q1. Walk me through how you would build a FastAPI endpoint that creates a new job posting, and how you would validate the data coming in.**

> I'd define a Pydantic model — say `JobCreate` — with the fields the posting needs: title,
> department, location, requirements, description. Pydantic validates the request body
> automatically, so if a field is missing or the wrong type, FastAPI returns a 422 with the
> exact field that failed before my code ever runs. The route itself would be a POST to
> `/jobs` with `response_model=JobRead`, so the response shape is validated too and I'm not
> leaking internal fields. Inside the handler I'd write the row through the database session
> and return the created object with a 201. Anything beyond type checking — like a title that
> has to be unique — I'd handle with a Pydantic validator or a check in the handler that
> raises an `HTTPException` with a clear message.

**Q2. When would you make a FastAPI endpoint async instead of a normal def, and what goes wrong if you get that choice wrong?**

> I make it `async def` when the work inside is I/O bound and I'm using libraries that
> support awaiting — an async database driver, or `httpx` for calling another service. That
> lets the event loop serve other requests while I'm waiting on the database. I use a plain
> `def` when the work is blocking or CPU bound, because FastAPI runs those in a threadpool and
> the loop stays free. The mistake that hurts is putting blocking code inside an `async def` —
> a synchronous database call or `time.sleep` — because that blocks the whole event loop and
> every other request stalls behind it, even though the code looks correct and passes tests.

**Q3. One of your API endpoints backed by MySQL has become slow. How do you find the cause and fix it?**

> First I measure instead of guessing — I check whether the time is in the query or in the
> Python around it, usually by logging the SQL and timing it. Then I run `EXPLAIN` on the slow
> query to see if it's doing a full table scan, and add an index on the columns in the WHERE
> or JOIN if one is missing. The other thing I look for is the N+1 pattern, where the code
> loops over rows and fires one query per row — that's fixed with a join or an eager load,
> which in SQLAlchemy is `selectinload`. If the query is genuinely expensive and the data
> doesn't change often, I'd cache the result. I always verify with the same measurement I
> started with, so I know the fix actually worked.

**Q4. How do you handle errors in a REST API so the client gets a useful response instead of a 500?**

> I map failures to the right status code rather than letting everything fall through as a
> 500. A missing record is a 404, bad input is a 400 or 422, not signed in is a 401, signed in
> but not allowed is a 403. In FastAPI I raise `HTTPException` with a clear detail message. I
> also add a global exception handler so an unexpected error still returns clean JSON in the
> same shape as every other error, with the full traceback going to the logs instead of to the
> client — you don't want stack traces or database details leaking out. The rule I follow is
> that the message should tell the client what to do differently.

**Q5. Tell me about a time you used Docker to run or ship a Python service, and what it solved for you.**

> On the recruitment platform I worked on, the service needed Python, a MySQL database and an
> Ollama model server running together, and getting everyone's machine set up the same way was
> eating a lot of time — it worked locally and broke elsewhere. I wrote a Dockerfile for the
> FastAPI service that pinned the Python version and installed from `requirements.txt`, then a
> compose file so the API and the database came up together with one command. That killed the
> environment drift, and because the same image ran in deployment as on my laptop, we stopped
> getting surprises that only showed up after shipping.

---

## Frontend Developer

**Q1. Walk me through how you would build a reusable React component for a candidate card showing a name, a role, and a match score.**

> I'd make a `CandidateCard` component that takes name, role and matchScore as props, so it
> holds no state of its own and can be dropped anywhere a candidate is displayed. Keeping it
> presentational matters — the parent owns the data and the card just renders it, which makes
> it easy to reuse in a list, a search result or a detail drawer. For the score I'd render a
> small badge whose colour comes from a threshold — green for a strong match, amber for
> middling — kept in one helper so it stays consistent across the app. I'd handle the empty
> cases too, like a missing role or no score yet, so one bad record can't break the layout,
> and I'd map over the list with a stable candidate ID as the key rather than the array index.

**Q2. What is the difference between server-side and client-side rendering in Next.js, and how do you decide which one a page should use?**

> With server-side rendering the HTML is built on the server for each request, so the browser
> gets a complete page — better for first paint and for SEO, because crawlers see real content.
> With client-side rendering the browser gets a mostly empty shell and React fetches the data
> and fills it in after load. I use server rendering for anything public and content-driven —
> a job listing page, for example, where search engines need to index it and the first view
> should be fast. I use client rendering for the parts behind a login that are highly
> interactive and personal, like a recruiter dashboard, where SEO is irrelevant and the data
> changes as you click. Next.js lets you mix them per route, so it isn't an all-or-nothing
> decision.

**Q3. Several components in your app need the same piece of data. How do you manage that state?**

> I start by lifting the state to the closest common parent and passing it down as props —
> that's usually enough and it's the simplest thing that works. When the data is genuinely
> app-wide, like the signed-in user or a theme, and passing it down means threading props
> through components that don't care about it, I put it in a React context instead. For
> anything bigger or more frequently updated I'd reach for a state library — Redux or Zustand —
> but I don't start there, because it adds a lot of structure for a problem you might not
> have. And for data that comes from the server I treat it separately, with something like
> React Query, since that's really caching rather than UI state.

**Q4. How would you fetch data from an Express API in a React app, and how do you handle the loading and error states?**

> I'd call the API from inside a `useEffect` when the component mounts, or through a data
> library, and track three things: the data, a loading flag and an error. While loading I show
> a spinner or a skeleton so the user knows something's happening rather than staring at an
> empty screen. If the request fails I show a readable message and a retry option instead of a
> blank page — and I check the response status, because a failed `fetch` doesn't throw on a
> 404 or 500 the way people expect. I also clean up if the component unmounts before the
> request finishes, with an abort controller, so I'm not setting state on something that's
> gone. If several screens need the same call, I pull it into a custom hook so the loading and
> error handling isn't rewritten each time.

**Q5. Tell me about a time you worked with a designer or a backend developer to get a feature shipped.**

> On the candidate matching screen I was building the UI while the backend was still being
> written, so the first thing we did was agree the response shape — what fields the candidate
> object would have and what the match score looked like. That let me build against mock data
> matching that contract and not sit blocked. When the real endpoint landed, one field was
> named differently and the score came back on a different scale than we'd agreed, so we
> talked it through and fixed it on the API side rather than patching around it in the UI. With
> the designer, I flagged early that long job titles broke the card layout, and we settled on
> truncation with a tooltip. Agreeing the contract up front is the part that saved us the most
> time.

---

## Running the demo

1. Schedule an interview for the candidate with **Round = "AI Interview"** — the AI interview
   endpoints only accept that round.
2. Open the interview and start it. Q1 arrives immediately; questions 2–5 arrive after each
   answer is submitted and scored.
3. Leaving mid-interview is recorded as a **FAIL** by design, and an already-finished
   interview can't be restarted from that screen — so use a fresh interview record per demo run.
4. The five scores per answer are internal and never shown to the candidate; only the final
   PASS/FAIL is written back to the interview record.

To pin a set for another role, add it to `_SCRIPTED_ROLES` in
`backend/scripts/services/ai_interview_question_bank.py`.
