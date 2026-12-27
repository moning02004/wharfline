import { Link, useNavigate } from "react-router-dom";
import { useApi, useApp } from "../lib/app";
import type { Cluster, Dashboard as D, DashboardAlert, Host, Inventory, Job } from "../lib/types";
import { TargetCell, countDeployable, hostState, type HostTone } from "../components/Targets";
import { Icon, type IconName } from "../components/Icon";
import { since, stamp } from "../lib/time";
import { ApprovalButtons, shortImage, useRun } from "../modals/RunModals";
import { BuildBadge } from "../components/BuildBadge";
import { MoreMenu } from "../components/Menu";
import { AddJobModal, DeployState, useJobActions } from "./Jobs";
import { Button, Byline, Card, CardHeader, Chip, Loading, StatusPill, TableWrap, cx } from "../components/ui";

const ALERT_ICON: Record<string, IconName> = {
  hostKey: "alert",
  failed: "x",
  approval: "lock",
  offline: "server",
  tfa: "shield",
};
/** Problems the loop found (app/ops), by what they are about. */
const alertIcon = (kind: string): IconName =>
  ALERT_ICON[kind] ?? ({ host: "server", system: "server", container: "box", deploy: "rocket", image: "box", notify: "bell", cert: "shield", cluster: "cluster" } as Record<string, IconName>)[kind.split(".")[0]] ?? "alert";

/** The same three colors as everywhere: red needs fixing, amber needs a look, gray is a suggestion. */
const ALERT_TONE: Record<DashboardAlert["tone"], string> = {
  bad: "bg-bad-soft text-bad",
  warn: "bg-warn-soft text-warn",
  neutral: "bg-surface-2 text-muted",
};

/** Most urgent first: failed, then waiting/moving, then never deployed, then fine. */
const JOB_RANK: Record<Job["last"]["status"], number> = { bad: 0, rejected: 0, approval: 1, run: 2, queued: 2, warn: 3, cancel: 4, ok: 5 };

/**
 * Dashboard: one look says what is fine and what is not.
 * 1) a health line with counts, 2) 지금 확인할 것 (only when there is something),
 * 3) every job's state with 배포·이전 배포 on the row, 4) recent runs.
 */
