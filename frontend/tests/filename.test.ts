import assert from "node:assert/strict";
import test from "node:test";

import { shortenFileName } from "../src/workflow/shorten-filename.ts";

const measure = (value: string) => Array.from(value).length;

test("shows the entire filename at its measured width", () => {
  const name = "2026_collection.xlsx";
  assert.equal(shortenFileName(name, measure(name), measure), name);
});

test("preserves the beginning, ending and complete extension", () => {
  const name = "SUPP_2026_Collection_Supplier_Updated_Final_Version.xlsx";
  assert.equal(shortenFileName(name, 18, measure), "SUPP_2…ersion.xlsx");
  assert.equal(shortenFileName(name, 12, measure), "SUP…ion.xlsx");
  assert.equal(shortenFileName(name, 5, measure), ".xlsx");
});

test("uses rendered widths and keeps Chinese characters and Unicode graphemes intact", () => {
  const name = "👩🏻‍💻新季供货商清单e\u0301.xlsx";
  const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
  const varyingWidth = (value: string) => Array.from(segmenter.segment(value)).reduce(
    (width, { segment }) => width + (/\p{Script=Han}|\p{Extended_Pictographic}/u.test(segment) ? 2 : 1), 0,
  );
  assert.equal(shortenFileName(name, 9, varyingWidth), "👩🏻‍💻…e\u0301.xlsx");
});

test("handles names with no extension and hidden dotfiles", () => {
  assert.equal(shortenFileName("original", 5, measure), "or…al");
  assert.equal(shortenFileName(".gitignore", 5, measure), ".g…re");
});
