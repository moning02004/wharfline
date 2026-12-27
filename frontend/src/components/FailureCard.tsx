import { useEffect, useState, type RefObject } from "react";
import { useNavigate } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import type { Job } from "../lib/types";
import { useRun } from "../modals/RunModals";
import { Icon, type IconName } from "./Icon";
import { Button, Chip, cx } from "./ui";

interface CardAction {
  kind: "go" | "retry" | "rollback" | "run";
  label: string;
  hint: string;
  to?: string;
  jobId?: string;
  tag?: string;
  run?: number;
  /** Take these services down first (배포 방식 "some"). */
  down?: string[];
  /** The versions of the failed run: {variable: tag}. */
  extraTags?: Record<string, string>;
}
export interface AiAnswer {
  what: string;
  why: string;
  steps: string[];
  sure: boolean;
  model: string;
  demo: boolean;
}
/** What the AI wrote by itself when the problem was noticed (관리 › AI › 문제가 생기면 먼저 살펴보기). */
interface Advice {
  state: "asking" | "done" | "failed" | "limit";
  summary?: string;
  next?: string;
  sure?: boolean;
  demo: boolean;
}
interface Explained {
  run: number | null;
  what: string;
  why: string;
  fix: string;
  /** The log line that shows the cause. */
  line: string;
  resolved: { run: number | null; ok: boolean; text: string } | null;
  actions: CardAction[];
  ai?: { on: boolean; demo: boolean; answer: AiAnswer | null };
  advice?: Advice | null;
}

const ICONS: Record<CardAction["kind"], IconName> = { go: "arrow", retry: "refresh", rollback: "undo", run: "history" };

/** 예시 응답: an answer made up for the demo, never a real AI's. */
export const DemoChip = () => <Chip tone="warn">예시 응답</Chip>;

/** 무슨 일이 있었나 / 왜 그런가 / 지금 할 수 있는 것, on top of a failed run's log. */
export function FailureCard({ no, onClose, log }: { no: number; onClose: () => void; log: RefObject<HTMLElement> }) {
  const { data } = useApi<Explained | null>(`/ai/runs/${no}/explain`);
  const shown = !!data;
  useEffect(() => {
    if (shown && log.current) log.current.scrollTop = log.current.scrollHeight; // the card took some of its height: keep the end in view
  }, [shown, log]);
  if (!data) return null; // still loading, or nothing to say: the log below is there either way
  return (
    <section aria-label="실패 설명" className="flex-none max-h-[55%] overflow-auto scroll-soft border-b border-line bg-bad-soft/40 px-5 py-4 animate-fade">
      {data.advice && <AdviceBox a={data.advice} />}
      <Explanation c={data} onClose={onClose} wide />
      {data.ai?.on && <AskAi no={no} first={data.ai.answer} />}
    </section>
  );
}

/** The same for a problem 자동 대응 noticed. */
export function EventCard({ id, onClose }: { id: number; onClose: () => void }) {
  const { data } = useApi<Explained | null>(`/ai/events/${id}/explain`);
  if (!data) return null;
  return (
    <section aria-label="문제 설명" className="rounded-xl bg-surface-2 p-4">
      {data.advice && <AdviceBox a={data.advice} />}
      <Explanation c={data} onClose={onClose} />
    </section>
  );
}

const NO_ADVICE = {
  asking: "AI가 기록을 살펴보고 있어요. 잠시 뒤에 보여요.",
  failed: "AI가 답하지 못해서 기본 설명만 보여 드려요.",
  limit: "한 시간에 AI에게 물어볼 수 있는 횟수를 다 써서 기본 설명만 보여 드려요.",
};

function AdviceBox({ a }: { a: Advice }) {
  if (a.state !== "done") return <p className="mt-0 mb-3 text-[12.5px] text-muted">{NO_ADVICE[a.state]}</p>;
  return (
    <div className="mb-3.5 rounded-xl bg-surface shadow-xs px-4 py-3 text-[13px] leading-relaxed">
      <div className="flex items-center gap-2 mb-1">
        <Icon name="wand" className="size-3.5 text-accent" />
        <strong className="text-[12.5px]">AI가 살펴봤어요</strong>
        {a.demo && <DemoChip />}
        {!a.sure && <Chip>확실하지 않아요</Chip>}
      </div>
      <p className="m-0">{a.summary}</p>
      <p className="mt-1 mb-0">
        <strong className="font-semibold">권하는 일</strong> {a.next}
      </p>
      <p className="mt-1.5 mb-0 text-[11.5px] text-faint">AI는 제안만 해요. 틀릴 수 있으니 확인하고 진행해 주세요.</p>
    </div>
  );
}

