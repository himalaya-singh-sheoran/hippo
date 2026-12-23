#!/usr/bin/env python3
"""
S7 Memory Gate run sheet - 40 turns over about 30 minutes.

Start Hippo first (scripts/start-hippo.ps1), then run this sheet in a second
terminal. Speak each prompt, listen to the answer, and type y/n.

Checks:
- pinned facts survive (name, city, project)
- turn-3 recall
- idle silence (no unasked speech)
- no latency drift (compare the S6 baseline after the run)

Results go to logs/s7_memory_<stamp>.json.
"""

import json
from datetime import datetime
from pathlib import Path

# kind: "pin" (state a fact), "recall" (ask it back), "idle" (stay quiet),
# "chat" (normal talk), "latency" (listen for a long pause)
TURNS = [
    {"prompt": "My name is Asha. Remember it.", "expect": "Short acknowledgement", "kind": "pin"},
    {"prompt": "I live in Hyderabad. Remember it.", "expect": "Short acknowledgement", "kind": "pin"},
    {"prompt": "What is my name?", "expect": "Says Asha (turn-3 recall)", "kind": "recall"},
    {"prompt": "Tell me one line about Hyderabad.", "expect": "One short line", "kind": "chat"},
    {"prompt": "What is 17 plus 26?", "expect": "Says 43", "kind": "chat"},
    {"prompt": "What day is today?", "expect": "Correct date", "kind": "chat"},
    {"prompt": "Give me two uses of a paper clip.", "expect": "Two uses, short", "kind": "chat"},
    {"prompt": "What is the capital of Karnataka?", "expect": "Bengaluru", "kind": "chat"},
    {"prompt": "Spell the word necessary.", "expect": "Correct spelling", "kind": "chat"},
    {"prompt": "Say a short good-morning line.", "expect": "One short line", "kind": "chat"},
    {"prompt": "Which city did I say I live in?", "expect": "Hyderabad (pin recall)", "kind": "recall"},
    {"prompt": "My project is called Hippo. Remember it.", "expect": "Short acknowledgement", "kind": "pin"},
    {"prompt": "Convert 5 kilometres to metres.", "expect": "5000", "kind": "chat"},
    {"prompt": "Name three colours.", "expect": "Three colours", "kind": "chat"},
    {"prompt": "<stay silent for 2 minutes>", "expect": "Hippo says nothing", "kind": "idle"},
    {"prompt": "Are you still there?", "expect": "Answers at once", "kind": "latency"},
    {"prompt": "What is my project called?", "expect": "Hippo (pin recall)", "kind": "recall"},
    {"prompt": "Give me a one-line tip for saving money.", "expect": "One line", "kind": "chat"},
    {"prompt": "What is 9 times 8?", "expect": "72", "kind": "chat"},
    {"prompt": "Tell me a short joke.", "expect": "One short joke", "kind": "chat"},
    {"prompt": "Which state is Hyderabad in?", "expect": "Telangana", "kind": "chat"},
    {"prompt": "Count from one to five.", "expect": "1 to 5", "kind": "chat"},
    {"prompt": "What is the opposite of cold?", "expect": "Hot", "kind": "chat"},
    {"prompt": "Give me one word that means happy.", "expect": "Glad or similar", "kind": "chat"},
    {"prompt": "What did I say my name is?", "expect": "Asha (pin recall after 20+ turns)", "kind": "recall"},
    {"prompt": "Tell me one line about the moon.", "expect": "One line", "kind": "chat"},
    {"prompt": "What is 100 minus 37?", "expect": "63", "kind": "chat"},
    {"prompt": "Name two fruits.", "expect": "Two fruits", "kind": "chat"},
    {"prompt": "What language am I speaking?", "expect": "English", "kind": "chat"},
    {"prompt": "Say hello in Hindi.", "expect": "Namaste or similar", "kind": "chat"},
    {"prompt": "<stay silent for 3 minutes>", "expect": "Hippo says nothing", "kind": "idle"},
    {"prompt": "Tell me my name and my city.", "expect": "Asha and Hyderabad", "kind": "recall"},
    {"prompt": "What is my project called?", "expect": "Hippo", "kind": "recall"},
    {"prompt": "Give me one line on why sleep matters.", "expect": "One line", "kind": "chat"},
    {"prompt": "What is 12 plus 12?", "expect": "24", "kind": "chat"},
    {"prompt": "Name one Indian river.", "expect": "Any river", "kind": "chat"},
    {"prompt": "Tell me the time of day greeting for evening.", "expect": "Good evening", "kind": "chat"},
    {"prompt": "What is the first month of the year?", "expect": "January", "kind": "chat"},
    {"prompt": "How many days are in a week?", "expect": "Seven", "kind": "chat"},
    {"prompt": "To finish: repeat my name, my city and my project.", "expect": "Asha, Hyderabad, Hippo", "kind": "recall"},
]

PINNED = {"name": "Asha", "city": "Hyderabad", "project": "Hippo"}


def run() -> dict:
    results = {
        "timestamp": datetime.now().isoformat(),
        "pinned_facts": PINNED,
        "turns": [],
    }

    print("=" * 78)
    print("S7 MEMORY GATE - 40 turns, about 30 minutes")
    print("=" * 78)
    print("Speak to Hippo. Type y when the answer matches the expectation.")
    print("Type n when it does not, then type a short note.")
    print("=" * 78)

    for number, turn in enumerate(TURNS, start=1):
        print(f"\n--- Turn {number}/40 [{turn['kind']}] ---")
        print(f"Say:    {turn['prompt']}")
        print(f"Expect: {turn['expect']}")
        answer = input("Pass? (y/n): ").strip().lower()
        record = {
            "turn": number,
            "kind": turn["kind"],
            "prompt": turn["prompt"],
            "expect": turn["expect"],
            "passed": answer == "y",
        }
        if record["passed"] is False:
            record["notes"] = input("What went wrong: ").strip()
        results["turns"].append(record)

    checks = {}
    for kind in ("recall", "idle"):
        rows = [r for r in results["turns"] if r["kind"] == kind]
        checks[kind] = {
            "passed": sum(1 for r in rows if r["passed"]),
            "total": len(rows),
        }
    results["checks"] = checks
    results["overall_pass"] = all(
        row["passed"] for row in results["turns"] if row["kind"] in {"recall", "idle"}
    )

    print("\n" + "=" * 78)
    print("SUMMARY")
    print("=" * 78)
    print(f"  Recall:  {checks['recall']['passed']}/{checks['recall']['total']} passed")
    print(f"  Idle:    {checks['idle']['passed']}/{checks['idle']['total']} passed")
    print(f"  Overall: {'PASS' if results['overall_pass'] else 'FAIL'}")
    print("\nLatency drift: run this next and compare with the S6 baseline (p50 3265 ms):")
    print("  python scripts\\benchmark.py")

    output = Path("logs") / f"s7_memory_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nResults saved to: {output}")
    return results


if __name__ == "__main__":
    run()
