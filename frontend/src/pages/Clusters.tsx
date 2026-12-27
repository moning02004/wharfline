import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, ApiError, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import type { Cluster, ClusterFound } from "../lib/types";
import { since, stamp } from "../lib/time";
import { MoreMenu } from "../components/Menu";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { Banner, Button, Card, CardHeader, Chip, Dot, Empty, ErrorText, Field, Hint, Input, KV, Loading, PageHeader, Select, Textarea } from "../components/ui";
import { copyText } from "../modals/ResourceModals";
import { ConfirmDelete } from "./Resources";

/*
 * 리소스 › 클러스터: the Kubernetes clusters jobs deploy to. A cluster is saved only after it answered,
 * and its kubeconfig is never shown again.
 */

const ENVS: [string, string][] = [
  ["production", "운영"],
  ["staging", "스테이징"],
  ["development", "개발"],
  ["other", "기타"],
];
const envName = (env: string) => ENVS.find(([v]) => v === env)?.[1] ?? env;

export function Clusters() {
  const { data } = useApi<Cluster[]>("/clusters", 30000);
  const { openModal, can, withSudo, refresh, toast } = useApp();
  const [testing, setTesting] = useState<string | null>(null);
  const manage = can("resources");
  if (!data) return <Loading />;

  const test = async (c: Cluster) => {
    setTesting(c.id);
    try {
      const r = await api.post<Cluster>(`/clusters/${c.id}/test`);
      refresh();
      toast(r.ok ? `${c.name}에 연결됐어요` : `${c.name}: ${r.error}`, r.ok ? "info" : "error");
    } catch (e) {
      toast(errMsg(e), "error");
    }
    setTesting(null);
  };
  const edit = (c?: Cluster) => openModal((close) => <ClusterModal cluster={c} onClose={close} />, "md");
  const del = (c: Cluster) =>
    openModal((close) => (
      <ConfirmDelete
        title="클러스터 삭제"
        action="삭제"
        onClose={close}
        onConfirm={() =>
          withSudo("클러스터 삭제", async () => {
            await api.del(`/clusters/${c.id}`);
            refresh();
            toast(`${c.name}을(를) 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">{c.name}</span>과(와) 저장된 접속 정보를 Wharfline에서 지워요. 클러스터에서 돌고 있는 것은 그대로예요.
      </ConfirmDelete>
    ));

  return (
    <>
      <PageHeader title="클러스터" desc="배포할 쿠버네티스 클러스터예요. 서버 묶음은 인벤토리에 있어요.">
        {manage && (
          <>
            <Button icon="shield" onClick={() => openModal((c) => <AccessExampleModal onClose={c} />, "wide")}>
              최소 권한 만들기
            </Button>
            <Button variant="primary" icon="plus" onClick={() => edit()}>
              클러스터 추가
            </Button>
          </>
        )}
      </PageHeader>
      {!data.length && (
        <Card>
          <Empty>
            아직 등록한 클러스터가 없어요.
            {manage ? " 클러스터를 추가하면 그 안의 앱을 새 버전으로 배포할 수 있어요." : " Owner나 Admin이 추가할 수 있어요."}
          </Empty>
        </Card>
      )}
      {data.map((c) => (
        <Card key={c.id}>
          <CardHeader
            title={
              <span className="inline-flex items-center gap-2 flex-wrap">
                {c.name}
                <Chip>{envName(c.env)}</Chip>
                <span className="font-normal">{c.ok ? <Dot tone="ok">연결됨</Dot> : <Dot tone="bad">연결 안 됨</Dot>}</span>
              </span>
            }
          >
            {manage && (
              <>
                <Button size="sm" icon="refresh" disabled={testing === c.id} onClick={() => test(c)}>
                  {testing === c.id ? "확인 중…" : "연결 테스트"}
                </Button>
                <MoreMenu
                  label={`${c.name} 메뉴`}
                  items={[
                    { label: "편집", icon: "edit", onClick: () => edit(c) },
                    { label: "삭제", icon: "trash", danger: true, disabled: c.jobs.length > 0, title: c.jobs.length ? "이 클러스터에 배포하는 작업이 있어요" : undefined, onClick: () => del(c) },
                  ]}
                />
              </>
            )}
          </CardHeader>
          <div className="px-5 py-4 flex flex-col gap-3">
            {!c.ok && (
              <Banner tone="warn" icon="alert" title={c.error}>
                연결되기 전까지 이 클러스터에는 배포하지 않아요. {c.seenAt ? `마지막 연결은 ${since(c.seenAt)}이에요.` : ""}
              </Banner>
            )}
            {c.broad && <BroadNote />}
            <KV
              labelWidth={110}
              items={[
                ["버전", <span className="font-mono text-[12.5px]">{c.version || "-"}</span>],
                ["노드", nodesText(c)],
                ["네임스페이스", <NamespaceList found={c} />, "!whitespace-normal"],
                ...(c.server ? ([["주소", <span className="font-mono text-[12.5px]">{c.server}</span>]] as [string, ReactNode][]) : []),
                [
                  "배포 작업",
                  c.jobs.length ? (
                    <span className="flex flex-wrap gap-x-3 gap-y-1">
                      {c.jobs.map((j) => (
                        <Link key={j.id} to={`/jobs/${j.id}`} className="text-accent hover:underline">
                          {j.name}
                        </Link>
                      ))}
                    </span>
                  ) : (
                    <span className="text-muted">없음</span>
                  ),
                  "!whitespace-normal",
                ],
                ["마지막 확인", <span title={stamp(c.checkedAt)}>{c.checkedAt ? since(c.checkedAt) : "-"}</span>],
              ]}
            />
          </div>
        </Card>
      ))}
    </>
  );
}

const nodesText = (f: ClusterFound) =>
  f.nodes == null ? (
    <span className="text-muted">볼 권한이 없어요 (배포에는 필요 없어요)</span>
  ) : f.nodesReady === f.nodes ? (
    `${f.nodes}대 모두 준비됨`
  ) : (
    <span className="text-warn">
      {f.nodes}대 중 {f.nodesReady}대 준비됨
    </span>
  );

/** The namespaces a deploy may go to; the rest only as a number. */
function NamespaceList({ found }: { found: ClusterFound }) {
  const all = found.namespaces ?? [];
  const ok = all.filter((n) => n.deploy);
  const rest = all.length - ok.length;
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      {ok.map((n) => (
        <Chip key={n.name} mono tone="ok">
          {n.name}
        </Chip>
      ))}
      {!ok.length && <span className="text-warn">배포할 수 있는 네임스페이스가 없어요</span>}
      {rest > 0 && (
        <span className="text-[12px] text-faint" title={all.filter((n) => !n.deploy).map((n) => n.name).join(", ")}>
          배포 권한이 없는 {rest}개 더
        </span>
      )}
    </span>
  );
}

const BroadNote = () => (
  <Banner tone="warn" icon="shield" title="관리자 권한으로 접속해요">
    Wharfline은 정해 준 네임스페이스에서 이미지만 바꾸면 돼요. &lsquo;최소 권한 만들기&rsquo;의 계정으로 바꾸면, 접속 정보가 새더라도 클러스터 전체가 위험해지지 않아요.
  </Banner>
);

/** Add or edit. 연결 테스트 shows what the login can do before it is saved; saving asks the cluster once more. */
function ClusterModal({ cluster, onClose }: { cluster?: Cluster; onClose: () => void }) {
  const { withSudo, refresh, toast, openModal } = useApp();
  const [name, setName] = useState(cluster?.name ?? "");
  const [env, setEnv] = useState(cluster?.env ?? "staging");
  const [text, setText] = useState("");
  const [found, setFound] = useState<(ClusterFound & { context: string; server: string }) | null>(null);
  const [busy, setBusy] = useState<"" | "test" | "save">("");
  const [err, setErr] = useState("");

  const test = async () => {
    setErr("");
    setFound(null);
    setBusy("test");
    try {
      setFound(await api.post("/clusters/test", { kubeconfig: text }));
    } catch (e) {
      setErr(errMsg(e));
    }
    setBusy("");
  };
  const save = () => {
    setErr("");
    if (!name.trim()) return setErr("이름을 적어 주세요.");
    if (!cluster && !text.trim()) return setErr("kubeconfig를 붙여 넣어 주세요.");
    withSudo(cluster ? "클러스터 수정" : "클러스터 추가", async () => {
      setBusy("save");
      try {
        const body = { name: name.trim(), env, kubeconfig: text };
        if (cluster) await api.put(`/clusters/${cluster.id}`, body);
        else await api.post("/clusters", body);
      } catch (e) {
        if (e instanceof ApiError && e.sudoRequired) throw e;
        return setErr(errMsg(e));
      } finally {
        setBusy("");
      }
      refresh();
      onClose();
      toast(cluster ? "클러스터를 고쳤어요" : `${name.trim()}을(를) 추가했어요`);
    });
  };

  return (
    <>
      <ModalHead title={cluster ? "클러스터 편집" : "클러스터 추가"} sub="연결을 확인한 뒤에 저장해요." onClose={onClose} />
      <ModalBody>
        <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-[minmax(0,2fr)_minmax(0,1fr)] gap-4">
          <Field label="이름" htmlFor="clName">
            <Input id="clName" mono autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder="shop-prod" />
          </Field>
          <Field label="환경" htmlFor="clEnv">
            <Select id="clEnv" value={env} onChange={(e) => setEnv(e.target.value)}>
              {ENVS.map(([v, l]) => (
                <option key={v} value={v}>
                  {l}
                </option>
              ))}
            </Select>
          </Field>
        </div>
        <Field
          label="접속 정보 (kubeconfig)"
          htmlFor="clConfig"
          hint={
            cluster
              ? "저장된 접속 정보는 다시 보여 주지 않아요. 바꿀 때만 붙여 넣으세요. 비워 두면 그대로 써요."
              : "암호화해서 저장하고, 저장한 뒤에는 다시 보여 주지 않아요."
          }
          right={
            <Button size="sm" variant="ghost" icon="shield" onClick={() => openModal((c) => <AccessExampleModal onClose={c} />, "wide")}>
              최소 권한 만들기
            </Button>
          }
        >
          <Textarea
            id="clConfig"
            rows={9}
            spellCheck={false}
            autoComplete="off"
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setFound(null);
            }}
            placeholder={cluster ? "저장됨 · 바꾸려면 붙여 넣으세요" : "apiVersion: v1\nkind: Config\nclusters: …"}
          />
        </Field>
        {found && (
          <div className="rounded-xl border border-line px-4 py-3 flex flex-col gap-3">
            <Dot tone="ok">연결됐어요</Dot>
            <KV
              labelWidth={110}
              items={[
                ["주소", <span className="font-mono text-[12.5px]">{found.server}</span>],
                ["버전", <span className="font-mono text-[12.5px]">{found.version}</span>],
                ["노드", nodesText(found)],
                ["네임스페이스", <NamespaceList found={found} />, "!whitespace-normal"],
              ]}
            />
            {found.broad && <BroadNote />}
          </div>
        )}
        <ErrorText>{err}</ErrorText>
        {err && <span className="text-[13px] text-bad">{err}</span>}
      </ModalBody>
      <ModalFoot between>
        <Button icon="refresh" disabled={!text.trim() || !!busy} onClick={test}>
          {busy === "test" ? "확인 중…" : "연결 테스트"}
        </Button>
        <span className="flex gap-2">
          <Button onClick={onClose}>취소</Button>
          <Button variant="primary" disabled={!!busy} onClick={save}>
            {busy === "save" ? "확인하고 저장 중…" : cluster ? "저장" : "추가"}
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}

/** The account with only the rights a deploy needs, and the commands that turn it into a kubeconfig. */
function AccessExampleModal({ onClose }: { onClose: () => void }) {
  const { data } = useApi<{ rbac: string; commands: string }>("/clusters/access-example");
  const { toast } = useApp();
  const block = (title: string, text: string) => (
    <div className="flex flex-col gap-1.5 min-w-0">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[13px] font-semibold">{title}</span>
        <Button size="sm" variant="ghost" icon="copy" onClick={() => copyText(text, toast)}>
          복사
        </Button>
      </div>
      <pre className="m-0 px-3.5 py-3 rounded-lg bg-surface-2 border border-line text-[12px] leading-relaxed font-mono overflow-x-auto scroll-soft">{text}</pre>
    </div>
  );
  return (
    <>
      <ModalHead title="최소 권한 만들기" sub="Wharfline 전용 계정을 만들어, 정한 네임스페이스에서 이미지를 바꾸는 권한만 줘요." onClose={onClose} />
      <ModalBody>
        <Hint>클러스터 관리자가 두 단계를 차례로 하면 돼요. 예제의 shop을 배포할 네임스페이스 이름으로 바꿔 주세요.</Hint>
        {data ? (
          <>
            {block("1. wharfline-rbac.yaml로 저장", data.rbac)}
            {block("2. 적용하고 kubeconfig 만들기", data.commands)}
          </>
        ) : (
          <Loading />
        )}
      </ModalBody>
    </>
  );
}
