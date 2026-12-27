import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { useRun } from "../modals/RunModals";
import { DemoChip } from "./FailureCard";
import { Icon } from "./Icon";
import { Button, cx } from "./ui";

export interface AiStatus {
  on: boolean;
  demo: boolean;
  mcp: boolean;
}
interface Proposal {
  tool: string;
  args: Record<string, unknown>;
  title: string;
  lines: string[];
  /** What became of it. */
  done?: { text: string; run?: number; bad?: boolean };
}
interface Said {
  role: "user" | "assistant";
  text: string;
  cards?: Proposal[];
  bad?: boolean;
}

const EXAMPLES = ["마지막 배포가 왜 실패했어?", "어제 뭐 배포됐어?", "지금 문제 있는 거 있어?"];

let show: (() => void) | null = null;
/** Opens the assistant; false when AI is off, so the caller does what it did before. */
export function openAssistant(): boolean {
  show?.();
  return !!show;
}

/** 도우미: ask in your own words. It looks things up by itself; a change waits on a card for a click. */
export function Assistant() {
  const { viewAs } = useApp();
  const form = /^\/jobs\/(new|.+\/(edit|copy)$)/.test(useLocation().pathname); // 저장 sits at the bottom right there
  const { data } = useApi<AiStatus>("/ai/status");
  const [open, setOpen] = useState(false);
  const ready = !!data?.on && !viewAs;
  useEffect(() => {
    if (!ready) return;
    show = () => setOpen(true);
    return () => {
      show = null;
    };
  }, [ready]);
  const [log, setLog] = useState<Said[]>([]);
  if (!ready) return null;
  if (!open)
    return (
      <Button variant="primary" icon="wand" className={cx("fixed right-5 z-30 h-11! px-4! shadow-pop", form ? "bottom-40" : "bottom-5")} onClick={() => setOpen(true)}>
        도우미
      </Button>
    );
  return <Panel demo={data!.demo} log={log} setLog={setLog} onClose={() => setOpen(false)} />;
}

function Panel({ demo, log, setLog, onClose }: { demo: boolean; log: Said[]; setLog: (f: (l: Said[]) => Said[]) => void; onClose: () => void }) {
  const { can, refresh } = useApp();
  const nav = useNavigate();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    input.current?.focus();
  }, []);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" }); // no return: newer browsers give back a promise, which React would take for a cleanup
  }, [log, busy]);

  const ask = async (q: string) => {
    if (!q.trim() || busy) return;
    const next: Said[] = [...log, { role: "user", text: q.trim() }];
    setLog(() => next);
    setText("");
    setBusy(true);
    try {
      const messages = next.filter((x) => !x.bad).slice(-20).map(told);
      const r = await api.post<{ text: string; cards: Proposal[] }>("/ai/chat", { messages });
      setLog((l) => [...l, { role: "assistant", text: r.text, cards: r.cards }]);
    } catch (e) {
      setLog((l) => [...l, { role: "assistant", text: errMsg(e), bad: true }]);
    } finally {
      setBusy(false);
    }
  };

  const settle = (at: number, i: number, done: Proposal["done"]) =>
    setLog((l) => l.map((x, n) => (n === at ? { ...x, cards: x.cards?.map((c, k) => (k === i ? { ...c, done } : c)) } : x)));
  const go = async (at: number, i: number, c: Proposal) => {
    try {
      const r = await api.post<{ message: string; run_no?: number }>("/ai/act", { tool: c.tool, args: c.args, title: c.title });
      settle(at, i, { text: r.message.replace(" 끝났는지는 list_runs로 확인해 주세요.", ""), run: r.run_no });
      refresh();
    } catch (e) {
      settle(at, i, { text: errMsg(e), bad: true });
    }
  };

  return (
    <aside
      aria-label="도우미"
      onKeyDown={(e) => e.key === "Escape" && onClose()}
      className="fixed inset-y-0 right-0 z-40 w-full sm:w-[400px] bg-surface shadow-pop border-l border-line flex flex-col animate-fade"
    >
      <header className="flex items-center gap-2 px-4 h-14 border-b border-line flex-none">
        <Icon name="wand" className="size-4 text-accent" />
        <h2 className="m-0 text-[15px] font-bold">도우미</h2>
        {demo && <DemoChip />}
        <span className="flex-1" />
        {log.length > 0 && (
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setLog(() => [])}>
            새로 시작
          </Button>
        )}
        <Button size="sm" variant="ghost" iconOnly icon="x" aria-label="도우미 닫기" onClick={onClose} />
      </header>

      <div className="flex-1 overflow-auto scroll-soft px-4 py-4 flex flex-col gap-3 text-[13.5px] leading-relaxed" aria-live="polite">
        {log.length === 0 && (
          <div className="flex flex-col gap-3">
            <p className="m-0">배포나 서버에 대해 편하게 물어보세요. 배포하거나 되돌리는 일은 제가 바로 하지 않고, 확인을 누르면 시작해요.</p>
            <div className="flex flex-col items-start gap-1.5">
              {EXAMPLES.map((x) => (
                <Button key={x} size="sm" onClick={() => ask(x)}>
                  {x}
                </Button>
              ))}
              {can("job_create") && (
                <Button
                  size="sm"
                  icon="plus"
                  onClick={() => {
                    onClose();
                    nav("/jobs/new?guide=1");
                  }}
                >
                  새 배포 작업 만들기
                </Button>
              )}
            </div>
            {demo && <p className="m-0 text-[12px] text-muted">실제 AI가 연결되지 않은 데모예요. 정해진 질문에만 예시로 답해요.</p>}
          </div>
        )}
        {log.map((x, n) => (
          <div key={n} className={cx("flex flex-col gap-2", x.role === "user" && "items-end")}>
            <div
              className={cx(
                "max-w-[92%] px-3.5 py-2.5 rounded-2xl whitespace-pre-wrap break-words",
                x.role === "user" ? "bg-primary text-primary-fg" : x.bad ? "bg-bad-soft text-bad" : "bg-surface-2",
              )}
            >
              {x.role === "user" ? x.text : <RunLinks text={x.text} />}
            </div>
            {x.cards?.map((c, i) => <ProposalCard key={i} c={c} onGo={() => go(n, i, c)} onNo={() => settle(n, i, { text: "하지 않았어요." })} />)}
          </div>
        ))}
        {busy && <p className="m-0 text-muted animate-pulse-dot">찾아보고 있어요…</p>}
        <div ref={end} />
      </div>

      <form
        className="flex-none flex items-end gap-2 p-3 border-t border-line"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          ask(text);
        }}
      >
        <textarea
          ref={input}
          rows={2}
          maxLength={2000}
          value={text}
          aria-label="도우미에게 물어보기"
          placeholder="예: web-front 왜 실패했어?"
          className="flex-1 min-w-0 resize-none rounded-xl border border-line-strong bg-surface px-3 py-2 text-[13.5px]"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              ask(text);
            }
          }}
        />
        <Button type="submit" variant="primary" disabled={busy || !text.trim()}>
          보내기
        </Button>
      </form>
    </aside>
  );
}

