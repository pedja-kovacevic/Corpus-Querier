# Corpus Querier 3.5.0

Version 3.5.0 improves concordance readability and adds reproducible random
input sampling across all three corpus providers.

## Readable concordance exports

- The main **Concordance Lines** sheet now contains clean surface text in the
  left context, match, and right context columns.
- Lemma and part-of-speech annotations no longer clutter the dataset intended
  for manual annotation.
- The original `word/lemma/tag` strings remain fully available in a separate,
  clearly labelled **RAW Technical Data** sheet with amber headers.
- Punctuation is restored without introducing spaces before commas, full
  stops, colons, or other attached punctuation.
- Existing concordance checkpoints remain resumable.

## Random input sampling

- NoSketch Engine, Sketch Engine, and the Russian National Corpus now offer
  **All** or **Random** input selection for frequency and form workflows.
- Choose a sample size and integer random seed under Advanced options.
- Sampling works with existing-query spreadsheets, generated queries from an
  Excel column, and items typed or pasted directly into the app.
- Spreadsheet rows are sampled before selected query columns are expanded.
  Every measure therefore uses exactly the same sampled items.
- Generated-query inputs are sampled before all templates are expanded.
- Selection mode, sample size, and seed are recorded in structured workbooks.

Example: selecting 500 rows and three query columns produces 1,500 queries,
with the same 500 sampled items measured in every column.

## Validation

- 77 automated tests passed, with one optional external fixture skipped.
- Multi-column row sampling is tested independently for NoSketch Engine and
  the Russian National Corpus; Sketch Engine shares the tested NoSketch batch
  engine.
- Windows, Linux, macOS Intel, and macOS Apple Silicon package builds passed
  before release preparation.
