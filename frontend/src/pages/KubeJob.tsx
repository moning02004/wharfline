import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { toTag } from "../lib/steps";
import type { Cluster, Job, Key, KubeManifests, KubePreview, KubeTarget, KubeWorkload, PodLog, PodsNow, Repo } from "../lib/types";
import { since, stamp } from "../lib/time";
import { ModalFoot, ModalHead } from "../components/Modal";
import { copyText, NewKeyModal } from "../modals/ResourceModals";
import { HookRulePicker, Toggle } from "../modals/JobEditor";
import { useRun } from "../modals/RunModals";
import { Banner, Button, Card, CardHeader, Chip, Dot, Empty, ErrorText, Field, Input, Loading, PageHeader, Seg, Select, TableWrap } from "../components/ui";
import { BackLink, RepoUrlInput, Section } from "./PlaybookEditor";

/*
 * Jobs that deploy to a Kubernetes cluster: pick a workload that already runs there, and a deploy changes its
 * image. The image comes from the workload, so nobody types it. Or a deploy applies a folder of yaml from a Git
 * repo ("manifest"): then the apps to pick from are the ones in that folder.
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
  const { can, canSee, toast, refresh, openModal } = useApp();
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
  const [how, setHow] = useState<"image" | "manifest">(saved?.mode ?? "image");
  const manifest = how === "manifest";
  const repos = (useApi<Repo[]>(manifest ? "/repos" : null).data ?? []).filter((r) => r.kind === "git");
  const keys = useApi<Key[]>(manifest ? "/keys" : null).data ?? [];
  const [url, setUrl] = useState(job?.playbook.url ?? "");
  const [branch, setBranch] = useState((job?.playbook.url && job.playbook.branch) || "main");
  const [gitKey, setGitKey] = useState("");
  const [found, setFound] = useState<KubeManifests | null>(null);
  const [folder, setFolder] = useState(saved?.path ?? "");
  const [reading, setReading] = useState(false);
  const ssh = /^(git@|ssh:\/\/)/.test(url.trim());
  const keyOptions = keys.filter((k) => k.kind === (ssh ? "ssh" : "token"));
  const reused = repos.find((r) => r.url === url.trim() && r.branch === (branch.trim() || "main"));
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
    if (manifest) return; // its apps come from the repo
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
  }, [cluster, ns, manifest]);
  useEffect(() => {
    if (!typed) load(); // a typed name is looked up when its field is left
  }, [cluster, ns, typed, manifest]); // eslint-disable-line react-hooks/exhaustive-deps

  const w = works?.find((x) => wkey(x) === work);
  const image = w?.containers.find((x) => x.name === container)?.image;
  useEffect(() => {
    if (w && !w.containers.some((x) => x.name === container)) setContainer(w.containers.length === 1 ? w.containers[0].name : "");
  }, [w, container]);
  useEffect(() => {
    if (!nameTouched) setName(work && c ? `${work.split("/")[1]} · ${c.name}` : "");
  }, [work, c, nameTouched]);

  const readRepo = async (path: string) => {
    if (!url.trim()) return setListErr("저장소 주소를 넣어 주세요.");
    if (!ns.trim()) return setListErr("네임스페이스를 먼저 골라 주세요.");
    setReading(true);
    setListErr("");
    try {
      const r = await api.post<KubeManifests>("/kube-manifests", { url: url.trim(), branch: branch.trim() || "main", key: reused ? "" : gitKey, path, namespace: ns.trim() });
      setFound(r);
      setFolder(r.path);
      setWorks(r.workloads);
      const only = r.workloads.length === 1 ? wkey(r.workloads[0]) : "";
      setWork((x) => (r.workloads.some((y) => wkey(y) === x) ? x : only));
      if (!r.workloads.length) setContainer("");
    } catch (e) {
      setListErr(errMsg(e));
    } finally {
      setReading(false);
    }
  };
  const forget = () => (setFound(null), setFolder(""), setWorks(null), setWork(""), setContainer(""), setListErr(""));

  const moveTo = (patch: () => void) => {
    patch();
    setFound(null);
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
        : manifest && !folder
          ? "저장소 읽기를 눌러 yaml이 있는 폴더를 골라 주세요."
        : manifest && found?.error
          ? "고른 폴더를 배포할 수 없어요. 위의 이유를 확인해 주세요."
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
      kube: { cluster, namespace: ns.trim(), kind, name: workload, container, timeout: Math.round(mins * 60), ...(manifest ? { mode: how, path: folder } : {}) } as KubeTarget,
      git: manifest ? { url: url.trim(), branch: branch.trim() || "main", key: reused ? "" : gitKey } : null,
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
      <PageHeader title={title} desc={manifest ? "저장소의 yaml 폴더를 골라요. 배포하면 이미지 버전을 넣어 클러스터에 적용하고 새 파드가 다 뜰 때까지 지켜봐요." : "클러스터에 떠 있는 앱을 골라요. 배포하면 이미지 버전을 바꾸고 새 파드가 다 뜰 때까지 지켜봐요."} />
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
          <Section no={1} title="배포할 앱" sub={manifest ? "저장소의 yaml에 있는 앱 중에 골라요. 아직 클러스터에 없어도 돼요." : "클러스터에서 지금 돌고 있는 것 중에 골라요."}>
            <Field label="배포 방법" hint={manifest ? "저장소의 yaml을 배포할 때마다 새로 읽어 적용해요. Secret과 클러스터 전체에 걸친 리소스는 받지 않아요." : "이미지 버전만 바꾸고 다른 설정은 건드리지 않아요."}>
              <Seg
                options={[
                  { value: "image", label: "이미지 버전만 바꾸기" },
                  { value: "manifest", label: "매니페스트 적용" },
                ]}
                value={how}
                onChange={(v) => (setHow(v as "image" | "manifest"), forget())}
              />
            </Field>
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
            {manifest && (
              <>
                <Field label="저장소 주소" htmlFor="kjUrl">
                  <RepoUrlInput id="kjUrl" value={url} onChange={(v) => (setUrl(v), forget())} repos={repos} onPick={(r) => (setUrl(r.url), setBranch(r.branch), forget())} />
                </Field>
                <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[minmax(0,1fr)_minmax(0,2fr)] gap-4">
                  <Field label="브랜치" htmlFor="kjBranch">
                    <Input id="kjBranch" mono value={branch} placeholder="main" autoComplete="off" spellCheck={false} onChange={(e) => (setBranch(e.target.value), forget())} />
                  </Field>
                  <Field
                    label={ssh ? "SSH 키" : "토큰"}
                    htmlFor="kjKey"
                    hint={reused ? `이미 연결된 저장소의 인증을 그대로 써요 · ${reused.auth}` : ssh ? "git@ 주소는 SSH 키가 필요해요" : "비공개 저장소면 읽기 토큰을 골라요"}
                    right={
                      !reused && (
                        <Button size="sm" variant="ghost" icon="plus" onClick={() => openModal((c) => <NewKeyModal onClose={c} />)}>
                          키 추가
                        </Button>
                      )
                    }
                  >
                    <Select id="kjKey" value={reused ? "" : gitKey} onChange={(e) => setGitKey(e.target.value)} disabled={!!reused}>
                      <option value="">{reused ? "연결된 저장소의 인증" : ssh ? "SSH 키를 골라 주세요" : "공개 저장소(키 없음)"}</option>
                      {!reused &&
                        keyOptions.map((k) => (
                          <option key={k.id} value={k.name}>
                            {k.name} · {k.type}
                          </option>
                        ))}
                    </Select>
                  </Field>
                </div>
                <div className="flex items-center gap-3 flex-wrap">
                  <Button icon="refresh" disabled={reading} onClick={() => readRepo(folder)}>
                    {reading ? "저장소 읽는 중…" : found ? "다시 읽기" : "저장소 읽기"}
                  </Button>
                  {found && (
                    <span className="text-muted text-[12.5px]">
                      커밋 <span className="font-mono">{found.commit}</span> · yaml 폴더 {found.folders.length}개
                    </span>
                  )}
                </div>
                {(found || folder) && (
                  <Field label="yaml 폴더" htmlFor="kjFolder" hint={found?.kustomize ? "kustomize 폴더예요. 배포할 때 kustomize로 만든 결과를 적용해요." : undefined}>
                    <Select id="kjFolder" value={folder} disabled={!found || reading} onChange={(e) => readRepo(e.target.value)}>
                      {[...new Set([folder, ...(found?.folders ?? [])])].map((f) => (
                        <option key={f} value={f}>
                          {f === "." ? "저장소 맨 위" : f}
                        </option>
                      ))}
                    </Select>
                  </Field>
                )}
                {found?.error ? (
                  <Banner tone="warn" icon="alert" title="이 폴더는 배포할 수 없어요">
                    {found.error.split(" / ").map((x) => (
                      <div key={x}>{x}</div>
                    ))}
                  </Banner>
                ) : (
                  found && (
                    <div className="flex flex-wrap gap-1.5" aria-label="적용할 리소스">
                      {found.objects.map((o) => (
                        <Chip key={wkey(o)} mono>
                          {o.kind} {o.name}
                        </Chip>
                      ))}
                    </div>
                  )
                )}
              </>
            )}
            {listErr && (
              <Banner tone="warn" icon="alert" title={manifest ? "저장소를 읽지 못했어요" : "앱 목록을 불러오지 못했어요"}>
                {listErr}{" "}
                <button type="button" className="text-accent hover:underline" onClick={() => (manifest ? readRepo(folder) : load())}>
                  다시 불러오기
                </button>
              </Banner>
            )}
            <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-4">
              <Field label="워크로드" htmlFor="kjWork" hint={manifest ? "배포가 끝났는지와 지금 버전을 이 앱으로 봐요. 같은 폴더의 다른 앱도 함께 적용하고 지켜봐요." : works && !works.length ? "이 네임스페이스에 Deployment나 StatefulSet이 없어요." : "Deployment와 StatefulSet이 보여요."}>
                <Select id="kjWork" value={work} disabled={!works?.length && !work} placeholder={loading ? "불러오는 중…" : "골라 주세요"} onChange={(e) => setWork(e.target.value)}>
                  {work && !w && <option value={work}>{work.replace("/", " · ")}</option>}
                  {(works ?? []).map((x) => (
                    <option key={wkey(x)} value={wkey(x)}>
                      {x.name} · {x.kind}
                      {manifest ? "" : ` · 준비 ${x.ready}/${x.want}`}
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
                {manifest ? "버전을 바꿀 이미지" : "지금 이미지"} <span className="font-mono text-fg break-all">{image.split("@")[0]}</span>
                {manifest && " · yaml에 적힌 태그 대신 배포할 때 고른 버전을 넣어요"}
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

const WHAT = { new: { text: "만들어짐", tone: "ok" }, changed: { text: "바뀜", tone: "warn" }, same: { text: "그대로", tone: "neutral" }, "": { text: "거절됨", tone: "bad" } } as const;

/** Before a deploy: the cluster says what it would change (a dry run), without changing it. */
function PreviewModal({ job, onClose }: { job: Job; onClose: () => void }) {
  const { confirm } = useRun();
  const tags = job.imageTags.map((t) => t.name).filter((t) => t !== "latest");
  const [tag, setTag] = useState(tags[0] ?? (job.tagNow !== "-" ? job.tagNow : ""));
  const [seen, setSeen] = useState<KubePreview | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    if (!tag) return;
    let live = true;
    setSeen(null);
    setErr("");
    api.post<KubePreview>(`/jobs/${job.id}/kube-preview`, { tag }).then(
      (r) => live && setSeen(r),
      (e) => live && setErr(errMsg(e)),
    );
    return () => {
      live = false;
    };
  }, [job.id, tag]);
  const refused = seen?.items.some((x) => x.error);
  return (
    <>
      <ModalHead title="배포하면 바뀌는 것" sub="클러스터에 물어보기만 하고 아무것도 바꾸지 않아요." onClose={onClose} border />
      <div className="flex-1 min-h-0 overflow-auto scroll-soft px-5 py-4 flex flex-col gap-4">
        <div className="flex items-center gap-3 flex-wrap">
          {tags.length ? (
            <Select aria-label="버전" className="w-[240px]" value={tag} onChange={(e) => setTag(e.target.value)}>
              {[...new Set([tag, ...tags])].map((t) => (
                <option key={t} value={t}>
                  {t}
                  {t === job.tagNow ? " (지금 버전)" : ""}
                </option>
              ))}
            </Select>
          ) : (
            <span className="text-muted">{tag || "아직 모은 버전이 없어요. 배포하기에서 태그를 직접 적으면 배포 로그에 바뀌는 것이 나와요."}</span>
          )}
          {seen && (
            <span className="text-[12.5px] text-muted">
              {seen.path} 폴더 · {seen.ref} · 커밋 <span className="font-mono">{seen.commit}</span>
            </span>
          )}
        </div>
        {err ? (
          <Banner tone="warn" icon="alert" title="이대로는 배포할 수 없어요">
            {err.split(" / ").map((x) => (
              <div key={x}>{x}</div>
            ))}
          </Banner>
        ) : !seen ? (
          tag && <Loading />
        ) : (
          <>
            {seen.note && <Banner tone="info" icon="info">{seen.note}</Banner>}
            <div className="rounded-xl border border-line divide-y divide-line">
              {seen.items.map((x) => (
                <div key={wkey(x)} className="flex items-start gap-3 px-4 py-3">
                  <span className="w-[84px] flex-none">
                    <Dot tone={WHAT[x.error ? "" : x.what].tone}>{WHAT[x.error ? "" : x.what].text}</Dot>
                  </span>
                  <span className="min-w-0 flex flex-col gap-1">
                    <span>
                      <span className="text-muted">{x.kind}</span> <span className="font-mono text-[12.5px]">{x.name}</span>
                    </span>
                    {x.error && <span className="text-[12.5px] text-bad break-words">{x.error}</span>}
                    {x.changes.map((c) => (
                      <span key={c} className="text-[12.5px] text-muted break-all">
                        {c}
                      </span>
                    ))}
                  </span>
                </div>
              ))}
            </div>
          </>
        )}
      </div>
      <ModalFoot between>
        <span className="text-[12px] text-muted">{refused ? "거절된 것이 있으면 아무것도 적용하지 않아요." : "값은 이미지와 파드 수만 보여 줘요. 폴더에서 빠진 리소스는 지우지 않아요."}</span>
        <span className="flex gap-2">
          <Button onClick={onClose}>닫기</Button>
          <Button variant="primary" icon="rocket" disabled={!seen || refused} onClick={() => (onClose(), confirm(job, { tag }))}>
            이 버전 배포하기
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}

/** The job page of a job that applies yaml: where it comes from, and what a deploy would change. */
export function ManifestCard({ job }: { job: Job }) {
  const { can, openModal } = useApp();
  return (
    <Card>
      <CardHeader title="매니페스트" sub="배포할 때마다 저장소를 새로 읽어 적용해요. 이전 배포는 그때 적용한 yaml로 되돌려요.">
        {can("run") && (
          <Button size="sm" icon="search" onClick={() => openModal((c) => <PreviewModal job={job} onClose={c} />, "wide")}>
            바뀌는 것 보기
          </Button>
        )}
      </CardHeader>
      <div className="px-5 py-4 flex items-center gap-2 flex-wrap text-[13px]">
        <span className="font-mono text-[12.5px] break-all">{job.playbook.url || "지워진 저장소"}</span>
        <Chip mono>{job.playbook.branch}</Chip>
        <span className="text-muted">
          <span className="font-mono text-fg">{job.kube!.path === "." ? "저장소 맨 위" : job.kube!.path}</span> 폴더
        </span>
      </div>
    </Card>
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
                  {toTag(job.tagNow)} 되돌리기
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
