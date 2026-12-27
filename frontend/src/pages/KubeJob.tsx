import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import type { Cluster, Job, KubeTarget, KubeWorkload, PodLog, PodsNow } from "../lib/types";
import { since, stamp } from "../lib/time";
import { ModalFoot, ModalHead } from "../components/Modal";
import { copyText } from "../modals/ResourceModals";
import { HookRulePicker, Toggle } from "../modals/JobEditor";
import { useRun } from "../modals/RunModals";
import { Banner, Button, Card, CardHeader, Chip, Dot, Empty, ErrorText, Field, Input, Loading, PageHeader, Seg, Select, TableWrap } from "../components/ui";
import { BackLink, Section } from "./PlaybookEditor";

/*
 * Jobs that deploy to a Kubernetes cluster: pick a workload that already runs there, and a deploy changes its
 * image. The image comes from the workload, so nobody types it.
 */

const TYPED = "\u0000typed"; // "직접 입력" in the namespace list
const wkey = (w: { kind: string; name: string }) => `${w.kind}/${w.name}`;

/** /jobs/new-kubernetes */
export function NewKubeJobPage() {
  const nav = useNavigate();
  const loc = useLocation();
  return <KubeJobEditor mode="new" onClose={() => (loc.key !== "default" ? nav(-1) : nav("/jobs"))} />;
}

