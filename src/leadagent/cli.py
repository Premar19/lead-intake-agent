"""Command line entry point:  leadagent <command>

  run-once        process everything waiting (IMAP UNSEEN + data/inbox/*.eml), then exit  [cron/Task Scheduler]
  watch           same, every --interval seconds
  seed-demo       copy N emails from the eval set into data/inbox/ as .eml files
  approve-ui      start the approval web app on http://127.0.0.1:8000
  eval            run the labelled eval (--provider local|hosted|router, --drafts, --limit N)
  report          print minutes saved per lead, cost per lead, etc.
  baseline        time yourself triaging 10 leads by hand (sets MANUAL_MINUTES_PER_LEAD)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time

from .config import settings


async def _process_all() -> list[dict]:
    from .llm import build_router
    from .mcp_client import ToolHub
    from .pipeline import LeadPipeline
    from .store import Store
    from .triggers import folder_messages, imap_messages

    store, router, results = Store(), build_router(), []
    try:
        router.local.warmup()
    except Exception as e:  # local model down: the router will fall back per call
        print(f"[warn] local model warm-up failed: {e}", file=sys.stderr)
    async with ToolHub() as hub:
        pipe = LeadPipeline(router, hub, store)
        for email in imap_messages():
            results.append(await pipe.process(email))
        done = settings.inbox_dir / "processed"
        done.mkdir(parents=True, exist_ok=True)
        for path, email in folder_messages():
            res = await pipe.process(email)
            results.append(res)
            if res.get("status") != "failed":
                shutil.move(str(path), done / path.name)
    return results


def cmd_run_once(_: argparse.Namespace) -> None:
    results = asyncio.run(_process_all())
    for r in results:
        print(json.dumps(r, default=str))
    print(f"processed {len(results)} email(s)")


def cmd_watch(a: argparse.Namespace) -> None:
    print(f"watching IMAP + {settings.inbox_dir} every {a.interval}s (Ctrl+C to stop)")
    while True:
        try:
            for r in asyncio.run(_process_all()):
                print(json.dumps(r, default=str), flush=True)
        except Exception as e:  # keep the scheduler alive; the failure is logged and retried next tick
            print(f"[watch] error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        time.sleep(a.interval)


def cmd_seed(a: argparse.Namespace) -> None:
    from .evaluate import load_cases
    from .triggers import build_eml

    settings.inbox_dir.mkdir(parents=True, exist_ok=True)
    cases = load_cases()[: a.n]
    for c in cases:
        eml = build_eml(c["from"], c["subject"], c["body"], f"<{c['id']}.{int(time.time())}@demo.local>")
        (settings.inbox_dir / f"{c['id']}.eml").write_bytes(eml)
    print(f"wrote {len(cases)} .eml files to {settings.inbox_dir}")


def cmd_ui(a: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("leadagent.approval_app:app", host="127.0.0.1", port=a.port)


def cmd_eval(a: argparse.Namespace) -> None:
    from .evaluate import run

    s = run(provider=a.provider, with_drafts=a.drafts, limit=a.limit, ids=a.ids.split(",") if a.ids else None)
    print(json.dumps(s, indent=2))


# A typical inbox mix, none of them among the demo emails already in the approval queue (L01-L05).
BASELINE_IDS = ["L07", "L09", "L11", "L17", "L20", "L27", "L36", "L41", "L46", "L53"]
MANUAL_STEPS = """For this email, do what a person would do without the agent:
  1. Read it. Decide: who is it (buyer / publisher / consumer / vendor / recruiter / spam),
     is it a real lead, how urgent, which team.
  2. Look the company up (search its name or website, e.g. on find-and-update.company-information.service.gov.uk).
  3. Add a row to data/manual_crm.csv (open it in Excel): date, name, email, company, type, country, volume, budget, priority, team.
  4. Buyers and publishers only: write a reply in your email app as a draft (don't send it).
Spam: just decide and move on."""


def cmd_baseline(a: argparse.Namespace) -> None:
    """Time a person triaging leads by hand, the 'before' half of minutes saved per lead."""
    import csv
    import re

    from .evaluate import load_cases

    data = settings.data_dir
    data.mkdir(parents=True, exist_ok=True)
    sheet = data / "manual_crm.csv"
    if not sheet.exists():
        sheet.write_text("date,name,email,company,type,country,monthly_volume,budget,priority,team\n", encoding="utf-8")
    out = data / "baseline.csv"
    done = {}
    if out.exists():
        done = {r["id"]: r for r in csv.DictReader(out.open(encoding="utf-8"))}
    cases = {c["id"]: c for c in load_cases()}
    todo = [i for i in BASELINE_IDS if i not in done]
    print(f"Manual baseline: {len(done)}/{len(BASELINE_IDS)} done. Ctrl+C stops; run again to continue.\n")
    try:
        for n, cid in enumerate(todo, len(done) + 1):
            c = cases[cid]
            input(f"--- Email {n} of {len(BASELINE_IDS)}. Press Enter to show it and START the timer ---")
            print(f"\nFrom:    {c['from']}\nSubject: {c['subject']}\n\n{c['body']}\n\n{MANUAL_STEPS}\n")
            t0 = time.monotonic()
            input(">>> Press Enter when you have FINISHED this email (timer is running) ")
            secs = round(time.monotonic() - t0, 1)
            guess = input(f"Took {secs / 60:.1f} min. Which type did you decide? buyer / publisher / consumer / vendor / recruitment / spam (not timed, Enter to skip):").strip()
            new = not out.exists()
            with out.open("a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["id", "seconds", "your_type", "correct_type"])
                w.writerow([cid, secs, guess, c["expected"]["category"]])
            done[cid] = {"seconds": secs}
            print()
    except KeyboardInterrupt:
        print("\nStopped. Your times so far are saved; run `leadagent baseline` again to continue.")
    if not done:
        return
    avg_min = sum(float(r["seconds"]) for r in done.values()) / len(done) / 60
    print(f"\n{len(done)} email(s) timed. Average: {avg_min:.1f} minutes per lead.")
    if len(done) == len(BASELINE_IDS):
        env = settings.data_dir.parent / ".env"
        text = env.read_text(encoding="utf-8") if env.exists() else ""
        line = f"MANUAL_MINUTES_PER_LEAD={avg_min:.1f}"
        text = (re.sub(r"(?m)^#?\s*MANUAL_MINUTES_PER_LEAD=.*$", line, text)
                if re.search(r"(?m)^#?\s*MANUAL_MINUTES_PER_LEAD=", text) else text.rstrip("\n") + "\n" + line + "\n")
        env.write_text(text, encoding="utf-8")
        print(f"Saved {line} to .env. `leadagent report` and the approval page now use your measured baseline.")


def cmd_report(_: argparse.Namespace) -> None:
    from .metrics import report
    from .store import Store

    print(json.dumps(report(Store()), indent=2))


def main() -> None:
    p = argparse.ArgumentParser(prog="leadagent")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run-once").set_defaults(fn=cmd_run_once)
    w = sub.add_parser("watch"); w.add_argument("--interval", type=int, default=60); w.set_defaults(fn=cmd_watch)
    s = sub.add_parser("seed-demo"); s.add_argument("-n", type=int, default=10); s.set_defaults(fn=cmd_seed)
    u = sub.add_parser("approve-ui"); u.add_argument("--port", type=int, default=8000); u.set_defaults(fn=cmd_ui)
    e = sub.add_parser("eval")
    e.add_argument("--provider", choices=["local", "hosted", "router"], default="local")
    e.add_argument("--drafts", action="store_true"); e.add_argument("--limit", type=int)
    e.add_argument("--ids", help="comma-separated case ids, e.g. L15,L24")
    e.set_defaults(fn=cmd_eval)
    sub.add_parser("report").set_defaults(fn=cmd_report)
    sub.add_parser("baseline").set_defaults(fn=cmd_baseline)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
