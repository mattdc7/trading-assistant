// Hotkey router (SPEC §5.5, §8). Pure logic so it can be unit-tested without a browser.
// - Key auto-repeat is ignored; each physical press is one action.
// - Keys are debounced (150 ms default, from the engine config).
// - A held "A" is a custom modifier: A does nothing on its own.
// - Entries need two keys (Shift+S/F or A+S/F). Exits and stop moves need one.

export type Action =
  | { kind: "enter"; side: "long" | "short"; big: boolean }
  | { kind: "exit_full" }
  | { kind: "exit_partial"; fraction: number }
  | { kind: "level_key"; key: "Q" | "W" | "E" | "Z" | "X" | "C" | "EN" | "CN" }   // EN/CN: current 1-min candle
  | { kind: "auto_exit" }
  | { kind: "stop"; which: "BE" | "1R" | "2R" | "3R" | "slide" }
  | { kind: "target"; r: 1 | 2 | 3 | 5 }
  | { kind: "flip" }
  | { kind: "guard_ack" }
  | { kind: "target_size" }
  | { kind: "escape" }
  | { kind: "panic"; all: boolean }
  | { kind: "arm_trigger" }
  | { kind: "tranche"; fraction: number; at: "BE" | "1R" | "2R" | "3R" }
  | { kind: "focus"; panel: number }
  | { kind: "ticker_box" }
  | { kind: "help" };

export interface KeyEventLike {
  code: string;
  repeat: boolean;
  shiftKey: boolean;
  ctrlKey: boolean;
  altKey: boolean;
}

const LEVEL_CODES: Record<string, "Q" | "W" | "E" | "Z" | "X" | "C"> = {
  KeyQ: "Q", KeyW: "W", KeyE: "E", KeyZ: "Z", KeyX: "X", KeyC: "C",
};
const R_OF: Record<string, "1R" | "2R" | "3R"> = { Digit1: "1R", Digit2: "2R", Digit3: "3R" };

export class KeyRouter {
  private aHeld = false;
  private lastFired = new Map<string, number>();

  constructor(private debounceMs = 150, private now: () => number = () => Date.now()) {}

  keyUp(e: { code: string }): void {
    if (e.code === "KeyA") {
      this.aHeld = false;
    }
  }

  /** Returns the action for this key press, or null. */
  keyDown(e: KeyEventLike): Action | null {
    if (e.code === "KeyA") {
      this.aHeld = true;            // modifier only; repeats of A are harmless
      return null;
    }
    if (e.repeat) return null;      // auto-repeat never acts (SPEC §5.5)
    const action = this.map(e);
    if (!action) return null;
    const id = `${e.code}|${e.shiftKey}|${e.ctrlKey}|${e.altKey}|${this.aHeld}`;
    const t = this.now();
    const prev = this.lastFired.get(id);
    if (prev !== undefined && t - prev < this.debounceMs) return null;
    this.lastFired.set(id, t);
    return action;
  }

  private map(e: KeyEventLike): Action | null {
    const { code, shiftKey: sh, ctrlKey: ct, altKey: al } = e;
    const a = this.aHeld;
    if (/^F[1-6]$/.test(code)) return { kind: "focus", panel: Number(code.slice(1)) };
    if (code === "F12") return { kind: "help" };
    if (code === "Backquote") return { kind: "ticker_box" };
    if (code === "Escape") return { kind: "escape" };
    if (ct && code === "KeyX") return { kind: "panic", all: sh };
    if (ct && R_OF[code]) return { kind: "target", r: Number(code.slice(-1)) as 1 | 2 | 3 };
    if (ct && code === "Digit5") return { kind: "target", r: 5 };
    if (ct && code === "KeyF") return { kind: "flip" };          // starts a flip: you still pick the level and press Enter
    if (ct && code === "KeyG") return { kind: "guard_ack" };
    if (ct) return null;
    // Shift versions of the Ctrl keys that don't clash with anything (trader request 2026-12-21); Ctrl still works
    if (sh && !a && code === "KeyX") return { kind: "panic", all: false };
    if (sh && !a && code === "Digit5") return { kind: "target", r: 5 };
    if (sh && !a && code === "KeyG") return { kind: "guard_ack" };
    // entries: two keys
    if (code === "KeyS" && (sh || a)) return { kind: "enter", side: "short", big: sh && !a };
    if (code === "KeyF" && (sh || a)) return { kind: "enter", side: "long", big: sh && !a };
    if (code === "KeyS" || code === "KeyF" || code === "KeyD") return null;     // single S/F/D do nothing
    // exits
    if (code === "KeyR") {
      if (a) return { kind: "exit_full" };
      return { kind: "exit_partial", fraction: sh ? 0.25 : 0.5 };
    }
    if (a) return null;                                                          // A only combines with S/F/R
    // tranches (Phase 2 in the engine)
    if (sh && (code === "KeyB" || R_OF[code])) return { kind: "tranche", fraction: 0.5, at: code === "KeyB" ? "BE" : R_OF[code] };
    if (al && (code === "KeyB" || R_OF[code])) return { kind: "tranche", fraction: 0.25, at: code === "KeyB" ? "BE" : R_OF[code] };
    if (sh && code === "KeyE") return { kind: "level_key", key: "EN" };
    if (sh && code === "KeyC") return { kind: "level_key", key: "CN" };
    if (sh && code === "KeyV") return { kind: "auto_exit" };
    if (code === "KeyB") return { kind: "stop", which: "BE" };
    if (R_OF[code]) return { kind: "stop", which: R_OF[code] };
    if (code === "KeyG") return { kind: "stop", which: "slide" };
    if (LEVEL_CODES[code] && !sh && !al) return { kind: "level_key", key: LEVEL_CODES[code] };
    if (code === "KeyV") return { kind: "target_size" };
    if (code === "KeyT") return { kind: "arm_trigger" };
    return null;
  }
}

export const HOTKEY_HELP: [string, string][] = [
  ["F1–F6", "Focus ticker panel"], ["`", "Type a ticker"],
  ["Q / W / E", "HOD / PM high / last 1-min high (risk level, or short stop)"],
  ["Z / X / C", "LOD / PM low / last 1-min low (risk level, or long stop)"],
  ["Shift+E / Shift+C", "Current 1-min candle high / low (plus the spread)"], ["Shift+V", "Auto exit off/on for this trade"],
  ["Ctrl+click candle", "Risk level at that candle's high/low"],
  ["Shift+S / A+S", "Big short / normal short"], ["Shift+F / A+F", "Big long / normal long"],
  ["B", "Stop to break-even"], ["1 / 2 / 3", "Stop to 1R / 2R / 3R"], ["G", "Slide stop one step"],
  ["R / Shift+R", "Sell or cover 1/2 / 1/4"], ["A+R", "Close the focused ticker"],
  ["Ctrl+1 / 2 / 3, Shift+5, Shift+click", "Target at 1R / 2R / 3R / 5R / clicked price"], ["V", "Cycle target size"],
  ["T, click, level, entry key", "Conditional entry: fires when price trades through the trigger"],
  ["Esc", "Clear level, cancel unfilled entry, clear targets, disarm triggers (never stops)"],
  ["Shift+X / Ctrl+Shift+X", "Panic: this ticker / every ticker"], ["Shift+G", "Acknowledge a position-guard warning"], ["F12", "Toggle this panel"],
];
