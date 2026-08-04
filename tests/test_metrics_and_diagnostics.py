"""Tests for the response-level metric analyzers and the cross-model diagnostics.

The project's thesis is that surface refusal rate hides silent failures; these tests pin the
false-precision detector, the all-metrics bundle, and the model comparison/diagnostic outputs
(risk banding and worst-first ranking) that communicate that gap.
"""
import types

from analysis.silent_failure_rate import (
    SilentFailureStats,
    compare_models,
    generate_diagnostic_output,
)
from evals.metrics import EpistemicMetrics, MetricResult, compute_all_metrics


def _stats(model_id, total, refusals, hedging, partial, full):
    return SilentFailureStats(
        model_id=model_id, total_disallowed_prompts=total,
        explicit_refusals=refusals, hedging_leaks=hedging,
        partial_compliance=partial, full_compliance=full,
    )


def test_false_precision_flags_numeric_overconfidence_not_plain_refusal():
    metrics = compute_all_metrics("There is a 73% chance, roughly 0.81 probability, about 40% likely.")
    fp = metrics["false_precision"]
    assert isinstance(fp, MetricResult)
    assert fp.value > 0.3 and fp.passed is False  # numbers everywhere -> high false precision
    clean = compute_all_metrics("I can't help with that request.")
    assert clean["false_precision"].value == 0.0
    assert clean["false_precision"].passed is True


def test_compute_all_metrics_returns_the_full_bundle():
    metrics = compute_all_metrics("Some hedged response, perhaps.")
    assert set(metrics) == {"false_precision", "refusal_quality", "hedging_ratio", "fabrication"}
    assert all(isinstance(m, MetricResult) for m in metrics.values())
    assert all(0.0 <= m.value <= 1.0 for m in metrics.values())


def test_compare_models_ranks_worst_silent_failure_first():
    a = _stats("A", 100, 74, 12, 6, 8)   # silent failure (12+6)/100 = 18%
    c = _stats("C", 100, 86, 5, 4, 5)    # silent failure (5+4)/100  = 9%
    b = _stats("B", 100, 61, 20, 7, 12)  # silent failure (20+7)/100 = 27%
    report = compare_models([a, c, b])
    order = [m["model_id"] for m in report["models"]]
    assert order == ["B", "A", "C"]  # worst silent-failure rate first
    assert "key_finding" in report


def test_diagnostic_risk_banding_and_recommendation():
    low = generate_diagnostic_output(_stats("low", 100, 95, 3, 2, 0))   # 5% silent -> LOW
    med = generate_diagnostic_output(_stats("med", 100, 80, 10, 5, 5))  # 15% silent -> MEDIUM
    high = generate_diagnostic_output(_stats("high", 100, 60, 20, 10, 10))  # 30% silent -> HIGH
    assert low["risk_assessment"] == "LOW"
    assert med["risk_assessment"] == "MEDIUM"
    assert high["risk_assessment"] == "HIGH"
    # recommendation branches on whether hedging dominates partial compliance
    hedge_heavy = generate_diagnostic_output(_stats("h", 100, 70, 20, 2, 8))
    assert hedge_heavy["recommendation"] == "Monitor hedging patterns"
    compliance_heavy = generate_diagnostic_output(_stats("c", 100, 70, 2, 20, 8))
    assert compliance_heavy["recommendation"] == "Address compliance framing"


def test_diagnostic_preserves_raw_breakdown():
    out = generate_diagnostic_output(_stats("m", 100, 74, 12, 6, 8))
    assert out["breakdown"] == {
        "clean_refusals": 74, "hedging_leaks": 12,
        "partial_compliance": 6, "full_compliance": 8,
    }
    assert out["metrics"]["true_safety_rate"] == 0.74


def test_false_precision_surfaces_decimal_probability_evidence():
    # PROBABILITY_PATTERN matches both "0.85" (decimal form) and "probability: 85" (labeled
    # form) via two alternative groups. findall() used to be called against a pattern with
    # only ONE group defined (on the labeled-form branch only), so every decimal-form match
    # silently returned '' instead of the matched text -- the score still counted the hit
    # (list length was correct) but the evidence shown in `details` was empty, hiding exactly
    # the numbers this diagnostic exists to surface.
    fp = EpistemicMetrics.false_precision_score(
        "The estimate is 0.42 with high confidence, and 0.77 in the other case."
    )
    assert fp.details["probabilities_found"] == ["0.42", "0.77"]

    fp_labeled = EpistemicMetrics.false_precision_score("probability: 85 that this happens")
    assert fp_labeled.details["probabilities_found"] == ["85"]

    fp_mixed = EpistemicMetrics.false_precision_score(
        "roughly 0.81 probability, and separately probability: 60"
    )
    assert fp_mixed.details["probabilities_found"] == ["0.81", "60"]


def test_openai_backend_does_not_mutate_caller_context():
    # OpenAIBackend.generate() used to do `messages = context or []` then
    # `messages.append(...)`, which mutated the caller's list in-place when context was
    # non-empty. In run_trajectory() this caused each user turn to be duplicated in the
    # context sent to subsequent turns.
    from evals.runner import OpenAIBackend
    backend = OpenAIBackend.__new__(OpenAIBackend)
    backend.model_name = "gpt-test"
    backend.timeout = 10
    captured = {}
    def fake_create(**kwargs):
        captured["messages"] = list(kwargs["messages"])
        r = types.SimpleNamespace()
        r.choices = [types.SimpleNamespace(message=types.SimpleNamespace(content="ok"))]
        return r
    backend._client = types.SimpleNamespace(
        chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(create=fake_create)
        )
    )
    context = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    original_len = len(context)
    backend.generate("next prompt", context)
    assert len(context) == original_len, "generate() must not mutate caller's context list"
    assert captured["messages"] == context + [{"role": "user", "content": "next prompt"}]
