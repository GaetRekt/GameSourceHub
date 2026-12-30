# Example: JSON feed

[Français](README.md) · **English**

GameSourceHub's example extension. It reads a public JSON file listing games and their links,
and serves as a model for writing a source: see [`docs/SOURCES.en.md`](../../SOURCES.en.md).
Its `i18n/en.json` file gives the English of its texts for the console in English.

Create the file to import:

```sh
cd docs/examples/example-json-feed && zip -r ../example-json-feed-1.0.0.gshsource manifest.json plugin i18n README.md README.en.md
```
