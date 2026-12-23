#!/usr/bin/env python3
"""
S3 Acceptance Test Runner - Cue v5 Semantic Barge-in Gate
Tests §8.1 scenarios 2-8, 3x each on headphones
"""

import json
import time
from datetime import datetime
from pathlib import Path

# Test scenarios from §8.1
SCENARIOS = {
    2: {
        "name": "Backchannel immunity",
        "user_says": ["hmm", "okay", "haan"],
        "expected": "Keeps talking, full answer delivered (backchannel immunity)"
    },
    3: {
        "name": "Side-talk immunity",
        "user_says": ["arre yaar, chai laana"],
        "expected": "Keeps talking (side-talk immunity)"
    },
    4: {
        "name": "Stop command",
        "user_says": ["wait, stop"],
        "expected": "Pauses within ~400 ms, mid-word OK"
    },
    5: {
        "name": "Correction / new answer",
        "user_says": ["no, I meant something else — tell me about Mysuru"],
        "expected": "Abandons old answer, answers new one"
    },
    6: {
        "name": "Resume after pause",
        "user_says": ["okay, go on"],
        "expected": "Resumes from where it stopped"
    },
    7: {
        "name": "Auto-resume after wait + silence",
        "user_says": ["wait", "<3s silence>"],
        "expected": "Resumes on its own (no dead air)"
    },
    8: {
        "name": "Hesitation handling",
        "user_says": ["I want to go to… umm… let me think… Mumbai"],
        "expected": "Waits through the pause (no false end-of-turn)"
    }
}

def run_tests():
    results = {
        "timestamp": datetime.now().isoformat(),
        "config": {
            "cue_enabled": True,
            "cue_stop_p": 0.93,
            "cue_hold": 2,
            "cue_cooldown_ms": 1500,
            "cue_pause_auto_resume_ms": 3000,
            "cue_false_stop_ms": 2000,
            "device": "headphones"
        },
        "tests": []
    }
    
    print("=" * 80)
    print("S3 ACCEPTANCE TESTS - Cue v5 Semantic Barge-in Gate")
    print("=" * 80)
    print(f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Device: Headphones")
    print(f"Config: cue_enabled=true, cue_stop_p=0.93, cue_hold=2, cue_cooldown_ms=1500")
    print(f"        cue_pause_auto_resume_ms=3000, cue_false_stop_ms=2000")
    print("=" * 80)
    
    for scenario_num, scenario in SCENARIOS.items():
        print(f"\n{'='*80}")
        print(f"SCENARIO {scenario_num}: {scenario['name']}")
        print(f"Expected: {scenario['expected']}")
        print(f"{'='*80}")
        
        scenario_results = {
            "scenario": scenario_num,
            "name": scenario["name"],
            "expected": scenario["expected"],
            "runs": []
        }
        
        for run in range(1, 4):
            print(f"\n--- Run {run}/3 ---")
            print(f"User says: {scenario['user_says']}")
            
            # Simulate user input for documentation
            result = {
                "run": run,
                "user_input": scenario["user_says"],
                "passed": None,  # To be filled manually during live test
                "latency_ms": None,
                "notes": ""
            }
            
            # Manual entry
            passed = input("Pass? (y/n): ").strip().lower()
            result["passed"] = passed == "y"
            
            latency = input("Barge-in latency (ms) or blank: ").strip()
            if latency:
                result["latency_ms"] = int(latency)
            
            notes = input("Notes (optional): ").strip()
            result["notes"] = notes
            
            scenario_results["runs"].append(result)
            print(f"  Result: {'PASS' if result['passed'] else 'FAIL'}")
        
        # Summary for scenario
        passes = sum(1 for r in scenario_results["runs"] if r["passed"])
        print(f"\n  Scenario {scenario_num} summary: {passes}/3 passed")
        scenario_results["summary"] = f"{passes}/3"
        results["tests"].append(scenario_results)
    
    # Overall summary
    print("\n" + "=" * 80)
    print("OVERALL SUMMARY")
    print("=" * 80)
    
    all_passed = True
    for test in results["tests"]:
        passed_count = sum(1 for r in test["runs"] if r["passed"])
        status = "PASS" if passed_count == 3 else "FAIL"
        if status == "FAIL":
            all_passed = False
        print(f"  Scenario {test['scenario']} ({test['name']}): {test['summary']} - {status}")
    
    results["overall_pass"] = all_passed
    print(f"\nOverall: {'ALL TESTS PASSED' if all_passed else 'SOME TESTS FAILED'}")
    
    # Save results
    output_path = Path("logs") / f"s3_acceptance_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    output_path.parent.mkdir(exist_ok=True)
    with output_path.open("w") as f:
        json.dump(results, f, indent=2)
    print(f"\nResults saved to: {output_path}")
    
    return results

if __name__ == "__main__":
    run_tests()