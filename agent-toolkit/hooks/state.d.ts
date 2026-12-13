export type GuidanceSubjects = Record<string, string[]>;
export type BackgroundWait = { id: string; command: string; replExpiresAt?: number };
export type RuntimeChangeNotification = "ready" | "submitting";
export type RuntimeChangeResult =
  | { target: string; text?: string; context?: readonly string[]; ref?: number; error?: undefined }
  | { target: string; error: string; text?: undefined; context?: undefined; ref?: undefined };
export type RuntimeChangeBase = {
  id: string;
  targets: string[];
  applyBy: number;
  ackFile?: string;
  turnId?: string;
  results: RuntimeChangeResult[];
};
export type RuntimeChange =
  | (RuntimeChangeBase & { phase: "pending"; notification?: undefined })
  | (RuntimeChangeBase & { phase: "running"; notification?: undefined })
  | (RuntimeChangeBase & { phase: "done"; notification?: RuntimeChangeNotification });

declare module "claude-code" {
  interface PluginState {
    "agent-toolkit": { uiMessages: Record<string, string | { message: string; placedAt: number }>; uiCalls: Record<string, string>; output_guidance_presented: GuidanceSubjects; uiConsumed: Record<string, number>; runtimeChange: RuntimeChange | null; backgroundWaits: Record<string, BackgroundWait>; backgroundSeen: Record<string, boolean>; compactRequested: boolean | "resume"; turnRunning: boolean; sendContractNotified: false | "contract" | "search" };
  }
}
