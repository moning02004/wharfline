import type { ReactNode } from "react";

/** An empty list that says what to do about it: what is missing, why it matters, and the button that starts it. */
export function NextStep({ title, children, action }: { title: ReactNode; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="px-5 py-9 flex flex-col items-center gap-2 text-center whitespace-normal">
      <span className="text-[14px] font-semibold text-fg">{title}</span>
      {children && (
        <span className="max-w-[52ch] text-[13px] leading-relaxed text-muted">
          <b className="font-semibold text-fg">다음에 할 일</b> · {children}
        </span>
      )}
      {action && <span className="mt-1.5 inline-flex gap-2">{action}</span>}
    </div>
  );
}
