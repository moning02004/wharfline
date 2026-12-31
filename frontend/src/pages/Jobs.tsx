import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useApi, useApp } from "../lib/app";
import { RunTrigger, useRollbackRule } from "../lib/ops";
import { toTag } from "../lib/steps";
import type { Build, BuildRepo, Job, JobImage, Run } from "../lib/types";
import { MoreMenu, type MenuItem } from "../components/Menu";
import { ApprovalButtons, PlaybookLine, kubeMethod, shortImage, useRun } from "../modals/RunModals";
import { BuildBadge, DEPLOY_STAGE, buildNo, buildState, elapsed } from "../components/BuildBadge";
import { openAssistant } from "../components/Assistant";
import { Icon, type IconName } from "../components/Icon";
import { ModalBody, ModalHead } from "../components/Modal";
import { EnvLink } from "../modals/EnvModals";
import { FileHistoryModal } from "../modals/FileHistoryModal";
import { FileWorkspaceModal } from "../modals/FileWorkspace";
import { api, errMsg } from "../lib/api";
import { since, stamp } from "../lib/time";
import { ConfirmDelete } from "./Resources";
import { ManifestCard, PodCard } from "./KubeJob";
import { copyText } from "../modals/ResourceModals";
import { claudeSetupPrompt } from "../lib/claudeSetup";
import { HostTable, TargetCell, countDeployable } from "../components/Targets";
import { NextStep } from "../components/NextStep";
import { Term } from "../components/Term";
import { ServicesCard, upModeText } from "../components/ComposeServices";
import { DEFAULT_WATCH, verifyText } from "../components/VerifyField";
import { Button, Byline, Card, CardHeader, Chip, Empty, Input, KV, Loading, PageHeader, Dot, Seg, Select, StatusPill, TableWrap, cx } from "../components/ui";

/** The job list, refreshed every few seconds while a CI build or a deploy is in progress. */
function useJobs() {
  const [poll, setPoll] = useState(0);
  const res = useApi<Job[]>("/jobs", poll);
  useEffect(() => {
    setPoll(res.data?.some((j) => jobBuilds(j).some((b) => b.active || b.deployStage) || j.last.status === "run" || j.last.status === "approval") ? 3000 : 0);
  }, [res.data]);
  return res.data;
}

/** 실행 and the ⋮ menu of a job, shared by the list and the job page. */
export function useJobActions(afterDelete?: () => void) {
  const { openModal, can, withSudo, refresh, toast } = useApp();
  const { confirm, rollbackNow } = useRun();
  const nav = useNavigate();
  const toggleHook = async (j: Job) => {
    try {
      await api.put(`/jobs/${j.id}/hook`, { on: !j.hook });
      refresh();
      toast(j.hook ? `${j.name}의 자동 배포를 껐어요` : `${j.name}의 자동 배포를 켰어요`);
    } catch (e) {
      toast(errMsg(e), "error");
    }
  };
  const del = (j: Job) =>
    openModal((c) => (
      <ConfirmDelete
        title="배포 작업 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("배포 작업 삭제", async () => {
            await api.del(`/jobs/${j.id}`);
            refresh();
            toast(`${j.name}을(를) 지웠어요`);
            afterDelete?.();
          })
        }
      >
        <span className="font-medium">{j.name}</span>을(를) Wharfline에서 지워요. 서버에서 돌고 있는 컨테이너와 파일은 그대로이고, 실행 기록과 환경 변수도 남아요.
      </ConfirmDelete>
    ));
  const tracksImage = (j: Job) => !!j.image || (j.extraImages ?? []).length > 0;
  const edit = (j: Job) => nav(`/jobs/${j.id}/edit`);
  const menuItems = (j: Job, { withEdit = true, withRuns = true, withRollback = true } = {}): MenuItem[] => [
    ...(withEdit && j.canEdit ? [{ label: "편집", icon: "edit" as const, onClick: () => edit(j) }] : []),
    ...(withRollback && canRollback(j)
      ? [{ label: `이전 배포로 되돌리기 (${j.prevTag})`, icon: "undo" as const, onClick: () => confirm(j, { tag: j.prevTag!, rollback: true }) }]
      : []),
    ...(j.canEdit && can("run_protected") && tracksImage(j)
      ? [{ label: j.hook ? "자동 배포 끄기" : "자동 배포 켜기", icon: "refresh" as const, onClick: () => toggleHook(j) }]
      : []),
    ...(withRuns ? [{ label: "실행 기록", icon: "history" as const, onClick: () => nav(`/runs?job=${encodeURIComponent(j.id)}`) }] : []),
    ...(can("job_create") ? [{ label: "복제", icon: "copy" as const, onClick: () => nav(`/jobs/${j.id}/copy`) }] : []),
    ...(j.canEdit && (!j.protected || can("run_protected"))
      ? [
          {
            label: "삭제",
            icon: "trash" as const,
            danger: true,
            disabled: j.last.status === "run",
            title: j.last.status === "run" ? "실행 중에는 지울 수 없어요" : undefined,
            onClick: () => del(j),
          },
        ]
      : []),
  ];
  const canRollback = (j: Job) => can("run") && !!j.prevTag && j.prevTag !== j.tagNow;
  /** 이전 배포: deploys the version before this one right away (the run log opens). */
  const rollbackButton = (j: Job) =>
    canRollback(j) && (
      <Button size="sm" variant="ghost" icon="undo" title={`${toTag(j.prevTag!)} 되돌리기`} onClick={() => rollbackNow(j)}>
        이전 배포
      </Button>
    );
  const runButton = (j: Job) =>
    can("run") && (
      <Button size="sm" icon={j.protected && !can("run_protected") ? "lock" : "play"} onClick={() => confirm(j)}>
        {j.protected && !can("run_protected") ? "승인 요청" : "배포하기"}
      </Button>
    );
  return { menuItems, runButton, rollbackButton, edit };
}

/** The builds of a job's images, one per build repo (images built by the same repo share it). */
function jobBuilds(j: Job): Build[] {
  const all = [j.build, ...(j.extraImages ?? []).map((x) => x.build)].filter((b): b is Build => !!b);
  return all.filter((b, i) => all.findIndex((o) => o.id === b.id) === i);
}

/** Under 상태: what the image builds are doing, without versions (the tooltip has them). Running beats finished;
 * several at once are counted, not listed. */
