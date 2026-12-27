import { useEffect, useState } from "react";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { since, stamp } from "../lib/time";
import { DemoChip } from "../components/FailureCard";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { Banner, Button, Card, CardHeader, Check, Chip, Dot, Empty, Field, Hint, Input, Loading, PageHeader, Seg, Select, Switch, TableWrap } from "../components/ui";

interface AiSettings {
  on: boolean;
  provider: "anthropic";
  model: string;
  mcp: boolean;
  events: boolean;
  eventsNotify: boolean;
  perHour: number;
  hasKey: boolean;
  demo: boolean;
  models: { id: string; label: string; note: string }[];
  providers: { id: string; label: string }[];
}
interface ApiToken {
  id: number;
  name: string;
  member: string;
  memberEmail: string;
  hint: string;
  scope: "read" | "run";
  state: "ok" | "expired" | "revoked";
  createdAt: number;
  expiresAt: number;
  lastUsedAt: number | null;
}

/** 관리 › AI: the AI service (Owner), and API tokens for outside agents. */
export function Ai() {
  const { can } = useApp();
  return (
    <>
      <PageHeader title="AI" desc="실패한 이유를 쉬운 말로 설명하고, 물어보면 찾아 줘요." />
      {can("admin") ? <Settings /> : <Tokens />}
    </>
  );
}

const OTHER = "other";

