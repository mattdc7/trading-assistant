import { test } from "node:test";
import assert from "node:assert/strict";
import { KeyRouter } from "./keys";

const k = (code: string, o: Partial<{ repeat: boolean; shiftKey: boolean; ctrlKey: boolean; altKey: boolean }> = {}) =>
  ({ code, repeat: false, shiftKey: false, ctrlKey: false, altKey: false, ...o });

test("SPEC test 8: a held-down entry key produces exactly one entry", () => {
  let t = 0;
  const r = new KeyRouter(150, () => t);
  r.keyDown(k("KeyA"));
  const actions = [];
  actions.push(r.keyDown(k("KeyF")));
  for (let i = 0; i < 30; i++) { t += 33; actions.push(r.keyDown(k("KeyF", { repeat: true }))); r.keyDown(k("KeyA", { repeat: true })); }
  assert.deepEqual(actions.filter(Boolean), [{ kind: "enter", side: "long", big: false }]);
});

test("debounce drops a second press inside 150 ms, allows one after", () => {
  let t = 0;
  const r = new KeyRouter(150, () => t);
  assert.ok(r.keyDown(k("KeyR")));
  t = 100; assert.equal(r.keyDown(k("KeyR")), null);
  t = 260; assert.ok(r.keyDown(k("KeyR")));
});

test("entries need two keys; S, F and D alone do nothing", () => {
  const r = new KeyRouter();
  assert.equal(r.keyDown(k("KeyS")), null);
  assert.equal(r.keyDown(k("KeyF")), null);
  assert.equal(r.keyDown(k("KeyD")), null);
  assert.deepEqual(r.keyDown(k("KeyS", { shiftKey: true })), { kind: "enter", side: "short", big: true });
});

test("A+R closes, R and Shift+R are partials, A alone does nothing", () => {
  const r = new KeyRouter(0);
  assert.equal(r.keyDown(k("KeyA")), null);
  assert.deepEqual(r.keyDown(k("KeyR")), { kind: "exit_full" });
  r.keyUp({ code: "KeyA" });
  assert.deepEqual(r.keyDown(k("KeyR")), { kind: "exit_partial", fraction: 0.5 });
  assert.deepEqual(r.keyDown(k("KeyR", { shiftKey: true })), { kind: "exit_partial", fraction: 0.25 });
});

test("Ctrl+X panics one ticker, Ctrl+Shift+X all; X alone is a level key", () => {
  const r = new KeyRouter(0);
  assert.deepEqual(r.keyDown(k("KeyX", { ctrlKey: true })), { kind: "panic", all: false });
  assert.deepEqual(r.keyDown(k("KeyX", { ctrlKey: true, shiftKey: true })), { kind: "panic", all: true });
  assert.deepEqual(r.keyDown(k("KeyX")), { kind: "level_key", key: "X" });
  assert.deepEqual(r.keyDown(k("Digit2", { ctrlKey: true })), { kind: "target", r: 2 });
  assert.deepEqual(r.keyDown(k("Digit2")), { kind: "stop", which: "2R" });
});

test("Shift+E / Shift+C set the current 1-min candle level, Shift+V toggles auto exit", () => {
  const k = new KeyRouter(0);
  const ev = (code: string, shiftKey = false) => ({ code, repeat: false, shiftKey, ctrlKey: false, altKey: false });
  assert.deepEqual(k.keyDown(ev("KeyE", true)), { kind: "level_key", key: "EN" });
  assert.deepEqual(k.keyDown(ev("KeyC", true)), { kind: "level_key", key: "CN" });
  assert.deepEqual(k.keyDown(ev("KeyV", true)), { kind: "auto_exit" });
  assert.deepEqual(k.keyDown(ev("KeyE")), { kind: "level_key", key: "E" });
});

test("Ctrl+F flip, Ctrl+5 target 5R, Ctrl+G guard ack", () => {
  const k = new KeyRouter(0);
  const ev = (code: string) => ({ code, repeat: false, shiftKey: false, ctrlKey: true, altKey: false });
  assert.deepEqual(k.keyDown(ev("KeyF")), { kind: "flip" });
  assert.deepEqual(k.keyDown(ev("Digit5")), { kind: "target", r: 5 });
  assert.deepEqual(k.keyDown(ev("KeyG")), { kind: "guard_ack" });
});

test("Shift+X panics one ticker, Shift+5 target 5R, Shift+G guard ack; G alone still slides", () => {
  const r = new KeyRouter(0);
  assert.deepEqual(r.keyDown(k("KeyX", { shiftKey: true })), { kind: "panic", all: false });
  assert.deepEqual(r.keyDown(k("Digit5", { shiftKey: true })), { kind: "target", r: 5 });
  assert.deepEqual(r.keyDown(k("KeyG", { shiftKey: true })), { kind: "guard_ack" });
  assert.deepEqual(r.keyDown(k("KeyG")), { kind: "stop", which: "slide" });
  assert.deepEqual(r.keyDown(k("KeyX", { ctrlKey: true, shiftKey: true })), { kind: "panic", all: true });
});