function BuildLine({ job }: { job: Job }) {
  const builds = jobBuilds(job);
  if (!builds.length) return null;
  const running = builds.filter((b) => b.active);
  const failed = builds.filter((b) => b.status === "failure");
  const deploying = builds.filter((b) => b.status === "success" && b.deployStage);
  const done = builds.filter((b) => b.status === "success" && !b.deployStage);
  let tone: "accent" | "ok" | "bad", text: string, title: string | undefined;
  if (running.length) {
    const count = running.reduce((n, b) => n + Math.max(1, b.activeCount ?? 1), 0);
    const b = running.reduce((a, x) => (x.startedAt > a.startedAt ? x : a));
    tone = "accent";
    text = running.length > 1 ? `빌드 중 ${count}개` : count > 1 ? `빌드 중 ${buildNo(b)} 외 ${count - 1}건` : `빌드 중 ${buildNo(b)} · ${elapsed(b.startedAt)}`;
    title = running.map((x) => `${x.repo} ${buildNo(x)}${x.step ? ` · ${x.step}` : ""}`).join("\n");
  } else if (failed.length) {
    tone = "bad";
    text = failed.length > 1 ? `빌드 실패 ${failed.length}개` : `빌드 실패 ${buildNo(failed[0])}`;
    title = failed.map((x) => `${x.repo} ${buildNo(x)}`).join("\n");
  } else if (deploying.length) {
    // 배포 중 beats 승인 대기 beats 배포 대기: the furthest along says where the new version is.
    const b = ["deploying", "approval", "waiting"].map((st) => deploying.find((x) => x.deployStage === st)).find(Boolean)!;
    tone = "accent";
    text = `${DEPLOY_STAGE[b.deployStage!]} ${buildNo(b)}`;
    title = deploying.map((x) => `${x.repo} ${buildNo(x)} · ${DEPLOY_STAGE[x.deployStage!]}${x.tag ? ` → ${x.tag}` : ""}`).join("\n");
  } else if (done.length) {
    tone = "ok";
    text = done.length > 1 ? `빌드 성공 ${done.length}개` : `빌드 성공 ${buildNo(done[0])}`;
    title = done.map((x) => `${x.repo} ${buildNo(x)}${x.tag ? ` → ${x.tag}` : ""}`).join("\n");
  } else return null;
  const color = { accent: "text-accent", ok: "text-ok", bad: "text-bad" }[tone];
  const dot = { accent: "bg-accent animate-pulse-dot", ok: "bg-ok", bad: "bg-bad" }[tone];
  return (
    <div className={cx("mt-1 flex items-center gap-1.5 text-[11.5px] whitespace-nowrap", color)} title={title}>
      <span className={cx("size-1.5 rounded-full flex-none", dot)} />
      {text}
    </div>
  );
}

/** Above the job list, in small type: how many jobs, and how many are deploying, building, waiting or failed now. */
function JobCounts({ jobs, total }: { jobs: Job[]; total: number }) {
  const count = (f: (j: Job) => boolean) => jobs.filter(f).length;
  const items: { label: string; n: number; tone: "accent" | "warn" | "bad"; pulse?: boolean }[] = [
    { label: "배포 중", n: count((j) => j.last.status === "run" || j.last.status === "queued"), tone: "accent", pulse: true },
    { label: "빌드 중", n: count((j) => jobBuilds(j).some((b) => b.active)), tone: "accent", pulse: true },
    { label: "승인 대기", n: count((j) => j.last.status === "approval"), tone: "warn" },
    { label: "실패", n: count((j) => j.last.status === "bad"), tone: "bad" },
  ];
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 px-1 -mb-1 text-[12.5px] text-muted tabular-nums">
      <span>
        총 <b className="font-semibold text-fg">{jobs.length}</b>
        {jobs.length !== total && <span className="text-faint"> / {total}</span>}
      </span>
      {items.map((x) =>
        x.n ? (
          <Dot key={x.label} tone={x.tone} pulse={x.pulse}>
            <span className="font-normal text-muted">{x.label}</span> <b className="font-semibold text-fg">{x.n}</b>
          </Dot>
        ) : (
          <span key={x.label} className="text-faint">
            {x.label} 0
          </span>
        ),
      )}
    </div>
  );
}

/** The job's web links (작업 편집 → 링크): open in a new tab without opening the job. */
export function JobLinks({ job, className }: { job: Job; className?: string }) {
  const links = job.links ?? [];
  if (!links.length) return null;
  return (
    <span className={cx("flex flex-wrap gap-x-2.5 gap-y-0.5", className)} onClick={(e) => e.stopPropagation()}>
      {links.map((l) => (
        <a
          key={l.url}
          href={l.url}
          target="_blank"
          rel="noreferrer noopener"
          title={l.url}
          className="inline-flex items-center gap-1 max-w-[220px] text-[12px] text-accent hover:underline"
        >
          <Icon name="external" className="size-3 flex-none" />
          <span className="truncate">{l.name}</span>
        </a>
      ))}
    </span>
  );
}

const needsCheck = (j: Job) => (j.buildRepos ?? []).some((r) => r.check);
const imageName = (ref: string) => ref.slice(ref.lastIndexOf("/") + 1);

/** What starts an auto-deploy of the job. Images no build repo covers deploy on their own new tags. */
function autoDeployText(j: Job): string {
  if (needsCheck(j)) return "멈춤 · 빌드 레포를 확인해야 해요";
  const onBuild = (j.buildRepos ?? []).filter((r) => r.on === "build");
  const byTag = `새 버전 빌드가 성공하면 배포 (${j.hookRule || "모든 태그"})`;
  if (!onBuild.length) return byTag;
  const refs = [...(j.image ? [j.image] : []), ...(j.extraImages ?? []).map((x) => x.ref)];
  const rest = refs.some((ref) => !onBuild.some((r) => !r.images.length || r.images.includes(ref)));
  return rest ? `빌드가 성공하면 배포 · 나머지 이미지는 ${byTag}` : "빌드가 성공하면 바로 배포";
}

/** The job's build repos, one per line: address, branch, the images it builds. */
function BuildRepoLines({ job }: { job: Job }) {
  return (
    <span className="flex flex-col gap-1.5">
      {(job.buildRepos ?? []).map((r) => (
        <span key={`${r.url || r.repo}@${r.branch ?? ""}`} className="flex flex-col min-w-0">
          <span className="font-mono text-[12.5px] break-all">
            {r.url ? (
              <a href={r.url} target="_blank" rel="noreferrer noopener" className="text-accent hover:underline">
                {r.url}
              </a>
            ) : (
              <span title="주소가 없어 호스트는 비교하지 않아요. 작업 편집 → 설정에서 https://부터 붙여 넣어 주세요.">
                {r.repo} <span className="text-warn font-sans">· 주소 없음</span>
              </span>
            )}
            {r.branch && <span className="text-muted"> ({r.branch})</span>}
          </span>
          <span className={cx("text-[12px]", r.check ? "text-warn" : "text-muted")}>
            {r.check ? "확인 필요 · 빌드하는 이미지를 골라 주세요" : `${r.images.map(imageName).join(", ") || "작업 전체"} · ${r.on === "build" ? "빌드가 성공할 때마다 배포" : "새 버전 빌드가 성공하면 배포"}`}
          </span>
        </span>
      ))}
    </span>
  );
}