function Settings() {
  const { toast, withSudo, refresh, reloadAccess } = useApp();
  const { data, reload } = useApi<AiSettings>("/ai/settings");
  const [key, setKey] = useState("");
  const [model, setModel] = useState("");
  const [typed, setTyped] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!data) return;
    setModel(data.model);
    setTyped(!data.models.some((x) => x.id === data.model));
  }, [data?.model]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!data) return <Loading />;
  const usable = data.hasKey || data.demo;

  const save = (change: Partial<AiSettings> & { key?: string }, ok: string, sudo?: string) => {
    const { on, provider, model: saved, mcp } = data;
    const run = async () => {
      setBusy(true);
      try {
        await api.put("/ai/settings", { on, provider, model: saved, mcp, ...change });
        if (change.key !== undefined) setKey("");
        toast(ok);
        reload();
        reloadAccess();
        refresh(); // the assistant's button follows
      } finally {
        setBusy(false);
      }
    };
    if (sudo) withSudo(sudo, run);
    else run().catch((e) => toast(errMsg(e), "error"));
  };
  const test = async () => {
    setBusy(true);
    try {
      const r = await api.post<{ demo: boolean }>("/ai/test", { model, key: key || undefined });
      toast(r.demo ? "데모라서 실제로 연결하지 않았어요" : "연결됐어요");
    } catch (e) {
      toast(errMsg(e), "error");
    } finally {
      setBusy(false);
    }
  };
  const dirty = !!key || model !== data.model;

  return (
    <>
      <Card>
        <CardHeader title="AI 설명과 도우미" sub="꺼 두어도 실패 이유는 정해진 규칙으로 설명해 드려요.">
          {data.demo && !data.hasKey && <DemoChip />}
          <Switch checked={data.on} disabled={busy || (!data.on && !usable)} onChange={(on) => save({ on }, on ? "AI를 켰어요" : "AI를 껐어요")} label="AI 설명과 도우미" />
        </CardHeader>
        <div className="p-5 flex flex-col gap-4">
          {!data.hasKey && (
            <Banner icon="info" title={data.demo ? "지금은 데모예요" : "API 키를 넣으면 켤 수 있어요"}>
              {data.demo ? "API 키가 없어서 만들어 둔 예시로 답해요. 키를 넣으면 실제 AI가 답해요." : "Claude Console(platform.claude.com)에서 API 키를 만들어 붙여 넣어 주세요. 쓴 만큼 Anthropic에서 요금이 나와요."}
            </Banner>
          )}
          <div className="grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 gap-4">
            <Field label="AI 서비스" htmlFor="ai-provider">
              <Select id="ai-provider" value={data.provider} onChange={() => {}} disabled>
                {data.providers.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="모델" htmlFor="ai-model">
              <Select
                id="ai-model"
                value={typed ? OTHER : model}
                onChange={(e) => {
                  setTyped(e.target.value === OTHER);
                  if (e.target.value !== OTHER) setModel(e.target.value);
                }}
              >
                {data.models.map((x) => (
                  <option key={x.id} value={x.id}>
                    {`${x.label} · ${x.note}`}
                  </option>
                ))}
                <option value={OTHER}>직접 입력</option>
              </Select>
              {typed && <Input mono aria-label="모델 이름" value={model} placeholder="claude-…" onChange={(e) => setModel(e.target.value)} />}
            </Field>
          </div>
          <Field label="API 키" htmlFor="ai-key" hint="암호화해서 저장하고, 저장한 뒤에는 다시 보여 주지 않아요.">
            <div className="flex gap-1.5">
              <Input id="ai-key" type="password" mono autoComplete="off" className="flex-1" value={key} placeholder={data.hasKey ? "저장됨 · 바꾸려면 새 키를 넣어 주세요" : "sk-ant-…"} onChange={(e) => setKey(e.target.value)} />
              {data.hasKey && !key && (
                <Button variant="ghost" disabled={busy} onClick={() => save({ key: "", on: data.on && data.demo }, "API 키를 지웠어요", "AI API 키 지우기")}>
                  지우기
                </Button>
              )}
            </div>
          </Field>
          <div className="flex items-center justify-between gap-3 flex-wrap">
            <Hint className="max-w-[56ch]">
              실패한 실행의 로그와 작업 이름, 도우미에게 물어본 말이 AI 서비스로 가요. 환경 변수 값, 비밀번호, 토큰은 ••••로 가리고 보내요. Claude Opus 5.6은 Anthropic이 내용을 30일 동안 보관하는 설정에서만 쓸 수 있어요.
            </Hint>
            <span className="flex gap-2">
              <Button icon="play" disabled={busy || (!key && !usable)} onClick={test}>
                연결 테스트
              </Button>
              <Button variant="primary" disabled={busy || !dirty} onClick={() => save({ model, ...(key ? { key } : {}) }, "AI 설정을 저장했어요", key ? "AI API 키 저장" : undefined)}>
                저장
              </Button>
            </span>
          </div>
        </div>
      </Card>
      <Card>
        <CardHeader title="문제가 생기면 AI가 먼저 살펴보기" sub="배포 실패, 서버 끊김 같은 문제를 알아채면 AI가 요약과 할 일 하나를 적어 줘요.">
          <Switch
            checked={data.events}
            disabled={busy || (!data.events && !data.on)}
            onChange={(events) => save({ events }, events ? "지금부터 생기는 문제를 AI가 살펴봐요" : "문제가 생겨도 AI에게 묻지 않아요")}
            label="문제가 생기면 AI가 먼저 살펴보기"
          />
        </CardHeader>
        <div className="p-5 flex flex-col gap-4">
          {!data.on && <Banner icon="info" title="위의 AI 설명과 도우미를 먼저 켜 주세요" />}
          {data.events && (
            <Check
              checked={data.eventsNotify}
              onChange={(eventsNotify) => !busy && save({ eventsNotify }, eventsNotify ? "AI 요약을 알림으로도 보내요" : "AI 요약은 화면에만 보여요")}
              title="AI 요약을 알림으로 한 번 더 보내기"
              desc="문제 알림은 바로 가고, 요약이 준비되면 한 줄을 이어서 보내요. 끄면 화면에만 보여요."
            />
          )}
          <PerHour key={data.perHour} value={data.perHour} busy={busy} onSave={(perHour) => save({ perHour }, "한도를 저장했어요")} />
          <Hint className="max-w-[72ch]">
            관련 실행 로그, 최근 배포, 서버 상태를 비밀값을 가린 뒤 보내요. 답은 대시보드와 문제 상세에 보여요. 문제 알림은 AI를 기다리지 않고 바로 가요. AI는 제안만 하고 배포나 되돌리기는 하지 않아요.
          </Hint>
        </div>
      </Card>
      <Card>
        <CardHeader title="외부 AI 연결 허용" sub="Claude Code 같은 AI 도구가 API 토큰으로 Wharfline을 보고, 배포를 부탁할 수 있어요.">
          <Switch
            checked={data.mcp}
            disabled={busy}
            onChange={(mcp) => save({ mcp }, mcp ? "외부 AI 연결을 허용했어요" : "외부 AI 연결을 껐어요. 만든 토큰은 모두 멈춰요", mcp ? "외부 AI 연결 허용" : undefined)}
            label="외부 AI 연결 허용"
          />
        </CardHeader>
        <p className="m-0 px-5 py-4 text-[13px] text-muted">
          연결한 AI는 토큰을 만든 사람의 역할만큼만 할 수 있어요. 운영 보호 작업은 Owner의 토큰이라도 항상 사람이 승인해야 배포돼요. 한 일은 모두 활동 기록에 "AI(토큰 이름)"으로 남아요.
        </p>
      </Card>
      <Usage />
      {data.mcp && <Tokens />}
    </>
  );
}

