import unittest
import queue
import threading
from pathlib import Path

from concordance_sampling import SamplingSettings, normalize_lines, ordered_candidates
from corpus_querier_noske import JobConfig, QueryWorker


class FakeResponse:
    status_code = 200
    headers = {}
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): return None
    def json(self): return self.payload


class FakeSession:
    def __init__(self, payload): self.payload, self.calls = payload, []
    def get(self, endpoint, *, params, timeout):
        self.calls.append((endpoint, params, timeout))
        return FakeResponse(self.payload)


def sampling_config():
    return JobConfig(
        "generated", None, Path("sample.xlsx"), "preloaded/bnc2", [],
        1, None, "run", "typed", 0, ['[lemma="{LEMMA}"]'],
        1, 30, 2, 25, 1, True, "concordance",
        provider_name="Sketch Engine", api_key="secret",
        view_url="https://api.sketchengine.eu/bonito/run.cgi/view",
        freqs_url="https://api.sketchengine.eu/bonito/run.cgi/freqs",
        synchronous=True,
    )


class ConcordanceSamplingTests(unittest.TestCase):
    def test_seeded_order_is_reproducible(self):
        settings = SamplingSettings(input_selection="random", target_items=2, random_seed=17)
        self.assertEqual(ordered_candidates(range(8), settings), ordered_candidates(range(8), settings))

    def test_lines_are_deduplicated_by_position_and_reference(self):
        line = {"toknum": 12, "Refs": ["doc1"], "Left": [{"str": "left "}],
                "Kwic": [{"str": "match"}], "Right": [{"str": " right"}]}
        result = normalize_lines({"Lines": [line, dict(line)]}, 5)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["MATCH"], "match")

    def test_random_target_cannot_exceed_pool(self):
        with self.assertRaises(ValueError):
            SamplingSettings(input_selection="random", target_items=4).validate(3)

    def test_provider_sample_request_is_separate_and_deduplicated(self):
        payload = {"Lines": [
            {"toknum": 4, "Refs": ["doc"], "Left": [{"str": "a "}],
             "Kwic": [{"str": "run"}], "Right": [{"str": " b"}]},
        ]}
        worker = QueryWorker(sampling_config(), queue.Queue(), threading.Event())
        worker.session = FakeSession(payload)
        result = worker.fetch_concordance('[lemma="run"]', 1)
        self.assertEqual(result.lines[0]["MATCH"], "run")
        params = worker.session.calls[0][1]
        self.assertIn(("q", 'q[lemma="run"]'), params)
        self.assertIn(("q", "r1"), params)
        self.assertIn(("asyn", 0), params)
        self.assertEqual(len(worker.session.calls), 1)


if __name__ == "__main__":
    unittest.main()
