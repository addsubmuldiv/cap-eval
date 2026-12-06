from cap_eval.reporting.decision import single_run_decision


def arm(name, passed, tokens, seconds, *, valid=10, models=("mock",)):
    return {"id": name, "passed_runs": passed, "valid_runs": valid, "planned_runs": 10,
            "all_attempts": {"usage": {"total_tokens": tokens, "observed_total_tokens": tokens or 0,
                                        "by_model": dict.fromkeys(models, {}), "unconfirmed_models": []},
                             "seconds": seconds, "observed_seconds": seconds,
                             "attempts": 10, "tokens_per_pass": tokens / passed if passed and tokens is not None else None}}


def decision(*arms, grade="exploratory", model_expected=True):
    return single_run_decision(list(arms), [{"evidence_grade": grade}], model_expected=model_expected)


def test_independent_metrics_no_overall_judgment():
    d = decision(arm("raw", 6, 200, 60), arm("skill", 9, 100, 40))
    assert d["grade"] == "exploratory"
    assert d["completion_leaders"] == d["token_leaders"] == d["time_leaders"] == ["skill"]
    assert d["status"] == "observed" and "overall_winners" not in d


def test_rank_by_each_metric_without_weighting():
    d = decision(arm("skill-a", 5, 120, 40), arm("skill-b", 4, 110, 30), arm("skill-c", 2, 130, 50))
    assert d["ranks"]["passed_tasks"] == {"skill-a": 1, "skill-b": 2, "skill-c": 3}
    assert d["ranks"]["seconds"] == {"skill-a": 2, "skill-b": 1, "skill-c": 3}
    assert d["ranks"]["tokens"] == {"skill-a": 2, "skill-b": 1, "skill-c": 3}
    assert "overall_winners" not in d
    from cap_eval.reporting.report import decision_markdown
    from cap_eval.reporting.decision import decision_text
    rendered = "\n".join(decision_markdown(d))
    assert "skill-a" in rendered and "候选总耗时 40.000 秒" in rendered
    assert "第 2 名" not in rendered and "第 1 名" not in rendered
    assert "胜出" not in rendered and "综合胜者" not in rendered
    assert "winner" not in decision_text(d).lower()
    assert "Lowest" not in decision_text(d) and "Most passed" not in decision_text(d)


def test_partial_or_incompatible_evidence():
    a, b = arm("skill", 8, 120, 40), arm("workflow", 9, 150, 45)
    d = decision(a, arm("workflow", 9, None, 45))
    assert d["completion_leaders"] == ["workflow"] and not d["token_leaders"]
    assert d["ranks"]["seconds"] == {"skill": 1, "workflow": 2}
    assert decision(a, arm("workflow", 9, 150, 45, valid=9))["completion_leaders"] == []
    assert decision(a, b, grade="incompatible")["completion_leaders"] == []


def test_single_candidate_usage_coverage_is_independent_of_comparability():
    measured = single_run_decision([arm("raw", 6, 100, 40)], [])
    assert "incomplete_tokens" not in measured["limitations"]
    assert measured["status"] == "single_candidate" and measured["ranks"]["tokens"] == {}
    partial = single_run_decision([arm("raw", 6, None, 40)], [])
    assert "incomplete_tokens" in partial["limitations"]


def test_ties_and_model_free_comparison():
    a, b = arm("a", 9, None, 40, models=()), arm("b", 9, None, 40, models=())
    c = arm("c", 6, None, 60, models=())
    d = decision(a, b, c, model_expected=False)
    assert d["ranks"]["passed_tasks"] == {"a": 1, "b": 1, "c": 3}
    assert d["ranks"]["seconds"] == {"a": 1, "b": 1, "c": 3}
    assert not d["model_expected"] and not d["token_leaders"]
    d = decision(arm("a", 9, 1, 1), arm("b", 7, 2, 2, models=("other",)))
    assert not d["token_leaders"] and "different_models" in d["limitations"]


def test_failed_control_reports_raw_consumption_only():
    good, bad = arm("good", 10, 100, 100), arm("bad", 0, 1, 1)
    d = decision(good, bad)
    assert d["completion_leaders"] == ["good"]
    assert not d["token_leaders"] and not d["time_leaders"]
    assert "overall_winners" not in d
    assert d["rows"][1]["tokens_per_pass"] is None
    assert d["rows"][1]["tokens"] == d["rows"][1]["seconds"] == 1
    second = arm("second", 7, 150, 70)
    d = decision(good, bad, second)
    assert d["ranks"]["tokens"] == {"good": 1, "second": 2}
    assert d["ranks"]["seconds"] == {"good": 2, "second": 1}
    assert not decision(bad, arm("other", 0, 5, 3))["completion_leaders"]