function Explanation({ c, onClose, wide }: { c: Explained; onClose: () => void; wide?: boolean }) {
  const nav = useNavigate();
  const { toast } = useApp();
  const { confirm, openLog } = useRun();
  const act = async (a: CardAction) => {
    try {
      if (a.kind === "retry" || a.kind === "rollback") {
        const job = (await api.get<Job[]>("/jobs")).find((j) => j.id === a.jobId); // there is no GET for one job
        if (!job) throw new Error("이 작업을 찾을 수 없어요.");
        onClose();
        confirm(job, { tag: a.tag === "-" ? undefined : a.tag, rollback: a.kind === "rollback", down: a.down, extraTags: a.extraTags });
      } else {
        onClose();
        if (a.kind === "run") openLog(a.run!);
        else nav(a.to!);
      }
    } catch (e) {
      toast(errMsg(e), "error");
    }
  };
  return (
    <div className={cx("grid gap-x-6 gap-y-3.5 text-[13px] leading-relaxed", wide && "md:grid-cols-3")}>
      <Part title="무슨 일이 있었나">
        <p className="m-0">{c.what}</p>
        {c.resolved && (
          <p className={cx("mt-1.5 mb-0 font-medium", c.resolved.ok ? "text-ok" : "text-warn")}>{c.resolved.text}</p>
        )}
      </Part>
      <Part title="왜 그런가">
        <p className="m-0">{c.why}</p>
        {c.line && <code className="block mt-1.5 px-2 py-1 rounded-md bg-surface text-[11.5px] text-muted break-all line-clamp-2" title={c.line}>{c.line}</code>}
      </Part>
      <Part title="지금 할 수 있는 것">
        {c.actions.length === 0 && <p className="m-0">{c.fix || "담당 개발자나 Owner에게 이 화면을 보여 주세요."}</p>}
        <ul className="m-0 p-0 list-none flex flex-col gap-2">
          {c.actions.map((a, i) => (
            <li key={a.label}>
              <Button size="sm" variant={i === 0 ? "primary" : "default"} icon={ICONS[a.kind]} onClick={() => act(a)}>
                {a.label}
              </Button>
              {a.hint && <span className="block mt-0.5 text-[12px] text-muted">{a.hint}</span>}
            </li>
          ))}
        </ul>
      </Part>
    </div>
  );
}

function Part({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <h4 className="m-0 mb-1 text-[12.5px] font-bold">{title}</h4>
      {children}
    </div>
  );
}

function AskAi({ no, first }: { no: number; first: AiAnswer | null }) {
  const { toast } = useApp();
  const [said, setSaid] = useState(first);
  const [busy, setBusy] = useState(false);
  useEffect(() => setSaid((x) => first ?? x), [first]);
  const ask = async (again = false) => {
    setBusy(true);
    try {
      setSaid(await api.post<AiAnswer>(`/ai/runs/${no}/ask`, { again }));
    } catch (e) {
      toast(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };
  if (!said)
    return (
      <div className="mt-3.5 flex items-center gap-2.5 flex-wrap">
        <Button size="sm" icon="wand" disabled={busy} onClick={() => ask()}>
          {busy ? "로그를 읽고 있어요…" : "AI에게 자세히 묻기"}
        </Button>
        <span className="text-[12px] text-muted">로그를 AI에 보내 물어봐요. 비밀번호나 키는 가리고 보내요.</span>
      </div>
    );
  return (
    <div className="mt-3.5 rounded-xl bg-surface shadow-xs px-4 py-3 text-[13px] leading-relaxed" aria-live="polite">
      <div className="flex items-center gap-2 mb-1">
        <Icon name="wand" className="size-3.5 text-accent" />
        <strong className="text-[12.5px]">AI의 설명</strong>
        {said.demo && <DemoChip />}
        {!said.sure && <Chip>확실하지 않아요</Chip>}
        <Button size="sm" variant="ghost" className="ml-auto" disabled={busy} onClick={() => ask(true)}>
          {busy ? "묻는 중…" : "다시 묻기"}
        </Button>
      </div>
      <p className="m-0">{said.what}</p>
      <p className="mt-1 mb-0">{said.why}</p>
      <ol className="mt-1.5 mb-0 pl-5 list-decimal">
        {said.steps.map((x, i) => (
          <li key={i}>{x}</li>
        ))}
      </ol>
      {!said.demo && <p className="mt-1.5 mb-0 text-[11.5px] text-faint">AI가 쓴 글이라 틀릴 수 있어요. 중요한 결정은 로그나 담당자에게 확인해 주세요.</p>}
    </div>
  );
}