interface Used {
  calls: number;
  failed: number;
  sent: number;
  got: number;
}
interface UsageView {
  demo: boolean;
  features: (Used & { key: string; label: string })[];
  total: Used;
}
const count = (n: number) => n.toLocaleString("ko-KR");

/** How often Wharfline asked the AI, and the tokens that took. */
function Usage() {
  const [days, setDays] = useState<"7" | "30" | "90">("30");
  const { data } = useApi<UsageView>(`/ai/usage?days=${days}`);
  const row = (x: Used) => (
    <>
      <td className="text-right tabular-nums">
        {count(x.calls)}
        {x.failed > 0 && <span className="text-muted"> (실패 {count(x.failed)})</span>}
      </td>
      <td className="text-right tabular-nums">{count(x.sent)}</td>
      <td className="text-right tabular-nums">{count(x.got)}</td>
    </>
  );
  return (
    <Card>
      <CardHeader title="사용량" sub="Wharfline이 AI에게 물어본 횟수와 토큰(글자를 세는 단위)이에요. 토큰만큼 요금이 나와요.">
        {data?.demo && <DemoChip />}
        <Seg
          value={days}
          onChange={setDays}
          options={[
            { value: "7", label: "7일" },
            { value: "30", label: "30일" },
            { value: "90", label: "90일" },
          ]}
        />
      </CardHeader>
      {!data ? (
        <Loading />
      ) : data.total.calls === 0 ? (
        <Empty>이 기간에는 AI에게 물어본 적이 없어요.</Empty>
      ) : (
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>기능</th>
                <th className="text-right!">물어본 횟수</th>
                <th className="text-right!">보낸 토큰</th>
                <th className="text-right!">받은 토큰</th>
              </tr>
            </thead>
            <tbody>
              {data.features.map((f) => (
                <tr key={f.key}>
                  <td>{f.label}</td>
                  {row(f)}
                </tr>
              ))}
              <tr className="font-semibold">
                <td>합계</td>
                {row(data.total)}
              </tr>
            </tbody>
          </table>
        </TableWrap>
      )}
      <p className="m-0 px-5 py-3 text-[12px] text-muted">실패한 요청의 토큰은 세지 못해요. 외부 AI 연결로 쓴 양은 그 AI의 계정에서 나가서 여기에 없어요. 정확한 요금은 Claude Console에서 확인해 주세요.</p>
    </Card>
  );
}

function PerHour({ value, busy, onSave }: { value: number; busy: boolean; onSave: (n: number) => void }) {
  const [text, setText] = useState(String(value));
  const n = Number(text);
  const ok = /^\d+$/.test(text) && n >= 1 && n <= 200;
  return (
    <Field label="한 시간에 물어보는 횟수" htmlFor="ai-per-hour" hint="같은 문제는 한 번만 물어봐요. 한도를 넘으면 정해진 규칙으로 설명해요.">
      <span className="flex items-center gap-2">
        <Input id="ai-per-hour" inputMode="numeric" className="max-w-[96px]" value={text} aria-invalid={!ok} onChange={(e) => setText(e.target.value.trim())} />
        <span className="text-[13px] text-muted">번까지 (1~200)</span>
        {n !== value && (
          <Button disabled={busy || !ok} onClick={() => onSave(n)}>
            저장
          </Button>
        )}
      </span>
    </Field>
  );
}

