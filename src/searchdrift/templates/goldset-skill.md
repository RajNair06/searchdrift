---
name: searchdrift-goldset
description: Draft a SearchDrift gold set (goldset.yaml) from a team's real search queries - questions plus the answers that count as right - validate it with `searchdrift goldset check`, and hand it to a person to verify before it is frozen. Use when asked to write, extend or fix a gold set for SearchDrift.
---

# Drafting a SearchDrift gold set

A gold set is the exam every search API takes: questions, and the answers that
count as right. SearchDrift sends each question's text to every vendor, exactly
as written, and grades the results against the answers with no LLM. A wrong
answer in the gold set silently marks good vendors wrong, so this file matters
more than any setting.

Your job: draft it. A person's job: check every answer, then freeze it.
**You never freeze a gold set and never remove an `UNVERIFIED` marker.**

## 1. Get the questions from the team, not from yourself

Ask for real queries: search logs, the questions their users or their agent
send, support tickets. SearchDrift is used to pick a search API for *their*
traffic; questions you invent measure something else.

If they have none, say so, and draft questions in the style of their product,
labelled as made up in `description`.

## 2. Keep only questions with a settled answer

Keep a question only if all of these are true:

- **One right answer shape:** a name (a person, product, organisation, place)
  or a page (a URL). Not a list, a number, a date or an opinion.
- **Stable:** the answer will be the same in a year. Drop anything about
  "latest", "current", prices, rankings or news: a vendor would be marked wrong
  for being up to date.
- **Unambiguous:** two careful people would write the same answer.

Drop the rest and tell the person how many you dropped and why.

## 3. Write the question text as a user would

- A natural question, the way the team's users ask it. Don't turn it into
  keywords: keyword queries favour some vendors' engines over others.
- The text is sent as-is to every vendor. Two questions may not share the same
  text, and a key is never reused for a different question.
- `key`: short, lowercase, unique (`linux-creator`, `asyncio-docs`).

## 4. Write the answer

### Name answers: `scoring_unit: entities`

```yaml
- key: linux-creator
  text: Who created the Linux kernel?
  scoring_unit: entities
  gold:
    - {name: Linus Torvalds, aliases: [Linus Torvalds, Torvalds]}
  verification: "UNVERIFIED - https://en.wikipedia.org/wiki/Linux_kernel"
```

A result is right if its **title or the first 500 characters of its text**
contain one of the `aliases` as whole words. Case and punctuation are ignored;
accents are not (list `José` and `Jose` both if you need both).

- `name` is a label and must also be one of the aliases.
- Add the forms a page really uses: full name, surname, a well-known short form.
- **No alias that is common on its own.** `Apple` as an alias of "Apple Inc."
  matches fruit pages; `Python` matches anything about Python. A loose alias
  marks wrong results right, which is worse than missing a right one.
- Several entities in `gold` means several right answers, each needed for full
  recall. Use it only when the question really has several (co-founders).

### Page answers: `scoring_unit: urls`

```yaml
- key: asyncio-docs
  text: Where is the official documentation for Python's asyncio library?
  scoring_unit: urls
  gold:
    - {url: "https://docs.python.org/3/library/asyncio.html"}
  verification: "UNVERIFIED - open the page"
```

A result is right if its URL is the page. `http`/`https`, `www.`, a trailing
`/`, `#fragments` and `utm_*` parameters are ignored.

- **`match: exact`** (the default) for one specific page.
- **`match: prefix`** accepts the page and every page under its path. Use it
  for a docs section (`https://docs.python.org/3/library/asyncio`). Never at a
  site root: `https://python.org/` with prefix would accept the whole site, and
  validation refuses it.
- Several URLs in `gold` = several pages that are **all** expected: a vendor
  returning only one gets half the recall. If two URLs are the same thing
  (an arXiv abstract and its PDF), either list both and accept that, or pick
  the one users want. Say which you chose.
- Use the canonical address you get after redirects, opened in a browser.

### Optional fields

- `intent`: the kind of search, as a lowercase slug the team chooses
  (`discovery`, `troubleshooting`). Use the same few slugs throughout.
- `variant_of`: the key of a question this one rephrases. Write only `key`,
  `text`, `variant_of` and `verification: "UNVERIFIED - same meaning?"`; the
  answer is copied from the original. It must ask exactly the same thing.
- `constraints` (name answers only): conditions stated in the question, each
  with the words that prove it on a page:
  `- {text: released under the MIT license, aliases: [MIT License]}`

A question may not contain any alias of its own answer: pages repeat the words
of a query, so a wrong result would count as right. Validation refuses it.

## 5. Mark every answer UNVERIFIED

Write `verification` as `"UNVERIFIED - <where to check it>"`, in quotes (a
colon inside an unquoted value is invalid YAML). A person replaces it with how
they checked: `"checked 2026-12-29 - https://..."`. Freezing refuses any
question that still says `UNVERIFIED`. That is the point: an answer from a
model is a guess until a person checks it.

## 6. Size and balance

- Aim for **50 or more questions per scoring unit**. With 20, the confidence
  intervals are too wide to tell most vendors apart.
- Cover the team's query types in about the proportion they really occur.

## 7. Validate until it passes

```bash
searchdrift goldset check goldset.yaml
```

It needs no database. Fix every error it names (`questions.12.gold.0: ...` is
question 13, first answer) and run it again. It also lists the questions
still `UNVERIFIED`; at this stage, that should be all of them.

## 8. Hand it over

Tell the person:

1. How many questions, per unit, and how many you dropped (and why).
2. The answers you were least sure of, first.
3. What they do next:
   - open each `verification` source and check the answer;
   - replace `UNVERIFIED - ...` with how they checked it;
   - `searchdrift goldset check goldset.yaml` (no UNVERIFIED left);
   - `searchdrift goldset load goldset.yaml --freeze` (one-way: to change a
     frozen set, copy it and raise `version`).

Stop there. Freezing and running live benchmarks (which spend the team's API
credits) are the person's decisions.
