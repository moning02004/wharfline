import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { hostState } from "../components/Targets";
import { ApiError, api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { useRollbackRule } from "../lib/ops";
import type { Build, Job, KubeTarget, RepoCheck, RunDetail, RunEvent, RunServices, Status, UpMode } from "../lib/types";
import { PreflightPanel, usePreflight } from "../components/Preflight";
import { stepLabel, toTag } from "../lib/steps";
import { BuildBadge, PROVIDER_NAME, buildNo, buildState, elapsed } from "../components/BuildBadge";
import { PickDeploy, ServicesPanel, UP_KEEPS, UP_MODES, UpModeField, upModeText, useDownChoices } from "../components/ComposeServices";
import { FailureCard } from "../components/FailureCard";
import { Icon } from "../components/Icon";
import { Term } from "../components/Term";
import { EnvLink } from "./EnvModals";
import { FileHistoryModal } from "./FileHistoryModal";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { Check, Button, Chip, Input, KV, Seg, Select, StatusPill, cx } from "../components/ui";

/** Same rule as the server's TAG_RE. */
const TAG_RE = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const CUSTOM_TAG = "\u0000custom";

/** Where a job's playbook comes from: the repo and the path inside it, or the built-in one. */
/** How a job that deploys to a cluster does it. */
export const kubeMethod = (k: KubeTarget) => `쿠버네티스 · ${k.mode === "manifest" ? "매니페스트 적용" : "이미지 버전 바꾸기"}`;

export function PlaybookLine({ job }: { job: Job }) {
  const pb = job.playbook;
  if (pb.kind === "script")
    return (
      <>
        <Chip>SSH 스크립트</Chip> <span className="text-muted text-[12.5px]">{job.script?.map((st) => st.name).join(" → ")}</span>
      </>
    );
  if (pb.kind === "builtin")
    return (
      <>
        <Chip>기본 플레이북</Chip> <span className="font-mono text-muted text-[12.5px]">{pb.path}</span>
      </>
    );
  if (pb.kind === "upload")
    return (
      <>
        <Chip>올린 플레이북</Chip> <span className="font-mono text-muted text-[12.5px]">{pb.path}</span>
      </>
    );
  return (
    <>
      {pb.repo} <span className="text-faint">·</span> <span className="font-mono text-muted text-[12.5px]">{pb.path}</span>
    </>
  );
}

/** Short "name:tag" for lists, or null when the job runs without an image. */
export function shortImage(job: Job, tag = job.tagNow): string | null {
  return job.image ? `${job.image.split("/").pop()}:${tag}` : null;
}

/** `promote`: a version checked in one environment goes on to the next (pages/Services). */
export interface RunOptions {
  tag?: string;
  rollback?: boolean;
  extraTags?: Record<string, string>;
  promote?: { label: string; from: string; to: string };
  /** Open with these services picked to go down first. */
  down?: string[];
  /** Open with only these services to deploy. */
  only?: string[];
}

export function useRun() {
  const app = useApp();

  const openLog = useCallback(
    (no: number) => app.openModal((close) => <RunLog no={no} onClose={close} />, "wide", app.refresh),
    [app],
  );

  const confirm = useCallback(
    (job: Job, opt: RunOptions = {}) =>
      app.openModal(
        (close) => (
          <ConfirmRun
            job={job}
            opt={opt}
            onClose={close}
            onStarted={(no) => {
              close();
              openLog(no);
            }}
            onRequested={() => {
              close();
              app.toast("승인을 요청했어요");
              app.refresh();
            }}
          />
        ),
        "sm",
      ),
    [app, openLog],
  );

  const runById = useCallback(
    async (id: string) => {
      try {
        const jobs = await api.get<Job[]>("/jobs");
        const j = jobs.find((x) => x.id === id);
        if (j) confirm(j);
      } catch (e) {
        app.toast(errMsg(e));
      }
    },
    [app, confirm],
  );

  /** Owner/Admin: approve (starts the run and shows its log) or reject a run waiting for approval. */
  const decide = useCallback(
    async (no: number, how: "approve" | "reject") => {
      try {
        await api.post(`/runs/${no}/${how}`);
        app.refresh();
        if (how === "approve") openLog(no);
        else app.toast("실행을 거절했어요");
      } catch (e) {
        app.toast(errMsg(e));
        app.refresh();
      }
    },
    [app, openLog],
  );

  /** 이전 버전으로 without the dialog: the job's own servers, the previous tag, other images as they run now. */
  const rollbackNow = useCallback(
    async (job: Job) => {
      if (!job.prevTag) return;
      const extraTags = Object.fromEntries(
        (job.extraImages ?? []).filter((x) => x.var).map((x) => [x.var, x.tagNow && x.tagNow !== "-" ? x.tagNow : x.defaultTag]),
      );
      try {
        const r = await api.post<{ no: number; status: string }>(`/jobs/${job.id}/runs`, { tag: job.prevTag, groups: job.targets, extraTags, rollback: true });
        app.refresh();
        if (r.status === "approval") app.toast(`${toTag(job.prevTag!)} 되돌리기 승인을 요청했어요`);
        else openLog(r.no);
      } catch (e) {
        app.toast(errMsg(e), "error");
      }
    },
    [app, openLog],
  );

  return { confirm, openLog, runById, decide, rollbackNow };
}

/** 승인 / 거절 buttons for a run waiting for approval. */
export function ApprovalButtons({ no, after }: { no: number; after?: () => void }) {
  const { decide } = useRun();
  const [busy, setBusy] = useState(false);
  const act = async (how: "approve" | "reject") => {
    setBusy(true);
    after?.();
    await decide(no, how);
    setBusy(false);
  };
  return (
    <span className="inline-flex gap-1">
      <Button size="sm" variant="dangerGhost" disabled={busy} onClick={() => act("reject")}>
        거절
      </Button>
      <Button size="sm" variant="primary" icon="check" disabled={busy} onClick={() => act("approve")}>
        승인
      </Button>
    </span>
  );
}

/* ---------- "배포하시겠습니까?" ---------- */

function ConfirmRun({
  job,
  opt,
  onClose,
  onStarted,
  onRequested,
}: {
  job: Job;
  opt: RunOptions;
  onClose: () => void;
  onStarted: (no: number) => void;
  onRequested: () => void;
}) {
  const { toast, can } = useApp();
  // An Operator or Deployer can't start a protected job: the run waits for an Owner/Admin to approve it.
  const needsApproval = job.protected && !can("run_protected");
  const hasImage = job.image !== null;
  const [tag, setTag] = useState(opt.tag ?? job.defaultTag ?? "latest");
  // "직접 입력…": type a tag the image list doesn't know yet (the server records it on the image).
  const [custom, setCustom] = useState(() => tag !== "latest" && !job.imageTags.some((t) => t.name === tag));
  const sel = job.targets;
  // Extra watched images: each keeps the version running now unless picked here.
  const extras = job.extraImages ?? [];
  const [extraTags, setExtraTags] = useState<Record<string, string>>(() =>
    ({ ...Object.fromEntries(extras.filter((x) => x.var).map((x) => [x.var, x.tagNow && x.tagNow !== "-" ? x.tagNow : x.defaultTag])), ...opt.extraTags }),
  );
  const [openedWith] = useState(extraTags);
  // Extra images whose tag is typed ("직접 입력…") instead of picked.
  const [customExtra, setCustomExtra] = useState<Record<string, boolean>>({});
  const extraOk = Object.values(extraTags).every((t) => t === "latest" || TAG_RE.test(t));
  const [busy, setBusy] = useState(false);
  const [upMode, setUpMode] = useState<UpMode>(opt.down ? "some" : (job.upMode ?? "replace")); // for this run only
  const allChoices = useDownChoices(job.canDown ? job.id : null, null, !!job.canDown);
  // 배포할 서비스 (null: all): the others stay as they are, and 배포 방식 only takes down ones that are deployed.
  const [only, setOnly] = useState<string[] | null>(opt.only ?? null);
  const choices = only ? { list: allChoices.list?.filter((x) => only.includes(x.name)) ?? null, bad: allChoices.bad.filter((n) => only.includes(n)) } : allChoices;
  const [picks, setPicks] = useState<string[] | null>(null); // null: nobody touched the list yet
  const picked = (picks ?? opt.down ?? [...new Set([...(job.downServices ?? []), ...allChoices.bad])]).filter((n) => !only || only.includes(n));
  const onlyOk = !only || only.length > 0;
  const upOk = onlyOk && (!job.canDown || upMode !== "some" || (picked.length > 0 && !!choices.list && (!choices.list.length || picked.every((n) => choices.list!.some((x) => x.name === n)))));
  // A version row whose services are all left out keeps the version running now.
  const offRow = (ref: string, v: string) => {
    const svc = job.imageServices?.[`${ref}|${v}`] ?? [];
    return !!only && svc.length > 0 && !svc.some((n) => only.includes(n));
  };

  // Latest CI build of every tracked image ("" = the main image), polled while any runs,
  // so a deploy can wait for the fresh tags.
  const [poll, setPoll] = useState(2500);
  const jobBuilds = useApi<Record<string, Build | null>>(hasImage || extras.length ? `/jobs/${job.id}/builds` : null, poll).data;
  const latest = jobBuilds?.[""] ?? undefined;
  const showBuild = !!latest && (latest.active || Date.now() / 1000 - latest.updatedAt < 3600);
  const activeVars = Object.entries(jobBuilds ?? {})
    .filter(([, b]) => b?.active)
    .map(([v]) => v);
  // Images whose builds a deploy is waiting for; null when not waiting.
  const [waiting, setWaiting] = useState<string[] | null>(null);
  const waitForBuild = waiting !== null;
  const setWaitForBuild = (on: boolean) => setWaiting(on ? (activeVars.length ? activeVars : [""]) : null);
  useEffect(() => {
    if (jobBuilds) setPoll(activeVars.length ? 2500 : 0);
  }, [jobBuilds, activeVars.length]);

  const freshTag =
    latest?.status === "success" && latest.tag && !isTestTag(latest.tag) && !job.imageTags.some((t) => t.name === latest.tag) ? latest.tag : null;
  const tagOptions = freshTag ? [{ name: freshTag, digest: "", pushed: "방금" }, ...job.imageTags] : job.imageTags;
  const latestTag = freshTag ?? job.latestTag;
  const resolved = tag === "latest" ? latestTag ?? "latest" : tag;
  const hosts = Object.values(job.groups)
    .flat()
    .filter((h) => !sel.length || sel.includes(h.group));
  const ready = hosts.filter((h) => !h.skip);
  const tagOk = !hasImage || !tag || tag === "latest" || TAG_RE.test(tag); // empty only disables the button

  // Jobs whose files come from a repo: what this deploy would take from it, read again when the versions change.
  const fromRepo = !!job.repoSource || (!!job.compose && !!job.composePath);
  const [repo, setRepo] = useState<{ check?: RepoCheck; error?: string; key: string } | null>(null);
  const [seenRepo, setSeenRepo] = useState(""); // the digest someone said they looked at
  const repoKey = JSON.stringify([tag, extraTags]);
  const loadRepo = useCallback(() => {
    if (!fromRepo) return;
    const key = repoKey;
    setRepo((r) => (r?.key === key ? r : { key }));
    api.post<RepoCheck>(`/jobs/${job.id}/repo-check`, { tag: tag || "latest", extraTags }).then(
      (check) => setRepo((r) => (r?.key === key ? { key, check } : r)),
      (e) => setRepo((r) => (r?.key === key ? { key, error: errMsg(e) } : r)),
    );
  }, [fromRepo, job.id, repoKey]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const t = setTimeout(loadRepo, 400);
    return () => clearTimeout(t);
  }, [loadRepo]);
  const repoCheck = repo?.key === repoKey ? repo.check : undefined;
  const mustLook = !!repoCheck?.detect && repoCheck.changes.length > 0;
  const repoOk = !fromRepo || (!!repoCheck && (!mustLook || seenRepo === repoCheck.digest));

  // What it changes and whether it can work. The server looks again when the deploy starts, so this only decides the button.
  // What goes out: a row 배포할 서비스 leaves out keeps the version running now.
  const keepNow = (useTag: string, useExtra: Record<string, string>) => ({
    tag: hasImage && offRow(job.image!, "") && job.tagNow && job.tagNow !== "-" ? job.tagNow : useTag,
    extra: Object.fromEntries(
      Object.entries(useExtra).map(([k, t]) => {
        const x = extras.find((e) => e.var === k);
        return [k, x && offRow(x.ref, k) && x.tagNow && x.tagNow !== "-" ? x.tagNow : t];
      }),
    ),
  });
  const sent = keepNow(tag || "latest", extraTags);
  const look = usePreflight(job.id, { tag: sent.tag, groups: sel, extraTags: sent.extra }, tagOk && extraOk && (!hasImage || !!tag));
  const blocked = !!look.data?.blocked;

  const go = async (useTag = tag, useExtra = extraTags) => {
    // Another version picked in the dialog is an ordinary deploy; without a main image (opt.tag) the other images tell.
    const sameVersion = opt.tag !== undefined ? useTag === opt.tag : Object.entries(useExtra).every(([k, v]) => openedWith[k] === v);
    setBusy(true);
    try {
      const { tag: sendTag, extra: sendExtra } = keepNow(useTag, useExtra);
      const r = await api.post<{ no: number; status: string; after?: number }>(`/jobs/${job.id}/runs`, {
        tag: sendTag, groups: sel, extraTags: sendExtra, rollback: !!opt.rollback && sameVersion, repoDigest: repoCheck?.digest ?? "",
        ...(job.canDown ? { upMode, ...(upMode === "some" ? { downServices: picked } : {}) } : {}),
        ...(only ? { services: only } : {}),
      });
      if (r.status === "approval") onRequested();
      else {
        if (r.status === "queued") toast(r.after ? `#${r.after} 배포가 끝나면 이어서 시작해요` : "동시에 돌 수 있는 배포가 다 차서 대기해요. 자리가 나면 시작해요");
        onStarted(r.no);
      }
    } catch (e) {
      toast(errMsg(e));
      setBusy(false);
      if (e instanceof ApiError && e.status === 409) {
        setSeenRepo("");
        setRepo(null);
        loadRepo(); // the repo changed again: show what it holds now
      }
    }
  };

  // "Deploy when the builds finish": once every awaited build is done, deploy with the tags they pushed; stop on a failure.
  useEffect(() => {
    if (!waiting || !jobBuilds) return;
    const awaited = waiting.map((v) => [v, jobBuilds[v] ?? null] as const);
    if (awaited.some(([, b]) => b?.active)) return;
    setWaiting(null);
    const bad = awaited.filter(([, b]) => !b || b.status !== "success" || !b.tag || isTestTag(b.tag));
    if (bad.length) {
      const names = bad.map(([v, b]) => `${v || "이미지"}${b ? ` #${b.runNumber ?? b.runId}` : ""}`).join(", ");
      const test = bad.some(([, b]) => isTestTag(b?.tag));
      toast(test ? `시험 빌드(${names})라서 배포하지 않았어요` : `빌드(${names})가 실패했거나 새 태그가 없어서 배포하지 않았어요`, "error");
      return;
    }
    let mainTag = tag;
    const nextExtra = { ...extraTags };
    for (const [v, b] of awaited) {
      if (!b?.tag) continue;
      if (v === "") mainTag = b.tag;
      else nextExtra[v] = b.tag;
    }
    setTag(mainTag);
    setExtraTags(nextExtra);
    go(mainTag, nextExtra);
  }, [waiting, jobBuilds]); // react to build state changes

  // 버전 rows: the version running now beside the name, the picker for what this deploy puts up.
  const extraNow = (x: (typeof extras)[number]) => (x.tagNow && x.tagNow !== "-" ? x.tagNow : null);
  const mainNow = job.tagNow && job.tagNow !== "-" ? job.tagNow : null;
  const changes =
    (hasImage && resolved !== mainNow && !offRow(job.image!, "") ? 1 : 0) + extras.filter((x) => x.var && extraTags[x.var] !== extraNow(x) && !offRow(x.ref, x.var)).length;
  // Only images whose version can be picked count; fixed tags in the files are left out of the dialog.
  const imageCount = (hasImage ? 1 : 0) + extras.filter((x) => x.var).length;
  const behind = (hasImage && !!latestTag && resolved !== latestTag) || extras.some((x) => x.var && x.latestTag && extraTags[x.var] !== x.latestTag);
  const allLatest = () => {
    if (hasImage && latestTag) {
      setCustom(false);
      setTag(latestTag);
    }
    setCustomExtra({});
    setExtraTags(Object.fromEntries(extras.filter((x) => x.var).map((x) => [x.var, x.latestTag ?? extraTags[x.var]])));
  };
  const badge = (next: string, now: string | null, newest?: string | null) =>
    !now ? (
      <Chip tone="accent">처음</Chip>
    ) : next === now ? (
      <Chip>재배포</Chip>
    ) : opt.rollback ? (
      <Chip tone="warn">되돌리기</Chip>
    ) : next === newest ? (
      <Chip tone="ok">최신</Chip>
    ) : null;

  const rollbackRule = useRollbackRule();
  const safety = [job.rollback && `실패 시 되돌리기${rollbackRule.suffix}`].filter(Boolean) as string[];
  const cta = waitForBuild
    ? "빌드 끝나길 기다리는 중…"
    : needsApproval
      ? "승인 요청"
      : !job.kube && !ready.length
        ? "배포할 서버가 없어요"
        : blocked
          ? "지금은 배포할 수 없어요"
        : job.kube // one workload, always with an image
          ? `${resolved} 배포`
        : changes === 1 && hasImage && resolved !== mainNow
          ? `${resolved} 배포 · ${ready.length}대`
          : changes > 1
            ? `이미지 ${changes}개 배포 · ${ready.length}대`
            : `서버 ${ready.length}대에 배포`;

  return (
    <>
      <ModalHead
        title={opt.rollback ? `${job.name} 되돌리기` : opt.promote ? `${opt.promote.to}에 ${opt.promote.label} 올리기` : `${job.name} 배포`}
        sub={
          <span className="flex items-center gap-2 flex-wrap">
            {job.protected ? (
              <Chip icon="lock">
                운영 보호
              </Chip>
            ) : (
              <Chip>{job.inventory}</Chip>
            )}
            <span>
              {needsApproval
                ? "Owner나 Admin이 승인하면 실행돼요"
                : job.protected
                  ? "실제 사용자 트래픽에 반영돼요"
                  : imageCount > 1
                    ? `이미지 ${imageCount}개 중 ${changes}개가 바뀌어요`
                    : imageCount === 0
                      ? job.playbook.kind === "script"
                        ? "이미지 없이 스크립트만 실행해요"
                        : "이미지 없이 플레이북만 실행해요"
                      : null}
            </span>
          </span>
        }
        onClose={onClose}
      />
      <ModalBody className="pt-1">
        {hasImage && showBuild && latest && (
          <BuildPanel
            build={latest}
            selected={resolved === latest.tag}
            waiting={waitForBuild}
            onUseTag={() => {
              if (!latest.tag) return;
              setCustom(false);
              setTag(latest.tag);
            }}
            onWait={setWaitForBuild}
          />
        )}
        {job.canDown && (allChoices.list?.length ?? 0) > 1 && (
          <section className="flex flex-col gap-2">
            <h4 className="m-0 text-[12px] font-semibold text-muted">
              배포할 서비스
              {only && <span className="font-medium"> · {only.length}개만</span>}
            </h4>
            <PickDeploy choices={allChoices} picked={only} onPick={setOnly} label="배포할 서비스" />
          </section>
        )}
        {imageCount > 0 && (
          <section className="flex flex-col gap-2">
            <div className="flex items-center justify-between gap-2">
              <h4 className="m-0 text-[12px] font-semibold text-muted">버전</h4>
              <span className="flex items-center gap-1">
                {activeVars.some((v) => v !== "") && !(hasImage && showBuild && latest?.active) && (
                  <Button size="sm" variant={waitForBuild ? "primary" : "ghost"} onClick={() => setWaitForBuild(!waitForBuild)}>
                    {waitForBuild ? "기다리는 중 · 취소" : "빌드 끝나면 배포"}
                  </Button>
                )}
                {imageCount > 1 && behind && (
                  <Button size="sm" variant="ghost" onClick={allLatest}>
                    모두 최신으로
                  </Button>
                )}
              </span>
            </div>
            <div className="rounded-xl border border-line overflow-hidden divide-y divide-line">
              {hasImage && (
                <VersionRow
                  {...rowName(job, job.image!, "", imageName(job.image!))}
                  off={offRow(job.image!, "")}
                  now={mainNow}
                  badge={badge(resolved, mainNow, latestTag)}
                  error={!tagOk ? "태그는 영문, 숫자, 점(.), 밑줄(_), 하이픈(-)만 쓸 수 있어요." : undefined}
                >
                  {custom ? (
                    <span className="flex items-center gap-2">
                      <Input
                        id="cTag"
                        mono
                        aria-label="태그"
                        value={tag}
                        onChange={(e) => setTag(e.target.value.trim())}
                        placeholder="예: v1.8.3"
                        autoComplete="off"
                        spellCheck={false}
                        autoFocus
                      />
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setCustom(false);
                          setTag("latest");
                        }}
                      >
                        목록에서 고르기
                      </Button>
                    </span>
                  ) : (
                    <Select
                      id="cTag"
                      mono
                      aria-label="태그"
                      value={tag}
                      onChange={(e) => {
                        if (e.target.value === CUSTOM_TAG) {
                          setCustom(true);
                          setTag("");
                        } else setTag(e.target.value);
                      }}
                    >
                      <option value="latest">latest{latestTag ? ` (${latestTag})` : ""}</option>
                      {tagOptions.map((t) => (
                        <option key={t.name} value={t.name}>
                          {t.name}
                          {t.name === mainNow ? " · 지금" : ""}
                        </option>
                      ))}
                      <option value={CUSTOM_TAG}>직접 입력…</option>
                    </Select>
                  )}
                </VersionRow>
              )}
              {extras.map((x) => {
                const k = `${x.ref}|${x.var}`;
                const fallback = x.var && extras.filter((o) => o.var === x.var).length === 1 ? x.var.replace(/_TAG$/, "").toLowerCase() : imageName(x.ref);
                const build = jobBuilds?.[x.var || x.ref];
                if (!x.var) return null; // a fixed tag in the file: nothing to pick
                const now = extraNow(x);
                return (
                  <VersionRow
                    key={k}
                    {...rowName(job, x.ref, x.var, fallback, x.tagVar, x.fileVar)}
                    off={offRow(x.ref, x.var)}
                    build={build?.active ? build : undefined}
                    now={now}
                    badge={badge(extraTags[x.var], now, x.latestTag)}
                  >
                    {customExtra[x.var] ? (
                      <span className="flex items-center gap-2">
                        <Input
                          mono
                          aria-label={`${x.var} 태그`}
                          value={extraTags[x.var]}
                          onChange={(e) => setExtraTags({ ...extraTags, [x.var]: e.target.value.trim() })}
                          placeholder="예: v1.8.3"
                          autoComplete="off"
                          spellCheck={false}
                          autoFocus
                        />
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setCustomExtra({ ...customExtra, [x.var]: false });
                            setExtraTags({ ...extraTags, [x.var]: now ?? x.defaultTag });
                          }}
                        >
                          목록에서 고르기
                        </Button>
                      </span>
                    ) : (
                      <Select
                        mono
                        aria-label={`${x.var} 태그`}
                        value={extraTags[x.var]}
                        onChange={(e) => {
                          if (e.target.value === CUSTOM_TAG) {
                            setCustomExtra({ ...customExtra, [x.var]: true });
                            setExtraTags({ ...extraTags, [x.var]: "" });
                          } else setExtraTags({ ...extraTags, [x.var]: e.target.value });
                        }}
                      >
                        {[...new Set([extraTags[x.var], "latest", ...(x.tags ?? [])])].map((t) => (
                          <option key={t} value={t}>
                            {t}
                            {t === now ? " · 지금" : ""}
                          </option>
                        ))}
                        <option value={CUSTOM_TAG}>직접 입력…</option>
                      </Select>
                    )}
                  </VersionRow>
                );
              })}
            </div>
          </section>
        )}
        {fromRepo && (
          <RepoFilesSection
            source={job.repoSource ?? { url: job.playbook.url, branch: job.playbook.branch, path: job.composePath ?? "" }}
            loading={!repoCheck && !repo?.error}
            error={repo?.key === repoKey ? repo.error : undefined}
            check={repoCheck}
            seen={!!repoCheck && seenRepo === repoCheck.digest}
            onSeen={(v) => setSeenRepo(v && repoCheck ? repoCheck.digest : "")}
            onRetry={loadRepo}
          />
        )}
        {job.canDown && (
          <section className="flex flex-col gap-2">
            <h4 className="m-0 text-[12px] font-semibold text-muted">
              <Term k="upMode">이번 배포 방식</Term>
              {needsApproval && <span className="font-medium"> · 승인하는 사람에게도 보여요</span>}
            </h4>
            <UpModeField value={upMode} onChange={setUpMode} picked={picked} onPick={setPicks} choices={choices} usual={job.upMode ?? "replace"} />
          </section>
        )}
        <PreflightPanel kube={!!job.kube} data={look.data} error={look.error} rollback={opt.rollback} onRetry={look.reload} />
        <details className="group">
        <summary className="cursor-pointer text-[12.5px] font-medium text-muted hover:text-fg select-none">{job.kube ? "클러스터와" : "서버와"} 배포 방법 자세히 보기</summary>
        <div className="flex flex-col gap-5 pt-3">
        {!job.kube && <section className="flex flex-col gap-2">
          <h4 className="m-0 text-[12px] font-semibold text-muted">
            배포 대상 <span className="font-medium">· {job.inventory} · {ready.length}대</span>
            {ready.some((h) => !hostState(h).ok) && (
              <span className="font-medium text-warn"> · 배포 가능 {ready.filter((h) => hostState(h).ok).length}대</span>
            )}
          </h4>
          {/* Servers by group, each a small "name ip" tile that wraps; a long list scrolls inside the box. */}
          <div className="rounded-xl border border-line px-3.5 py-3 overflow-y-auto scroll-soft max-h-[232px] flex flex-col gap-3">
            {hosts.length ? (
              [...new Set(hosts.map((h) => h.group))].map((g) => (
                <div key={g} className="flex flex-col gap-1.5">
                  <span className="text-[11.5px] font-medium text-muted">{g}</span>
                  <span className="flex flex-wrap gap-1.5">
                    {hosts
                      .filter((h) => h.group === g)
                      .map((h) => {
                        const st = hostState(h);
                        return (
                          <span
                            key={h.name}
                            title={h.skip ? `건너뜀: ${h.skip}` : `${st.label}${st.ok ? "" : ` · ${st.detail}`}`}
                            className={cx(
                              "inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[12.5px] leading-none whitespace-nowrap",
                              h.skip ? "border-dashed border-line-strong text-muted" : "border-line bg-surface-2",
                            )}
                          >
                            <span className="dot" style={{ ["--dot" as string]: `var(--${st.tone})` }} />
                            <span className={cx(h.skip && "line-through")}>{h.name}</span>
                            <span className="font-mono text-[11.5px] text-muted">{h.ip}</span>
                          </span>
                        );
                      })}
                  </span>
                </div>
              ))
            ) : (
              <span className="text-[13px] text-muted">배포할 서버가 없어요</span>
            )}
          </div>
          {hosts.some((h) => h.skip) && (
            <span className="text-[12px] text-warn">건너뜀: {hosts.filter((h) => h.skip).map((h) => `${h.name} (${h.skip})`).join(", ")}</span>
          )}
          {/* Servers the API still counts, but whose agent is missing or not connected: the run will leave them out too. */}
          {hosts.some((h) => !h.skip && !hostState(h).ok) && (
            <span className="text-[12px] text-warn">
              배포가 닿지 않을 수 있어요:{" "}
              {hosts
                .filter((h) => !h.skip && !hostState(h).ok)
                .map((h) => `${h.name} (${hostState(h).label})`)
                .join(", ")}
            </span>
          )}
        </section>}
        <div className="rounded-xl bg-surface-2 px-3.5 py-3">
          <KV
            labelWidth={76}
            items={[
              ...((job.kube
                ? [
                    ["배포 대상", `${job.inventory} 클러스터 · ${job.kube.namespace}`],
                    ["워크로드", `${job.kube.kind} ${job.kube.name} · 컨테이너 ${job.kube.container}`],
                    ["배포 방법", kubeMethod(job.kube)],
                    ["기다리는 시간", `새 버전이 다 뜰 때까지 최대 ${Math.round(job.kube.timeout / 6) / 10}분`],
                  ]
                : [
                    ["배포 방법", <PlaybookLine job={job} />],
                    ["환경 변수", job.env ? <EnvLink name={job.env} /> : "없음"],
                  ]) as [string, React.ReactNode][]),
              // Git playbook jobs only: the playbook variables it passes.
              ...(job.playbook.kind === "git" || job.playbook.kind === "local" || job.playbook.kind === "upload"
                ? ([
                    ...((job.playVars?.length ?? 0) + (job.secretVarNames?.length ?? 0)
                      ? [["플레이북 변수", `일반 ${job.playVars?.length ?? 0}개 · 비밀 ${job.secretVarNames?.length ?? 0}개`, "text-muted"]]
                      : []),
                  ] as [string, string, string | undefined][])
                : []),
              ...(safety.length ? ([["안전장치", safety.join(" · ")]] as [string, string][]) : []),
            ]}
          />
        </div>
        </div>
        </details>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>취소</Button>
        <Button
          variant="primary"
          icon={needsApproval ? "lock" : "play"}
          disabled={(!job.kube && !ready.length) || blocked || busy || waitForBuild || !tagOk || (hasImage && !tag) || !extraOk || !repoOk || !upOk}
          onClick={() => go()}
          autoFocus
        >
          {cta}
        </Button>
      </ModalFoot>
    </>
  );
}

