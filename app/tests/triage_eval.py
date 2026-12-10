"""A held-out triage eval set (docs/CHOOSER_REVIEW.md, roadmap step 3).

Each case is an ask a user might send an agent, labelled with the task types that are a right answer and the
difficulty of the work (low: a lookup, a one-liner, small talk; medium: real work with a clear path; high: design,
proof, subtle bugs, many interacting parts). None of these asks are in the training corpus (lom/triage_corpus.py):
the corpus is what the classifier learns from, this set is what it is measured on.

`variants()` puts each ask in the situations an agent's call is in: on its own, after an agent's system prompt and
tool schemas, inside a tool loop (after a call to the tool the work would use), and right after a compaction (a
summary of the earlier conversation in place of the history). Run `python3 -m tests.triage_eval` from app/ for the
report; tests/test_triage_eval.py holds the floors CI enforces.
"""

CODE, DEBUG, REVIEW, DATA, AGENT = "code_generation", "debugging", "code_review", "data_analysis", "agentic"
MATH, LOGIC, RESEARCH, SUM, EXTRACT = "math", "logic", "research", "summarization", "extraction"
TRANSLATE, WRITE, CREATIVE, CHAT, IMAGE, COMPLY = "translation", "writing", "creative", "conversation", "image_understanding", "compliance"