/** What the AI is told was said: its cards, and what became of them, included. */
function told(x: Said): { role: Said["role"]; text: string } {
  const cards = (x.cards ?? []).map((c) => `[확인 카드: ${c.title} → ${c.done ? `${c.done.text}${c.done.run ? ` (#${c.done.run})` : ""}` : "아직 누르지 않음"}]`);
  return { role: x.role, text: [x.text, ...cards].join("\n").slice(0, 8000) };
}

/** "이렇게 할게요": nothing happens until 확인. The words come from the server, not from the AI. */
function ProposalCard({ c, onGo, onNo }: { c: Proposal; onGo: () => Promise<void>; onNo: () => void }) {
  const { openLog } = useRun();
  const [busy, setBusy] = useState(false);
  return (
    <div className="w-full rounded-2xl border border-line-strong p-3.5 flex flex-col gap-2">
      <span className="text-[12px] text-muted">이렇게 할게요</span>
      <strong className="text-[13.5px]">{c.title}</strong>
      <ul className="m-0 pl-4 list-disc text-[12.5px] text-muted">
        {c.lines.map((l) => (
          <li key={l}>{l}</li>
        ))}
      </ul>
      {c.done ? (
        <p className={cx("m-0 text-[13px] font-medium", c.done.bad ? "text-bad" : "text-fg")}>
          {c.done.text}{" "}
          {c.done.run && (
            <button type="button" className="text-accent hover:underline" onClick={() => openLog(c.done!.run!)}>
              #{c.done.run} 보기
            </button>
          )}
        </p>
      ) : (
        <div className="flex gap-2">
          <Button
            size="sm"
            variant="primary"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              await onGo();
              setBusy(false);
            }}
          >
            {busy ? "하는 중…" : "확인하고 시작"}
          </Button>
          <Button size="sm" disabled={busy} onClick={onNo}>
            하지 않기
          </Button>
        </div>
      )}
    </div>
  );
}

/** "#214" in an answer opens that run. */
function RunLinks({ text }: { text: string }): ReactNode {
  const { openLog } = useRun();
  return text.split(/(#\d+)/).map((x, i) =>
    /^#\d+$/.test(x) ? (
      <button key={i} type="button" className="text-accent hover:underline" onClick={() => openLog(Number(x.slice(1)))}>
        {x}
      </button>
    ) : (
      x
    ),
  );
}