const STATE = { ok: ["ok", "사용 중"], expired: ["neutral", "만료됨"], revoked: ["neutral", "폐기함"] } as const;

function Tokens() {
  const { session, openModal, runAction } = useApp();
  const { data, reload } = useApi<ApiToken[]>("/ai/tokens");
  const [all, setAll] = useState(false);
  if (!data) return <Loading />;
  const shown = data.filter((t) => all || t.state === "ok");
  const gone = data.length - data.filter((t) => t.state === "ok").length;
  return (
    <>
      <Card>
        <CardHeader title="API 토큰" sub="AI 도구가 나 대신 로그인할 때 쓰는 열쇠예요. 도구마다 하나씩 만드는 게 좋아요.">
          <Button variant="primary" icon="plus" onClick={() => openModal((c) => <NewToken onClose={c} onMade={reload} />, "md")}>
            토큰 만들기
          </Button>
        </CardHeader>
        {shown.length === 0 ? (
          <Empty>쓰고 있는 토큰이 없어요.</Empty>
        ) : (
          <TableWrap>
            <table className="tbl">
              <thead>
                <tr>
                  <th>이름</th>
                  <th>할 수 있는 일</th>
                  <th>마지막 사용</th>
                  <th>만료</th>
                  <th>상태</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {shown.map((t) => (
                  <tr key={t.id}>
                    <td>
                      <span className="font-medium">{t.name}</span>
                      <span className="block text-[12px] text-faint">
                        {t.memberEmail === session?.me.email ? "내 토큰" : t.member} · <span className="font-mono">wfl_…{t.hint}</span>
                      </span>
                    </td>
                    <td>{t.scope === "run" ? "보기와 배포 요청" : "보기만"}</td>
                    <td className="text-muted" title={t.lastUsedAt ? stamp(t.lastUsedAt) : undefined}>
                      {t.lastUsedAt ? since(t.lastUsedAt) : "아직 없음"}
                    </td>
                    <td className="text-muted">{stamp(t.expiresAt)}</td>
                    <td>
                      <Dot tone={STATE[t.state][0]}>{STATE[t.state][1]}</Dot>
                    </td>
                    <td className="text-right">
                      {t.state === "ok" && (
                        <Button size="sm" variant="dangerGhost" onClick={async () => (await runAction(() => api.del(`/ai/tokens/${t.id}`), "토큰을 폐기했어요. 이제 쓸 수 없어요")) && reload()}>
                          폐기
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TableWrap>
        )}
        {gone > 0 && (
          <div className="flex justify-center py-2">
            <Button size="sm" variant="ghost" onClick={() => setAll(!all)}>
              {all ? "쓰는 토큰만 보기" : `만료되거나 폐기한 토큰 ${gone}개 보기`}
            </Button>
          </div>
        )}
      </Card>
      <Card>
        <CardHeader title="연결하는 방법" />
        <ol className="m-0 p-5 pl-9 flex flex-col gap-3 text-[13px] list-decimal">
          <li>
            위에서 <strong>토큰 만들기</strong>를 눌러 토큰을 만들어요. 토큰은 만든 직후 한 번만 보여요.
          </li>
          <li>
            쓰는 AI 도구에 아래 내용을 붙여 넣어요. <span className="font-mono">토큰</span> 자리에 만든 토큰을 넣어 주세요.
            <Examples token="토큰" />
          </li>
          <li>AI에게 "Wharfline에서 어제 실패한 배포가 뭐야?"라고 물어보세요.</li>
        </ol>
      </Card>
    </>
  );
}

const address = () => `${window.location.origin}/api/mcp`;

/** What to paste into the agent. */
function Examples({ token }: { token: string }) {
  const command = `claude mcp add --transport http wharfline ${address()} --header "Authorization: Bearer ${token}"`;
  const json = JSON.stringify({ mcpServers: { wharfline: { type: "http", url: address(), headers: { Authorization: `Bearer ${token}` } } } }, null, 2);
  return (
    <div className="mt-2.5 flex flex-col gap-3">
      <Copyable label="주소" text={address()} />
      <Copyable label="Claude Code (터미널에 붙여 넣기)" text={command} />
      <Copyable label="설정 파일을 쓰는 다른 도구" text={json} />
    </div>
  );
}

function Copyable({ label, text }: { label: string; text: string }) {
  const { toast } = useApp();
  return (
    <div className="min-w-0">
      <div className="flex items-center justify-between gap-2 mb-1">
        <span className="text-[12px] text-muted">{label}</span>
        <Button
          size="sm"
          variant="ghost"
          icon="copy"
          onClick={() => navigator.clipboard.writeText(text).then(() => toast("복사했어요"), () => toast("복사하지 못했어요. 직접 선택해서 복사해 주세요.", "error"))}
        >
          복사
        </Button>
      </div>
      <pre className="m-0 px-3 py-2 rounded-lg bg-surface-2 text-[12px] font-mono whitespace-pre-wrap break-all">{text}</pre>
    </div>
  );
}

function NewToken({ onClose, onMade }: { onClose: () => void; onMade: () => void }) {
  const { withSudo, session } = useApp();
  const canRun = session?.me.role !== "Viewer";
  const [name, setName] = useState("");
  const [scope, setScope] = useState<"read" | "run">("read");
  const [days, setDays] = useState("90");
  const [made, setMade] = useState<string | null>(null);
  if (made)
    return (
      <>
        <ModalHead title="토큰을 만들었어요" sub="지금만 볼 수 있어요. 복사해서 AI 도구에 넣어 주세요." onClose={onClose} />
        <ModalBody>
          <Copyable label="토큰" text={made} />
          <Examples token={made} />
          <Banner tone="warn" icon="alert">
            이 토큰을 가진 사람은 {scope === "run" ? "내 이름으로 배포를 요청할 수 있어요" : "내가 보는 작업과 로그를 볼 수 있어요"}. 다른 사람에게 보내지 마세요.
          </Banner>
        </ModalBody>
        <ModalFoot>
          <Button variant="primary" onClick={onClose}>
            복사했어요
          </Button>
        </ModalFoot>
      </>
    );
  return (
    <form
      className="flex flex-col min-h-0"
      onSubmit={(e) => {
        e.preventDefault();
        withSudo("API 토큰 만들기", async () => {
          const r = await api.post<{ token: string }>("/ai/tokens", { name, scope, days: Number(days) });
          setMade(r.token);
          onMade();
        });
      }}
    >
      <ModalHead title="API 토큰 만들기" onClose={onClose} />
      <ModalBody>
        <Field label="이름" htmlFor="t-name" hint="활동 기록에 “AI(이름)”으로 남아요.">
          <Input id="t-name" autoFocus maxLength={40} value={name} placeholder="예: 내 노트북 Claude" onChange={(e) => setName(e.target.value)} />
        </Field>
        <Field label="할 수 있는 일" htmlFor="t-scope">
          <Select id="t-scope" value={scope} onChange={(e) => setScope(e.target.value as "read" | "run")}>
            <option value="read">보기만 (작업, 실행, 로그, 서버)</option>
            {canRun && <option value="run">보기와 배포 요청 (배포, 되돌리기, 다시 시도)</option>}
          </Select>
          {scope === "run" && (
            <Hint>
              <Chip>운영 보호</Chip> 작업은 항상 승인을 받아야 배포돼요. 나머지는 바로 배포돼요.
            </Hint>
          )}
        </Field>
        <Field label="쓸 수 있는 기간" htmlFor="t-days">
          <Select id="t-days" value={days} onChange={(e) => setDays(e.target.value)}>
            <option value="30">30일</option>
            <option value="90">90일</option>
            <option value="365">1년</option>
          </Select>
        </Field>
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>취소</Button>
        <Button type="submit" variant="primary" disabled={!name.trim()}>
          만들기
        </Button>
      </ModalFoot>
    </form>
  );
}
