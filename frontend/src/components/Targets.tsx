import { useState } from "react";
import type { Host, Job } from "../lib/types";
import { since, stamp } from "../lib/time";
import { Dot, cx } from "./ui";

export type HostTone = "ok" | "warn" | "bad";

/**
 * Whether a deploy reaches this server, and if not, the first reason why. The same checks the server makes,
 * in its order: store.host_skip (host key, 응답), executor.agent_skip (agent enrolled), then connect_agents
 * (agent connected). The one rule behind every server count and server dot on the screens.
 */
export function hostState(h: Host): { ok: boolean; tone: HostTone; label: string; detail: string } {
  if (h.mode === "cluster") {
    if (h.status === "off") return { ok: false, tone: "bad", label: "연결 안 됨", detail: h.skip || "클러스터에 연결할 수 없어요" };
    if (h.want == null) return { ok: true, tone: "warn", label: "상태 확인 전", detail: "클러스터에서 아직 찾지 못했어요" };
    return { ok: true, tone: h.ready === h.want ? "ok" : h.ready ? "warn" : "bad", label: `준비 ${h.ready}/${h.want}`, detail: "준비된 파드 / 있어야 할 파드" };
  }
  if (h.hostKey === "changed") return { ok: false, tone: "bad", label: "호스트 키 확인 필요", detail: "확인 전까지 배포에서 빠져요" };
  if (h.mode === "ssh" || (!h.mode && !h.agent)) return { ok: false, tone: "warn", label: "에이전트 없음", detail: "인벤토리에서 에이전트로 전환해야 배포돼요" };
  if (h.mode === "pending" || h.status === "pending") return { ok: false, tone: "warn", label: "에이전트 등록 대기", detail: "서버에서 설치 명령을 실행해야 해요" };
  if (h.status === "off") return { ok: false, tone: "bad", label: "응답 없음", detail: "배포에서 빠져요" };
  const simulated = h.agent?.version === "simulated";
  const online = !!h.agent?.seen && Date.now() / 1000 - h.agent.seen < 60;
  if (!simulated && !online)
    return {
      ok: false,
      tone: "warn",
      label: "에이전트 연결 끊김",
      detail: h.agent?.seen ? `${since(h.agent.seen)} 마지막 연결 · 배포 때 다시 연결되길 기다려요` : "아직 연결된 적 없어요",
    };
  return { ok: true, tone: "ok", label: "배포 가능", detail: "에이전트 연결됨" };
}

const hostTitle = (h: Host) => {
  const st = hostState(h);
  if (h.mode === "cluster") return `${h.ip} ${h.name} · ${h.group}\n${st.label} · ${st.detail}`;
  return `${h.name} · ${h.ip}${h.port && h.port !== 22 ? `:${h.port}` : ""} · ${h.group}\n${st.label}${st.ok ? "" : ` · ${st.detail}`}`;
};

/** Small colored dot and the server name; the address and state on hover. */
function HostName({ h }: { h: Host }) {
  const st = hostState(h);
  return (
    <span title={hostTitle(h)} className="inline-flex items-center gap-1 whitespace-nowrap">
      <span className="dot" style={{ ["--dot" as string]: `var(--${st.tone})` }} />
      <span className={cx("text-[12.5px]", !st.ok && "text-muted")}>{h.name}</span>
    </span>
  );
}

/**
 * A table cell: "production · web" and the servers by name (dot = can a deploy reach it), the first few only;
 * +N opens the rest in place. Address and state are in each name's tooltip.
 */
export function TargetCell({ job: j, max = 3 }: { job: Job; max?: number }) {
  const [open, setOpen] = useState(false);
  if (j.kube) return <ClusterTarget job={j} />;
  const hosts = j.targetHosts;
  const okCount = hosts.filter((h) => hostState(h).ok).length;
  const shown = open ? hosts : hosts.slice(0, max);
  return (
    <span className="flex flex-col gap-1 min-w-0">
      <span className="text-[12.5px] whitespace-nowrap">
        <span className="font-medium">{j.inventory || "-"}</span>
        <span className="text-faint"> · </span>
        <span className="text-muted">{j.targetLabel}</span>
        {hosts.length > 0 && (
          <span
            className={cx("ml-1.5 text-[11.5px] tabular-nums", okCount === hosts.length ? "text-faint" : okCount === 0 ? "text-bad" : "text-warn")}
            title="배포 가능한 서버 / 대상 서버"
          >
            {okCount}/{hosts.length}대
          </span>
        )}
      </span>
      {hosts.length ? (
        <span className="flex flex-wrap items-center gap-x-2.5 gap-y-1" onClick={(e) => e.stopPropagation()}>
          {shown.map((h) => (
            <HostName key={`${h.name}-${h.ip}`} h={h} />
          ))}
          {hosts.length > max && (
            <button type="button" className="text-[11.5px] text-accent hover:underline" onClick={() => setOpen((o) => !o)}>
              {open ? "접기" : `+${hosts.length - max}`}
            </button>
          )}
        </span>
      ) : (
        <span className="text-[12px] text-faint">대상 서버 없음</span>
      )}
    </span>
  );
}

/** "클러스터 · 네임스페이스 · 워크로드" and how many of its pods are ready. */
function ClusterTarget({ job: j }: { job: Job }) {
  const h = j.targetHosts[0];
  const st = hostState(h);
  return (
    <span className="flex flex-col gap-1 min-w-0" title={hostTitle(h)}>
      <span className="text-[12.5px] whitespace-nowrap">
        <span className="font-medium">{j.inventory}</span>
        <span className="text-faint"> · </span>
        <span className="text-muted">{j.targetLabel}</span>
      </span>
      <span className="inline-flex items-center gap-1 whitespace-nowrap">
        <span className="dot" style={{ ["--dot" as string]: `var(--${st.tone})` }} />
        <span className={cx("text-[12.5px] tabular-nums", st.tone !== "ok" && "text-muted")}>{st.label}</span>
      </span>
    </span>
  );
}

/** Every target server on its own line: name, address, group, and whether a deploy reaches it (job page). */
export function HostTable({ hosts }: { hosts: Host[] }) {
  if (!hosts.length) return <span className="text-faint">대상 서버 없음</span>;
  return (
    <span className="flex flex-col gap-1.5">
      {hosts.map((h) => {
        const st = hostState(h);
        return (
          <span key={`${h.name}-${h.ip}`} className="grid grid-cols-[minmax(90px,auto)_minmax(110px,auto)_1fr] items-baseline gap-x-3 min-w-0">
            <span className="font-medium text-[13px] truncate">{h.name}</span>
            <span className="font-mono text-[12.5px] text-muted">
              {h.ip || "-"}
              {h.port && h.port !== 22 ? `:${h.port}` : ""} <span className="font-sans text-faint">· {h.group}</span>
            </span>
            <span title={st.ok ? stamp(h.agent?.seen) : st.detail} className="min-w-0">
              <Dot tone={st.tone}>{st.label}</Dot>
            </span>
          </span>
        );
      })}
    </span>
  );
}

/** Deployable servers over all of them, by the same rule (dashboard and summaries). */
export function countDeployable(hosts: Host[]) {
  return { ok: hosts.filter((h) => hostState(h).ok).length, total: hosts.length };
}