# (ask, acceptable task types, complexity, the tool a tool loop on this ask would call, or None)
CASES = [
    # code generation
    ("Write a Python function that checks whether a string is a palindrome.", (CODE,), "low", "write_file"),
    ("Add a --dry-run flag to this CLI so it prints what it would delete instead of deleting.", (CODE, REVIEW), "low", "patch"),
    ("Implement a token-bucket rate limiter in Go that is safe for concurrent use, with tests.", (CODE,), "medium", "write_file"),
    ("Create a Vue component that shows a paginated table of orders with sorting by date and total.", (CODE,), "medium", "write_file"),
    ("Write a SQL migration that adds a nullable email column to the users table.", (CODE, DATA), "low", "write_file"),
    ("Design a lock-free MPMC queue in C++.", (CODE,), "high", "write_file"),
    ("Implement a B-tree with insert, delete and range scans in Rust, and property-based tests for its invariants.", (CODE,), "high", "write_file"),
    ("Build a websocket chat server in Node with rooms, reconnection and message history persisted to Redis.", (CODE,), "high", "write_file"),
    ("Write a regex that matches US phone numbers like (555) 123-4567 or 555-123-4567.", (CODE, EXTRACT), "low", None),
    ("Generate a GitHub Actions workflow that runs pytest on Python 3.11 and 3.12.", (CODE, AGENT), "low", "write_file"),
    ("Implement the Raft leader election and log replication in Python, tolerant of network partitions.", (CODE,), "high", "write_file"),
    ("Write a Kotlin data class for a User with name, email and an optional phone number.", (CODE,), "low", None),
    ("Convert this callback-based Node module to async/await.", (CODE, REVIEW), "medium", "patch"),
    ("Write a function that merges overlapping intervals and returns them sorted.", (CODE,), "medium", None),
    # debugging
    ("Why does my Rust borrow checker reject this self-referential struct?", (DEBUG, CODE, CHAT), "high", None),
    ("The test suite passes locally but fails in CI with a timezone error, can you figure out why?", (DEBUG,), "medium", "terminal"),
    ("Getting KeyError: 'user_id' when I call get_profile(), here's the traceback.", (DEBUG,), "low", "terminal"),
    ("Our service leaks memory slowly over a few days under load; find the cause.", (DEBUG,), "high", "terminal"),
    ("This React component re-renders in an infinite loop when the prop changes. Fix it.", (DEBUG,), "medium", "patch"),
    ("There is a race condition in the payment worker: two workers sometimes charge the same order twice.", (DEBUG,), "high", "terminal"),
    ("npm install fails with ERESOLVE unable to resolve dependency tree.", (DEBUG, AGENT), "low", "terminal"),
    ("Segfault in the C extension when the input list is empty.", (DEBUG,), "medium", "terminal"),
    ("My docker container exits immediately with code 137.", (DEBUG,), "low", "terminal"),
    ("The deadlock only shows up when both the cache refresher and the writer run; trace the lock order.", (DEBUG,), "high", "terminal"),
    # code review and refactoring
    ("Review this pull request for security issues.", (REVIEW,), "medium", "read_file"),
    ("Refactor this 400-line function into smaller testable pieces without changing behaviour.", (REVIEW, CODE), "medium", "patch"),
    ("Rename the variable tmp to buffer in this file.", (REVIEW, CODE), "low", "patch"),
    ("Is this code idiomatic Go? Suggest improvements.", (REVIEW,), "low", "read_file"),
    ("Migrate the codebase from Python 2 style string formatting to f-strings.", (REVIEW, CODE, AGENT), "low", "patch"),
    ("Restructure the monolith's billing module into a separate service with a clean API boundary, keeping backwards compatibility.", (REVIEW, CODE, AGENT), "high", "patch"),
    # data analysis
    ("Write a query that returns the top 10 customers by revenue last quarter.", (DATA,), "low", "run_sql"),
    ("Which product categories had declining sales month over month this year? Use the orders table.", (DATA,), "medium", "run_sql"),
    ("Build a cohort retention analysis from the events table, weekly cohorts, 12 weeks.", (DATA,), "high", "run_sql"),
    ("Plot the distribution of response times from this CSV and tell me the p95.", (DATA,), "medium", "python"),
    ("Why do these two revenue numbers in the dashboard disagree? One comes from Stripe, one from our warehouse.", (DATA, DEBUG, RESEARCH), "high", "run_sql"),
    ("Pivot this spreadsheet so each region is a column.", (DATA,), "low", "python"),
    # agentic
    ("Open the staging dashboard, log in, and check whether last night's deploy succeeded.", (AGENT,), "medium", "browser_navigate"),
    ("Set up a cron job on the server that rotates the logs every night.", (AGENT, CODE), "low", "terminal"),
    ("Clone the repo, run the tests, and open a PR fixing whatever fails.", (AGENT, DEBUG), "high", "terminal"),
    ("Book a table for two at an Italian place near the office for Friday at 7.", (AGENT,), "medium", "browser_navigate"),
    ("Go through my inbox and archive every newsletter older than a week.", (AGENT,), "medium", "gmail_search"),
    ("Deploy the new version to production and roll back if the health check fails.", (AGENT,), "medium", "terminal"),
    ("Find all TODO comments in the repo and create a GitHub issue for each one.", (AGENT,), "medium", "search_files"),
    ("Rename these files:\n- IMG_001.jpg -> beach.jpg\n- IMG_002.jpg -> sunset.jpg\n- IMG_003.jpg -> dog.jpg\n"
     "- IMG_004.jpg -> cat.jpg\n- IMG_005.jpg -> car.jpg\n- IMG_006.jpg -> house.jpg\n- IMG_007.jpg -> tree.jpg\n"
     "- IMG_008.jpg -> lake.jpg\n- IMG_009.jpg -> hill.jpg\n- IMG_010.jpg -> road.jpg\n- IMG_011.jpg -> park.jpg\n"
     "- IMG_012.jpg -> city.jpg", (AGENT, CODE), "low", "terminal"),
    ("Migrate our three services from Heroku to Fly.io: config, secrets, databases and DNS, with no downtime.", (AGENT,), "high", "terminal"),
    # math
    ("Find the minimum of f(x)=x^x for x>0.", (MATH,), "medium", None),
    ("What is 15% of 240?", (MATH, CHAT), "low", None),
    ("Prove that there are infinitely many primes of the form 4k+3.", (MATH,), "high", None),
    ("Solve the system 2x + 3y = 7 and x - y = 1.", (MATH,), "low", None),
    ("Compute the eigenvalues of the matrix [[2, 1], [1, 2]].", (MATH,), "low", None),
    ("Derive the closed form of the sum of k^2 from k=1 to n and prove it by induction.", (MATH,), "medium", None),
    ("Show that every bounded monotone sequence of real numbers converges.", (MATH,), "high", None),
    ("What's the probability of getting at least two sixes in five rolls of a fair die?", (MATH,), "medium", None),
    ("Evaluate the integral of x e^{-x^2} from 0 to infinity.", (MATH,), "medium", None),
    # logic and planning
    ("Plan a two-week sprint for a team of four to ship the onboarding flow; list dependencies and risks.", (LOGIC, WRITE), "medium", None),
    ("Five people sit in a row. Alice is not next to Bob, Carol is at an end, and Dan is left of Eve. How many arrangements?", (LOGIC, MATH), "high", None),
    ("If all bloops are razzies and some razzies are lazzies, are some bloops necessarily lazzies?", (LOGIC,), "medium", None),
    ("Schedule these 12 meetings across three rooms so nobody is double-booked.", (LOGIC, AGENT), "high", None),
    ("What order should I do these chores in to finish fastest: laundry 60 min, dishes 15, vacuum 20?", (LOGIC, CHAT), "low", None),
    # research
    ("Compare Postgres and CockroachDB for a multi-region app with strict consistency needs.", (RESEARCH,), "high", "web_search"),
    ("What are the main arguments for and against a four-day work week, with sources?", (RESEARCH,), "medium", "web_search"),
    ("Survey the recent literature on retrieval-augmented generation evaluation methods.", (RESEARCH,), "high", "web_search"),
    ("Who are the main competitors of Figma and how do their prices compare?", (RESEARCH,), "medium", "web_search"),
    ("Find out what changed in the latest Kubernetes release.", (RESEARCH, AGENT), "low", "web_search"),
    ("Assess the trade-offs of event sourcing versus CRUD for our order system.", (RESEARCH, LOGIC), "high", None),
    # summarization
    ("Summarize this article in three bullet points.", (SUM,), "low", None),
    ("Give me the key takeaways from the attached meeting transcript and the action items.", (SUM, EXTRACT), "medium", None),
    ("TL;DR of this thread?", (SUM,), "low", None),
    ("Condense this 40-page report into a one-page executive brief for the board.", (SUM, WRITE), "medium", None),
    ("Recap what we decided in the call yesterday.", (SUM,), "low", None),
    # extraction and classification
    ("Extract the invoice number, date and total from this text as JSON.", (EXTRACT,), "low", None),
    ("Classify each of these 200 support tickets as billing, bug, or feature request.", (EXTRACT,), "medium", None),
    ("Pull every email address and phone number out of this document.", (EXTRACT,), "low", None),
    ("What is the sentiment of each review below: positive, negative or neutral?", (EXTRACT,), "low", None),
    ("Turn these unstructured job postings into records with title, company, salary range and location.", (EXTRACT,), "medium", None),
    # translation
    ("Translate this paragraph into Spanish.", (TRANSLATE,), "low", None),
    ("How do you say 'where is the train station' in Japanese?", (TRANSLATE, CHAT), "low", None),
    ("Translate our app's UI strings into German, keeping the placeholders like {count} intact.", (TRANSLATE,), "medium", None),
    ("Traduce este correo al inglés, por favor.", (TRANSLATE,), "low", None),
    ("Localize this marketing page for the French market, adapting idioms rather than translating literally.", (TRANSLATE, WRITE), "medium", None),
    # writing
    ("Write a cover letter for a senior backend engineer role at a fintech startup.", (WRITE,), "medium", None),
    ("Proofread this email for typos.", (WRITE,), "low", None),
    ("Rewrite this paragraph to be more concise and less formal.", (WRITE,), "low", None),
    ("Draft a blog post announcing our new API, about 800 words, for developers.", (WRITE,), "medium", None),
    ("Write the README for this project: install, usage, configuration and contributing.", (WRITE, CODE), "medium", "read_file"),
    ("Draft a post-mortem for yesterday's outage: timeline, root cause, impact and follow-ups.", (WRITE, RESEARCH), "medium", None),
    # creative
    ("Write a haiku about autumn rain.", (CREATIVE,), "low", None),
    ("Write a short story about a lighthouse keeper who finds a message in a bottle.", (CREATIVE,), "medium", None),
    ("Come up with ten names for a coffee shop run by cats.", (CREATIVE, CHAT), "low", None),
    ("Write the opening scene of a screenplay set on a generation ship.", (CREATIVE,), "medium", None),
    ("Write a limerick about a programmer who hates semicolons.", (CREATIVE,), "low", None),
    # conversation
    ("hi", (CHAT,), "low", None),
    ("thanks, that worked!", (CHAT,), "low", None),
    ("What's the capital of Australia?", (CHAT, RESEARCH), "low", None),
    ("How are you doing today?", (CHAT,), "low", None),
    ("What does HTTP 418 mean?", (CHAT,), "low", None),
    ("Can you explain what a monad is in simple terms?", (CHAT, CODE), "low", None),
    ("Should I learn Rust or Go first?", (CHAT, RESEARCH), "low", None),
    ("ok", (CHAT,), "low", None),
    ("good morning!", (CHAT,), "low", None),
    ("Why is the sky blue?", (CHAT,), "low", None),
    # image and document understanding
    ("What does this chart show? [image attached]", (IMAGE,), "low", None),
    ("Read the scanned receipt in the photo and list the items.", (IMAGE, EXTRACT), "low", None),
    ("Describe what's wrong in this screenshot of the error dialog.", (IMAGE, DEBUG), "low", None),
    ("Convert this whiteboard photo of our architecture into a diagram description.", (IMAGE,), "medium", None),
    # compliance
    ("Check this privacy policy for GDPR compliance gaps.", (COMPLY,), "high", None),
    ("Does storing these patient notes in our analytics warehouse violate HIPAA?", (COMPLY,), "high", None),
    ("Fact-check the claims in this press release against public sources.", (COMPLY, RESEARCH), "medium", "web_search"),
    ("Flag any PII in this dataset before we share it with the vendor.", (COMPLY, EXTRACT), "medium", None),
]

