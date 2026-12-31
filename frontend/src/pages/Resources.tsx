import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import type { Build, GitProvider, Image, ImageUsage, Inventory as Inv, Key, Registry, Repo , OpsEvent } from "../lib/types";
import { EditHostModal, EditInventoryModal, HostKeyModal, MoveHostModal, NewHostModal, NewImageModal, NewInventoryModal, NewKeyModal, NewRegistryModal, PubKeyModal, copyText } from "../modals/ResourceModals";
import { AgentSettingsModal, AgentState, AgentTokenModal, ConvertHostModal } from "../modals/AgentModals";
import { ServerHealth } from "../components/ServerHealth";
import { Icon } from "../components/Icon";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { NextStep } from "../components/NextStep";
import { Term } from "../components/Term";
import { Banner, Button, Card, CardHeader, cx, Chip, Dot, ErrorText, Field, Input, KV, Loading, PageHeader, Seg, Select, TableWrap, Textarea } from "../components/ui";
import { MoreMenu, type MenuItem } from "../components/Menu";
import { PROVIDER_NAME } from "../components/BuildBadge";
import { claudeSetupPrompt } from "../lib/claudeSetup";
import { since, stamp } from "../lib/time";

const Mono = ({ children }: { children: React.ReactNode }) => <span className="font-mono">{children}</span>;

/* ---------- registries ---------- */