/** 설정 column: only the switches that are on (an off switch is the default and says nothing), plus 확인 필요. */
/** 설정: 자동 배포 and 승인 필요, always both, one per line: colored when on, gray when off. */
function JobFlags({ job: j }: { job: Job }) {
  const paused = j.hook && j.hookHold?.paused;
  const flags: { on: boolean; tone: "warn" | "accent"; icon: IconName; label: string; title: string }[] = [
    paused
      ? { on: true, tone: "warn", icon: "alert", label: "자동 배포 멈춤", title: `${j.hookHold!.paused!.reason} · 작업 화면에서 다시 켤 수 있어요` }
      : { on: j.hook, tone: "accent", icon: "refresh", label: "자동 배포", title: j.hook ? autoDeployText(j) : "자동 배포가 꺼져 있어요. 직접 실행할 때만 배포돼요" },
    { on: j.protected, tone: "warn", icon: "lock", label: "승인 필요", title: j.protected ? "Owner·Admin이 아니면 승인을 받아야 배포돼요" : "승인 없이 배포돼요" },
  ];
  return (
    <span className="inline-flex flex-col items-start gap-1">
      {flags.map((f) => (
        <span key={f.label} title={f.title}>
          <Chip tone={f.on ? f.tone : "neutral"} icon={f.icon} className={f.on ? undefined : "!text-faint"}>
            {f.label}
          </Chip>
        </span>
      ))}
      {needsCheck(j) && (
        <span title="빌드 레포가 빌드하는 이미지를 골라야 자동 배포가 다시 돼요 (작업 편집 → 설정)">
          <Chip tone="warn" icon="alert">
            확인 필요
          </Chip>
        </span>
      )}
    </span>
  );
}


export function DeployState({ status }: { status: Job["last"]["status"] }) {
  return status === "warn" ? <span className="text-faint text-[12.5px]">배포 전</span> : <StatusPill status={status} />;
}

function ImageCell({ job: j }: { job: Job }) {
  const newer = j.latestTag && j.latestTag !== j.tagNow;
  return (
    <>
      {j.image ? <span className="font-mono text-[12.5px]">{shortImage(j)}</span> : <span className="text-faint text-[12.5px]">이미지 없음</span>}
      {newer && (
        <span className="ml-2">
          <Chip tone="accent" mono>
            ↑ {j.latestTag}
          </Chip>
        </span>
      )}
      {(j.build || (j.extraImages ?? []).some((x) => x.build)) && (
        <div className="mt-1 flex flex-wrap gap-1">
          <BuildBadge build={j.build} />
          {(j.extraImages ?? []).map((x) => (x.build ? <BuildBadge key={x.var || x.ref} build={x.build} /> : null))}
        </div>
      )}
    </>
  );
}

/** 작업 추가: pick what to add, then go to its page. 배포 추가 is the deploy job editor as it was. */
export function AddJobModal({ onClose }: { onClose: () => void }) {
  const nav = useNavigate();
  const go = (to: string) => {
    onClose();
    nav(to);
  };
  const choices: { to: string; icon: IconName; title: string; desc: string; eg: string }[] = [
    {
      to: "/jobs/new",
      icon: "rocket",
      title: "배포 추가",
      desc: "이미지나 docker-compose 파일로 앱을 서버에 띄워요.",
      eg: "예: API 서버, 웹 프런트, docker-compose.yml",
    },
    {
      to: "/jobs/new-kubernetes",
      icon: "cluster",
      title: "쿠버네티스 배포 추가",
      desc: "클러스터에 있는 앱의 이미지 버전을 바꾸거나, 저장소의 yaml을 적용해요.",
      eg: "예: Deployment, StatefulSet",
    },
    {
      to: "/jobs/new-playbook",
      icon: "book",
      title: "플레이북 추가",
      desc: "Ansible 플레이북을 올려 서버를 설치·설정해요. 필요한 값은 칸으로 물어봐요.",
      eg: "예: stack.yml, 서버 초기 설정, nginx 설치",
    },
  ];
  return (
    <>
      <ModalHead title="작업 추가" sub="무엇을 추가할지 골라 주세요." onClose={onClose} />
      <ModalBody>
        <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-3">
          {choices.map((c, i) => (
            <button
              key={c.to}
              type="button"
              autoFocus={i === 0}
              onClick={() => go(c.to)}
              className="group flex flex-col gap-2 rounded-xl border border-line bg-surface p-4 text-left hover:border-accent/50 hover:bg-hover focus-visible:border-accent transition-colors"
            >
              <span className="grid place-items-center size-9 rounded-lg bg-accent/10 text-accent">
                <Icon name={c.icon} className="size-[18px]" />
              </span>
              <span className="text-[14px] font-semibold">{c.title}</span>
              <span className="text-[12.5px] text-muted">{c.desc}</span>
              <span className="text-[12px] text-faint">{c.eg}</span>
            </button>
          ))}
        </div>
      </ModalBody>
    </>
  );
}

type JobSort = "active" | "problems" | "deployed" | "created" | "name";

/** 진행 중 먼저: what is moving now on top, finished ones at the bottom.
 *  배포 중 → 빌드 중 → 배포 대기 → 승인 대기 → 실패 → 취소 → 완료 → 실행 기록 없음. */
function activityRank(j: Job): number {
  const builds = jobBuilds(j);
  const stage = (st: string) => builds.some((b) => b.status === "success" && b.deployStage === st);
  const s = j.last.status;
  if (s === "run" || stage("deploying")) return 0;
  if (builds.some((b) => b.active)) return 1;
  if (s === "queued" || stage("waiting")) return 2;
  if (s === "approval" || stage("approval")) return 3;
  if (s === "bad" || s === "rejected" || builds.some((b) => b.status === "failure")) return 4;
  if (s === "cancel") return 5;
  if (s === "ok") return 6;
  return 7;
}
type JobLayout = "table" | "cards";

