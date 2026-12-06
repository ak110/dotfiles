import type { GuidanceSubjects } from "../agent_toolkit/_common/output-policy.ts";

export type BackgroundWait = { id: string; command: string; replExpiresAt?: number };
export type RuntimeChange = { id: string; targets: string[]; applyBy: number; ackFile?: string; turnId?: string; phase: "pending" | "running" | "done"; notification?: "ready" | "submitting"; results: { target: string; text?: string; context?: readonly string[]; ref?: number; error?: string }[] };

declare module "claude-code" {
  interface PluginState {
    "agent-toolkit": { uiMessages: Record<string, string | { message: string; placedAt: number }>; uiCalls: Record<string, string>; output_guidance_presented: GuidanceSubjects; uiConsumed: Record<string, number>; runtimeChange: RuntimeChange | null; backgroundWaits: Record<string, BackgroundWait>; backgroundSeen: Record<string, boolean>; compactRequested: boolean | "resume"; turnRunning: boolean; sendContractNotified: false | "contract" | "search" };
  }
}