export function KubeJobEditor({ mode, job, onClose }: { mode: "new" | "edit" | "copy"; job?: Job; onClose: () => void }) {
  const { can, canSee, toast, refresh } = useApp();
  const nav = useNavigate();
  const { data: clusters } = useApi<Cluster[]>("/clusters");
  const editing = mode === "edit";
  const saved = job?.kube;
  const fixedSafety = !can("run_protected");

  const [cluster, setCluster] = useState(saved?.cluster ?? "");
  const [ns, setNs] = useState(saved?.namespace ?? "");
  const [typed, setTyped] = useState(false); // the namespace is typed, not picked
  // A copy starts without the workload: two jobs on one container would undo each other's versions.
  const [work, setWork] = useState(editing && saved ? wkey(saved) : "");
  const [container, setContainer] = useState(editing && saved ? saved.container : "");
  const [works, setWorks] = useState<KubeWorkload[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [listErr, setListErr] = useState("");
  const [name, setName] = useState(editing ? job!.name : "");
  const [nameTouched, setNameTouched] = useState(editing);
  const [minutes, setMinutes] = useState(String((saved?.timeout ?? 300) / 60));
  const [prot, setProt] = useState(job?.protected ?? true);
  const [hook, setHook] = useState(editing ? job!.hook : false);
  const [rule, setRule] = useState(job?.hookRule ?? "v");
  const [rollback, setRollback] = useState(job?.rollback ?? true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const c = clusters?.find((x) => x.id === cluster);
  const spaces = (c?.namespaces ?? []).filter((n) => n.deploy).map((n) => n.name);
  const options = ns && !typed && !spaces.includes(ns) ? [ns, ...spaces] : spaces;

  useEffect(() => {
    if (!cluster && clusters?.length) setCluster((clusters.find((x) => x.ok) ?? clusters[0]).id);
  }, [clusters, cluster]);
  useEffect(() => {
    if (!c || typed || ns) return;
    if (spaces.length) setNs(spaces[0]);
    else setTyped(true); // the login may not list namespaces
  }, [c, ns, typed]); // eslint-disable-line react-hooks/exhaustive-deps

  const load = useCallback(() => {
    if (!cluster || !ns.trim()) return;
    setLoading(true);
    setListErr("");
    api.get<KubeWorkload[]>(`/clusters/${cluster}/workloads?namespace=${encodeURIComponent(ns.trim())}`).then(
      (r) => {
        setWorks(r);
        setLoading(false);
      },
      (e) => {
        setWorks(null);
        setListErr(errMsg(e));
        setLoading(false);
      },
    );
  }, [cluster, ns]);
  useEffect(() => {
    if (!typed) load(); // a typed name is looked up when its field is left
  }, [cluster, ns, typed]); // eslint-disable-line react-hooks/exhaustive-deps

  const w = works?.find((x) => wkey(x) === work);
  const image = w?.containers.find((x) => x.name === container)?.image;
  useEffect(() => {
    if (w && !w.containers.some((x) => x.name === container)) setContainer(w.containers.length === 1 ? w.containers[0].name : "");
  }, [w, container]);
  useEffect(() => {
    if (!nameTouched) setName(work && c ? `${work.split("/")[1]} · ${c.name}` : "");
  }, [work, c, nameTouched]);

  const moveTo = (patch: () => void) => {
    patch();
    setWorks(null);
    setWork("");
    setContainer("");
  };

  const submit = async () => {
    const mins = Number(minutes);
    const problem = !cluster
      ? "클러스터를 골라 주세요."
      : !ns.trim()
        ? "네임스페이스를 골라 주세요."
        : !work
          ? "배포할 워크로드를 골라 주세요."
          : !container
            ? "이미지를 바꿀 컨테이너를 골라 주세요."
            : !name.trim()
              ? "작업 이름을 넣어 주세요."
              : !(mins >= 0.5 && mins <= 60)
                ? "제한 시간은 0.5분에서 60분 사이로 적어 주세요."
                : "";
    if (problem) return setErr(problem);
    setErr("");
    setBusy(true);
    const [kind, workload] = work.split("/");
    const body = {
      name: name.trim(),
      kube: { cluster, namespace: ns.trim(), kind, name: workload, container, timeout: Math.round(mins * 60) } as KubeTarget,
      protected: prot,
      hook,
      hookRule: rule,
      rollback,
      autoDelay: job?.autoDelay ?? null,
      editors: job?.editors ?? { groups: [], members: [] },
    };
    try {
      const r = editing ? await api.put<Job>(`/kube-jobs/${job!.id}`, body) : await api.post<Job>("/kube-jobs", body);
      refresh();
      if (editing) onClose();
      else nav(`/jobs/${r.id}`, { replace: true });
      toast(editing ? "작업을 고쳤어요" : "작업을 만들었어요. 배포하기를 누르면 클러스터에 배포해요");
    } catch (e) {
      setBusy(false);
      setErr(errMsg(e));
    }
  };

  if (!clusters) return <Loading />;
  const title = editing ? "쿠버네티스 배포 편집" : mode === "copy" ? "쿠버네티스 배포 복제" : "쿠버네티스 배포 추가";
  return (
    <>
      <BackLink onClick={onClose} />
      <PageHeader title={title} desc="클러스터에 떠 있는 앱을 골라요. 배포하면 이미지 버전을 바꾸고 새 파드가 다 뜰 때까지 지켜봐요." />
      {!clusters.length ? (
        <Card>
          <Empty>
            <span className="flex flex-col items-center gap-3">
              먼저 클러스터를 등록해야 해요.
              {can("resources") && canSee("clusters") ? (
                <Link to="/clusters" className="text-accent hover:underline">
                  클러스터 등록하러 가기
                </Link>
              ) : (
                <span>Owner나 Admin에게 부탁해 주세요.</span>
              )}
            </span>
          </Empty>
        </Card>
      ) : (
        <div className="flex flex-col gap-5 max-w-[880px]">
          <Section no={1} title="배포할 앱" sub="클러스터에서 지금 돌고 있는 것 중에 골라요.">
            <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-4">
              <Field label="클러스터" htmlFor="kjCluster">
                <Select id="kjCluster" value={cluster} onChange={(e) => moveTo(() => (setCluster(e.target.value), setNs(""), setTyped(false)))}>
                  {clusters.map((x) => (
                    <option key={x.id} value={x.id}>
                      {x.name}
                      {x.ok ? "" : " (연결 안 됨)"}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="네임스페이스" htmlFor="kjNs" hint={typed ? "이름을 적고 Enter를 누르면 앱 목록을 불러와요." : undefined}>
                {typed ? (
                  <Input
                    id="kjNs"
                    mono
                    value={ns}
                    placeholder="shop"
                    onChange={(e) => moveTo(() => setNs(e.target.value))}
                    onBlur={load}
                    onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), load())}
                  />
                ) : (
                  <Select id="kjNs" value={ns} onChange={(e) => moveTo(() => (e.target.value === TYPED ? (setTyped(true), setNs("")) : setNs(e.target.value)))}>
                    {options.map((n) => (
                      <option key={n} value={n}>
                        {n}
                      </option>
                    ))}
                    <option value={TYPED}>직접 입력…</option>
                  </Select>
                )}
              </Field>
            </div>
            {listErr && (
              <Banner tone="warn" icon="alert" title="앱 목록을 불러오지 못했어요">
                {listErr}{" "}
                <button type="button" className="text-accent hover:underline" onClick={load}>
                  다시 불러오기
                </button>
              </Banner>
            )}
            <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-4">
              <Field label="워크로드" htmlFor="kjWork" hint={works && !works.length ? "이 네임스페이스에 Deployment나 StatefulSet이 없어요." : "Deployment와 StatefulSet이 보여요."}>
                <Select id="kjWork" value={work} disabled={!works?.length && !work} placeholder={loading ? "불러오는 중…" : "골라 주세요"} onChange={(e) => setWork(e.target.value)}>
                  {work && !w && <option value={work}>{work.replace("/", " · ")}</option>}
                  {(works ?? []).map((x) => (
                    <option key={wkey(x)} value={wkey(x)}>
                      {x.name} · {x.kind} · 준비 {x.ready}/{x.want}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="컨테이너" htmlFor="kjCtr" hint={w && w.containers.length > 1 ? "이미지를 바꿀 컨테이너 하나를 골라 주세요." : undefined}>
                <Select id="kjCtr" value={container} disabled={!w} placeholder="워크로드를 먼저 골라 주세요" onChange={(e) => setContainer(e.target.value)}>
                  {container && !w && <option value={container}>{container}</option>}
                  {(w?.containers ?? []).map((x) => (
                    <option key={x.name} value={x.name}>
                      {x.name}
                    </option>
                  ))}
                </Select>
              </Field>
            </div>
            {image && (
              <span className="text-[12.5px] text-muted">
                지금 이미지 <span className="font-mono text-fg break-all">{image.split("@")[0]}</span>
              </span>
            )}
          </Section>

          <Section no={2} title="작업 이름" sub="배포 작업 목록에 이 이름으로 보여요.">
            <Field label="이름" htmlFor="kjName">
              <Input
                id="kjName"
                value={name}
                placeholder="shop-web · 운영"
                onChange={(e) => {
                  setName(e.target.value);
                  setNameTouched(e.target.value.trim() !== "");
                }}
              />
            </Field>
          </Section>

          <Section no={3} title="안전장치" sub="그대로 두어도 괜찮아요.">
            <Field label="제한 시간 (분)" htmlFor="kjTime" hint="이 시간 안에 새 파드가 모두 준비되지 않으면 실패로 끝내요. 천천히 켜지는 앱이면 늘려 주세요.">
              <Input id="kjTime" className="max-w-[120px]" inputMode="decimal" value={minutes} onChange={(e) => setMinutes(e.target.value)} />
            </Field>
            <div className="rounded-xl border border-line divide-y divide-line">
              <Toggle checked={prot} onChange={setProt} disabled={fixedSafety} title="운영 보호" desc="Owner·Admin이 아니면 승인을 받아야 배포돼요." />
              <Toggle checked={rollback} onChange={setRollback} title="실패 시 되돌리기" desc="배포가 실패했을 때 자동 대응이 마지막으로 성공한 버전으로 되돌릴 수 있게 해요." />
              <div>
                <Toggle checked={hook} onChange={setHook} disabled={fixedSafety} title="자동 배포" desc="새 이미지가 올라오면 저절로 배포해요." />
                {hook && <HookRulePicker value={rule} onChange={setRule} disabled={fixedSafety} />}
              </div>
            </div>
          </Section>

          <ErrorText>{err}</ErrorText>
          <div className="flex justify-end gap-2">
            <Button onClick={onClose}>취소</Button>
            <Button variant="primary" disabled={busy} onClick={submit}>
              {busy ? "저장 중…" : editing ? "저장" : "작업 만들기"}
            </Button>
          </div>
        </div>
      )}
    </>
  );
}

/** A pod's last 200 log lines. A pod that keeps dying opens on the log of before it was started again: that one says why. */
function PodLogModal({ job, pod, before, onClose }: { job: Job; pod: string; before: boolean; onClose: () => void }) {
  const { toast } = useApp();
  const [container, setContainer] = useState("");
  const [previous, setPrevious] = useState(before);
  const [log, setLog] = useState<PodLog | null>(null);
  const [err, setErr] = useState("");
  const [again, setAgain] = useState(0);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let live = true;
    setErr("");
    api.get<PodLog>(`/jobs/${job.id}/pods/${encodeURIComponent(pod)}/log?container=${encodeURIComponent(container)}&previous=${previous}`).then(
      (r) => live && setLog(r),
      (e) => live && (setLog(null), setErr(errMsg(e))),
    );
    return () => {
      live = false;
    };
  }, [job.id, pod, container, previous, again]);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" }); // not returned: newer browsers answer with a promise, which React would call to clean up
  }, [log]);
  const lines = log?.text ? log.text.replace(/\n$/, "").split("\n") : [];
  return (
    <>
      <ModalHead title="파드 로그" sub={<span className="font-mono">{pod}</span>} onClose={onClose} border />
      <div className="flex items-center gap-3 px-5 py-3 flex-wrap">
        {log && log.containers.length > 1 && (
          <Select aria-label="컨테이너" className="w-[220px]" value={log.container} onChange={(e) => setContainer(e.target.value)}>
            {log.containers.map((c) => (
              <option key={c.name} value={c.name}>
                {c.name}
              </option>
            ))}
          </Select>
        )}
        <Seg
          options={[
            { value: "now", label: "지금" },
            { value: "before", label: "다시 시작하기 전" },
          ]}
          value={previous ? "before" : "now"}
          onChange={(v) => setPrevious(v === "before")}
        />
        <span className="text-[12px] text-muted">최근 200줄</span>
      </div>
      <div className="flex-1 min-h-0 overflow-auto scroll-soft bg-[#0b0c10] text-[#d7dae0] px-5 py-3 font-mono text-[12px] leading-relaxed">
        {err ? (
          <span className="text-[#ff9b8f]">{err}</span>
        ) : !log ? (
          "불러오는 중…"
        ) : !lines.length ? (
          <span className="text-[#9aa1ad]">{log.note}</span>
        ) : (
          lines.map((l, i) => {
            const m = /^(\d{4}-\d\d-\d\dT\S+Z) ?(.*)$/.exec(l);
            return (
              <div key={i} className="flex gap-3">
                {m && <span className="flex-none text-[#737b89] select-none">{new Date(m[1]).toLocaleTimeString("ko-KR", { hour12: false })}</span>}
                <span className="whitespace-pre-wrap break-all min-w-0">{m ? m[2] : l}</span>
              </div>
            );
          })
        )}
        <div ref={end} />
      </div>
      <ModalFoot between>
        <span className="text-[12px] text-muted">비밀번호나 토큰처럼 보이는 값은 가렸어요. 앱이 다른 모양으로 남긴 비밀 값은 보일 수 있어요.</span>
        <span className="flex gap-2">
          <Button icon="copy" disabled={!lines.length} onClick={() => copyText(log!.text, toast)}>
            복사
          </Button>
          <Button icon="refresh" onClick={() => setAgain((x) => x + 1)}>
            새로고침
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}

/** The job page's 파드: what runs in the cluster right now, asked again every few seconds. */
export function PodCard({ job }: { job: Job }) {
  const { can, openModal } = useApp();
  const { rollbackNow } = useRun();
  const [now, setNow] = useState<PodsNow | null>(null);
  const running = job.last.status === "run";
  useEffect(() => {
    let live = true;
    const ask = () => {
      if (document.hidden) return;
      api.get<PodsNow>(`/jobs/${job.id}/pods`).then(
        (r) => live && setNow(r),
        (e) => live && setNow({ ok: false, error: errMsg(e), want: null, ready: null, image: "", tag: "", pods: [] }),
      );
    };
    ask();
    const t = setInterval(ask, running ? 3000 : 10000);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, [job.id, job.tagNow, running]);

  // A failed deploy leaves the new version set in the cluster while the job's last good one is another.
  const off = !!now?.ok && !running && !!now.tag && !!job.tagNow && job.tagNow !== "-" && now.tag !== job.tagNow;
  const ran = job.last.status !== "warn";
  return (
    <Card>
      <CardHeader title="파드" sub={now?.ok ? `준비 ${now.ready}/${now.want} · 클러스터에서 방금 본 상태예요` : "클러스터에서 지금 돌고 있는 것이에요"} />
      {off && (
        <div className="px-5 py-4">
          <Banner tone="warn" icon="alert" title={`클러스터에는 ${now.tag}이(가) 설정돼 있어요`}>
            <span className="flex items-center gap-3 flex-wrap">
              <span>
                {ran ? "마지막으로 성공한 배포는" : "이 작업이 아는 버전은"} <span className="font-mono text-fg">{job.tagNow}</span>이에요. 배포가 실패했거나, 누군가 클러스터에서 직접 바꿨어요.
              </span>
              {can("run") && (
                <Button size="sm" icon="undo" onClick={() => rollbackNow({ ...job, prevTag: job.tagNow })}>
                  {job.tagNow}로 되돌리기
                </Button>
              )}
            </span>
          </Banner>
        </div>
      )}
      {!now ? (
        <Empty>클러스터에 묻고 있어요…</Empty>
      ) : !now.ok ? (
        <Empty>{now.error}</Empty>
      ) : !now.pods.length ? (
        <Empty>{now.want === 0 ? "파드 수가 0으로 설정돼 있어요." : "떠 있는 파드가 없어요."}</Empty>
      ) : (
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>파드</th>
                <th>상태</th>
                <th>버전</th>
                <th>다시 시작</th>
                <th>노드</th>
                <th>시작</th>
                {can("run") && (
                  <th>
                    <span className="sr-only">동작</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody>
              {now.pods.map((p) => {
                const at = p.startedAt ? Date.parse(p.startedAt) / 1000 : null;
                const tag = p.image.split("@")[0].split("/").pop()!.split(":")[1] ?? "-";
                return (
                  <tr key={p.name}>
                    <td className="font-mono text-[12.5px]">{p.name}</td>
                    <td className="!whitespace-normal">
                      <Dot tone={p.tone}>{p.text}</Dot>
                    </td>
                    <td>{tag === now.tag ? <span className="font-mono text-[12.5px]">{tag}</span> : <Chip mono>{tag}</Chip>}</td>
                    <td className="tabular-nums text-muted">{p.restarts ? `${p.restarts}번` : "-"}</td>
                    <td className="font-mono text-[12px] text-muted">{p.node || "-"}</td>
                    <td className="text-muted" title={at ? stamp(at) : undefined}>
                      {at ? since(at) : "-"}
                    </td>
                    {can("run") && (
                      <td className="!text-right">
                        <Button size="sm" variant="ghost" icon="list" onClick={() => openModal((c) => <PodLogModal job={job} pod={p.name} before={p.state === "crash"} onClose={c} />, "wide")}>
                          로그
                        </Button>
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </TableWrap>
      )}
    </Card>
  );
}
