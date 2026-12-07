#!/usr/bin/env python3
"""Generate new Knowledge Bowl questions with Google Gemini (free tier works), review them, then merge them in.

Setup:   1. Get a free key at https://aistudio.google.com/apikey
         2. Set it (never commit your key):
              Mac/Linux:   export GEMINI_API_KEY=your-key
              Windows CMD: set GEMINI_API_KEY=your-key
              PowerShell:  $env:GEMINI_API_KEY="your-key"
Steps:   python generate_questions.py --group Art --count 10      # writes questions_pending.json
         python generate_questions.py --review                    # read them, correct answer marked with *
         python generate_questions.py --approve                   # merge pending into questions.json

Two passes: pass 1 writes the questions. Pass 2 fact-checks each one independently and either keeps it,
fixes it, or replaces it with a new question. Fixed and replaced questions are checked again (up to
MAX_ROUNDS times). Anything that still can't be verified is dropped, so you may get fewer than --count.
Use --no-check to skip pass 2.

Generated questions can still be wrong. Always review before approving.
Uses only the Python standard library.
"""
import argparse, json, os, random, re, sys, time, urllib.error, urllib.request

MODEL = os.environ.get("KB_MODEL", "gemini-3.5-flash-lite")   # override with KB_MODEL if Google retires it
API = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
QFILE, PFILE = "questions.json", "questions_pending.json"
MAX_ROUNDS = 3                                                # fact-check rounds per batch


def load(path):
    return json.load(open(path, encoding="utf-8")) if os.path.exists(path) else []


def save(path, data):
    json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def ask_gemini(prompt, temperature=0.8):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        sys.exit("Set GEMINI_API_KEY first (see the top of this file).")
    body = json.dumps({"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json", "temperature": temperature}}).encode()
    req = urllib.request.Request(API.format(MODEL), body, {"content-type": "application/json", "x-goog-api-key": key})
    for attempt in range(4):                      # the free tier is rate limited, so back off and retry
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 3:
                wait = 15 * (attempt + 1)
                print(f"Rate limited or busy ({e.code}), retrying in {wait}s...")
                time.sleep(wait)
                continue
            sys.exit(f"Gemini API error {e.code}: {e.read().decode()[:300]}")


def parse_array(text):
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return []


def norm(s):
    return re.sub(r"\W+", " ", str(s).lower()).strip()


def pick_examples(existing, per_group=2, cap=12):
    """Random style examples, a few from every set, shuffled."""
    by = {}
    for q in existing:
        by.setdefault(q["group"], []).append(q)
    picks = [q for qs in by.values() for q in random.sample(qs, min(per_group, len(qs)))]
    random.shuffle(picks)
    return "\n".join(f"- {q['question']} | correct: {q['options'][0]} | wrong: {'; '.join(q['options'][1:])}"
                     for q in picks[:cap])


def avoid_list(existing, n=60):
    return "\n".join(f"- {q['question']} (answer: {q['options'][0]})" for q in existing[-n:])


def clean(it, seen, fallback_category, seen_ans):
    """Validate one question dict. Returns a normalized dict, or None if it is unusable or a duplicate
    (same question text, or same correct answer as an existing question)."""
    if not isinstance(it, dict):
        return None
    opts = [str(o).strip() for o in it.get("options", [])]
    q = str(it.get("question", "")).strip()
    if len(opts) != 4 or len(set(o.lower() for o in opts)) != 4 or not all(opts) or not q or q.lower() in seen or norm(opts[0]) in seen_ans:
        return None
    return {"category": str(it.get("category") or fallback_category).strip(), "question": q, "options": opts}


# ---------- pass 2: fact-check ----------
def verify(items, group, topic, avoid, examples):
    """Ask the model to independently check each question. Returns {index: verdict dict}."""
    listing = "\n\n".join(
        f"n={i}\nQuestion: {it['question']}\nA) {it['options'][0]}  (claimed correct)\nB) {it['options'][1]}\nC) {it['options'][2]}\nD) {it['options'][3]}"
        for i, it in enumerate(items))
    prompt = f"""You are a meticulous fact-checker for U.S. academic Knowledge Bowl written-round questions (set: "{group}"{f', topic: {topic}' if topic else ''}).
Below are {len(items)} multiple-choice questions. Option A is CLAIMED to be the correct answer. Do not trust that claim.

For each question:
1. Work out the correct answer yourself from the question alone and put it in "my_answer".
2. Check all of these: the claimed answer is actually correct; exactly one option is defensible (no other option could reasonably be correct); the question text does not contain or give away the answer; the question is specific and unambiguous; no unverifiable dates, numbers or "first/only/largest" claims you are unsure about; the wrong options are plausible and the same type as the answer.
3. Give a verdict:
   - "ok": everything passes.
   - "fixed": a small edit to the question or options repairs it.
   - "replace": broken beyond repair. Write a brand-new question for the same set using only facts you are certain of, different from these and from the existing questions below.
For "fixed" and "replace", return the full corrected question with the correct answer as the FIRST of exactly 4 options. If you are not certain of a fact, do not use it.

Style examples (match this difficulty and format when writing fixes or replacements):
{examples}

Existing questions to avoid duplicating:
{avoid}

Questions to check:
{listing}

Reply with ONLY a JSON array, no markdown fences, one object per question:
[{{"n":0,"my_answer":"...","verdict":"ok|fixed|replace","reason":"short reason if not ok","category":"...","question":"...","options":["correct","wrong","wrong","wrong"]}}]
Include category, question and options only when the verdict is "fixed" or "replace"."""
    out = {}
    for v in parse_array(ask_gemini(prompt, temperature=0.2)):
        if isinstance(v, dict) and isinstance(v.get("n"), int):
            out[v["n"]] = v
    return out