export default function Dashboard() {
  const { data } = useApi<D>("/dashboard");
  const { can, canSee, openModal } = useApp();
  // Every server, to count the ones a deploy reaches (only when this member may see the inventory).
  const { data: inventories } = useApi<Inventory[]>(canSee("inventory") ? "/inventory" : null);
  const { data: allClusters } = useApi<Cluster[]>(canSee("clusters") ? "/clusters" : null);
  const { openLog } = useRun();
  const nav = useNavigate();
  if (!data) return <Loading />;

  const jobs = [...data.jobs].sort((a, b) => JOB_RANK[a.last.status] - JOB_RANK[b.last.status]);

  // Servers, counted one way everywhere: can a deploy reach it (hostState). All servers when the inventory menu is
  // visible, else the servers this member's jobs deploy to.
  const servers: (Host & { inv: string })[] = inventories
    ? inventories.flatMap((i) => i.hosts.map((h) => ({ ...h, inv: i.name })))
    : [...new Map(data.jobs.filter((j) => !j.kube).flatMap((j) => j.targetHosts.map((h) => [`${j.inventory}/${h.name}`, { ...h, inv: j.inventory }] as const))).values()];
  // Clusters count next to the servers: one that can be reached is one place to deploy to.
  const clusters: { name: string; ok: boolean; error: string }[] =
    allClusters ?? [...new Map(data.jobs.filter((j) => j.kube).map((j) => [j.inventory, { name: j.inventory, ok: j.targetHosts.every((h) => hostState(h).ok), error: j.targetHosts[0]?.skip ?? "" }])).values()];
  const reached = countDeployable(servers);
  const deployable = { ok: reached.ok + clusters.filter((c) => c.ok).length, total: reached.total + clusters.length };
  // Server alerts from the same rule, one per reason, so they add up to the servers the count leaves out.
  // They replace the API's host-key and 응답 없음 lines, which judge without the agent.
  const byReason = new Map<string, { tone: HostTone; detail: string; hosts: (Host & { inv: string })[] }>();
  for (const h of servers) {
    const st = hostState(h);
    if (st.ok) continue;
    const g = byReason.get(st.label) ?? { tone: st.tone, detail: st.detail, hosts: [] };
    g.hosts.push(h);
    byReason.set(st.label, g);
  }
  // The loop's 연결 끊김 is about the same servers: one line each, which says that people were told.
  const lost = new Map(data.alerts.filter((a) => a.kind === "host.offline" && a.hostId).map((a) => [a.hostId, a]));
  const listed = new Set(servers.filter((h) => !hostState(h).ok).map((h) => h.id));
  const told = (hs: Host[]) => (hs.some((h) => h.id && lost.get(h.id)?.sub.endsWith("알림 보냄")) ? " · 알림 보냄" : "");
  const serverAlerts: DashboardAlert[] = [...byReason].map(([label, g]) => ({
    kind: label === "호스트 키 확인 필요" ? "hostKey" : "offline",
    tone: g.tone === "bad" ? "bad" : "warn",
    title: g.hosts.length === 1 ? `${g.hosts[0].name} · ${label}` : `${label} 서버 ${g.hosts.length}대`,
    sub:
      (g.hosts.length === 1
        ? `${g.hosts[0].inv} · ${g.hosts[0].ip}`
        : `${g.hosts.slice(0, 4).map((h) => h.name).join(", ")}${g.hosts.length > 4 ? ` 외 ${g.hosts.length - 4}대` : ""}`) + ` · ${g.detail}${told(g.hosts)}`,
    to: "/inventory",
  }));
  // A cluster out of reach shows at once; the loop's own line replaces it once it is sure and told people.
  const clustersTold = data.alerts.filter((a) => a.kind === "cluster.offline").map((a) => a.title);
  for (const c of clusters)
    if (!c.ok && !clustersTold.some((t) => t.startsWith(`${c.name} 클러스터`))) serverAlerts.push({ kind: "cluster.offline", tone: "bad", title: `${c.name} 클러스터에 연결할 수 없어요`, sub: c.error, to: canSee("clusters") ? "/clusters" : "/jobs" });
  const apiAlerts = data.alerts.filter((a) => !(a.kind === "hostKey" || a.kind === "offline" || (a.kind === "host.offline" && a.hostId && listed.has(a.hostId))));
  // A job whose last deploy failed is a problem even when the server's alert list left it out (it only looks back a few days).
  const failedAlerts = new Set(apiAlerts.filter((a) => a.kind === "failed").map((a) => a.title));
  const alerts: DashboardAlert[] = [
    ...serverAlerts.filter((a) => a.tone === "bad"),
    ...apiAlerts.filter((a) => a.tone === "bad"),
    ...jobs
      .filter((j) => j.last.status === "bad" && !failedAlerts.has(`${j.name} 배포 실패`))
      .map((j) => ({
        kind: "failed" as const,
        tone: "bad" as const,
        title: `${j.name} 배포 실패`,
        sub: [j.tagNow, `${since(j.last.at, j.last.time)} 마지막 배포`].filter(Boolean).join(" · "),
        to: `/jobs/${encodeURIComponent(j.id)}`,
      })),
    ...apiAlerts.filter((a) => a.tone === "warn"),
    ...serverAlerts.filter((a) => a.tone === "warn"),
    ...apiAlerts.filter((a) => a.tone === "neutral"),
  ];
  const bad = alerts.filter((a) => a.tone === "bad").length;
  const warn = alerts.filter((a) => a.tone === "warn").length;
  const jobsBad = jobs.filter((j) => j.last.status === "bad" || j.last.status === "rejected").length;
  const jobsMoving = jobs.filter((j) => ["run", "queued", "approval"].includes(j.last.status)).length;
  const jobsOk = jobs.filter((j) => j.last.status === "ok").length;

  const health =
    bad > 0
      ? { tone: "bad" as const, icon: "alert" as IconName, title: `문제 ${bad}건`, text: "지금 손봐야 할 것이 있어요. 아래 목록부터 확인하세요." }
      : warn > 0
        ? { tone: "warn" as const, icon: "alert" as IconName, title: `확인할 것 ${warn}건`, text: "급한 문제는 없지만 살펴볼 것이 있어요." }
        : { tone: "ok" as const, icon: "check" as IconName, title: "모두 정상이에요", text: "실패한 배포나 배포에서 빠지는 서버가 없어요." };

  return (
    <>
      {/* 1. health: one sentence and four numbers */}
      <section
        aria-label="전체 상태"
        className={cx(
          "rounded-[18px] shadow-soft overflow-hidden",
          health.tone === "bad" ? "bg-bad-soft" : health.tone === "warn" ? "bg-warn-soft" : "bg-ok-soft",
        )}
      >
        <div className="flex items-center gap-4 flex-wrap px-6 pt-5 pb-4">
          <span
            className={cx(
              "grid place-items-center size-11 rounded-full flex-none text-white",
              health.tone === "bad" ? "bg-bad" : health.tone === "warn" ? "bg-warn" : "bg-ok",
            )}
          >
            <Icon name={health.icon} className="size-5" strokeWidth={2.4} />
          </span>
          <div className="flex-1 min-w-0">
            <h1 className="m-0 text-[24px] font-extrabold tracking-[-0.03em] leading-tight text-fg">{health.title}</h1>
            <p className="m-0 mt-0.5 text-[13px] text-muted">
              {health.text} <span className="text-faint">· {data.me.name}님</span>
            </p>
          </div>
          {can("job_create") && (
            <Button variant="primary" icon="plus" onClick={() => openModal((c) => <AddJobModal onClose={c} />)}>
              작업 추가
            </Button>
          )}
        </div>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-px bg-line border-t border-line">
          <Stat label="실패한 작업" value={jobsBad} tone={jobsBad ? "bad" : "ok"} onClick={() => nav("/jobs")} />
          <Stat label="진행·승인 대기" value={jobsMoving} tone={jobsMoving ? "accent" : "neutral"} onClick={() => nav("/runs")} />
          <Stat label="정상 작업" value={`${jobsOk}/${jobs.length}`} tone="ok" onClick={() => nav("/jobs")} />
          <Stat
            label={clusters.length ? "배포 가능한 대상" : "배포 가능한 서버"}
            hint={`에이전트가 연결돼 있고, 호스트 키가 맞고, 응답하는 서버예요. 이 셋 중 하나라도 아니면 배포에서 빠져요.${clusters.length ? ` 쿠버네티스 클러스터(${clusters.length}개)는 연결돼 있으면 세요.` : ""}`}
            value={`${deployable.ok}/${deployable.total}`}
            tone={deployable.ok === deployable.total ? "ok" : deployable.ok === 0 ? "bad" : "warn"}
            onClick={() => nav(canSee("inventory") ? "/inventory" : "/jobs")}
          />
        </div>
      </section>

      {/* 2. what to look at now: shown only when there is something */}
      {alerts.length > 0 && (
        <Card>
          <CardHeader title="지금 확인할 것" sub="심각한 것부터 보여요">
            {data.alertsMore > 0 && <Chip>+{data.alertsMore}</Chip>}
          </CardHeader>
          {alerts.map((a) => {
            const open = () => (a.run ? openLog(a.run) : a.to && nav(a.to));
            return (
              <div key={`${a.kind}-${a.run ?? a.title}`} className="flex items-center gap-3.5 px-5 py-3 border-b border-line last:border-b-0 min-w-0">
                <span className={cx("grid place-items-center size-8 rounded-full flex-none", ALERT_TONE[a.tone])}>
                  <Icon name={alertIcon(a.kind)} className="size-4" />
                </span>
                <div className="flex-1 min-w-0">
                  <button type="button" className="block max-w-full text-left font-semibold text-[14px] truncate hover:underline" onClick={open}>
                    {a.title}
                  </button>
                  <div className="text-[12.5px] text-muted truncate">{a.sub}</div>
                  {a.ai && (
                    <div className="mt-0.5 text-[12.5px] line-clamp-2" title={`${a.ai.summary} ${a.ai.next}`}>
                      <Icon name="wand" className="inline size-3.5 mr-1 -mt-0.5 text-accent" />
                      <span className="text-muted">{a.ai.demo ? "AI가 권하는 일(예시 응답)" : "AI가 권하는 일"}</span> {a.ai.next}
                    </div>
                  )}
                </div>
                {a.kind === "approval" && a.run && can("approve") ? (
                  <ApprovalButtons no={a.run} />
                ) : (
                  <Button size="sm" variant={a.tone === "bad" ? "primary" : undefined} onClick={open}>
                    {a.run ? "로그 보기" : a.kind === "failed" ? "작업 보기" : "확인하기"}
                  </Button>
                )}
              </div>
            );
          })}
        </Card>
      )}

      {/* 3. every job, problems first, with deploy and rollback on the row */}
      <Card>
        <CardHeader title="배포 작업 상태" sub="문제 있는 작업이 위에 와요">
          <Button size="sm" variant="ghost" onClick={() => nav("/jobs")}>
            전체 관리
          </Button>
        </CardHeader>
        {jobs.length ? <JobStateTable jobs={jobs} /> : <p className="m-0 px-5 py-8 text-center text-muted">아직 배포 작업이 없어요.</p>}
      </Card>

      {/* 4. recent runs */}
      <Card>
        <CardHeader title="최근 실행">
          <Button size="sm" variant="ghost" onClick={() => nav("/runs")}>
            실행 기록 전체
          </Button>
        </CardHeader>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th className="w-[90px]">실행</th>
                <th>작업</th>
                <th className="w-[120px]">상태</th>
                <th className="w-[120px]">버전</th>
                <th className="w-[110px]">시간</th>
              </tr>
            </thead>
            <tbody>
              {data.recentRuns.map((r) => (
                <tr key={r.no} className="click" onClick={() => openLog(r.no)}>
                  <td className="font-mono text-muted">#{r.no}</td>
                  <td>
                    {r.job}
                    <Byline label="실행" name={r.by} />
                  </td>
                  <td>
                    <StatusPill status={r.status} />
                  </td>
                  <td className="font-mono text-[12.5px]">{r.tag && r.tag !== "-" ? r.tag : <span className="text-faint">-</span>}</td>
                  <td className="text-muted" title={stamp(r.at)}>
                    {since(r.at, r.time)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      </Card>
    </>
  );
}

function Stat({ label, hint, value, tone, onClick }: { label: string; hint?: string; value: number | string; tone: "ok" | "bad" | "warn" | "accent" | "neutral"; onClick: () => void }) {
  const color = { ok: "text-ok", bad: "text-bad", warn: "text-warn", accent: "text-accent", neutral: "text-fg" }[tone];
  return (
    <button type="button" onClick={onClick} title={hint} className="flex flex-col items-start gap-0.5 px-6 py-3.5 bg-surface/70 hover:bg-surface text-left transition-colors">
      <span className="text-[12px] text-muted">{label}</span>
      <span className={cx("text-[22px] font-extrabold tabular-nums tracking-[-0.02em] leading-none", color)}>{value}</span>
    </button>
  );
}

/** Each job on one line: state, the version running now, when, and 이전 배포 · 배포하기 · ⋮ on the right. */
function JobStateTable({ jobs }: { jobs: Job[] }) {
  const { menuItems, runButton, rollbackButton } = useJobActions();
  const nav = useNavigate();
  return (
    <TableWrap>
      <table className="tbl">
        <thead>
          <tr>
            <th>작업</th>
            <th>대상</th>
            <th className="w-[100px]">상태</th>
            <th>지금 버전</th>
            <th className="w-[110px]">마지막 배포</th>
            <th className="w-[1%]" />
          </tr>
        </thead>
        <tbody>
          {jobs.map((j) => {
            const href = `/jobs/${encodeURIComponent(j.id)}`;
            const newer = j.latestTag && j.latestTag !== j.tagNow;
            const items = menuItems(j, { withRollback: false });
            return (
              <tr key={j.id} className="click" onClick={() => nav(href)}>
                <td>
                  <Link to={href} className="font-semibold text-fg hover:underline" onClick={(e) => e.stopPropagation()}>
                    {j.name}
                  </Link>
                  <span className="block text-[12px] text-faint truncate max-w-[300px]" title={shortImage(j) ?? j.playbook.path}>
                    {[shortImage(j) ?? j.playbook.path, j.protected && "승인 필요", j.hook && "자동 배포"].filter(Boolean).join(" · ")}
                  </span>
                </td>
                <td>
                  <TargetCell job={j} />
                </td>
                <td>
                  <DeployState status={j.last.status} />
                </td>
                <td>
                  <span className="font-mono text-[12.5px]">{j.image ? j.tagNow || "-" : <span className="text-faint font-sans">이미지 없음</span>}</span>
                  {newer && (
                    <span className={`${j.tagNow}${j.latestTag}`.length > 14 ? "block mt-1" : "ml-2"} title="레지스트리에 더 새 버전이 있어요">
                      <Chip tone="accent">
                        새 버전 <span className="font-mono">{j.latestTag}</span>
                      </Chip>
                    </span>
                  )}
                  {(j.build || (j.extraImages ?? []).some((x) => x.build)) && (
                    <span className="flex flex-wrap gap-1 mt-1">
                      <BuildBadge build={j.build} />
                      {(j.extraImages ?? []).map((x) => (x.build ? <BuildBadge key={x.var || x.ref} build={x.build} /> : null))}
                    </span>
                  )}
                </td>
                <td className="text-muted text-[12.5px]" title={stamp(j.last.at)}>
                  {j.last.status === "warn" ? "-" : since(j.last.at, j.last.time)}
                </td>
                <td className="!text-right whitespace-nowrap">
                  <span className="inline-flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                    {rollbackButton(j)}
                    {runButton(j)}
                    {items.length > 0 && <MoreMenu label={`${j.name} 메뉴`} items={items} />}
                  </span>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </TableWrap>
  );
}
