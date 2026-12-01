import unittest
import queue
import threading
import tempfile
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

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

    def test_annotated_tokens_are_split_into_readable_and_raw_text(self):
        payload = {"Lines": [{
            "toknum": 14,
            "Refs": ["doc2"],
            "Left": [
                {"str": "jer/jer/Cs "},
                {"str": "se/sebe/Px--sa "},
                {"str": "brane/braniti/Vmr3p "},
                {"str": "mišlju/misao/Ncfsi"},
                {"str": "://Z "},
            ],
            "Kwic": [{"str": "Biće/biće/Ncnsn"}],
            "Right": [{"str": " kako/kako/Cs"}],
        }]}
        line = normalize_lines(payload, 1)[0]
        self.assertEqual(line["LEFT CONTEXT"], "jer se brane mišlju:")
        self.assertEqual(line["MATCH"], "Biće")
        self.assertEqual(line["RIGHT CONTEXT"], "kako")
        self.assertEqual(
            line["RAW LEFT CONTEXT (word/lemma/tag)"],
            "jer/jer/Cs se/sebe/Px--sa brane/braniti/Vmr3p "
            "mišlju/misao/Ncfsi://Z",
        )

    def test_surface_form_with_slashes_is_parsed_from_the_right(self):
        payload = {"Lines": [{
            "toknum": 15,
            "Refs": ["doc3"],
            "Left": [],
            "Kwic": [{"str": "and/or/and-or/Cc"}],
            "Right": [],
        }]}
        line = normalize_lines(payload, 1)[0]
        self.assertEqual(line["MATCH"], "and/or")

    def test_flattened_punctuation_tokens_are_restored(self):
        payload = {"Lines": [{
            "toknum": 16,
            "Refs": ["doc4"],
            "Left": [{
                "str": (
                    "jer/jer/Cs se/sebe/Px--sa brane/braniti/Vmr3p "
                    "mišlju/misao/Ncfsi://Z"
                )
            }],
            "Kwic": [{"str": "Biće/biće/Ncnsn,//Z"}],
            "Right": [],
        }]}
        line = normalize_lines(payload, 1)[0]
        self.assertEqual(line["LEFT CONTEXT"], "jer se brane mišlju:")
        self.assertEqual(line["MATCH"], "Biće,")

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

    def test_workbook_separates_readable_and_raw_technical_context(self):
        with tempfile.TemporaryDirectory() as directory:
            config = sampling_config()
            config.output_file = Path(directory) / "sample.xlsx"
            worker = QueryWorker(
                config, queue.Queue(), threading.Event()
            )
            shared = {
                "QUERY ID": "R000002C002", "INPUT ROW": 2,
                "ITEM": "run", "CQL": '[lemma="run"]',
                "TOTAL HITS": 10, "SAMPLE RANK": 1,
                "CORPUS REFERENCE": "doc", "TOKEN NUMBER": 4,
            }
            worker.concordance_records = [{
                **shared, "LEFT CONTEXT": "people", "MATCH": "run",
                "RIGHT CONTEXT": "quickly",
            }]
            worker.concordance_technical_records = [{
                **shared,
                "RAW LEFT CONTEXT (word/lemma/tag)": "people/person/NNS",
                "RAW MATCH (word/lemma/tag)": "run/run/VV",
                "RAW RIGHT CONTEXT (word/lemma/tag)": "quickly/quickly/RB",
            }]
            worker.query_records = [{"QUERY ID": "R000002C002"}]
            worker.save(pd.DataFrame())
            workbook = load_workbook(config.output_file, read_only=False)
            self.assertIn("Concordance Lines", workbook.sheetnames)
            self.assertIn("RAW Technical Data", workbook.sheetnames)
            readable_headers = [
                cell.value for cell in workbook["Concordance Lines"][1]
            ]
            raw_headers = [
                cell.value for cell in workbook["RAW Technical Data"][1]
            ]
            self.assertNotIn(
                "RAW LEFT CONTEXT (word/lemma/tag)", readable_headers
            )
            self.assertIn(
                "RAW LEFT CONTEXT (word/lemma/tag)", raw_headers
            )
            self.assertEqual(
                workbook["RAW Technical Data"]["A1"].fill.fgColor.rgb[-6:],
                "B45309",
            )
            worker.session.close()


if __name__ == "__main__":
    unittest.main()
