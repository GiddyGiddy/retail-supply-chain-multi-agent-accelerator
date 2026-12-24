import type { StockoutBrief } from "../types";

export function Brief({ brief }: { brief: StockoutBrief | undefined }) {
  if (!brief?.text) return null;
  return (
    <span className="brief">
      <strong>Why: </strong>{brief.text}
      {brief.source === "llm" && <span className="muted"> Worded by the agent; figures calculated by the app.</span>}
    </span>
  );
}
