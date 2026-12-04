from cap_eval.reporting.decision import single_run_decision


def arm(name, passed, tokens, seconds, *, valid=10, models=("mock",)):
    return {"id": name, "passed_runs": passed, "valid_runs": valid, "planned_runs": 10,
            "all_attempts": {"usage": {"total_tokens": tokens, "observed_total_tokens": tokens or 0,
                                        "by_model": dict.fromkeys(models, {}), "unconfirmed_models": []},
                             "seconds": seconds, "observed_seconds": seconds,
                             "attempts": 10, "tokens_per_pass": tokens / passed if passed and tokens is not None else None}}


def decision(*arms, grade="exploratory", model_expected=True):
    return single_run_decision(list(arms), [{"evidence_grade": grade}], model_expected=model_expected)


def test_observed_dominance_without_claiming_formal_control():
    d = decision(arm("raw", 6, 200, 60), arm("skill", 9, 100, 40))
    assert d["grade"] == "exploratory"
    assert d["completion_leaders"] == d["token_leaders"] == d["time_leaders"] == ["skill"]
    assert d["overall_winners"] == ["skill"] and d["status"] == "winner"


def test_tradeoff_and_partial_or_incompatible_evidence():
    a, b = arm("skill", 8, 120, 40), arm("workflow", 9, 150, 45)
    d = decision(a, b)
    assert d["completion_leaders"] == ["workflow"] and d["token_leaders"] == ["skill"]
    assert d["status"] == "tradeoff"
    d = decision(a, arm("workflow", 9, None, 45))
    assert d["completion_leaders"] == ["workflow"] and not d["token_leaders"]
    assert d["status"] == "insufficient"
    assert decision(a, arm("workflow", 9, 150, 45, valid=9))["completion_leaders"] == []
    assert decision(a, b, grade="incompatible")["completion_leaders"] == []


def test_ties_and_model_free_comparison():
    a, b = arm("a", 9, None, 40, models=()), arm("b", 9, None, 40, models=())
    assert decision(a, b, model_expected=False)["status"] == "tie"
    c = arm("c", 6, None, 60, models=())
    d = decision(a, b, c, model_expected=False)
    assert d["status"] == "winner" and set(d["overall_winners"]) == {"a", "b"}
    assert not d["model_expected"] and not d["token_leaders"]
    d = decision(arm("a", 9, 1, 1), arm("b", 7, 2, 2, models=("other",)))
    assert d["status"] == "insufficient" and not d["token_leaders"]


def test_failed_control_is_not_an_efficient_success():
    d = decision(arm("good", 10, 100, 100), arm("bad", 0, 1, 1))
    assert d["status"] == "only_success" and d["overall_winners"] == ["good"]
    assert d["token_leaders"] == ["bad"]  # still reports observed consumption
    d = decision(arm("a", 0, 1, 1), arm("b", 0, 2, 2))
    assert d["status"] == "no_success" and not d["overall_winners"]
