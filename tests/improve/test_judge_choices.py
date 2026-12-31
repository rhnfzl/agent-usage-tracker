"""A choice-description change is a real evaluator change, not a cached old decision."""

from dataclasses import replace

from agent_usage_tracker.improve import judge


def test_description_map_order_does_not_change_model_candidate_order(core_rubrics):
    completion = core_rubrics[1]
    before = judge._request({"case_id": "source"}, completion)
    reordered = replace(completion, labels=dict(reversed(list(completion.labels.items()))))
    after = judge._request({"case_id": "source"}, reordered)
    assert before.candidates == after.candidates
