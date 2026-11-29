import { beside } from "./beside.mjs";
import { notice, text } from "./widgets.mjs";
import { toolLines } from "./progress.mjs";

// The selected Change's tool calls, read beside its detail: the host derives them from the whole spend ledger,
// again after every line a run adds.
const calls = beside("tool-use");

export function toolUse(d) {
  const got = calls.read(d);
  if (got instanceof Error) return notice("error", "Tool calls could not be read", got.message);
  return got ? toolLines(got) : text("Reading the tool calls", { size: "xs", color: "contrast-medium" });
}