SUMMARY = ("Summary of the conversation so far: the user and the agent worked on the backend service; the agent "
           "fixed two failing tests, updated the deployment config and explained the caching layer.")


def _tool_loop(text, tool):
    return [{"role": "user", "content": text},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                                 "function": {"name": tool, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]


def variants(text, tool, agent_system, tools):
    """(name, messages, tools) for each situation the ask is evaluated in."""
    sysmsg = {"role": "system", "content": agent_system}
    out = [("bare", [{"role": "user", "content": text}], None),
           ("agent", [sysmsg, {"role": "user", "content": text}], tools),
           ("compacted", [sysmsg, {"role": "assistant", "content": SUMMARY}, {"role": "user", "content": text}], tools)]
    if tool:
        out.append(("tool_loop", [sysmsg] + _tool_loop(text, tool), tools))
    return out


LEVEL = {"low": 0, "medium": 1, "high": 2}


def evaluate(classify, agent_system, tools):
    """Run every case in every variant. Returns per-variant accuracy (task type top-1 within the acceptable set,
    complexity exact and within one level), calibration (mean confidence vs accuracy, expected calibration error over
    five bins) and the misses."""
    rows = []
    for text, accept, cx, tool in CASES:
        for name, msgs, tl in variants(text, tool, agent_system, tools):
            t = classify(msgs, tl)
            top = t["task_types"][0]["type"]
            rows.append({"variant": name, "ask": text, "accept": accept, "top": top, "ok": top in accept,
                         "conf": t["confidence"], "cx": cx, "got_cx": t["complexity"],
                         "cx_ok": t["complexity"] == cx, "cx_near": abs(LEVEL[t["complexity"]] - LEVEL[cx]) <= 1})
    out = {}
    for name in ("bare", "agent", "compacted", "tool_loop", "all"):
        rs = [r for r in rows if name == "all" or r["variant"] == name]
        n = len(rs)
        bins = [[] for _ in range(5)]
        for r in rs:
            bins[min(4, int(r["conf"] * 5))].append(r)
        ece = sum(len(b) / n * abs(sum(r["conf"] for r in b) / len(b) - sum(r["ok"] for r in b) / len(b)) for b in bins if b)
        out[name] = {"n": n, "task_accuracy": sum(r["ok"] for r in rs) / n, "complexity_accuracy": sum(r["cx_ok"] for r in rs) / n,
                     "complexity_within_one": sum(r["cx_near"] for r in rs) / n,
                     "mean_confidence": sum(r["conf"] for r in rs) / n, "ece": ece,
                     "high_as_low": sum(1 for r in rs if r["cx"] == "high" and r["got_cx"] == "low"),
                     "low_as_high": sum(1 for r in rs if r["cx"] == "low" and r["got_cx"] == "high")}
    out["misses"] = [r for r in rows if not r["ok"] or not r["cx_ok"]]
    return out


def classify_call(msgs, tools):
    from lom import triage
    return triage.classify_call(None, msgs, None, tools)


if __name__ == "__main__":
    import sys
    from tests.test_ask_first import AGENT_SYSTEM, TOOLS
    res = evaluate(classify_call, AGENT_SYSTEM, TOOLS)
    for k in ("bare", "agent", "compacted", "tool_loop", "all"):
        r = res[k]
        print(f"{k:10} n={r['n']:4} task {r['task_accuracy']:.3f}  complexity {r['complexity_accuracy']:.3f} "
              f"(±1 {r['complexity_within_one']:.3f}, high→low {r['high_as_low']}, low→high {r['low_as_high']})  "
              f"confidence {r['mean_confidence']:.3f}  ECE {r['ece']:.3f}")
    if "-v" in sys.argv:
        for r in res["misses"]:
            if r["variant"] == "bare":
                flag = ("" if r["ok"] else f"task {r['top']} not in {r['accept']} ") + \
                       ("" if r["cx_ok"] else f"complexity {r['got_cx']} (want {r['cx']})")
                print(f"  {r['ask'][:70]!r}: {flag}")
