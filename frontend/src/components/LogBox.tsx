import { useEffect, useRef } from "react";
import { cx } from "./ui";

/** Time and words of one log line: Docker and Kubernetes put the time in front when asked. */
const TIMED = /^(\d{4}-\d\d-\d\dT\S+?(?:Z|[+-]\d\d:\d\d)) ?(.*)$/;
const ERRORISH = /\b(?:error|exception|fatal|panic|traceback)\b|실패|오류/i;

/** What a container wrote, the end in view. `mark`: lines that say error stand out. */
export function LogBox({ text, note, error, mark, className }: { text?: string; note?: string; error?: string; mark?: boolean; className?: string }) {
  const box = useRef<HTMLDivElement>(null);
  const lines = text ? text.replace(/\n$/, "").split("\n") : [];
  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [text]);
  return (
    <div ref={box} className={cx("overflow-auto scroll-soft bg-[#0b0c10] text-[#d7dae0] font-mono text-[12px] leading-relaxed", className)}>
      {error ? (
        <span className="text-[#ff9b8f]">{error}</span>
      ) : text === undefined ? (
        "불러오는 중…"
      ) : !lines.length ? (
        <span className="text-[#9aa1ad]">{note || "남긴 로그가 없어요."}</span>
      ) : (
        lines.map((l, i) => {
          const m = TIMED.exec(l);
          return (
            <div key={i} className="flex gap-3">
              {m && <span className="flex-none text-[#737b89] select-none">{new Date(m[1]).toLocaleTimeString("ko-KR", { hour12: false })}</span>}
              <span className={cx("whitespace-pre-wrap break-all min-w-0", mark && ERRORISH.test(m ? m[2] : l) && "text-[#ff9b8f]")}>{m ? m[2] : l}</span>
            </div>
          );
        })
      )}
    </div>
  );
}

export const LOG_HIDDEN = "비밀번호나 토큰처럼 보이는 값은 가렸어요. 앱이 다른 모양으로 남긴 비밀 값은 보일 수 있어요.";