def check_all(items, group, topic, avoid, examples, seen, seen_ans):
    """Run up to MAX_ROUNDS fact-check rounds. Returns (verified items, number dropped)."""
    final, todo = [], items
    stats = {"ok": 0, "fixed": 0, "replaced": 0}
    for rnd in range(1, MAX_ROUNDS + 1):
        if not todo:
            break
        print(f"Pass 2, round {rnd}: checking {len(todo)} question(s)...")
        verdicts = verify(todo, group, topic, avoid, examples)
        next_todo = []
        for i, it in enumerate(todo):
            v = verdicts.get(i)
            kind = (v or {}).get("verdict")
            if kind == "ok":
                final.append(it)
                stats["ok"] += 1
            elif kind in ("fixed", "replace"):
                seen.discard(it["question"].lower())          # a fixed question may keep its old wording
                seen_ans.discard(norm(it["options"][0]))
                new = clean(v, seen, it["category"], seen_ans)
                if new:
                    seen.add(new["question"].lower())
                    seen_ans.add(norm(new["options"][0]))
                    next_todo.append(new)                       # corrected questions get checked again
                    stats["fixed" if kind == "fixed" else "replaced"] += 1
                    print(f"  {kind}: {it['question'][:70]}... ({v.get('reason', 'no reason given')})")
                else:
                    print(f"  dropped (bad correction): {it['question'][:70]}...")
            else:
                next_todo.append(it)                            # no verdict came back, so try it again
        todo = next_todo
    if todo:
        print(f"  {len(todo)} question(s) could not be verified in {MAX_ROUNDS} rounds and were dropped.")
    print(f"Pass 2 done: {stats['ok']} verified, {stats['fixed']} fixed, {stats['replaced']} replaced.")
    return final, len(todo)


# ---------- pass 1: write ----------
def generate(group, count, topic, do_check=True):
    existing = load(QFILE) + load(PFILE)
    examples = pick_examples(existing)
    avoid = avoid_list(existing)
    prompt = f"""You write practice questions for a U.S. academic Knowledge Bowl written round: specific, factual, high-school level and up.

Style examples:
{examples}

Write {count} NEW multiple-choice questions for the set "{group}"{f', focused on: {topic}' if topic else ''}.
Rules: exactly 4 options; the FIRST option must be the correct one (the app shuffles them); distractors plausible and the same type as the answer; only facts you are certain of; the question must not contain its own answer; no duplicates of these existing questions, and do not reuse any of their answers:
{avoid}

Reply with ONLY a JSON array, no markdown fences:
[{{"category":"short topic label","question":"...","options":["correct","wrong","wrong","wrong"]}}]"""
    print(f"Pass 1: writing {count} question(s)...")
    seen = {q["question"].strip().lower() for q in existing}
    seen_ans = {norm(q["options"][0]) for q in existing}
    items = []
    for it in parse_array(ask_gemini(prompt)):
        c = clean(it, seen, group, seen_ans)
        if c:
            seen.add(c["question"].lower())
            seen_ans.add(norm(c["options"][0]))
            items.append(c)
    print(f"Pass 1 produced {len(items)} usable question(s).")

    if do_check and items:
        items, _ = check_all(items, group, topic, avoid, examples, seen, seen_ans)

    pending, prefix = load(PFILE), re.sub(r"\W+", "", group.lower())[:8] or "gen"
    n = sum(q["id"].startswith(prefix + "-") for q in existing) + 1
    for c in items:
        pending.append({"id": f"{prefix}-{n:03d}", "group": group, **c})
        n += 1
    save(PFILE, pending)
    print(f"Added {len(items)} question(s) to {PFILE}. Run with --review, then --approve.")


def review():
    pending = load(PFILE)
    if not pending:
        return print("Nothing pending.")
    for q in pending:
        print(f"\n[{q['id']}] ({q['group']} / {q['category']})\n{q['question']}")
        for i, o in enumerate(q["options"]):
            print(f"   {'*' if i == 0 else ' '} {'ABCD'[i]}) {o}")
    print(f"\n{len(pending)} pending. Edit {PFILE} to fix or delete entries, then run --approve.")


def approve():
    pending = load(PFILE)
    if not pending:
        return print("Nothing pending.")
    save(QFILE, load(QFILE) + pending)
    os.remove(PFILE)
    print(f"Merged {len(pending)} question(s) into {QFILE}. Commit and push to update the site.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--group", default="Mixed topics (from the practice packet)", help="question set name, e.g. Art, Sports, Science")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--topic", default="", help="optional focus, e.g. 'Renaissance painters'")
    p.add_argument("--no-check", action="store_true", help="skip the second fact-checking pass")
    p.add_argument("--review", action="store_true")
    p.add_argument("--approve", action="store_true")
    a = p.parse_args()
    review() if a.review else approve() if a.approve else generate(a.group, a.count, a.topic, not a.no_check)