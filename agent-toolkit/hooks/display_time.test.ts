import { expect, test } from "claude-code/testing";
import { formatDisplayTime } from "./display_time.ts";

test("表示形式は指定したタイムゾーンのローカル時刻を空白区切りで秒とタイムゾーン表記なしに示す", () => {
  expect(formatDisplayTime(Date.parse("2026-12-01T04:50:00.001Z"), "Asia/Tokyo")).toBe("2026-12-01 13:50");
  expect(formatDisplayTime(Date.parse("2026-12-01T15:05:59Z"), "Asia/Tokyo")).toBe("2026-12-02 00:05");
  expect(formatDisplayTime(Date.parse("2026-12-01T15:05:59Z"), "UTC")).toBe("2026-12-01 15:05");
});