/** A per-browser preference (view, sort); falls back when storage is unavailable. */
function useStored<T extends string>(key: string, fallback: T, allowed: readonly T[]): [T, (v: T) => void] {
  const [v, setV] = useState<T>(() => {
    try {
      const got = localStorage.getItem(key) as T | null;
      return got && allowed.includes(got) ? got : fallback;
    } catch {
      return fallback;
    }
  });
  const set = (next: T) => {
    setV(next);
    try {
      localStorage.setItem(key, next);
    } catch {
      /* storage unavailable */
    }
  };
  return [v, set];
}

export function Jobs() {
  const data = useJobs();
  const { can, openModal } = useApp();
  const { menuItems, runButton, rollbackButton } = useJobActions();
  const { openLog } = useRun();
  const nav = useNavigate();
  const [q, setQ] = useState("");
  const [sort, setSort] = useStored<JobSort>("wharfline-jobs-sort", "active", ["active", "problems", "deployed", "created", "name"]);
  const [layout, setLayout] = useStored<JobLayout>("wharfline-jobs-layout", "table", ["table", "cards"]);
  if (!data) return <Loading />;

  const needle = q.trim().toLowerCase();
  const found = data.filter(
    (j) =>
      !needle ||
      [j.name, j.createdByName ?? "", j.image ?? "", j.inventory].some((t) => t.toLowerCase().includes(needle)),
  );
  // The API lists jobs in the order they were made.
  const order = new Map(data.map((j, i) => [j.id, i]));
  // When the last deploy ended, in epoch seconds; older records only keep text like "12분 전" or "어제".
  const deployedAt = (j: Job): number => {
    if (j.last.status === "warn") return -1;
    if (j.last.at) return j.last.at;
    const t = j.last.time ?? "";
    const n = parseInt(t, 10) || 1;
    const ago = t === "방금" ? 0 : t.includes("분") ? n * 60 : t.includes("시간") ? n * 3600 : t === "어제" ? 86400 : t.includes("일") ? n * 86400 : null;
    return ago === null ? 0 : Date.now() / 1000 - ago;
  };
  const rank: Record<Job["last"]["status"], number> = { bad: 0, rejected: 0, approval: 1, run: 2, queued: 2, warn: 3, cancel: 4, ok: 5 };
  const rows = [...found].sort((a, b) =>
    sort === "active"
      ? activityRank(a) - activityRank(b) || deployedAt(b) - deployedAt(a)
      : sort === "problems"
      ? rank[a.last.status] - rank[b.last.status] || deployedAt(b) - deployedAt(a)
      : sort === "name"
      ? a.name.localeCompare(b.name, "ko")
      : sort === "created"
        ? (order.get(b.id) ?? 0) - (order.get(a.id) ?? 0)
        : deployedAt(b) - deployedAt(a),
  );
  const actions = (j: Job) => (
    <span className="inline-flex gap-1" onClick={(e) => e.stopPropagation()}>
      {rollbackButton(j)}
      {runButton(j)}
      {menuItems(j, { withRollback: false }).length > 0 && <MoreMenu label={`${j.name} 메뉴`} items={menuItems(j, { withRollback: false })} />}
    </span>
  );
  const when = (j: Job) =>
    j.last.status === "warn" ? "-" : <span title={`${stamp(j.last.at)} · ${j.last.duration}`}>{since(j.last.at, j.last.time)}</span>;
  const empty = needle ? (
    "찾는 작업이 없어요."
  ) : (
    <NextStep
      title="아직 배포 작업이 없어요"
      action={
        can("job_create") && (
          <Button variant="primary" icon="wand" onClick={() => nav("/jobs/new?guide=1")}>
            안내를 보며 만들기
          </Button>
        )
      }
    >
      {can("job_create") ? "무엇을 어느 서버에 올릴지 작업으로 만들어 두면, 그다음부터는 버튼 한 번으로 배포할 수 있어요." : "작업을 만들 수 있는 사람에게 만들어 달라고 하거나, 만든 작업에 나를 넣어 달라고 해 주세요."}
    </NextStep>
  );

  return (
    <>
      <PageHeader title="배포 작업" desc="무엇을, 어디에, 어떻게 배포할지 묶은 단위예요.">
        {can("job_create") && (
          <>
            <Button variant="ghost" icon="wand" onClick={() => openAssistant() || nav("/jobs/new?guide=1")}>
              배포를 도와드릴까요?
            </Button>
            <Button variant="primary" icon="plus" onClick={() => openModal((c) => <AddJobModal onClose={c} />)}>
              작업 추가
            </Button>
          </>
        )}
      </PageHeader>
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[220px] max-w-[380px]">
          <Icon name="search" className="absolute left-3 top-1/2 -translate-y-1/2 size-3.5 text-faint pointer-events-none" />
          <Input aria-label="배포 작업 검색" placeholder="작업, 생성자, 이미지, 인벤토리로 찾기" className="pl-8" value={q} onChange={(e) => setQ(e.target.value)} />
        </div>
        <span className="flex-1" />
        <Select aria-label="정렬" className="w-[140px]" value={sort} onChange={(e) => setSort(e.target.value as JobSort)}>
          <option value="active">진행 중 먼저</option>
          <option value="problems">문제 먼저</option>
          <option value="deployed">마지막 실행순</option>
          <option value="created">최근 생성순</option>
          <option value="name">이름순</option>
        </Select>
        <Seg
          options={[
            { value: "table", label: "표" },
            { value: "cards", label: "카드" },
          ]}
          value={layout}
          onChange={setLayout}
        />
      </div>
      <JobCounts jobs={found} total={data.length} />
      {layout === "cards" ? (
        rows.length ? (
          <div className="grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-3">
            {rows.map((j) => (
              <Card key={j.id} hover className="!overflow-visible">
                <div className="flex flex-col gap-3 p-4 cursor-pointer h-full" onClick={() => nav(`/jobs/${encodeURIComponent(j.id)}`)}>
                  <div className="flex items-start gap-2">
                    <div className="flex-1 min-w-0">
                      <Link to={`/jobs/${encodeURIComponent(j.id)}`} className="font-semibold text-[14.5px] text-fg hover:underline break-keep" onClick={(e) => e.stopPropagation()}>
                        {j.name}
                      </Link>
                      <Byline label="생성자" name={j.createdByName} />
                      <JobLinks job={j} className="mt-1" />
                    </div>
                    <DeployState status={j.last.status} />
                  </div>
                  <div className="flex flex-col gap-1 text-[12.5px] text-muted">
                    <span className="truncate">
                      <ImageCell job={j} />
                    </span>
                    <TargetCell job={j} />
                    <span>마지막 실행 {when(j)}</span>
                  </div>
                  {(j.protected || j.hook) && (
                    <span className="flex gap-1.5">
                      {j.protected && <Chip tone="warn" icon="lock">승인 필요</Chip>}
                      {j.hook && <Chip tone="accent" icon="refresh">자동 배포</Chip>}
                    </span>
                  )}
                  <div className="mt-auto pt-1 flex justify-end">{actions(j)}</div>
                </div>
              </Card>
            ))}
          </div>
        ) : (
          <Card>
            <Empty>{empty}</Empty>
          </Card>
        )
      ) : (
        <Card>
          <TableWrap>
            <table className="tbl">
              <thead>
                <tr>
                  <th className="w-[22%]">작업</th>
                  <th className="w-[1%] whitespace-nowrap">설정</th>
                  <th className="w-[15%]">
                    <Term k="inventory">대상</Term>
                  </th>
                  <th>
                    <Term k="tag">지금 버전</Term>
                  </th>
                  <th>상태</th>
                  <th>최근 실행</th>
                  <th className="w-[1%]" />
                </tr>
              </thead>
              <tbody>
                {rows.length === 0 && (
                  <tr>
                    <td colSpan={7} className="!text-center text-muted py-10">
                      {empty}
                    </td>
                  </tr>
                )}
                {rows.map((j) => (
                  <tr key={j.id} className="click" onClick={() => nav(`/jobs/${encodeURIComponent(j.id)}`)}>
                    <td>
                      <Link to={`/jobs/${encodeURIComponent(j.id)}`} className="font-medium text-fg hover:underline" onClick={(e) => e.stopPropagation()}>
                        {j.name}
                      </Link>
                      <Byline label="생성자" name={j.createdByName} />
                      <JobLinks job={j} className="mt-1" />
                    </td>
                    <td className="whitespace-nowrap">
                      <JobFlags job={j} />
                    </td>
                    <td>
                      <TargetCell job={j} max={2} />
                    </td>
                    <td>
                      <span className="font-mono text-[12.5px]">{j.image ? j.tagNow || "-" : <span className="text-faint font-sans">-</span>}</span>
                      {j.latestTag && j.latestTag !== j.tagNow && (
                        <span className="block mt-1" title="레지스트리에 더 새 버전이 있어요">
                          <Chip tone="accent" mono>
                            {j.latestTag}
                          </Chip>
                        </span>
                      )}
                    </td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
                        <DeployState status={j.last.status} />
                        {j.last.no != null && (
                          <Button size="sm" variant="ghost" icon="list" title={`#${j.last.no} 실행 로그 보기`} onClick={() => openLog(j.last.no!)}>
                            로그
                          </Button>
                        )}
                      </span>
                      <BuildLine job={j} />
                      {j.last.status === "approval" && j.last.no != null && can("approve") && (
                        <span className="block mt-1.5">
                          <ApprovalButtons no={j.last.no} />
                        </span>
                      )}
                    </td>
                    <td className="text-muted text-[12.5px] tabular-nums whitespace-nowrap">{when(j)}</td>
                    <td className="!text-right whitespace-nowrap">{actions(j)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TableWrap>
        </Card>
      )}
    </>
  );
}

/** /jobs/:id — one job: what it deploys and where, its safety settings, and its recent runs. */
export function JobDetail() {
  const { id = "" } = useParams();
  const data = useJobs();
  const nav = useNavigate();
  const { openModal, can, session, runAction, toast, refresh } = useApp();
  const { openLog } = useRun();
  const { menuItems, runButton, rollbackButton, edit } = useJobActions(() => nav("/jobs"));
  const job = data?.find((j) => j.id === id);
  const running = job?.last.status === "run";
  const rollbackRule = useRollbackRule();
  // Only this job's runs: 20 are shown, the 21st tells there are more.
  const { data: runs } = useApi<Run[]>(`/runs?job=${encodeURIComponent(id)}&limit=21`, running ? 3000 : 0);
  if (!data) return <Loading />;
  if (!job) {
    return (
      <>
        <BackLink />
        <Card>
          <Empty>이 배포 작업을 찾을 수 없어요. 지워졌거나 볼 권한이 없어요.</Empty>
        </Card>
      </>
    );
  }
  const j = job;
  const mine = runs ?? [];
  const more = menuItems(j, { withEdit: false, withRuns: false, withRollback: false });
  // 파일 고치기: the file editor, saving only the files (the rest of the job stays as it is).
  const editFiles = () =>
    openModal(
      (c) => (
        <FileWorkspaceModal
          jobId={j.id}
          initial={j.files}
          start={null}
          update={() => {}}
          onEnv={() => toast(".env는 파일로 두지 않아요. 환경 변수는 아래 환경 변수에서 고쳐 주세요.", "error")}
          onClose={c}
          onSave={async (files) => {
            try {
              await api.put(`/jobs/${j.id}/files`, { files: files.map((f) => ({ path: f.path, content: f.content ?? "" })), filesVer: j.filesVer ?? 0 });
              toast("파일을 저장했어요. 다음 배포부터 이 파일이 올라가요");
              refresh();
              return true;
            } catch (e) {
              toast(errMsg(e), "error");
              return false;
            }
          }}
        />
      ),
      "full",
    );
  return (
    <>
      <BackLink />
      <PageHeader
        title={
          <span className="inline-flex items-center gap-2 flex-wrap">
            {j.name}
            {j.protected && (
              <Chip tone="warn" icon="lock">
                승인 필요
              </Chip>
            )}
          </span>
        }
        desc={
          <span className="inline-flex items-center gap-2 flex-wrap">
            <DeployState status={j.last.status} />
            {j.last.status !== "warn" && (
              <span title={stamp(j.last.at)}>
                {since(j.last.at, j.last.time)}
                {j.tagNow ? ` · 지금 ${j.tagNow}` : ""}
              </span>
            )}
            {j.hook && j.hookHold?.paused && (
              <span className="inline-flex items-center gap-2">
                <Chip tone="warn" icon="alert">
                  자동 배포 멈춤 · {j.hookHold.paused.reason}
                </Chip>
                {j.canEdit && can("run_protected") && (
                  <Button size="sm" onClick={() => runAction(() => api.post(`/jobs/${j.id}/hook-hold/clear`), "자동 배포를 다시 켰어요")}>
                    다시 켜기
                  </Button>
                )}
              </span>
            )}
          </span>
        }
      >
        {(j.links ?? []).slice(0, 3).map((l) => (
          <a
            key={l.url}
            href={l.url}
            target="_blank"
            rel="noreferrer noopener"
            title={l.url}
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-lg border border-line text-[13px] font-medium text-fg hover:bg-hover max-w-[220px]"
          >
            <Icon name="external" className="size-3.5 flex-none text-muted" />
            <span className="truncate">{l.name}</span>
          </a>
        ))}
        {rollbackButton(j)}
        {runButton(j)}
        {j.canEdit && (
          <Button size="sm" icon="edit" onClick={() => edit(j)}>
            편집
          </Button>
        )}
        {more.length > 0 && <MoreMenu label={`${j.name} 메뉴`} items={more} />}
      </PageHeader>

      <div className="grid grid-cols-[minmax(0,1fr)] lg:grid-cols-2 gap-6">
        <Card>
          <CardHeader title="배포" />
          <div className="px-5 py-4">
            <KV
              labelWidth={96}
              items={[
                [j.kube || j.script ? "방법" : <Term k="playbook">방법</Term>, j.kube ? kubeMethod(j.kube) : <PlaybookLine job={j} />],
                [<Term k="image" />, <ImageCell job={j} />],
                [
                  <Term k="inventory">대상</Term>,
                  <>
                    {j.inventory} <span className="text-faint mx-1">·</span>
                    <Chip mono>{j.targetLabel}</Chip>
                    {!j.kube && j.targetHosts.length > 0 && (
                      <span className="ml-2 text-[12px] text-muted" title="배포 가능한 서버 / 대상 서버">
                        배포 가능 {countDeployable(j.targetHosts).ok}/{j.targetHosts.length}대
                      </span>
                    )}
                  </>,
                ],
                j.kube
                  ? [<Term k="workload" />, <span>{j.kube.kind} {j.kube.name} <span className="text-faint">· 컨테이너 {j.kube.container} · 제한 시간 {Math.round(j.kube.timeout / 6) / 10}분</span></span>, "!whitespace-normal"]
                  : [<Term k="agent">서버</Term>, <HostTable hosts={j.targetHosts} />, "!whitespace-normal"],
                ...(j.usesCompose ? ([[<Term k="upMode" />, upModeText(j.upMode ?? "replace", j.downServices), "!whitespace-normal"]] as [React.ReactNode, React.ReactNode, string][]) : []),
                ...(j.servicePath ? ([["배포 폴더", <span className="font-mono text-[12.5px]">{j.servicePath}</span>]] as [string, React.ReactNode][]) : []),
                ...(j.filesVer
                  ? ([
                      [
                        "파일",
                        <span className="inline-flex items-center gap-2 flex-wrap">
                          <span className="font-mono text-[12.5px]">v{j.filesVer}</span>
                          <span className="text-muted">{j.files.map((f) => f.path).join(", ")}</span>
                          {j.canEdit && j.playbook.kind === "script" && !j.repoSource && !j.composePath && (
                            <Button size="sm" variant="ghost" icon="edit" onClick={editFiles}>
                              고치기
                            </Button>
                          )}
                          <Button size="sm" variant="ghost" icon="history" onClick={() => openModal((c) => <FileHistoryModal jobId={j.id} jobName={j.name} onClose={c} />, "wide")}>
                            기록
                          </Button>
                        </span>,
                      ],
                    ] as [string, React.ReactNode][])
                  : []),
                ...(j.kube ? [] : ([[<Term k="env" />, j.env ? <EnvLink name={j.env} button /> : <span className="text-faint">없음</span>]] as [React.ReactNode, React.ReactNode][])),
              ]}
            />
          </div>
        </Card>
        <Card>
          <CardHeader title="설정" />
          <div className="px-5 py-4">
            <KV
              labelWidth={96}
              items={[
                [
                  "최근 실행",
                  <span className="inline-flex items-center gap-2">
                    <StatusPill status={j.last.status} />
                    <span className="text-muted text-[12px] tabular-nums">
                      <span title={stamp(j.last.at)}>{since(j.last.at, j.last.time)}</span> · {j.last.duration}
                    </span>
                  </span>,
                ],
                ["지금 버전", <span className="font-mono text-[12.5px]">{j.tagNow || "-"}</span>],
                ["생성자", j.createdByName ?? <span className="text-muted">기록 없음</span>],
                [
                  <Term k="hook" />,
                  !j.hook ? (
                    <span className="text-muted">수동 실행만</span>
                  ) : (
                    <span className={needsCheck(j) ? "text-warn" : undefined}>
                      {autoDeployText(j)} · {j.autoDelay ?? session?.autoDelayDefault ?? 20}초 기다린 뒤
                      {j.autoDelay == null && <span className="text-muted"> (기본값)</span>}
                      {j.hookHold?.blocked?.length ? (
                        <span className="block text-warn">되돌린 버전은 저절로 배포하지 않아요: {j.hookHold.blocked.map((x) => x.split("/").pop()).join(", ")}</span>
                      ) : null}
                    </span>
                  ),
                  "!whitespace-normal",
                ],
                [<Term k="build">빌드 레포</Term>, j.buildRepos?.length ? <BuildRepoLines job={j} /> : <span className="text-muted">아직 없음 · 이미지를 푸시하면 저절로 연결돼요</span>, "!whitespace-normal"],
                ["링크", j.links?.length ? <JobLinks job={j} /> : <span className="text-muted">없음</span>, "!whitespace-normal"],
                [
                  <Term k="domain" />,
                  j.sites?.length ? (
                    <span className="font-mono text-[12.5px]">{j.sites.map((x) => `${x.domain} → ${x.target}`).join(", ")}</span>
                  ) : (
                    <span className="text-muted">없음</span>
                  ),
                  "!whitespace-normal",
                ],
                ...(j.usesCompose ? ([[<Term k="watch">지켜보기</Term>, j.watch === 0 ? <span className="text-muted">꺼짐</span> : `올린 뒤 ${j.watch ?? DEFAULT_WATCH}초 동안 서비스가 꺼지지 않는지`, "!whitespace-normal"]] as [React.ReactNode, React.ReactNode, string][]) : []),
                ...(j.kube ? [] : ([[<Term k="verify" />, j.verify ? <span className="break-all">{verifyText(j.verify)}</span> : <span className="text-muted">꺼짐</span>, "!whitespace-normal"]] as [React.ReactNode, React.ReactNode, string][])),
                [<Term k="protected">안전장치</Term>, [j.protected && "운영 보호", j.rollback && `실패 시 되돌리기${rollbackRule.suffix}`].filter(Boolean).join(" · ") || "없음"],
                [
                  "권한",
                  j.editors.groups.length || j.editors.members.length
                    ? `그룹 ${j.editors.groups.length}개 · 멤버 ${j.editors.members.length}명이 고칠 수 있어요`
                    : <span className="text-muted">Owner, Admin, 만든 사람만 고칠 수 있어요</span>,
                ],
              ]}
            />
          </div>
        </Card>
      </div>

      {j.kube?.mode === "manifest" && <ManifestCard job={j} />}
      {j.kube && <PodCard job={j} />}
      {j.usesCompose && <ServicesCard job={j} />}
      <ImageBuilds job={j} />
      {(j.buildRepos?.length ?? 0) > 0 && <ClaudeSetupCard />}

      <Card>
        <CardHeader title="실행 기록" sub={mine.length ? `최근 ${Math.min(mine.length, 20)}건` : undefined}>
          {mine.length > 20 && (
            <Button size="sm" variant="ghost" onClick={() => nav(`/runs?job=${encodeURIComponent(j.id)}`)}>
              전체 보기
            </Button>
          )}
        </CardHeader>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>실행</th>
                <th>상태</th>
                <th><Term k="trigger" /></th>
                <th><Term k="tag">버전</Term></th>
                <th>소요</th>
                <th>시간</th>
                <th className="text-right">
                  <span className="sr-only">동작</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {mine.slice(0, 20).map((r) => (
                <tr key={r.no} className="click" onClick={() => openLog(r.no)}>
                  <td className="font-mono">#{r.no}</td>
                  <td>
                    <StatusPill status={r.status} />
                  </td>
                  <td className="text-muted">
                    <RunTrigger run={r} />
                    <Byline label="실행" name={r.by} />
                  </td>
                  <td className="font-mono">{r.tag}</td>
                  <td className="tabular-nums text-muted">{r.duration}</td>
                  <td className="text-muted" title={stamp(r.at)}>
                    {since(r.at, r.time)}
                  </td>
                  <td className="text-right" onClick={(e) => e.stopPropagation()}>
                    {r.status === "approval" && can("approve") && <ApprovalButtons no={r.no} />}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!runs ? <Loading /> : !mine.length && (
            <NextStep title="아직 배포한 적이 없어요" action={runButton(j)}>
              {can("run") ? "배포하기를 누르면 무엇이 바뀌는지 먼저 보여 줘요. 확인하고 시작하면 돼요." : "배포할 수 있는 사람이 배포하면 여기에 기록이 남아요."}
            </NextStep>
          )}
        </TableWrap>
      </Card>
    </>
  );
}

/** A build date for the table: "11월 13일 14:05". */
const buildDate = (at: number) => {
  const d = new Date(at * 1000);
  return `${d.getMonth() + 1}월 ${d.getDate()}일 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
};

/** 이미지 빌드 on the job page: a tab per image the job follows, then its builds as 빌드 번호 | 태그 | 상태 | 날짜 (running first). */
function ImageBuilds({ job }: { job: Job }) {
  const { can, runAction } = useApp();
  const [poll, setPoll] = useState(0);
  const { data } = useApi<JobImage[]>(`/jobs/${encodeURIComponent(job.id)}/images`, poll);
  const [pick, setPick] = useState<string | null>(null);
  useEffect(() => {
    setPoll(data?.some((im) => im.builds.some((b) => b.active)) ? 3000 : 0);
  }, [data]);
  if (!data?.length) return null;
  const cur = data.find((im) => im.ref === pick) ?? data[0];
  const builds = [...cur.builds].sort((a, b) => Number(b.active) - Number(a.active) || b.startedAt - a.startedAt);
  // 시험 빌드: a made-up build in the host's own format. It shows here and never deploys.
  const test = (r: BuildRepo, fail: boolean) => {
    const host = r.url ? new URL(r.url).hostname : "";
    const provider = host === "github.com" ? "github" : host.includes("gitlab") ? "gitlab" : "gitea";
    runAction(() => api.post("/integrations/git/test", { jobId: job.id, repo: r.repo, url: r.url, fail, provider }), fail ? "실패하는 시험 빌드를 보냈어요" : "시험 빌드를 보냈어요. 배포는 하지 않아요").then(() => setPoll(3000));
  };
  const repos = (job.buildRepos ?? []).filter((r, i, all) => all.findIndex((o) => o.repo === r.repo && o.url === r.url) === i);
  const repoLabel = (r: BuildRepo) => (r.url ? r.url.replace(/^https?:\/\//, "") : r.repo);
  const tests: MenuItem[] = !can("resources")
    ? []
    : repos.flatMap((r) => [
        { label: `시험 빌드 · ${repoLabel(r)}`, icon: "play" as const, onClick: () => test(r, false) },
        { label: `실패 시험 · ${repoLabel(r)}`, icon: "alert" as const, onClick: () => test(r, true) },
      ]);
  const name = (im: JobImage) => (im.repo ? `빌드 레포 · ${im.name ?? im.ref}${im.branch ? ` (${im.branch})` : ""}` : im.var ? im.var.toLowerCase() : im.ref.slice(im.ref.lastIndexOf("/") + 1));
  return (
    <Card>
      <CardHeader title="이미지 빌드">{tests.length > 0 && <MoreMenu label="시험 빌드 메뉴" items={tests} />}</CardHeader>
      <div role="tablist" aria-label="이미지" className="flex flex-wrap gap-1.5 px-5 pt-3 pb-3 border-b border-line">
        {data.map((im) => (
          <button
            key={im.ref}
            type="button"
            role="tab"
            aria-selected={im.ref === cur.ref}
            title={im.ref}
            onClick={() => setPick(im.ref)}
            className={cx(
              "inline-flex items-center gap-1.5 h-7 px-3 rounded-md border text-[12.5px] transition-colors",
              im.ref === cur.ref ? "border-accent/40 bg-accent-soft text-accent font-medium" : "border-line text-muted hover:bg-hover hover:text-fg",
            )}
          >
            {im.builds.some((b) => b.active) && <span className="size-1.5 rounded-full bg-accent animate-pulse-dot" />}
            {name(im)}
          </button>
        ))}
      </div>
      <div className="max-h-[360px] overflow-y-auto scroll-soft">
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>빌드 번호</th>
                <th>태그</th>
                <th>상태</th>
                <th>날짜</th>
              </tr>
            </thead>
            <tbody>
              {builds.map((b) => {
                const { tone, label } = buildState(b);
                return (
                  <tr key={b.id}>
                    <td className="font-mono">
                      {b.url ? (
                        <a href={b.url} target="_blank" rel="noreferrer noopener" className="text-accent hover:underline">
                          {buildNo(b)}
                        </a>
                      ) : (
                        buildNo(b)
                      )}
                    </td>
                    <td className="font-mono">{b.tag ?? <span className="text-faint">-</span>}</td>
                    <td>
                      <Dot tone={tone === "neutral" ? undefined : tone} pulse={b.active}>
                        {label}
                        {b.active && <span className="text-muted font-normal"> · {elapsed(b.startedAt)}</span>}
                      </Dot>
                    </td>
                    <td className="text-muted tabular-nums whitespace-nowrap" title={since(b.startedAt)}>
                      {buildDate(b.startedAt)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {!builds.length && <Empty>{cur.linked ? "아직 받은 빌드가 없어요." : "다음에 이미지를 푸시할 때 저절로 연결돼요. 푸시했는데도 비어 있으면 작업 편집 → 설정에서 레포를 한 번 골라 주세요."}</Empty>}
        </TableWrap>
      </div>
    </Card>
  );
}

/** For the people who push this job's repos from a local Claude app: one paste and Claude follows each push to the deploy. */
function ClaudeSetupCard() {
  const { toast } = useApp();
  const [open, setOpen] = useState(false);
  const prompt = claudeSetupPrompt(`${window.location.origin}/api/hooks/status`);
  return (
    <Card>
      <CardHeader title="Claude에게 배포 결과 알려 주기" sub="Claude가 배포 결과를 알 수 있도록 CLAUDE.md에 아래 내용을 추가하세요">
        <Button size="sm" variant="ghost" onClick={() => setOpen(!open)}>
          {open ? "접기" : "내용 보기"}
        </Button>
        <Button size="sm" icon="copy" onClick={() => copyText(prompt, toast)}>
          복사
        </Button>
      </CardHeader>
      <div className="px-5 py-4 flex flex-col gap-3">
        <p className="m-0 text-[12.5px] text-muted">
          복사해서 이 작업의 레포를 연 Claude에 한 번 붙여 넣으면, Claude가 <span className="font-mono">CLAUDE.md</span>와 확인용 스크립트(
          <span className="font-mono">scripts/wharfline-status.sh</span>)를 만들어요. 그 뒤로는 push할 때마다 빌드중 → 배포 진행중 → 배포 완료와 링크를 차례로 알려 줘요.
        </p>
        {open && (
          <pre className="m-0 max-h-[360px] overflow-auto scroll-soft rounded-md border border-line bg-surface-2 px-3 py-2.5 text-[11.5px] leading-[1.55] font-mono whitespace-pre-wrap break-all">
            {prompt}
          </pre>
        )}
      </div>
    </Card>
  );
}

function BackLink() {
  return (
    <Link to="/jobs" className="inline-flex items-center gap-1 text-[13px] text-muted hover:text-fg w-fit -mb-3">
      <Icon name="chev" className="size-3.5 rotate-90" />
      배포 작업
    </Link>
  );
}

/** 실행 기록 shows the newest runs; older ones stay in the database (a full list grew to megabytes). */
const RUNS_SHOWN = 300;

export function Runs() {
  const nav = useNavigate();
  const { openLog } = useRun();
  const { can } = useApp();
  const [params, setParams] = useSearchParams();
  const jobId = params.get("job");
  const { data: all } = useApi<Run[]>(`/runs?limit=${RUNS_SHOWN}${jobId ? `&job=${encodeURIComponent(jobId)}` : ""}`);
  // /runs?run=123 (the link in a deploy notification) opens that run's log.
  const openNo = Number(params.get("run")) || 0;
  useEffect(() => {
    if (!openNo) return;
    openLog(openNo);
    const next = new URLSearchParams(params);
    next.delete("run");
    setParams(next, { replace: true });
  }, [openNo]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!all) return <Loading />;
  const data = jobId ? all.filter((r) => r.jobId === jobId) : all;
  const jobName = jobId ? data[0]?.job ?? null : null;
  const waiting = data.filter((r) => r.status === "approval").length;
  return (
    <>
      <PageHeader
        title="실행 기록"
        desc={
          waiting
            ? `승인 대기 ${waiting}건이 있어요.`
            : `최근 ${RUNS_SHOWN}건을 보여 줘요. 로그는 90일 보관하고, 비밀 값은 가려서 저장해요.`
        }
      />
      {jobId && (
        <div className="flex items-center gap-2 text-[13px]">
          <Chip tone="accent">작업: {jobName ?? "기록 없음"}</Chip>
          <Button size="sm" variant="ghost" icon="x" onClick={() => setParams({})}>
            전체 보기
          </Button>
        </div>
      )}
      <Card>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>실행</th>
                <th>작업</th>
                <th>대상</th>
                <th>상태</th>
                <th><Term k="trigger" /></th>
                <th><Term k="tag">버전</Term></th>
                <th>소요</th>
                <th>시간</th>
                <th className="text-right">
                  <span className="sr-only">동작</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {data.map((r) => (
                <tr key={r.no} className="click" onClick={() => openLog(r.no)}>
                  <td className="font-mono">#{r.no}</td>
                  <td>
                    <Link to={`/jobs/${encodeURIComponent(r.jobId)}`} className="hover:underline" onClick={(e) => e.stopPropagation()}>
                      {r.job}
                    </Link>
                    <Byline label="실행" name={r.by}>
                      {r.decidedByName && <> · {r.status === "rejected" ? "거절" : "승인"} <span className="text-muted">{r.decidedByName}</span></>}
                    </Byline>
                  </td>
                  <td>
                    <Chip>{r.target || "전체"}</Chip>
                  </td>
                  <td>
                    <StatusPill status={r.status} />
                  </td>
                  <td className="text-muted">
                    <RunTrigger run={r} />
                  </td>
                  <td className="font-mono">{r.tag}</td>
                  <td className="tabular-nums text-muted">{r.duration}</td>
                  <td className="text-muted" title={stamp(r.at)}>
                    {since(r.at, r.time)}
                  </td>
                  <td className="text-right" onClick={(e) => e.stopPropagation()}>
                    {r.status === "approval" && can("approve") && <ApprovalButtons no={r.no} />}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!data.length && (
            <NextStep
              title={jobId ? "이 작업은 아직 배포한 적이 없어요" : "아직 배포한 기록이 없어요"}
              action={
                <Button icon="rocket" onClick={() => nav(jobId ? `/jobs/${encodeURIComponent(jobId)}` : "/jobs")}>
                  {jobId ? "작업 열기" : "배포 작업 보기"}
                </Button>
              }
            >
              배포 작업에서 배포하기를 누르면, 단계마다 어떻게 됐는지 여기에 남아요.
            </NextStep>
          )}
        </TableWrap>
      </Card>
    </>
  );
}