function RegistryActions({ g }: { g: Registry }) {
  const { openModal, withSudo, refresh, toast } = useApp();
  const del = () =>
    openModal((c) => (
      <ConfirmDelete
        title="레지스트리 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("레지스트리 삭제", async () => {
            await api.del(`/registries/${g.id}`);
            refresh();
            toast(`${g.host}/${g.namespace} 레지스트리를 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">
          {g.host}/{g.namespace}
        </span>
        와(과) 저장된 토큰을 지워요.
        {g.imageCount > 0 && (
          <>
            {" "}
            이 레지스트리로 받던 이미지 {g.imageCount}개는 이제 로그인 없이 받거나(같은 주소에 다른 레지스트리가 있으면 그걸로) 받아요. 비공개 이미지라면 배포가 실패해요.
          </>
        )}
      </ConfirmDelete>
    ));
  return (
    <span className="inline-flex gap-1">
      <Button size="sm" variant="ghost" icon="edit" onClick={() => openModal((c) => <NewRegistryModal reg={g} onClose={c} />)}>
        편집
      </Button>
      <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label={`${g.host}/${g.namespace} 레지스트리 삭제`} title="레지스트리 삭제" onClick={del} />
    </span>
  );
}

export function Registries() {
  const { data } = useApi<{ registries: Registry[]; images: Image[] }>("/registries");
  const { openModal, can } = useApp();
  if (!data) return <Loading />;
  return (
    <>
      <PageHeader title={<Term k="registry">이미지 레지스트리</Term>} desc={<>비공개 <Term k="image" />를 받을 곳과, 배포에 쓰는 이미지예요.</>}>
        {can("resources") && (
          <Button variant="primary" icon="plus" onClick={() => openModal((c) => <NewRegistryModal onClose={c} />)}>
            레지스트리 추가
          </Button>
        )}
      </PageHeader>
      <Card>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>레지스트리</th>
                <th>주소</th>
                <th>계정</th>
                <th>인증</th>
                <th>이미지</th>
                {can("resources") && <th />}
              </tr>
            </thead>
            <tbody>
              {!data.registries.length && (
                <tr>
                  <td colSpan={can("resources") ? 6 : 5} className="text-center text-muted py-6 !whitespace-normal">
                    <NextStep title="등록한 레지스트리가 없어요">누구나 받을 수 있는 공개 이미지만 쓴다면 그대로 두어도 돼요. 회사 이미지처럼 로그인이 필요하면 레지스트리 추가를 눌러 주세요.</NextStep>
                  </td>
                </tr>
              )}
              {data.registries.map((g) => (
                <tr key={g.id}>
                  <td className="font-medium">{g.name}</td>
                  <td className="font-mono">
                    {g.host}/{g.namespace}
                  </td>
                  <td className="font-mono text-muted">{g.user}</td>
                  <td className="text-muted">{g.auth}</td>
                  <td className="tabular-nums">{g.imageCount}개</td>
                  {can("resources") && (
                    <td className="text-right">
                      <RegistryActions g={g} />
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      </Card>
      <ImagesCard images={data.images} registries={data.registries} />
    </>
  );
}

/** 웹훅: the address and secret Git hosts post CI builds and image pushes to. */
export function Webhooks() {
  const git = useApi<GitSettings>("/integrations/git").data;
  const [picked, setProvider] = useState<GitProvider | null>(null);
  const provider = picked ?? lastSeenProvider(git) ?? "gitea";
  return (
    <>
      <PageHeader title={<Term k="webhook" />} desc="CI 빌드와 새 이미지 알림을 받아요." />
      <GitCard settings={git} provider={provider} onProvider={setProvider} />
      <RecentBuildsCard />
      <StatusCheckCard />
    </>
  );
}

/** GET /api/hooks/status: someone who pushed asks whether it is built and deployed yet (often from a local Claude app). */
function StatusCheckCard() {
  const { toast } = useApp();
  const base = `${window.location.origin}/api/hooks/status`;
  const prompt = claudeSetupPrompt(base);
  return (
    <Card>
      <CardHeader title="배포 확인 주소" sub="push 한 커밋이 빌드되고 배포됐는지 알려 줘요" />
      <div className="grid grid-cols-[minmax(0,1fr)] lg:grid-cols-2 gap-x-8 gap-y-5 p-4">
        <div className="flex flex-col gap-3.5 min-w-0">
          <Field label="주소" hint="Wharfline 계정은 필요 없어요. 어느 Git 서버든 저장된 HTTPS git 로그인(Authorization 헤더)으로 그 저장소에 push할 수 있으면 돼요. 작업의 빌드 레포에 넣은 저장소만 확인할 수 있어요.">
            <div className="flex gap-1.5">
              <Input mono readOnly value={`${base}?repo=https://git.example.com/owner/name&sha=<커밋>&wait=50&after=`} aria-label="배포 확인 주소" />
              <Button icon="copy" onClick={() => copyText(base, toast)}>
                복사
              </Button>
            </div>
          </Field>
          <ul className="m-0 pl-5 flex flex-col gap-1.5 text-[12.5px] text-muted marker:text-faint">
            <li>
              <Mono>sha</Mono>는 커밋(앞 7자도 돼요), 없으면 <Mono>branch</Mono>의 최근 빌드, 둘 다 없으면 저장소의 최근 빌드를 봐요.
            </li>
            <li>
              <Mono>wait</Mono>(초, 최대 55)를 주면 상태가 바뀔 때까지 기다렸다가 답해요. <Mono>after</Mono>에 마지막으로 받은 <Mono>state</Mono>를 주면 그 사이에
              바뀐 상태를 놓치지 않아요(처음에는 빈 값).
            </li>
            <li>
              <Mono>state</Mono>: 빌드 소식 없음 <Mono>no_build</Mono> → 러너 대기 <Mono>build_queued</Mono> → 빌드 중 <Mono>building</Mono> → 배포 대기 <Mono>waiting_deploy</Mono> ·
              승인 대기 <Mono>waiting_approval</Mono> → 배포 중 <Mono>deploying</Mono> → 끝 <Mono>deployed</Mono>. 실패면{" "}
              <Mono>build_failed</Mono>·<Mono>deploy_failed</Mono>, 자동 배포할 작업이 없으면 <Mono>no_deploy</Mono>.
              다른 빌드로 대체됐으면 <Mono>superseded</Mono>(실패가 아니에요), 일부 이미지만 대체됐으면 <Mono>partly_deployed</Mono>이고
              무엇이 대신했는지는 <Mono>supersededBy</Mono>에 있어요.
            </li>
            <li>
              배포가 끝나면 그 작업의 <B>링크</B>(작업 편집 → 링크)를 <Mono>links</Mono>로 돌려줘요.
            </li>
          </ul>
        </div>
        <Field
          label="Claude에게 한 번 붙여 넣기"
          hint="프로젝트마다 관리자가 한 번만 하면 돼요. Claude가 CLAUDE.md와 확인용 스크립트를 만들어요. 다른 사람은 그 커밋을 받으면, push할 때마다 빌드중 → 배포 진행중 → 배포 완료와 링크를 차례로 봐요."
          right={
            <Button size="sm" icon="copy" onClick={() => copyText(prompt, toast)}>
              복사
            </Button>
          }
        >
          <pre className="m-0 max-h-[260px] overflow-auto scroll-soft rounded-md border border-line bg-surface-2 px-3 py-2.5 text-[11.5px] leading-[1.55] font-mono whitespace-pre-wrap break-all">
            {prompt}
          </pre>
        </Field>
      </div>
    </Card>
  );
}

const IMAGES_PER_PAGE = 20;

function ImagesCard({ images, registries }: { images: Image[]; registries: Registry[] }) {
  const { runAction, toast, openModal, can, withSudo, refresh } = useApp();
  const manage = can("resources");
  const [q, setQ] = useState("");
  const [registry, setRegistry] = useState(""); // a registry id, "none" (no saved registry) or "" (all)
  const [usage, setUsage] = useState(""); // "used", "unused" or "" (all)
  const [pageWanted, setPage] = useState(0);
  // Any filter change starts again from the first page.
  const filter = (set: (v: string) => void) => (e: { target: { value: string } }) => {
    set(e.target.value);
    setPage(0);
  };
  const needle = q.trim().toLowerCase();
  const shown = images.filter(
    (i) =>
      (!needle || i.ref.toLowerCase().includes(needle)) &&
      (!registry || (i.registry || "none") === registry) &&
      (!usage || (usage === "used") === i.usedBy.length > 0),
  );
  const pages = Math.max(1, Math.ceil(shown.length / IMAGES_PER_PAGE));
  const page = Math.min(pageWanted, pages - 1); // deleting the last row of the last page steps back
  const start = page * IMAGES_PER_PAGE;
  const rows = shown.slice(start, start + IMAGES_PER_PAGE);

  const delTag = (ref: string, tag: string) => runAction(() => api.del(`/images/tags?ref=${encodeURIComponent(ref)}&tag=${encodeURIComponent(tag)}`), `${tag} 태그를 지웠어요`);
  const showTags = (i: Image) => openModal((c) => <ImageTagsModal image={i} canDelete={manage} onDelete={delTag} onClose={c} />);
  const del = (i: Image) =>
    openModal((c) => (
      <ConfirmDelete
        title="이미지 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("이미지 삭제", async () => {
            await api.del(`/images?ref=${encodeURIComponent(i.ref)}`);
            refresh();
            toast(`${i.ref}을(를) 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">{i.ref}</span>와(과) 태그 {i.tags.length}개를 Wharfline에서 지워요. 레지스트리의 이미지는 그대로예요.
      </ConfirmDelete>
    ));

  const items = (i: Image): MenuItem[] => [
    ...(i.tags.length ? [{ label: `태그 ${i.tags.length}개`, icon: "list" as const, onClick: () => showTags(i) }] : []),
    ...(manage
      ? [
          { label: "삭제", icon: "trash" as const, danger: true, disabled: i.usedBy.length > 0, title: i.usedBy.length ? "배포 작업에서 쓰고 있어 지울 수 없어요" : undefined, onClick: () => del(i) },
        ]
      : []),
  ];

  return (
    <Card>
      <CardHeader title="이미지">
        {manage && (
          <Button size="sm" icon="plus" onClick={() => openModal((c) => <NewImageModal registries={registries} onClose={c} />)}>
            이미지 추가
          </Button>
        )}
      </CardHeader>
      {images.length > 0 && (
        <div className="flex items-center gap-2 flex-wrap px-5 py-3 border-b border-line">
          <Input aria-label="이미지 이름으로 거르기" placeholder="이미지 이름으로 거르기" className="max-w-[260px]" value={q} onChange={filter(setQ)} />
          <Select aria-label="레지스트리로 거르기" className="w-[220px]" value={registry} onChange={filter(setRegistry)}>
            <option value="">모든 레지스트리</option>
            {registries.map((g) => (
              <option key={g.id} value={g.id}>
                {`${g.host}/${g.namespace}`}
              </option>
            ))}
            <option value="none">등록 안 된 레지스트리</option>
          </Select>
          <Select aria-label="쓰는 작업으로 거르기" className="w-[160px]" value={usage} onChange={filter(setUsage)}>
            <option value="">사용 여부 전체</option>
            <option value="used">쓰는 작업 있음</option>
            <option value="unused">쓰는 작업 없음</option>
          </Select>
        </div>
      )}
      <TableWrap>
        <table className="tbl">
          <thead>
            <tr>
              <th>이미지</th>
              <th>최신 태그</th>
              <th>쓰는 작업</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {!rows.length && (
              <tr>
                <td colSpan={4} className="!text-center text-muted py-6">
                  {images.length ? "조건에 맞는 이미지가 없어요." : "아직 이미지가 없어요."}
                </td>
              </tr>
            )}
            {rows.map((i) => {
              const t = i.tags[0];
              return (
                <tr key={i.ref}>
                  <td className="font-mono">{i.ref}</td>
                  <td>
                    <span className="font-mono">{t?.name ?? "-"}</span> <span className="text-faint text-[12px]">{t?.pushed}</span>
                  </td>
                  <td>
                    {i.usedBy.length ? (
                      <button type="button" className="link text-fg" onClick={() => openModal((c) => <ImageUsageModal image={i} onClose={c} />, "md")}>
                        {i.usedBy.length}개
                      </button>
                    ) : (
                      <span className="text-faint">없음</span>
                    )}
                  </td>
                  <td className="text-right">{items(i).length > 0 && <MoreMenu items={items(i)} />}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </TableWrap>
      {shown.length > 0 && (
        <div className="flex items-center justify-end gap-2 px-5 py-3 border-t border-line text-[12.5px] text-muted tabular-nums">
          <span>
            {shown.length}개 중 {start + 1}–{start + rows.length}
          </span>
          {pages > 1 && (
            <>
              <Button size="sm" disabled={page === 0} onClick={() => setPage(page - 1)}>
                이전
              </Button>
              <span>
                {page + 1} / {pages}
              </span>
              <Button size="sm" disabled={page === pages - 1} onClick={() => setPage(page + 1)}>
                다음
              </Button>
            </>
          )}
        </div>
      )}
    </Card>
  );
}

/** Every tag Wharfline knows for an image, newest first; a wrong one (typo, test, removed from the registry) can be deleted. */
function ImageTagsModal({ image, canDelete, onDelete, onClose }: { image: Image; canDelete: boolean; onDelete: (ref: string, tag: string) => Promise<unknown>; onClose: () => void }) {
  const [tags, setTags] = useState(image.tags);
  return (
    <>
      <ModalHead title="이미지 태그" sub={image.ref} onClose={onClose} />
      <ModalBody>
        <div className="text-[12.5px] text-muted">
          Wharfline이 아는 태그예요. 실행할 때 고르는 목록과 latest가 가리키는 태그가 여기서 나와요. 레지스트리의 이미지는 지우지 않아요.
        </div>
        <div className="rounded-lg border border-line divide-y divide-line max-h-[360px] overflow-auto">
          {tags.map((t) => (
            <div key={t.name} className="flex items-center gap-2 px-3 py-2 text-[13px]">
              <span className="font-mono flex-1 truncate">{t.name}</span>
              <span className="text-faint text-[12px]">{t.pushed}</span>
              {canDelete && (
                <Button
                  size="sm"
                  variant="ghost"
                  iconOnly
                  icon="trash"
                  aria-label={`${t.name} 태그 삭제`}
                  title="태그 삭제"
                  onClick={async () => {
                    if ((await onDelete(image.ref, t.name)) !== false) setTags((x) => x.filter((y) => y.name !== t.name));
                  }}
                />
              )}
            </div>
          ))}
          {!tags.length && <div className="px-3 py-4 text-center text-muted text-[13px]">아는 태그가 없어요.</div>}
        </div>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>닫기</Button>
      </ModalFoot>
    </>
  );
}

interface GitSettings {
  path: string;
  secretSet: boolean;
  secretCreated: number | null;
  lastSeen: Record<GitProvider, number | null>;
}

/** The host that sent a build most recently, so the card opens on the guide people actually use. */
function lastSeenProvider(s: GitSettings | null | undefined): GitProvider | null {
  if (!s) return null;
  const seen = (Object.entries(s.lastSeen) as [GitProvider, number | null][]).filter(([, t]) => t);
  return seen.length ? seen.sort((a, b) => (b[1] ?? 0) - (a[1] ?? 0))[0][0] : null;
}

const B = ({ children }: { children: React.ReactNode }) => <b className="text-fg">{children}</b>;

/** Where to click on each host. The webhook address and secret are the same for all three. */
const GUIDE: Record<GitProvider, React.ReactNode[]> = {
  gitea: [
    <>이미지를 빌드하는 <B>저장소(또는 조직)의 설정 → 웹훅 → 웹훅 추가 → Gitea</B>를 고르세요. Forgejo도 같아요.</>,
    <><B>대상 URL</B>에 위 웹훅 주소, <B>HTTP 메서드</B>는 POST, <B>POST 콘텐츠 유형</B>은 <Mono>application/json</Mono>.</>,
    <><B>비밀</B>에 위에서 만든 비밀값을 넣어요.</>,
    <><B>트리거</B>는 "사용자 지정 이벤트"에서 <B>Workflow run</B>, <B>Workflow job</B>, <B>패키지</B>를 체크하고 저장해요.</>,
  ],
  github: [
    <>이미지를 빌드하는 <B>저장소(또는 조직)의 Settings → Webhooks → Add webhook</B>으로 가세요.</>,
    <><B>Payload URL</B>에 위 웹훅 주소, <B>Content type</B>은 <Mono>application/json</Mono>.</>,
    <><B>Secret</B>에 위에서 만든 비밀값을 넣어요.</>,
    <>"Let me select individual events"에서 <B>Workflow runs</B>, <B>Workflow jobs</B>, <B>Registry packages</B>를 체크해요. 이미지는 ghcr.io에 올라가고 저장소에 연결돼 있어야 태그 알림이 와요.</>,
  ],
  gitlab: [
    <>이미지를 빌드하는 <B>프로젝트의 Settings → Webhooks → Add new webhook</B>으로 가세요.</>,
    <><B>URL</B>에 위 웹훅 주소를 넣어요.</>,
    <><B>Secret token</B>에 위에서 만든 비밀값을 넣어요. GitLab은 서명 대신 이 값을 그대로 보내요.</>,
    <><B>Trigger</B>에서 <B>Pipeline events</B>와 <B>Job events</B>를 체크하고 저장해요.</>,
    <>GitLab은 이미지 푸시 알림이 없어서 <B>파이프라인 성공</B>으로 새 태그를 알아요. Git 태그 파이프라인은 그 태그, 기본 브랜치는 커밋 SHA 앞 8자리예요(레포의 <Mono>.gitlab-ci.yml</Mono>과 같은 규칙).</>,
  ],
};

function GitCard({ settings, provider, onProvider }: { settings: GitSettings | null | undefined; provider: GitProvider; onProvider: (p: GitProvider) => void }) {
  const { withSudo, openModal, refresh, toast, can } = useApp();
  const url = `${window.location.origin}${settings?.path ?? "/api/hooks/git"}`;
  const name = PROVIDER_NAME[provider];

  const makeSecret = () =>
    withSudo("Git 웹훅 비밀값 만들기", async () => {
      const r = await api.post<{ secret: string }>("/integrations/git/secret");
      refresh();
      openModal((c) => <SecretModal secret={r.secret} onClose={c} />);
    });

  return (
    <Card>
      <CardHeader title="Git 연동">
        {settings?.secretSet ? <Dot tone="ok">연결 준비됨</Dot> : <Dot tone="warn">비밀값 필요</Dot>}
      </CardHeader>
      <div className="grid grid-cols-[minmax(0,1fr)] lg:grid-cols-2 gap-x-8 gap-y-5 p-4">
        <div className="flex flex-col gap-3.5">
          <Field label="웹훅 주소 (세 곳 모두 같아요)">
            <div className="flex gap-1.5">
              <Input mono readOnly value={url} aria-label="웹훅 주소" />
              <Button icon="copy" onClick={() => copyText(url, toast)}>
                복사
              </Button>
            </div>
          </Field>
          <Field
            label="비밀값"
            hint={settings?.secretSet ? "새로 만들면 이전 값은 바로 쓸 수 없게 돼요. 연결한 Git 호스트 쪽 값도 같이 바꿔 주세요." : "Git 호스트가 보낸 요청인지 확인하는 키예요. 암호화해 저장하고 한 번만 보여줘요."}
          >
            <div className="flex items-center gap-2">
              <span className="text-muted">{settings?.secretSet ? `설정됨 · ${new Date((settings.secretCreated ?? 0) * 1000).toLocaleString("ko-KR")}` : "아직 없어요"}</span>
              {can("resources") && (
                <Button size="sm" icon="key" onClick={makeSecret}>
                  {settings?.secretSet ? "새로 만들기" : "비밀값 만들기"}
                </Button>
              )}
            </div>
          </Field>
        </div>
        <div className="flex flex-col gap-3 min-w-0">
          <div className="flex items-center gap-2.5 flex-wrap">
            <Seg<GitProvider>
              options={[
                { value: "gitea", label: "Gitea" },
                { value: "github", label: "GitHub" },
                { value: "gitlab", label: "GitLab" },
              ]}
              value={provider}
              onChange={onProvider}
            />
            {settings?.lastSeen[provider] ? (
              <span className="text-[12px] text-muted">마지막 수신 {new Date(settings.lastSeen[provider]! * 1000).toLocaleString("ko-KR")}</span>
            ) : (
              <span className="text-[12px] text-faint">아직 받은 이벤트 없음</span>
            )}
          </div>
          <ol className="m-0 pl-5 flex flex-col gap-2 text-[12.5px] text-muted marker:text-faint">
            {GUIDE[provider].map((step, i) => (
              <li key={`${provider}-${i}`}>{step}</li>
            ))}
            <li>
              <B>빌드 레포</B>는 이미지를 푸시할 때 저절로 연결돼요. 푸시 알림에 레포가 없어서 연결되지 않은 이미지만 작업 편집 → 설정에서 한 번 골라 주세요.
              자동 배포를 켜 두면 새 이미지가 올라오고 <B>그 빌드가 성공했을 때</B> 한 번에 배포돼요. 빌드가 끝났는지 알려면 빌드 전체의 시작·완료
              이벤트(Workflow run)를 꼭 켜 주세요.
            </li>
            <li className="text-faint">
              {name} 서버가 이 주소로 접속할 수 있어야 해요(localhost는 안 돼요).{" "}
              {provider === "gitea" ? "사설망이면 Gitea에서 Wharfline 주소가 보이게 해 주세요." : `${name}.com을 쓰면 Wharfline이 인터넷에서 보여야 해요. 사내 ${name}면 사설망 주소도 돼요.`}
            </li>
          </ol>
        </div>
      </div>
    </Card>
  );
}

const BUILDS_SHOWN = 10;

/** 최근 빌드: running ones first (however long ago they were heard of), then the latest. Each row says which repo
 *  (links to it), which action run (links to the run) and which images it pushed. */
function RecentBuildsCard() {
  const { openModal, can } = useApp();
  const [poll, setPoll] = useState(0);
  const [all, setAll] = useState(false);
  const builds = useApi<Build[]>("/builds", poll).data;
  useEffect(() => {
    setPoll(builds?.some((b) => b.active) ? 3000 : 0);
  }, [builds]);
  const list = builds ?? [];
  const rows = all ? list : list.slice(0, Math.max(BUILDS_SHOWN, list.filter((b) => b.active).length));
  const endBuild = (b: Build) => openModal((c) => <EndBuildModal build={b} onClose={c} />);
  const open = (url: string) => window.open(url, "_blank", "noopener,noreferrer");
  // Every row has a menu; 상태 바꾸기 only while the build is still going (an ended one cannot change).
  const buildMenu = (b: Build): MenuItem[] => [
    { label: "액션 실행 보기", icon: "external", onClick: () => b.url && open(b.url), disabled: !b.url, title: b.url ? undefined : "Git 호스트 주소를 받지 못했어요" },
    { label: "레포 열기", icon: "git", onClick: () => b.repoUrl && open(b.repoUrl), disabled: !b.repoUrl, title: b.repoUrl ? undefined : "Git 호스트 주소를 받지 못했어요" },
    ...(b.sha ? [{ label: "커밋 복사", icon: "copy" as const, onClick: () => void navigator.clipboard?.writeText(b.sha!) }] : []),
    ...(b.active && can("resources") ? [{ label: "상태 바꾸기", icon: "edit" as const, onClick: () => endBuild(b) }] : []),
  ];
  return (
    <Card>
      <CardHeader title="최근 빌드" sub="웹훅으로 받은 CI 실행이에요. 레포나 액션을 누르면 Git 호스트에서 열려요." />
      <TableWrap>
        <table className="tbl">
          <thead>
            <tr>
              <th>레포</th>
              <th>액션</th>
              <th>이미지</th>
              <th>상태</th>
              <th className="w-px" />
            </tr>
          </thead>
          <tbody>
            {!builds && (
              <tr>
                <td colSpan={5}>
                  <Loading />
                </td>
              </tr>
            )}
            {builds && !list.length && (
              <tr>
                <td colSpan={5} className="!text-center text-muted py-6">
                  아직 받은 빌드가 없어요.
                </td>
              </tr>
            )}
            {rows.map((b) => (
              <tr key={b.id}>
                <td className="min-w-0 max-w-[280px]">
                  {b.repoUrl ? (
                    <a href={b.repoUrl} target="_blank" rel="noreferrer" className="link font-mono text-fg truncate block" title={`${b.repoUrl} 열기`}>
                      {b.repo}
                    </a>
                  ) : (
                    <span className="font-mono truncate block">{b.repo}</span>
                  )}
                  <div className="text-faint text-[11.5px] mt-0.5 truncate">
                    {PROVIDER_NAME[b.provider]}
                    {b.branch && ` · ${b.branch}`}
                    {b.sha && <span className="font-mono"> · {b.sha.slice(0, 7)}</span>}
                  </div>
                </td>
                <td className="min-w-0 max-w-[340px]">
                  {b.url ? (
                    <a href={b.url} target="_blank" rel="noreferrer" className="link text-fg truncate block" title="Git 호스트에서 이 실행 보기">
                      {b.workflow || "빌드"} #{b.runNumber ?? b.runId}
                    </a>
                  ) : (
                    <span className="truncate block">
                      {b.workflow || "빌드"} #{b.runNumber ?? b.runId}
                    </span>
                  )}
                  <div className="text-faint text-[11.5px] mt-0.5 truncate" title={b.title}>
                    {b.active ? b.step ?? "대기" : b.title || "-"}
                  </div>
                </td>
                <td className="min-w-0">
                  <BuildImages b={b} />
                </td>
                <td className="whitespace-nowrap">
                  <StatusPillForBuild b={b} />
                  <div className="text-faint text-[11.5px] mt-0.5" title={`${b.active ? "마지막 소식" : "끝난 시각"} ${stamp(b.updatedAt)}`}>
                    {since(b.updatedAt)}
                  </div>
                </td>
                <td className="text-right">
                  <MoreMenu label={`#${b.runNumber ?? b.runId} 빌드 메뉴`} items={buildMenu(b)} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </TableWrap>
      {list.length > rows.length && (
        <div className="flex justify-end px-5 py-3 border-t border-line">
          <Button size="sm" variant="ghost" onClick={() => setAll(true)}>
            모두 보기 ({list.length})
          </Button>
        </div>
      )}
    </Card>
  );
}

/** The images a build pushed, as name:tag (full address on hover). Only its tag when no registered image took it. */
function BuildImages({ b }: { b: Build }) {
  const pushed = b.pushed ?? [];
  if (!pushed.length) return b.tag ? <Chip mono>{b.tag}</Chip> : <span className="text-faint">-</span>;
  return (
    <div className="flex flex-wrap gap-1">
      {pushed.map((x) => (
        <span key={`${x.image}:${x.tag}`} title={`${x.image}:${x.tag}`}>
          <Chip mono>
            {x.image.split("/").pop()}:{x.tag}
          </Chip>
        </span>
      ))}
    </div>
  );
}

function StatusPillForBuild({ b }: { b: Build }) {
  if (b.active) return <Dot tone="accent" pulse>{b.status === "queued" ? "대기" : "빌드 중"}</Dot>;
  if (b.status === "success") return <Dot tone="ok">성공</Dot>;
  if (b.status === "failure") return <Dot tone="bad">실패</Dot>;
  return <Dot>{b.status === "cancelled" ? "취소" : "건너뜀"}</Dot>;
}

/** A build left 빌드 중 (its end never came, or came out of order) is ended by hand: 취소 or 실패. Nothing deploys. */
function EndBuildModal({ build: b, onClose }: { build: Build; onClose: () => void }) {
  const { runAction, refresh } = useApp();
  const [status, setStatus] = useState<"cancelled" | "failure">("cancelled");
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    const ok = await runAction(() => api.post(`/builds/${b.id}/end`, { status }), `#${b.runNumber ?? b.runId} 빌드를 ${status === "cancelled" ? "취소" : "실패"}로 바꿨어요`);
    setBusy(false);
    if (ok) {
      refresh();
      onClose();
    }
  };
  return (
    <>
      <ModalHead title="빌드 상태 바꾸기" sub={`${b.repo} #${b.runNumber ?? b.runId}${b.workflow ? ` · ${b.workflow}` : ""}`} onClose={onClose} />
      <ModalBody>
        <KV
          items={[
            ["지금", b.status === "queued" ? "대기" : "빌드 중"],
            ["마지막 소식", `${since(b.updatedAt)} · ${stamp(b.updatedAt)}`],
          ]}
        />
        <Field label="바꿀 상태">
          <Seg<"cancelled" | "failure">
            options={[
              { value: "cancelled", label: "취소" },
              { value: "failure", label: "실패" },
            ]}
            value={status}
            onChange={setStatus}
          />
        </Field>
        <Banner icon="info">
          Git 호스트에서 이미 끝났는데 끝났다는 소식이 오지 않아 '빌드 중'으로 남은 빌드를 정리해요. 이 빌드가 올린 이미지는 배포하지 않아요. 나중에 Git 호스트가 이 빌드 소식을 보내면 그게 우선해요. 아직 돌고 있으면 다시 '빌드 중'이 되고, 성공으로 끝나면 평소처럼 배포돼요.
          {b.url && (
            <>
              {" "}
              <a href={b.url} target="_blank" rel="noreferrer" className="underline">
                Git 호스트에서 보기
              </a>
            </>
          )}
        </Banner>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>닫기</Button>
        <Button variant="primary" disabled={busy} onClick={save}>
          바꾸기
        </Button>
      </ModalFoot>
    </>
  );
}

function SecretModal({ secret, onClose }: { secret: string; onClose: () => void }) {
  const { toast } = useApp();
  return (
    <>
      <ModalHead title="웹훅 비밀값" sub="이 창을 닫으면 다시 볼 수 없어요. 웹훅의 비밀값 칸(Gitea '비밀', GitHub 'Secret', GitLab 'Secret token')에 넣어 주세요." onClose={onClose} />
      <ModalBody>
        <div className="flex gap-1.5">
          <Input mono readOnly value={secret} aria-label="비밀값" />
          <Button icon="copy" onClick={() => copyText(secret, toast)}>
            복사
          </Button>
        </div>
        <Banner icon="lock">봉투 암호화로 저장돼요. 잃어버리면 새로 만들고 Git 호스트 쪽 값도 바꾸면 돼요.</Banner>
      </ModalBody>
      <ModalFoot>
        <Button variant="primary" onClick={onClose}>
          넣었어요
        </Button>
      </ModalFoot>
    </>
  );
}

/* ---------- repos ---------- */

export function Repos() {
  const { data } = useApi<Repo[]>("/repos");
  const { openModal, can, withSudo, refresh, toast } = useApp();
  const manage = can("resources");
  if (!data) return <Loading />;
  const del = (r: Repo) =>
    openModal((c) => (
      <ConfirmDelete
        title="플레이북 레포 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("플레이북 레포 삭제", async () => {
            await api.del(`/repos/${r.id}`);
            refresh();
            toast(`${r.name}을(를) 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">{r.name}</span> ({r.branch})을(를) Wharfline에서 지워요. Git 저장소와 키 저장소의 키는 그대로예요.
      </ConfirmDelete>
    ));
  const builtin = data.find((r) => r.kind === "builtin");
  const repos = data.filter((r) => r.kind !== "builtin");
  return (
    <>
      <PageHeader
        title={
          <>
            <Term k="playbook" /> <Term k="repo" />
          </>
        }
        desc={
          <>
            배포 작업이 쓰는 Ansible 플레이북 저장소예요. 작업을 만들 때 저절로 들어와요.
          </>
        }
      />
      {builtin && (
        <Card>
          <div className="flex items-start gap-3 p-4">
            <span className="flex-none grid place-items-center size-9 rounded-lg bg-accent-soft text-accent">
              <Icon name="box" className="size-[18px]" />
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 flex-wrap">
                <b className="font-semibold">Wharfline 기본 플레이북</b>
                <Chip tone="accent">늘 있어요</Chip>
              </div>
              <div className="text-muted text-[13px] mt-0.5">
                <Mono>container.yml</Mono>: 이미지 하나를 <Mono>.env</Mono>와 함께 컨테이너로 띄워요. 플레이북이 없으면 배포 작업에서 이걸 고르세요.
              </div>
              <UsedBy items={builtin.usedBy} className="mt-2" />
            </div>
          </div>
        </Card>
      )}
      <Card>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>레포</th>
                <th>브랜치</th>
                <th>인증</th>
                <th>쓰는 작업</th>
                {manage && <th />}
              </tr>
            </thead>
            <tbody>
              {!repos.length && (
                <tr>
                  <td colSpan={manage ? 5 : 4} className="text-center text-muted py-6 !whitespace-normal">
                    <NextStep title="아직 레포가 없어요">여기서 할 일은 없어요. 배포 작업을 만들 때 플레이북의 Git 주소를 넣으면 저절로 생겨요.</NextStep>
                  </td>
                </tr>
              )}
              {repos.map((r) => (
                <tr key={r.name}>
                  <td>
                    <div className="font-mono font-medium">{r.name}</div>
                    <div className="font-mono text-[12px] text-muted">
                      {r.kind === "local" && <Chip className="mr-1.5">서버 경로</Chip>}
                      {r.url}
                    </div>
                  </td>
                  <td className="font-mono">{r.branch}</td>
                  <td className="text-muted">{r.auth}</td>
                  <td>
                    <UsedBy items={r.usedBy} />
                  </td>
                  {manage && (
                    <td className="text-right">
                      {r.kind === "git" && (
                        <span className="inline-flex gap-1">
                          <Button size="sm" variant="ghost" icon="key" onClick={() => openModal((c) => <RepoKeyModal repo={r} onClose={c} />)}>
                            키 바꾸기
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            iconOnly
                            icon="trash"
                            aria-label={`${r.name} 레포 삭제`}
                            title={r.usedBy.length ? "배포 작업에서 쓰고 있어 지울 수 없어요" : "레포 삭제"}
                            disabled={r.usedBy.length > 0}
                            onClick={() => del(r)}
                          />
                        </span>
                      )}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      </Card>
      <Banner icon="shield" title="플레이북에 넘기는 변수는 정해져 있어요">
        <Mono>image</Mono>, <Mono>image_tag</Mono>, <Mono>image_ref</Mono>, <Mono>env_file</Mono>, <Mono>app_name</Mono>만 넘겨요. 이미지나 환경 변수가 없는 작업이면 그 변수는 빠져요. 화면에서 extra-vars나 임의 명령은 넣을 수 없어요.
      </Banner>
    </>
  );
}

/** Pick another SSH key or access token for a repo, e.g. after the old token was revoked on the Git host. */
function RepoKeyModal({ repo, onClose }: { repo: Repo; onClose: () => void }) {
  const { openModal, withSudo, refresh, toast } = useApp();
  const ssh = /^(git@|ssh:\/\/)/.test(repo.url);
  const keys = (useApi<Key[]>("/keys").data ?? []).filter((k) => k.kind === (ssh ? "ssh" : "token"));
  const current = repo.auth.includes(" · ") ? repo.auth.split(" · ").slice(1).join(" · ") : "";
  const [key, setKey] = useState(current);
  const [err, setErr] = useState("");

  const save = () =>
    withSudo("플레이북 레포 키 변경", async () => {
      setErr("");
      try {
        await api.put(`/repos/${repo.id}/key`, { key });
        refresh();
        toast(`${repo.name}의 인증을 바꿨어요`);
        onClose();
      } catch (e) {
        setErr(errMsg(e));
      }
    });

  return (
    <>
      <ModalHead title="레포 키 바꾸기" sub={`${repo.url} · ${repo.branch}`} onClose={onClose} />
      <ModalBody>
        <Field
          label={ssh ? "SSH 키" : "액세스 토큰"}
          htmlFor="rKey"
          hint={ssh ? "저장소에 읽기 권한이 있는 배포 키를 골라 주세요." : "Git 호스트에서 토큰을 새로 만들었다면 먼저 키 저장소에 넣고 골라 주세요."}
          right={
            <Button size="sm" variant="ghost" icon="plus" onClick={() => openModal((c) => <NewKeyModal onClose={c} onCreated={(k) => setKey(k.name)} />)}>
              {ssh ? "키 추가" : "토큰 추가"}
            </Button>
          }
        >
          <Select id="rKey" value={key} onChange={(e) => setKey(e.target.value)}>
            {!ssh && <option value="">공개 저장소(키 없음)</option>}
            {ssh && !key && <option value="">키를 골라 주세요</option>}
            {keys.map((k) => (
              <option key={k.id} value={k.name}>
                {k.name} · {k.type}
              </option>
            ))}
          </Select>
        </Field>
        <ErrorText>{err}</ErrorText>
        <Banner icon="git" title="이 레포를 쓰는 작업 모두에 적용돼요">
          {repo.usedBy.length ? repo.usedBy.map((u) => u.job).join(", ") : "아직 쓰는 작업이 없어요."}
        </Banner>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>취소</Button>
        <Button variant="primary" disabled={(ssh && !key) || key === current} onClick={save}>
          저장
        </Button>
      </ModalFoot>
    </>
  );
}

function UsedBy({ items, className }: { items: { job: string; path: string }[]; className?: string }) {
  if (!items.length) return <span className={`text-faint ${className ?? ""}`}>아직 없음</span>;
  return (
    <span className={`flex flex-wrap gap-1.5 ${className ?? ""}`}>
      {items.map((u) => (
        <Chip key={`${u.job}|${u.path}`}>
          {u.job} · <span className="font-mono text-[11px]">{u.path}</span>
        </Chip>
      ))}
    </span>
  );
}

/** Where an image is used: each job, how it names the image, the version running now, and auto-deploy. */
function ImageUsageModal({ image, onClose }: { image: Image; onClose: () => void }) {
  const usage = image.usage ?? [];
  const how = (u: ImageUsage) =>
    u.role === "main" ? (
      "메인 이미지"
    ) : u.role === "var" ? (
      <span className="font-mono">{"${" + u.var + "}"}</span>
    ) : (
      <>
        파일에 고정 <span className="font-mono">:{u.literal}</span>
      </>
    );
  const hook = (u: ImageUsage) =>
    !u.hook ? <span className="text-faint">꺼짐</span> : u.hookRule === "any" ? "모든 태그" : u.hookRule === "date" ? "날짜 태그" : u.hookRule.startsWith("re:") ? <span className="font-mono">{u.hookRule.slice(3)}</span> : <>v로 시작</>;
  return (
    <>
      <ModalHead title="쓰는 작업" sub={image.ref} onClose={onClose} />
      <ModalBody>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>작업</th>
                <th>쓰는 방식</th>
                <th>지금 버전</th>
                <th>대상</th>
                <th>자동 배포</th>
              </tr>
            </thead>
            <tbody>
              {usage.map((u, ix) => (
                <tr key={u.jobId + ix}>
                  <td className="font-medium">
                    <Link to="/jobs" className="link" onClick={onClose}>
                      {u.job}
                    </Link>
                  </td>
                  <td className="text-[12.5px]">{how(u)}</td>
                  <td className="font-mono text-[12.5px]">{u.role === "fixed" ? u.literal : u.tagNow && u.tagNow !== "-" ? u.tagNow : <span className="font-sans text-faint">배포 전</span>}</td>
                  <td className="text-[12.5px]">
                    {u.inventory}
                    {u.targets.length ? <span className="text-muted"> · {u.targets.join(", ")}</span> : null}
                  </td>
                  <td className="text-[12.5px]">{hook(u)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      </ModalBody>
      <ModalFoot>
        <Button variant="primary" onClick={onClose}>
          닫기
        </Button>
      </ModalFoot>
    </>
  );
}

/* ---------- inventory ---------- */

/** Asks before deleting; the password re-check follows. */
export function ConfirmDelete({ title, children, action, onConfirm, onClose }: { title: string; children: React.ReactNode; action: string; onConfirm: () => void; onClose: () => void }) {
  return (
    <>
      <ModalHead title={title} onClose={onClose} />
      <ModalBody>
        <div className="text-[13.5px] leading-relaxed">{children}</div>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>취소</Button>
        <Button
          variant="danger"
          onClick={() => {
            onClose();
            onConfirm();
          }}
        >
          {action}
        </Button>
      </ModalFoot>
    </>
  );
}

export function Inventory() {
  const { data } = useApi<Inv[]>("/inventory");
  const { data: events } = useApi<OpsEvent[]>("/ops/events");
  const { openModal, toast, can, withSudo, refresh } = useApp();
  const manage = can("resources");
  const [pinging, setPinging] = useState<string | null>(null);
  // Dragging a server row onto another inventory's card moves it there.
  const [drag, setDrag] = useState<{ inv: string; ix: number } | null>(null);
  const [over, setOver] = useState<string | null>(null);
  if (!data) return <Loading />;

  const askMove = (from: Inv, ix: number, to?: Inv) =>
    openModal((c) => <MoveHostModal from={from} ix={ix} all={data} to={to} onClose={c} />, "md");
  const canDrag = manage && data.length > 1;

  const ping = async (inv: Inv) => {
    setPinging(inv.id);
    try {
      const r = await api.post<{ total: number; ok: number; hosts: { name: string; ok: boolean; error: string | null }[] }>(`/inventory/${inv.id}/ping`);
      refresh();
      const bad = r.hosts.filter((h) => !h.ok);
      if (!bad.length) toast(`${inv.name}: ${r.total}대 모두 연결됐어요`);
      else toast(`${inv.name}: ${r.total}대 중 ${bad.length}대 실패 · ${bad.map((h) => `${h.name}: ${h.error ?? "연결 안 됨"}`).join(" / ")}`, "error");
    } catch (e) {
      toast(errMsg(e));
    }
    setPinging(null);
  };

  const delInventory = (inv: Inv) =>
    openModal((c) => (
      <ConfirmDelete
        title="인벤토리 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("인벤토리 삭제", async () => {
            await api.del(`/inventory/${inv.id}`);
            refresh();
            toast(`${inv.name}을(를) 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">{inv.name}</span>
        {inv.hosts.length ? `과(와) 서버 ${inv.hosts.length}대를 Wharfline에서 지워요.` : "을(를) 지워요."} 서버 자체와 서버에 넣은 키는 그대로예요.
      </ConfirmDelete>
    ));

  const delHost = (inv: Inv, ix: number) => {
    const h = inv.hosts[ix];
    openModal((c) => (
      <ConfirmDelete
        title="서버 삭제"
        action="삭제"
        onClose={c}
        onConfirm={() =>
          withSudo("서버 삭제", async () => {
            await api.del(`/inventory/${inv.id}/hosts/${ix}`);
            refresh();
            toast(`${h.name}을(를) 지웠어요`);
          })
        }
      >
        <span className="font-mono font-medium">{h.name}</span> ({h.ip || "주소 대기"})을(를) {inv.name}에서 지워요. 이 서버의 <span className="font-mono">{h.group}</span> 그룹에 배포하는 작업은 이제 이 서버에 배포하지
        않아요. {h.mode === "agent" && <>서버의 에이전트는 연결을 거부당해요. 서버에서 <span className="font-mono">docker rm -f wharfline-agent</span>로 지워 주세요.</>}
      </ConfirmDelete>
    ));
  };

  return (
    <>
      <PageHeader
        title={<Term k="inventory" />}
        desc={
          <>
            배포할 서버 묶음이에요. 서버마다 <Term k="agent" />가 연결돼 있어야 배포할 수 있어요.
          </>
        }
      >
        {manage && (
          <>
            <Button icon="server" onClick={() => openModal((c) => <AgentSettingsModal onClose={c} />)}>
              에이전트 설정
            </Button>
            <Button variant="primary" icon="plus" onClick={() => openModal((c) => <NewInventoryModal onClose={c} />)}>
              인벤토리 추가
            </Button>
          </>
        )}
      </PageHeader>
      {(() => {
        const ssh = data.flatMap((i) => i.hosts).filter((h) => h.mode === "ssh").length;
        const pending = data.flatMap((i) => i.hosts).filter((h) => h.mode === "pending").length;
        if (!ssh && !pending) return null;
        return (
          <Banner tone="warn" icon="alert" title={`배포에서 빠지는 서버 ${ssh + pending}대`}>
            {ssh > 0 && <>{ssh}대는 아직 SSH 방식이에요. 각 줄의 <b className="text-fg">에이전트로 전환</b>을 누르면 다음 배포부터 들어가요. </>}
            {pending > 0 && <>{pending}대는 에이전트 등록을 기다리고 있어요 (서버에서 설치 명령을 실행했는지 확인해 주세요).</>}
          </Banner>
        );
      })()}
      {!data.length && (
        <Card>
          <NextStep
            title="아직 서버가 없어요"
            action={
              manage && (
                <Button variant="primary" icon="plus" onClick={() => openModal((c) => <NewInventoryModal onClose={c} />)}>
                  인벤토리 추가
                </Button>
              )
            }
          >
            먼저 서버 묶음을 하나 만들고, 그 안에 서버를 추가해 주세요. 서버에서 명령 한 줄을 실행하면 연결돼요.
          </NextStep>
        </Card>
      )}
      {data.map((inv) => {
        const sharedWith = data.filter((o) => o.id !== inv.id && o.key === inv.key).map((o) => o.name);
        return (
          <div
            key={inv.id}
            onDragOver={(e) => {
              if (!drag || drag.inv === inv.id) return;
              e.preventDefault();
              e.dataTransfer.dropEffect = "move";
              if (over !== inv.id) setOver(inv.id);
            }}
            onDragLeave={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node)) setOver((o) => (o === inv.id ? null : o));
            }}
            onDrop={(e) => {
              e.preventDefault();
              const from = drag && data.find((i) => i.id === drag.inv);
              setOver(null);
              setDrag(null);
              if (from && drag && from.id !== inv.id) askMove(from, drag.ix, inv);
            }}
            className={cx(
              "relative rounded-[18px] transition-[box-shadow,transform] duration-150",
              over === inv.id && "ring-2 ring-accent ring-offset-2 ring-offset-canvas scale-[1.005]",
              drag && drag.inv !== inv.id && over !== inv.id && "outline-2 outline-dashed outline-accent/40 outline-offset-2",
            )}
          >
            {/* While dragging: a tinted layer over the cards a server can go to */}
            {drag && drag.inv !== inv.id && (
              <div
                className={cx(
                  "absolute inset-0 z-10 rounded-[18px] pointer-events-none grid place-items-center transition-colors",
                  over === inv.id ? "bg-accent/12" : "bg-accent/[.04]",
                )}
              >
                {over === inv.id && (
                  <span className="rounded-full bg-accent text-white text-[12.5px] font-semibold px-3.5 py-1.5 shadow-lift">{inv.name}(으)로 옮기기</span>
                )}
              </div>
            )}
          <Card>
            <CardHeader
              title={
                <span className="flex items-center gap-2 flex-wrap">
                  {inv.name}
                  <span className="inline-flex items-center gap-1 text-xs text-muted font-mono font-normal" title="실행 계정">
                    <Icon name="users" className="size-[13px]" />
                    {inv.user}
                  </span>
                  {inv.key && (
                    <span className="inline-flex items-center gap-1 text-xs text-muted font-mono font-normal" title="SSH 키 (전환 전 서버용)">
                      <Icon name="key" className="size-[13px]" />
                      {inv.key}
                    </span>
                  )}
                  {inv.key && sharedWith.length > 0 && <SharedKeyChip others={sharedWith} />}
                </span>
              }
            >
              {manage && (
                <div className="flex items-center gap-1.5">
                  <Button size="sm" icon="plus" onClick={() => openModal((c) => <NewHostModal inventory={inv} onClose={c} />)}>
                    서버 추가
                  </Button>
                  <Button size="sm" icon="refresh" disabled={pinging === inv.id || !inv.hosts.length} onClick={() => ping(inv)}>
                    {pinging === inv.id ? "확인 중…" : "연결 테스트"}
                  </Button>
                  <MoreMenu
                    label={`${inv.name} 인벤토리 메뉴`}
                    items={[
                      { label: "수정", icon: "edit", onClick: () => openModal((c) => <EditInventoryModal inventory={inv} onClose={c} />) },
                      { label: "삭제", icon: "trash", danger: true, onClick: () => delInventory(inv) },
                    ]}
                  />
                </div>
              )}
            </CardHeader>
            <TableWrap>
              <table className="tbl">
                <thead>
                  <tr>
                    <th>그룹</th>
                    <th>이름</th>
                    <th>주소</th>
                    <th>에이전트</th>
                    <th>연결</th>
                    <th>서버 상태</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {inv.hosts.map((h, ix) => (
                    <tr
                      key={h.name + ix}
                      draggable={canDrag}
                      title={canDrag ? "끌어서 다른 인벤토리로 옮길 수 있어요" : undefined}
                      onDragStart={(e) => {
                        e.dataTransfer.effectAllowed = "move";
                        e.dataTransfer.setData("text/plain", h.name);
                        // A solid card under the cursor instead of the see-through table row.
                        const ghost = document.createElement("div");
                        ghost.className = "fixed -left-[999px] top-0 flex items-center gap-2 px-3.5 py-2 rounded-xl bg-surface text-fg shadow-pop ring-2 ring-accent text-[13px] font-medium";
                        ghost.innerHTML = `<span class="font-mono"></span><span class="font-mono text-[12px] text-muted"></span>`;
                        (ghost.children[0] as HTMLElement).textContent = h.name;
                        (ghost.children[1] as HTMLElement).textContent = h.ip;
                        document.body.appendChild(ghost);
                        e.dataTransfer.setDragImage(ghost, 18, 18);
                        setTimeout(() => ghost.remove(), 0);
                        setDrag({ inv: inv.id, ix });
                      }}
                      onDragEnd={() => (setDrag(null), setOver(null))}
                      className={cx(canDrag && "cursor-grab active:cursor-grabbing", drag?.inv === inv.id && drag.ix === ix && "opacity-40")}
                    >
                      <td>
                        <Chip tone="accent" mono>
                          {h.group}
                        </Chip>
                      </td>
                      <td className="font-medium">{h.name}</td>
                      <td className="font-mono">{h.ip || <span className="text-faint">-</span>}</td>
                      <td className="font-mono text-[12.5px]">{h.mode === "agent" ? h.agent?.version ?? "-" : <span className="text-faint">-</span>}</td>
                      <td>
                        <AgentState h={h} />
                      </td>
                      <td>
                        <ServerHealth h={h} events={events} />
                      </td>
                      <td className="text-right">
                        <div className="inline-flex items-center gap-1.5">
                          {h.mode === "ssh" && manage && (
                            <Button size="sm" onClick={() => openModal((c) => <ConvertHostModal inventory={inv} ix={ix} onClose={c} />)}>
                              에이전트로 전환
                            </Button>
                          )}
                          {h.mode === "pending" && manage && (
                            <Button size="sm" onClick={() => openModal((c) => <AgentTokenModal inventory={inv} ix={ix} onClose={c} />)}>
                              설치 명령
                            </Button>
                          )}
                          {((h.mode === "ssh" && h.hostKey === "changed") || h.agent?.health?.keysChanged) && manage && (
                            <Button size="sm" variant="danger" onClick={() => openModal((c) => <HostKeyModal invId={inv.id} ix={ix} host={h} onClose={c} />)}>
                              지문 확인
                            </Button>
                          )}
                          {manage && (
                            <MoreMenu
                              label={`${h.name} 서버 메뉴`}
                              items={[
                                { label: "수정", icon: "edit", onClick: () => openModal((c) => <EditHostModal inventory={inv} ix={ix} onClose={c} />) },
                                { label: "설치 명령", icon: "key" as const, onClick: () => openModal((c) => <AgentTokenModal inventory={inv} ix={ix} onClose={c} />) },
                                ...(data.length > 1
                                  ? [{ label: "다른 인벤토리로 옮기기", icon: "arrow" as const, onClick: () => askMove(inv, ix) }]
                                  : []),
                                { label: "삭제", icon: "trash", danger: true, onClick: () => delHost(inv, ix) },
                              ]}
                            />
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </TableWrap>
          </Card>
          </div>
        );
      })}
    </>
  );
}

/* ---------- keys ---------- */

/** What a key is used by: tokens by repos, SSH keys by inventories. */
const keyUser = (k: Key) => (k.kind === "token" ? "레포" : "인벤토리");

export function Keys() {
  const { data } = useApi<Key[]>("/keys");
  const { openModal, toast, withSudo, refresh, can } = useApp();
  const manage = can("resources");
  if (!data) return <Loading />;

  const del = (k: Key) => {
    if (k.usedCount) return toast(`${keyUser(k)} ${k.usedCount}곳에서 쓰고 있어 지울 수 없어요`);
    withSudo("SSH 키 삭제", async () => {
      await api.del(`/keys/${k.id}`);
      refresh();
      toast(`${k.name}을(를) 지웠어요`);
    });
  };

  return (
    <>
      <PageHeader title={<Term k="key">키 저장소</Term>} desc="SSH 키, 액세스 토큰, 서버 비밀번호를 암호화해 저장해요.">
        {manage && (
          <Button variant="primary" icon="plus" onClick={() => openModal((c) => <NewKeyModal onClose={c} />)}>
            키 추가
          </Button>
        )}
      </PageHeader>
      {data.some((k) => k.sharedAcrossInventories) && (
        <Banner tone="warn" icon="alert" title="여러 인벤토리가 같은 SSH 키를 써요">
          환경마다 키를 따로 쓰는 게 안전해요.
        </Banner>
      )}
      <AccessFromCard />
      <Card>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>이름</th>
                <th>종류</th>
                <th>쓰는 곳</th>
                <th>마지막 사용</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {data.map((k) => (
                <tr key={k.id} className="click" onClick={() => openModal((c) => <KeyDetailModal k={k} manage={manage} onDelete={() => del(k)} onClose={c} />)}>
                  <td className="font-medium">{k.name}</td>
                  <td>
                    <Chip>{k.type}</Chip>
                  </td>
                  <td>
                    {k.kind === "ssh" && k.inventories?.length ? (
                      <span className="inline-flex items-center gap-1.5">
                        <span className="font-mono text-[12.5px]">{k.inventories.join(", ")}</span>
                        {k.sharedAcrossInventories && <Icon name="alert" className="size-3.5 text-warn" />}
                      </span>
                    ) : k.usedCount ? (
                      `${keyUser(k)} ${k.usedCount}곳`
                    ) : (
                      <span className="text-faint">없음</span>
                    )}
                  </td>
                  <td className="text-muted">{k.lastUsed}</td>
                  <td className="text-right">
                    <Button size="sm" variant="ghost">
                      자세히
                    </Button>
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

/** A key's details: what it is, where it's used, who made it; SSH keys show their public key. */
function KeyDetailModal({ k, manage, onDelete, onClose }: { k: Key; manage: boolean; onDelete: () => void; onClose: () => void }) {
  const { openModal } = useApp();
  const where =
    k.kind === "ssh" && k.inventories?.length ? `인벤토리 ${k.inventories.join(", ")}` : k.usedCount ? `${keyUser(k)} ${k.usedCount}곳` : "아직 안 써요";
  return (
    <>
      <ModalHead title={k.name} sub={k.type} onClose={onClose} />
      <ModalBody>
        <KV
          labelWidth={92}
          items={[
            [k.kind === "ssh" ? "지문" : "계정", <span className="break-all">{k.fingerprint}</span>, "font-mono text-[12.5px] !whitespace-normal"],
            ["쓰는 곳", where],
            ["마지막 사용", k.lastUsed],
            ["만든 사람", `${k.createdBy} · ${k.createdAt}`],
          ]}
        />
        {k.sharedAcrossInventories && (
          <Banner tone="warn" icon="alert" title="여러 인벤토리가 이 키를 써요">
            환경마다 키를 따로 쓰는 게 안전해요.
          </Banner>
        )}
      </ModalBody>
      <ModalFoot between>
        {manage ? (
          <Button
            variant="dangerGhost"
            icon="trash"
            onClick={() => {
              onClose();
              onDelete();
            }}
          >
            삭제
          </Button>
        ) : (
          <span />
        )}
        <div className="flex gap-2">
          {k.kind === "ssh" && (
            <Button
              onClick={() => {
                onClose();
                openModal((c) => <PubKeyModal k={k} onClose={c} />);
              }}
            >
              공개 키 보기
            </Button>
          )}
          <Button variant="primary" onClick={onClose}>
            닫기
          </Button>
        </div>
      </ModalFoot>
    </>
  );
}

function SharedKeyChip({ others }: { others?: string[] }) {
  return (
    <Chip tone="warn" icon="alert" className="font-sans">
      {others ? `키 공유 · ${others.join(", ")}` : "여러 인벤토리가 공유"}
    </Chip>
  );
}

/** Where Wharfline connects from. The public-key view puts these in authorized_keys as from="…". */
function AccessFromCard() {
  const { role, runAction } = useApp();
  const { data } = useApi<{ addresses: string[]; canEdit: boolean }>("/keys/access-from");
  const [text, setText] = useState<string | null>(null);
  const canEdit = role === "Owner" || role === "Admin";
  if (!data) return null;

  const editing = text !== null;
  const save = async () => {
    const addresses = (text ?? "").split(/[\s,]+/).filter(Boolean);
    const ok = await runAction(() => api.put("/keys/access-from", { addresses }), addresses.length ? "접속 허용 주소를 저장했어요" : "접속 허용 주소를 비웠어요");
    if (ok) setText(null);
  };

  return (
    <Card>
      <CardHeader
        title={
          <span className="flex items-center gap-2 flex-wrap">
            접속 허용 주소
            {data.addresses.length ? <Chip tone="ok">설정됨</Chip> : <Chip tone="warn">비어 있음</Chip>}
          </span>
        }
        sub="공개 키에 from=으로 붙어, 이 주소에서만 접속돼요."
      >
        {canEdit && !editing && (
          <Button size="sm" icon="edit" onClick={() => setText(data.addresses.join("\n"))}>
            편집
          </Button>
        )}
      </CardHeader>
      <div className="p-5 flex flex-col gap-3">
        {editing ? (
          <>
            <Field label="IP 또는 CIDR, 한 줄에 하나" htmlFor="accessFrom" hint="예: 203.0.113.10, 10.0.0.0/24. 비우면 제한 없이 어디서든 접속을 받아요.">
              <Textarea id="accessFrom" rows={3} spellCheck={false} value={text} onChange={(e) => setText(e.target.value)} autoFocus />
            </Field>
            <div className="flex gap-2 justify-end">
              <Button size="sm" onClick={() => setText(null)}>
                취소
              </Button>
              <Button size="sm" variant="primary" onClick={save}>
                저장
              </Button>
            </div>
          </>
        ) : data.addresses.length ? (
          <span className="flex flex-wrap gap-1.5">
            {data.addresses.map((a) => (
              <Chip key={a} mono>
                {a}
              </Chip>
            ))}
          </span>
        ) : (
          <span className="text-muted text-[13px]">
            아직 없어요. 지금은 어디서든 접속을 받아요.
          </span>
        )}
      </div>
    </Card>
  );
}
