import queue
import tempfile
import threading
import unittest
from pathlib import Path

import pandas as pd

from corpus_querier_noske import JobConfig as NoSketchConfig
from corpus_querier_noske import QueryWorker as NoSketchWorker
from corpus_querier_rnc import JobConfig as RNCConfig
from corpus_querier_rnc import QueryWorker as RNCWorker
from input_selection import select_input_items


class InputSelectionTests(unittest.TestCase):
    def test_seeded_subset_is_reproducible_and_keeps_source_order(self):
        first = select_input_items(
            list(range(20)), selection="random", sample_size=5, random_seed=17
        )
        second = select_input_items(
            list(range(20)), selection="random", sample_size=5, random_seed=17
        )
        self.assertEqual(first, second)
        self.assertEqual(first, sorted(first))

    def test_sample_cannot_exceed_available_inputs(self):
        with self.assertRaisesRegex(ValueError, "exceeds"):
            select_input_items(
                [1, 2], selection="random", sample_size=3, random_seed=1
            )

    def test_noske_existing_mode_samples_rows_before_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.xlsx"
            pd.DataFrame([
                [f'[lemma="a{row}"]', f'[lemma="b{row}"]']
                for row in range(10)
            ]).to_excel(source, index=False, header=False)
            config = NoSketchConfig(
                "existing", source, Path(directory) / "out.xlsx", "srwac",
                [0, 1], 1, 10, "", "spreadsheet", 0, [],
                0.1, 5, 1, 25, 1, True, "total",
                input_selection="random", target_items=3, random_seed=22,
            )
            worker = NoSketchWorker(
                config, queue.Queue(), threading.Event()
            )
            _, tasks = worker.load_job()
            rows = {task.row for task in tasks}
            self.assertEqual(len(rows), 3)
            self.assertEqual(len(tasks), 6)
            self.assertTrue(all(
                {task.column for task in tasks if task.row == row} == {0, 1}
                for row in rows
            ))
            worker.session.close()

    def test_noske_generated_mode_samples_inputs_before_templates(self):
        with tempfile.TemporaryDirectory() as directory:
            config = NoSketchConfig(
                "generated", None, Path(directory) / "out.xlsx", "srwac",
                [], 1, None, "one, two, three, four", "typed", 0,
                ['[lemma="{LEMMA}"]', '[word="{WORD}"]'],
                0.1, 5, 1, 25, 1, True, "total",
                input_selection="random", target_items=2, random_seed=4,
            )
            worker = NoSketchWorker(
                config, queue.Queue(), threading.Event()
            )
            dataframe, tasks = worker.load_job()
            self.assertEqual(len(dataframe) - 1, 2)
            self.assertEqual(len(tasks), 4)
            self.assertEqual(len({task.input_value for task in tasks}), 2)
            worker.session.close()

    def test_rnc_generated_mode_uses_the_same_seeded_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            config = RNCConfig(
                "generated", "token", None, Path(directory) / "out.xlsx",
                "MAIN", [], 1, None, "один, два, три, четыре", "typed", 0,
                ['[lemma="{LEMMA}"]', '[word="{WORD}"]'],
                0.1, 5, 1, 25, None, "Exact total frequency", True, 1,
                "random", 2, 4,
            )
            worker = RNCWorker(config, queue.Queue(), threading.Event())
            dataframe, tasks = worker.load_job()
            self.assertEqual(len(dataframe) - 1, 2)
            self.assertEqual(len(tasks), 4)
            worker.session.close()

    def test_rnc_existing_mode_samples_rows_before_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "rnc-source.xlsx"
            pd.DataFrame([
                [f'[lemma="слово{row}"]', f'[word="форма{row}"]']
                for row in range(8)
            ]).to_excel(source, index=False, header=False)
            config = RNCConfig(
                "existing", "token", source, Path(directory) / "out.xlsx",
                "MAIN", [0, 1], 1, 8, "", "spreadsheet", 0, [],
                0.1, 5, 1, 25, None, "Exact total frequency", True, 1,
                "random", 3, 19,
            )
            worker = RNCWorker(config, queue.Queue(), threading.Event())
            _, tasks = worker.load_job()
            rows = {row for row, _, _ in tasks}
            self.assertEqual(len(rows), 3)
            self.assertEqual(len(tasks), 6)
            self.assertTrue(all(
                {column for task_row, column, _ in tasks if task_row == row}
                == {0, 1}
                for row in rows
            ))
            worker.session.close()


if __name__ == "__main__":
    unittest.main()
