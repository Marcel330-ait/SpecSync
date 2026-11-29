import assert from "node:assert/strict";
import test from "node:test";

import { followingAfterScroll, showJumpToLatest } from "../src/workflow/conversation-scroll.ts";
import { requestEnterAction } from "../src/workflow/request-enter.ts";

const enter = {
  key: "Enter",
  shiftKey: false,
  keyCode: 13,
  nativeIsComposing: false,
  composing: false,
  elapsedSinceComposition: Infinity,
  repeat: false,
};

test("Enter sends only an ordinary request keystroke", () => {
  assert.equal(requestEnterAction(enter), "submit");
  assert.equal(requestEnterAction({ ...enter, key: "a" }), "native");
  assert.equal(requestEnterAction({ ...enter, shiftKey: true }), "native");
  assert.equal(requestEnterAction({ ...enter, repeat: true }), "block");
});

test("native and legacy IME signals keep Enter with the input method", () => {
  assert.equal(requestEnterAction({ ...enter, nativeIsComposing: true }), "native");
  assert.equal(requestEnterAction({ ...enter, keyCode: 229 }), "native");
  assert.equal(requestEnterAction({ ...enter, composing: true }), "native");
});

test("the 500 ms cooldown blocks Enter without preventing an explicit new line", () => {
  assert.equal(requestEnterAction({ ...enter, elapsedSinceComposition: 0 }), "block");
  assert.equal(requestEnterAction({ ...enter, elapsedSinceComposition: 499 }), "block");
  assert.equal(requestEnterAction({ ...enter, elapsedSinceComposition: 499, shiftKey: true }), "native");
  assert.equal(requestEnterAction({ ...enter, elapsedSinceComposition: 500 }), "submit");
});

test("an upward gesture stops following immediately even within 40 pixels", () => {
  assert.equal(followingAfterScroll(true, 500, 499, 1), false);
  assert.equal(followingAfterScroll(false, 499, 499, 1), false);
});

test("scrolling back down resumes at 40 pixels and exposes jump only after 120 pixels", () => {
  assert.equal(followingAfterScroll(false, 450, 460, 41), false);
  assert.equal(followingAfterScroll(false, 459, 460, 40), true);
  assert.equal(showJumpToLatest(120), false);
  assert.equal(showJumpToLatest(121), true);
});