/** What this deploy takes from the job's repo: the commit, the files that differ from the saved ones, .env gaps.
 *  With 변경 감지 on, changed files must be looked at (a checkbox) before the deploy button works. */
function RepoFilesSection({ source, loading, error, check, seen, onSeen, onRetry }: {
  source: { url: string; branch: string; path: string };
  loading: boolean;
  error?: string;
  check?: RepoCheck;
  seen: boolean;
  onSeen: (v: boolean) => void;
  onRetry: () => void;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const label = { added: "추가", changed: "수정", removed: "삭제" } as const;
  return (
    <section className="flex flex-col gap-2">
      <h4 className="m-0 text-[12px] font-semibold text-muted">
        저장소 파일{" "}
        <span className="font-medium font-mono" title={source.url}>
          · {source.path}
          {check ? ` @ ${check.ref} (${check.commit})` : ""}
        </span>
      </h4>
      <div className="rounded-xl border border-line px-3.5 py-3 flex flex-col gap-2 text-[12.5px]">
        {loading && <span className="text-muted">저장소를 읽는 중…</span>}
        {error && (
          <span className="flex items-center gap-2 text-bad">
            {error}
            <Button size="sm" variant="ghost" onClick={onRetry}>
              다시 읽기
            </Button>
          </span>
        )}
        {check && !check.changes.length && <span className="text-muted">지난번과 같아요. 바뀐 파일이 없어요.</span>}
        {check && check.changes.length > 0 && (
          <>
            <span className={check.detect ? "text-warn" : "text-muted"}>
              지난번 이후 파일 {check.changes.length}개가 바뀌었어요.{check.detect ? " 확인한 뒤 배포해 주세요." : " 이 내용으로 배포돼요."}
            </span>
            <ul className="m-0 p-0 list-none flex flex-col gap-1">
              {check.changes.map((c) => (
                <li key={c.path} className="flex flex-col gap-1">
                  <button type="button" className="self-start inline-flex items-center gap-2 text-left hover:text-fg" onClick={() => setOpen(open === c.path ? null : c.path)}>
                    <Chip tone={c.status === "removed" ? "bad" : c.status === "added" ? "ok" : "warn"}>{label[c.status]}</Chip>
                    <span className="font-mono">{c.path}</span>
                    <span className="text-faint">{open === c.path ? "접기" : "보기"}</span>
                  </button>
                  {open === c.path && (
                    <pre className="m-0 max-h-[240px] overflow-auto scroll-soft rounded-md border border-line bg-surface-2 px-3 py-2 text-[11.5px] leading-[1.55] font-mono">
                      {c.diff.slice(2).map((l, i) => (
                        <div key={i} className={l.startsWith("+") ? "text-ok" : l.startsWith("-") ? "text-bad" : l.startsWith("@@") ? "text-faint" : undefined}>
                          {l || " "}
                        </div>
                      ))}
                      {c.cut && <div className="text-faint">… 길어서 줄였어요</div>}
                    </pre>
                  )}
                </li>
              ))}
            </ul>
            {check.detect && <Check checked={seen} onChange={onSeen} title="바뀐 내용을 확인했어요" />}
          </>
        )}
        {check && check.newVars.length > 0 && (
          <span className="text-warn">
            환경 변수에 없는 변수가 있어요: <span className="font-mono">{check.newVars.join(", ")}</span>. 필요하면 환경 변수 세트에 넣어 주세요.
          </span>
        )}
      </div>
    </section>
  );
}

/** A 시험 빌드 tag (server: githooks.TEST_TAG_PREFIX): the registry has no such image, so it is never deployed. */
export const isTestTag = (t?: string | null) => !!t && t.startsWith("wharfline-test-");

/** Short name of an image: the last part of its ref (ghcr.io/acme/api-server → api-server). */
function imageName(ref: string) {
  return ref.slice(ref.lastIndexOf("/") + 1);
}

/** How a version row is named: the services that run the image, else the variable or the image's short name. */
function rowName(job: Job, ref: string, v: string, fallback: string, tagVar?: string, fileVar?: string): { name: string; about: string } {
  const services = job.imageServices?.[`${ref}|${v}`] ?? [];
  const variable = fileVar
    ? `$${fileVar} (이미지마다 따로)`
    : `$${tagVar || (v ? `${v}_TAG` : "IMAGE_TAG")}`;
  return {
    name: services.length ? services.join(", ") : fallback,
    about: [`이미지 ${ref}`, `버전 변수 ${variable}`, ...(services.length ? [`서비스 ${services.join(", ")}`] : [])].join("\n"),
  };
}

function RowTitle({ name, about, build, now }: { name: string; about: string; build?: Build; now?: string | null }) {
  return (
    <span className="flex items-center gap-1.5 min-w-0">
      <span className="text-[13.5px] font-medium truncate" title={name}>
        {name}
      </span>
      <span title={about} role="img" aria-label={about.replace(/\n/g, ", ")} className="inline-flex text-faint hover:text-muted cursor-help flex-none">
        <Icon name="info" className="size-3.5" />
      </span>
      {now && <span className="ml-1 text-[11.5px] text-muted whitespace-nowrap font-mono" title="지금 떠 있는 버전">{now}</span>}
      {build && <BuildBadge build={build} />}
    </span>
  );
}

/** One image in the deploy dialog: name and what runs now, then the version to deploy (a picker) with a badge. */
function VersionRow({
  name,
  about,
  build,
  now,
  badge,
  error,
  off,
  children,
}: {
  name: string;
  about: string;
  build?: Build;
  now: string | null;
  badge: React.ReactNode;
  error?: string;
  /** 배포할 서비스 leaves every service of this image out: it stays as it runs. */
  off?: boolean;
  children: React.ReactNode;
}) {
  if (off)
    return (
      <div className="px-3.5 py-3 flex flex-col gap-1 opacity-70">
        <RowTitle name={name} about={about} now={now} />
        <span className="text-[12.5px] text-muted">이번에는 배포하지 않아요. 지금 버전 그대로예요.</span>
      </div>
    );
  return (
    <div className="px-3.5 py-3 flex flex-col gap-1.5">
      <RowTitle name={name} about={about} build={build} now={now} />
      <div className="flex items-center gap-2 min-w-0">
        <div className="w-[300px] max-w-full min-w-0">{children}</div>
        {badge}
      </div>
      {error && <span className="text-[12px] text-bad">{error}</span>}
    </div>
  );
}

/** The image's latest CI build inside the deploy dialog: number, step, result, and what to do with it. */
function BuildPanel({ build, selected, waiting, onUseTag, onWait }: { build: Build; selected: boolean; waiting: boolean; onUseTag: () => void; onWait: (v: boolean) => void }) {
  const { tone, label } = buildState(build);
  const color = { accent: "border-accent/30 bg-accent-soft", ok: "border-ok/25 bg-ok-soft", bad: "border-bad/25 bg-bad-soft", neutral: "border-line bg-surface-2" }[tone];
  const text = { accent: "text-accent", ok: "text-ok", bad: "text-bad", neutral: "text-muted" }[tone];
  return (
    <div className={cx("rounded-lg border p-3 flex flex-col gap-2 animate-fade", color)}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className={cx("size-2 rounded-full", { accent: "bg-accent animate-pulse-dot", ok: "bg-ok", bad: "bg-bad", neutral: "bg-faint" }[tone])} />
        <b className={cx("font-semibold", text)}>
          {label} <span className="font-mono">{buildNo(build)}</span>
        </b>
        <span className="text-muted text-[12px]">
          {build.repo} · {build.branch ?? "-"}
          {build.sha ? `@${build.sha.slice(0, 7)}` : ""}
        </span>
        {build.url && (
          <a href={build.url} target="_blank" rel="noreferrer noopener" className="ml-auto text-[12px] text-accent hover:underline">
            {PROVIDER_NAME[build.provider] ?? "Git"}에서 보기
          </a>
        )}
      </div>
      {build.active && (
        <>
          <div className="text-[12.5px] text-muted">
            {build.step ? `지금 단계: ${build.step}` : "러너를 기다리는 중"} · {elapsed(build.startedAt)}
          </div>
          <div className="h-1 rounded-full bg-surface overflow-hidden">
            <div className="h-full w-1/3 rounded-full bg-accent animate-[indeterminate_1.4s_ease-in-out_infinite]" />
          </div>
          <label className="flex items-center gap-2 text-[12.5px] cursor-pointer">
            <input type="checkbox" className="accent-(--accent) size-3.5" checked={waiting} onChange={(e) => onWait(e.target.checked)} />
            빌드가 성공하면 새 태그로 바로 배포 <span className="text-faint">(이 창을 열어 두세요)</span>
          </label>
        </>
      )}
      {build.status === "success" && isTestTag(build.tag) && (
        <div className="text-[12.5px] text-muted">
          시험 빌드예요. <span className="font-mono">{build.tag}</span>는 레지스트리에 없는 태그라 배포할 수 없어요.
        </div>
      )}
      {build.status === "success" && build.tag && !isTestTag(build.tag) && (
        <div className="flex items-center gap-2 flex-wrap text-[12.5px]">
          <span>
            새 이미지 <span className="font-mono font-medium">{build.tag}</span>가 올라왔어요.
          </span>
          {selected ? (
            <span className="text-ok font-medium">이 태그로 배포해요</span>
          ) : (
            <Button size="sm" onClick={onUseTag}>
              {build.tag}로 배포
            </Button>
          )}
        </div>
      )}
      {build.status === "success" && !build.tag && <div className="text-[12.5px] text-muted">빌드는 성공했지만 아직 이미지 푸시 알림이 오지 않았어요.</div>}
      {build.status === "failure" && <div className="text-[12.5px] text-bad">이 빌드는 실패했어요. 이미 올라와 있는 태그만 배포할 수 있어요.</div>}
    </div>
  );
}

/* ---------- live log ---------- */

type StepState = "" | "run" | "ok" | "bad" | "skip";
const LINE_COLORS: Record<string, string> = {
  h: "text-[#a5b4fc] font-medium",
  g: "text-[#6ee7a8]",
  y: "text-[#fcd34d]",
  r: "text-[#fca5a5]",
  m: "text-[#c4b5fd]",
};

type Artifact = { id: number; host: string; path: string; size: number; at: number };

/** Files a playbook fetched to its controller (the server's agent) during the run, e.g. a generated key. */
function ArtifactsModal({ no, items, onClose }: { no: number; items: Artifact[]; onClose: () => void }) {
  const { withSudo, toast, can } = useApp();
  const get = (a: Artifact) =>
    withSudo("실행 결과 파일 받기", async () => {
      try {
        const r = await api.get<Artifact & { data: string }>(`/runs/${no}/artifacts/${a.id}`);
        const bytes = Uint8Array.from(atob(r.data), (ch) => ch.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes]));
        const link = document.createElement("a");
        link.href = url;
        link.download = a.path.split("/").pop() || "file";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (err) {
        if ((err as { sudoRequired?: boolean }).sudoRequired) throw err;
        toast(errMsg(err), "error");
      }
    });
  return (
    <>
      <ModalHead title="가져온 파일" sub={`실행 #${no}`} onClose={onClose} />
      <ModalBody>
        <p className="m-0 text-[13px] text-muted">플레이북이 실행 중에 컨트롤러로 가져온 파일이에요(fetch). 비밀 값일 수 있어서 암호화해 저장하고, 받을 때 비밀번호를 다시 확인해요.</p>
        <ul className="m-0 p-0 list-none flex flex-col divide-y divide-line rounded-lg border border-line">
          {items.map((a) => (
            <li key={a.id} className="flex items-center gap-3 px-3.5 py-2 text-[13px]">
              <span className="min-w-0 flex-1">
                <span className="block font-mono truncate">{a.path}</span>
                <span className="text-muted text-[12px]">
                  {a.host} · {a.size.toLocaleString()}바이트
                </span>
              </span>
              {can("resources") && (
                <Button size="sm" icon="arrow" onClick={() => get(a)}>
                  받기
                </Button>
              )}
            </li>
          ))}
        </ul>
      </ModalBody>
      <ModalFoot>
        <Button variant="primary" onClick={onClose}>
          닫기
        </Button>
      </ModalFoot>
    </>
  );
}

