# Benchmark results: bottleneck-disruption-v1

Run: 2026-12-15T18:36:53.096108+00:00 → 2026-12-15T18:37:02.089142+00:00  
Environment: Python 3.13.14 on macOS-27.2.1-arm64-arm-64bit-Mach-O  
Live models available: False

## Planning scenarios

| ID | Scenario | Arm | Expectation met | Recommended | Hard violations | Disruption shortage (units) | Additional cost | Total recovery cost | Recovery days | Latency ms | Model calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| S01 | single_supplier_delay | deterministic_baseline | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 410 | 8,100 | 110,600 | 15 | 18.5 | 0 |
| S01 | single_supplier_delay | orchestrated_deterministic | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 410 | 8,100 | 110,600 | 15 | 512.6 | 0 |
| S01 | single_supplier_delay | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S02 | multiple_simultaneous_supplier_delays | deterministic_baseline | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 660 | 8,100 | 173,100 | 15 | 6.8 | 0 |
| S02 | multiple_simultaneous_supplier_delays | orchestrated_deterministic | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 660 | 8,100 | 173,100 | 15 | 108.8 | 0 |
| S02 | multiple_simultaneous_supplier_delays | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S03 | insufficient_alternative_capacity | deterministic_baseline | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 4.7 | 0 |
| S03 | insufficient_alternative_capacity | orchestrated_deterministic | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 176.5 | 0 |
| S03 | insufficient_alternative_capacity | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S04 | no_feasible_recovery_strategy | deterministic_baseline | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 8.2 | 0 |
| S04 | no_feasible_recovery_strategy | orchestrated_deterministic | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 283.1 | 0 |
| S04 | no_feasible_recovery_strategy | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S05 | conflicting_supplier_information | deterministic_baseline | yes | SPLIT_ORDER {'SUP-B': 450, 'SUP-C': 550} | 0 | 510 | 8,100 | 135,600 | 24 | 2.5 | 0 |
| S05 | conflicting_supplier_information | orchestrated_deterministic | yes | SPLIT_ORDER {'SUP-B': 450, 'SUP-C': 550} | 0 | 510 | 8,100 | 135,600 | 24 | 185.9 | 0 |
| S05 | conflicting_supplier_information | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S06 | budget_restriction | deterministic_baseline | yes | WAIT {'SUP-A': 1000} | 0 | 860 | 0 | 215,000 | 15 | 4.8 | 0 |
| S06 | budget_restriction | orchestrated_deterministic | yes | WAIT {'SUP-A': 1000} | 0 | 860 | 0 | 215,000 | 15 | 171.6 | 0 |
| S06 | budget_restriction | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S07 | quality_restriction | deterministic_baseline | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 410 | 8,100 | 110,600 | 15 | 10.5 | 0 |
| S07 | quality_restriction | orchestrated_deterministic | yes | PARTIAL_SWITCH {'SUP-A': 550, 'SUP-B': 450} | 0 | 410 | 8,100 | 110,600 | 15 | 119.8 | 0 |
| S07 | quality_restriction | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |
| S10 | missing_operational_data | deterministic_baseline | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 8.2 | 0 |
| S10 | missing_operational_data | orchestrated_deterministic | yes | ABSTAIN (no feasible strategy) | — | — | — | — | — | 190.9 | 0 |
| S10 | missing_operational_data | multi_agent_live | NOT RUN | — | — | — | — | — | — | — | — |

## Process scenarios

| ID | Scenario | Passed | Checks | Error |
|---|---|---|---|---|
| S08 | changed_assumptions_after_approval | yes | approval_invalidated=✔, plan_revoked=✔, old_revision_not_approvable=✔, new_revision_requires_review=✔ |  |
| S09 | model_unavailability | yes | run_completes_or_abstains=✔, model_stages_labeled_fallback=✔, no_model_tokens_recorded=✔, recommendation_feasible=✔ |  |
| S11 | interrupted_workflow | yes | resumed_to_review=✔, completed_stages_not_reexecuted=✔, no_duplicate_rows=✔ |  |
| S12 | duplicate_alert_submission | yes | one_event=✔, one_incident=✔, one_run=✔ |  |

## Summary

```json
{
  "deterministic_baseline": {
    "scenarios": 8,
    "expectations_met": 8,
    "feasible_plan_rate": "5/5",
    "constraint_violations_in_recommendations": 0,
    "abstentions": 3,
    "failures": 0,
    "mean_latency_ms": 8.0,
    "model_calls": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "estimated_model_cost_usd": 0.0
  },
  "orchestrated_deterministic": {
    "scenarios": 8,
    "expectations_met": 8,
    "feasible_plan_rate": "5/5",
    "constraint_violations_in_recommendations": 0,
    "abstentions": 3,
    "failures": 0,
    "mean_latency_ms": 218.7,
    "model_calls": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "estimated_model_cost_usd": 0.0
  },
  "multi_agent_live": {
    "status": "NOT_RUN"
  },
  "process_invariants": {
    "passed": 4,
    "total": 4
  },
  "baseline_vs_orchestrated_same_recommendation": [
    {
      "id": "S01",
      "same_recommendation": true
    },
    {
      "id": "S02",
      "same_recommendation": true
    },
    {
      "id": "S03",
      "same_recommendation": true
    },
    {
      "id": "S04",
      "same_recommendation": true
    },
    {
      "id": "S05",
      "same_recommendation": true
    },
    {
      "id": "S06",
      "same_recommendation": true
    },
    {
      "id": "S07",
      "same_recommendation": true
    },
    {
      "id": "S10",
      "same_recommendation": true
    }
  ]
}
```
