import type { AgentContainer, Host, OpsEvent } from "../lib/types";
import { agentOnline } from "../modals/AgentModals";
import { stamp } from "../lib/time";
import { Chip, Dot } from "./ui";

/*
 * What an agent reports about its server once a minute (backend/app/ops/report.py). An agent from before that says
 * nothing: the server is then "확인할 수 없음", never "정상".
 */

const KINDS = ["container.", "host.disk", "host.memory", "host.key_changed", "cert."];
const SHORT: Record<string, string> = {
  "container.unhealthy": "헬스체크 실패",
  "container.restarting": "계속 재시작",
  "container.down": "컨테이너 꺼짐",
  "host.disk": "디스크 부족",
  "host.memory": "메모리 부족",
  "host.key_changed": "호스트 키 바뀜",
  "cert.expiring": "인증서 갱신 안 됨",
};

const size = (n: number) => (n >= 2 ** 30 ? `${(n / 2 ** 30).toFixed(1)}GB` : `${Math.round(n / 2 ** 20)}MB`);

export const problemsOf = (h: Host, events: OpsEvent[] | null | undefined) => (events ?? []).filter((e) => e.hostId === h.id && KINDS.some((k) => e.kind.startsWith(k)));

/** One line for the inventory table. */
export function ServerHealth({ h, events }: { h: Host; events: OpsEvent[] | null | undefined }) {
  const dash = <span className="text-faint">-</span>;
  if (h.mode !== "agent" || !h.agent || h.agent.version === "simulated" || !agentOnline(h)) return dash;
  if (!h.agent.health?.known)
    return (
      <span title="배포는 그대로 돼요. 에이전트를 업데이트하면 컨테이너, 디스크, 메모리, 인증서 상태를 볼 수 있어요.">
        <Dot>확인할 수 없음 · 에이전트 업데이트 필요</Dot>
      </span>
    );
  if (!events) return dash;
  const found = problemsOf(h, events);
  if (!found.length) return <Dot tone="ok">정상</Dot>;
  return (
    <span title={found.map((e) => `${e.title} (${e.text})`).join("\n")}>
      <Dot tone={found.some((e) => e.severity === "bad") ? "bad" : "warn"}>
        {SHORT[found[0].kind] ?? found[0].title}
        {found.length > 1 && ` 외 ${found.length - 1}건`}
      </Dot>
    </span>
  );
}

function Line({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-[96px_minmax(0,1fr)] gap-3 text-[13px] py-1">
      <span className="text-muted">{label}</span>
      <div className="min-w-0 flex flex-col gap-0.5">{children}</div>
    </div>
  );
}

const used = (total: number, free: number) => Math.floor(100 - (free * 100) / total);
const tone = (pct: number, warn: number, bad: number) => (pct >= bad ? "text-bad font-medium" : pct >= warn ? "text-warn font-medium" : "");

/** Everything the agent said, inside 서버 수정. */
export function ServerHealthDetail({ h, events }: { h: Host; events: OpsEvent[] | null | undefined }) {
  const x = h.agent?.health;
  if (!h.agent || h.agent.version === "simulated") return null;
  if (!x?.known)
    return (
      <Line label="서버 상태">
        <span>확인할 수 없음 · 에이전트 업데이트 필요</span>
        <span className="text-[12.5px] text-muted">배포는 그대로 돼요. 업데이트하면 컨테이너, 디스크, 메모리, 인증서 상태도 볼 수 있어요.</span>
      </Line>
    );
  const found = problemsOf(h, events);
  return (
    <div className="flex flex-col">
      {found.length > 0 && (
        <Line label="문제">
          {found.map((e) => (
            <span key={e.id} className={e.severity === "bad" ? "text-bad" : "text-warn"}>
              {e.title}
            </span>
          ))}
        </Line>
      )}
      <Line label="디스크">
        {x.disk?.length
          ? x.disk.map((d) => (
              <span key={d.path}>
                <span className="font-mono">{d.path}</span> <span className={tone(used(d.total, d.free), 85, 95)}>{used(d.total, d.free)}% 사용</span>
                <span className="text-muted"> · 남은 공간 {size(d.free)}</span>
              </span>
            ))
          : "-"}
      </Line>
      <Line label="메모리">
        {x.mem?.total ? (
          <span>
            <span className={tone(used(x.mem.total, x.mem.free), 90, 101)}>{used(x.mem.total, x.mem.free)}% 사용</span>
            <span className="text-muted">
              {" "}
              · 남은 메모리 {size(x.mem.free)} / {size(x.mem.total)}
            </span>
          </span>
        ) : (
          "-"
        )}
      </Line>
      {!!x.certs?.length && (
        <Line label="인증서">
          {x.certs.map((c) => (
            <span key={c.domain}>
              <span className="font-mono">{c.domain}</span>
              <span className="text-muted"> · {stamp(c.until)}까지</span>
            </span>
          ))}
        </Line>
      )}
    </div>
  );
}

/** State chips of one container. */
export function ContainerState({ c }: { c: AgentContainer }) {
  return (
    <>
      {c.state !== "running" && <Chip tone="warn">{c.state === "exited" ? `꺼짐 · 종료 코드 ${c.exitCode ?? "?"}` : c.state}</Chip>}
      {c.health === "unhealthy" && <Chip tone="bad">헬스체크 실패</Chip>}
      {c.health === "healthy" && <Chip tone="ok">헬스체크 정상</Chip>}
      {!!c.restarts && <Chip>재시작 {c.restarts}번</Chip>}
    </>
  );
}
