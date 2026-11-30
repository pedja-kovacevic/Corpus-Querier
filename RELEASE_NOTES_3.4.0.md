# Corpus Querier 3.4.0

Version 3.4.0 adds a dedicated concordance-sampling workflow for building
reproducible annotation datasets with Sketch Engine and NoSketch Engine.

## Concordance sampling

- Process every input item or draw items in a reproducible seeded random order.
- Request a configurable number of random concordance lines per eligible item.
- Require a minimum hit count and retain, exclude, or replace sparse items.
- Keep API failures separate from genuine zero-hit results.
- Remove duplicate concordance positions within each item.
- Preserve the original spreadsheet row together with the item, generated CQL,
  total hits, left context, match, right context, corpus reference, and token
  number.
- Save the random seed and the actual server-selected concordance lines.
- Resume interrupted runs from the existing output workbook without drawing a
  different sample for completed items.

The output workbook contains three sheets: **Concordance Lines**, **Item
Summary**, and **Run Information**. The sampling engine is isolated in its own
module; the established frequency, form-frequency, and Russian National Corpus
workflows remain unchanged.

## Availability

Installers are provided for Windows, Linux, macOS Intel, and macOS Apple
Silicon.