/** A docker layer's line ("[prod3]  3f2a1b0c9d8e Extracting 30B"): one layer's lines in a row show as one line that
 * changes, the way docker shows them in a terminal. Older logs hold tens of thousands of them. */
const LAYER_LINE = /^\s*(\[[^\]]+\]\s+)?([0-9a-f]{12}) /;

function RunLog({ no, onClose }: { no: number; onClose: () => void }) {
  const { toast, refresh, can, openModal } = useApp();
  const { runById } = useRun();
  const [run, setRun] = useState<RunDetail | null>(null);
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [elapsed, setElapsed] = useState(0);
  const logRef = useRef<HTMLDivElement>(null);
  const t0 = useRef(Date.now());
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let es: EventSource | null = null;
    let alive = true;
    let again: ReturnType<typeof setTimeout> | undefined;
    let flushAt: ReturnType<typeof setTimeout> | undefined;
    api
      .get<RunDetail>(`/runs/${no}`)
      .then((r) => {
        if (!alive) return;
        setRun(r);
        setEvents(r.events);
        if (r.status === "queued") {
          again = setTimeout(() => setReload((n) => n + 1), 1500); // look again until its turn comes
          return;
        }
        if (r.live) {
          t0.current = Date.now();
          es = new EventSource(`/api/runs/${no}/stream?since=${r.events.length}`);
          // Lines come in bursts; draw them a few times a second, not once each.
          let batch: RunEvent[] = [];
          const flush = () => {
            flushAt = undefined;
            const add = batch;
            batch = [];
            setEvents((prev) => prev.concat(add));
          };
          es.onmessage = (m) => {
            const ev = JSON.parse(m.data) as RunEvent;
            batch.push(ev);
            if (ev.t === "done") {
              es?.close();
              clearTimeout(flushAt);
              flush();
              refresh();
            } else if (flushAt === undefined) flushAt = setTimeout(flush, 150);
          };
          es.onerror = () => es?.close();
        }
      })
      .catch((e) => toast(errMsg(e)));
    return () => {
      alive = false;
      es?.close();
      clearTimeout(again);
      clearTimeout(flushAt);
    };
  }, [no, toast, refresh, reload]);

  const { steps, lines, done } = useMemo(() => {
    const steps: { state: StepState; d?: string }[] = (run?.steps ?? []).map(() => ({ state: "" }));
    const lines: { c: string; text: string; ts: string }[] = [];
    let done: { status: Status; duration: string } | null = null;
    let layers = new Map<string, number>(); // layer → its line, while layer lines keep coming
    for (const ev of events) {
      if (ev.t === "step" && steps[ev.i]) steps[ev.i] = { state: ev.state, d: ev.d };
      else if (ev.t === "line") {
        const m = LAYER_LINE.exec(ev.text);
        if (!m) {
          if (layers.size) layers = new Map();
          lines.push(ev);
          continue;
        }
        const key = `${m[1] ?? ""}${m[2]}`;
        const at = layers.get(key);
        if (at === undefined) {
          layers.set(key, lines.length);
          lines.push(ev);
        } else lines[at] = ev;
      }
      else if (ev.t === "cancel") steps.forEach((s) => s.state === "run" && (s.state = "bad"));
      else if (ev.t === "done") done = { status: ev.status, duration: ev.duration };
    }
    return { steps, lines, done: done as { status: Status; duration: string } | null };
  }, [run, events]);

  useEffect(() => {
    if (done || !run?.live) return;
    const t = setInterval(() => setElapsed(Math.round((Date.now() - t0.current) / 1000)), 500);
    return () => clearInterval(t);
  }, [done, run?.live]);

  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines.length]);

  const cancel = async () => {
    try {
      await api.post(`/runs/${no}/cancel`);
      if (queued) {
        setReload((n) => n + 1);
        refresh();
      }
    } catch (e) {
      toast(errMsg(e));
    }
  };

  const status: Status = done?.status ?? (run?.live ? "run" : run?.status ?? "run");
  const finished = !!done || (run && !run.live);
  useEffect(() => {
    if (!finished) return;
    api.get<Artifact[]>(`/runs/${no}/artifacts`).then(setArtifacts, () => setArtifacts([]));
  }, [finished, no]);
  const [services, setServices] = useState<RunServices | null>(null);
  const [tab, setTab] = useState<"services" | "log">("log");
  useEffect(() => {
    if (!finished || !run?.upMode) return;
    let left = 4;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = () =>
      api.get<RunServices | null>(`/runs/${no}/services`).then(
        (r) => {
          if (!r && run.live && left-- > 0) timer = setTimeout(load, 700); // it has only just ended: being saved
          setServices(r);
          if (r && status === "bad") setTab("services"); // what is down says more than the deploy's own log
        },
        () => setServices(null),
      );
    load();
    return () => clearTimeout(timer);
  }, [finished, no, run?.upMode, run?.live, status]);
  useEffect(() => {
    if (tab === "log" && logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight; // it had no height while hidden
  }, [tab]);
  const waiting = run?.status === "approval";
  const queued = run?.status === "queued";
  const short = run?.image?.split("/").pop();

  return (
    <>
      <ModalHead
        border
        onClose={onClose}
        title={
          <>
            {run?.job ?? "실행"} <span className="font-mono text-muted font-normal">#{no}</span>
          </>
        }
        sub={
          run && (
            <>
              {short ? (
                <span className="font-mono">
                  {short}:{run.tag}
                </span>
              ) : Object.keys(run.extraTags ?? {}).length ? null : (
                "이미지 없음"
              )}
              {Object.entries(run.extraTags ?? {}).map(([v, t], i) => (
                <span key={v} className="font-mono">
                  {short || i ? " · " : ""}
                  {v}:{t}
                </span>
              ))}{" "}
              {run.method && <>· {run.method} </>}
              {run.upMode && <>· {run.upMode === "replace" ? UP_MODES.replace.label : <strong className="font-semibold text-warn">{upModeText(run.upMode, run.downServices)}</strong>} </>}
              {run.onlyServices?.length ? <>· <strong className="font-semibold">{run.onlyServices.join(", ")}만 배포</strong> </> : null}· {run.inventory} / {run.target}
              {run.filesVer ? (
                <>
                  {" · "}
                  <button
                    type="button"
                    className="link font-mono"
                    title="이 실행에 쓴 파일 보기"
                    onClick={() => openModal((c) => <FileHistoryModal jobId={run.jobId} jobName={run.job} initialVer={run.filesVer} onClose={c} />, "wide")}
                  >
                    파일 v{run.filesVer}
                  </button>
                </>
              ) : null}
              {run.build && (
                <span className="block mt-1 text-[12px]">
                  <span className={run.build.status === "success" ? "text-ok" : "text-muted"}>
                    {buildState(run.build).label} <span className="font-mono">{buildNo(run.build)}</span>
                  </span>{" "}
                  · {run.build.repo} · {run.build.branch ?? "-"}
                  {run.build.sha ? `@${run.build.sha.slice(0, 7)}` : ""} → <span className="font-mono">{run.build.tag}</span>
                </span>
              )}
            </>
          )
        }
        extra={
          <span className="flex items-center gap-2.5">
            <StatusPill status={status} />
            <span className="tabular-nums text-muted text-[13px]">{done ? done.duration : `${elapsed}s`}</span>
          </span>
        }
      />
      {status === "bad" && finished && <FailureCard no={no} onClose={onClose} log={logRef} />}
      <div className="grid grid-cols-[minmax(0,1fr)] md:grid-cols-[220px_minmax(0,1fr)] max-md:grid-rows-[auto_minmax(0,1fr)] flex-1 min-h-0">
        <div className="md:border-r max-md:border-b border-line p-3 flex md:flex-col gap-0.5 overflow-auto scroll-soft">
          {(run?.steps ?? []).map((name, i) => {
            const st = steps[i]?.state ?? "";
            return (
              <div
                key={i}
                className={cx(
                  "flex items-center gap-2.5 px-3 py-2 rounded-md text-[13px] font-medium whitespace-nowrap transition-all duration-300",
                  (st === "" || st === "skip") && "text-faint",
                  st === "run" && "text-fg bg-surface-2",
                  (st === "ok" || st === "bad") && "text-fg",
                )}
              >
                <span
                  className={cx(
                    "size-4 rounded-full grid place-items-center flex-none border-[1.5px] transition-colors",
                    (st === "" || st === "skip") && "border-line-strong",
                    st === "run" && "border-accent border-t-transparent animate-spin",
                    st === "ok" && "bg-ok border-ok text-white",
                    st === "bad" && "bg-bad border-bad text-white",
                  )}
                >
                  {st === "ok" && <Icon name="check" className="size-2.5" strokeWidth={3} />}
                  {st === "bad" && <Icon name="x" className="size-2.5" strokeWidth={3} />}
                </span>
                <span title={name}>{stepLabel(name)}</span>
                <span className="ml-auto text-[11.5px] text-faint tabular-nums font-normal max-md:hidden">{st === "skip" ? "안 했어요" : steps[i]?.d}</span>
              </div>
            );
          })}
        </div>
        <div className="flex flex-col min-w-0 min-h-0">
        {services && (
          <div className="flex-none px-5 py-2 border-b border-line">
            <Seg
              options={[
                { value: "services", label: "서비스 상태와 로그" },
                { value: "log", label: "배포 과정" },
              ]}
              value={tab}
              onChange={setTab}
            />
          </div>
        )}
        {services && tab === "services" && <div className="flex-1 min-h-0 overflow-auto scroll-soft"><ServicesPanel report={services} /></div>}
        <div ref={logRef} hidden={!!services && tab === "services"} aria-live="polite" className="flex-1 min-h-0 bg-log-bg text-log-fg font-mono text-[12.5px] leading-[1.7] px-5 py-4 overflow-auto scroll-soft min-w-0 md:rounded-br-none">
          {waiting && (
            <div className="text-[#fcd34d]">
              ⏸ 승인 대기 · {run?.requestedByName ?? run?.by ?? "자동 배포"}님이 요청했어요. Owner나 Admin이 승인하면 실행돼요.
              {run?.upMode && <span className="block">배포 방식: {upModeText(run.upMode, run.downServices)}. {UP_MODES[run.upMode].stops}. {UP_KEEPS}</span>}
            </div>
          )}
          {queued && (
            <div className="text-[#fcd34d]">
              ⏳ 차례 대기 ·{" "}
              {run?.queue?.after
                ? `이 작업의 앞선 배포 #${run.queue.after}이(가) 끝나면 바로 시작해요.`
                : `동시에 돌 수 있는 배포 ${run?.queue?.capacity ?? ""}개가 다 차 있어요. 자리가 나면 순서대로 시작해요.`}{" "}
              창을 닫아도 순서대로 진행돼요.
            </div>
          )}
          {run?.status === "rejected" && (
            <div className="text-[#fca5a5]">✗ {run.decidedByName ?? "관리자"}님이 실행을 거절했어요. 서버에는 아무것도 바뀌지 않았어요.</div>
          )}
          {lines.map((l, i) => (
            <div key={i} className="whitespace-pre-wrap break-all">
              <span className="text-log-dim mr-3 select-none">{l.ts}</span>
              <span className={LINE_COLORS[l.c] ?? ""}>{l.text}</span>
            </div>
          ))}
        </div>
        </div>
      </div>
      <ModalFoot between>
        <span className="text-faint text-xs">
          {waiting ? "승인되기 전에는 서버에 접속하지 않아요." : queued ? "차례가 오기 전에는 서버에 접속하지 않아요." : "로그는 실행 기록에 저장돼요. 창을 닫아도 실행은 계속돼요."}
        </span>
        <span className="flex gap-2">
          {artifacts.length > 0 && (
            <Button icon="file" onClick={() => openModal((c) => <ArtifactsModal no={no} items={artifacts} onClose={c} />)}>
              가져온 파일 {artifacts.length}개
            </Button>
          )}
          {(queued || (run?.live && !done)) && can("run") && (
            <Button variant="danger" onClick={cancel}>
              {queued ? "대기 취소" : "실행 취소"}
            </Button>
          )}
          {waiting && can("approve") && <ApprovalButtons no={no} after={onClose} />}
          {(done || (run && !run.live)) && !waiting && !queued && run?.jobId && can("run") && (
            <Button
              icon="refresh"
              onClick={() => {
                onClose();
                runById(run.jobId);
              }}
            >
              다시 실행
            </Button>
          )}
          <Button variant="primary" onClick={onClose}>
            닫기
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}
