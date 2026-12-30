import { useCallback, useEffect, useRef, useState } from "react";
import { api, errMsg } from "../lib/api";
import { useApp } from "../lib/app";
import { since, stamp } from "../lib/time";
import type { ComposeService, Job, RunServices, UpMode } from "../lib/types";
import { copyText } from "../modals/ResourceModals";
import { LOG_HIDDEN, LogBox } from "./LogBox";
import { ModalFoot, ModalHead } from "./Modal";
import { Term } from "./Term";
import { Button, Card, CardHeader, Chip, Dot, Empty, TableWrap, cx } from "./ui";

/* ---------- 배포 방식: 그대로 교체 / 전부 내렸다가 다시 올리기 ---------- */

/** Also in backend/app/composeup.py (LABELS). `stops`: what is away for a while, the one thing that sets the three apart. */
export const UP_MODES: Record<UpMode, { label: string; desc: string; stops: string; tone: "neutral" | "warn" | "bad" }> = {
  replace: { label: "그대로 교체", stops: "바뀐 서비스만 잠깐 멈춤", tone: "neutral", desc: "버전이나 설정이 바뀐 서비스만 새로 시작해요. 보통은 이걸로 충분해요." },
  some: { label: "고른 서비스만 내렸다가 올리기", stops: "고른 서비스가 멈춤", tone: "warn", desc: "문제가 있는 서비스를 골라 먼저 내리고 새로 만들어요. 고르지 않은 서비스는 ‘그대로 교체’와 같아요." },
  down: { label: "전부 내렸다가 다시 올리기", stops: "모든 서비스가 멈춤", tone: "bad", desc: "멀쩡한 서비스까지 모두 내린 뒤 처음부터 다시 띄워요. 서비스를 골라 내려도 풀리지 않을 때 써요." },
};
export const UP_KEEPS = "어느 방식이든 새 이미지를 받은 뒤에 내리고, 저장된 데이터(볼륨)는 지우지 않아요.";

/** "고른 서비스만 내렸다가 올리기 (be, cron)" */
export const upModeText = (mode: UpMode, down?: string[] | null) => UP_MODES[mode].label + (mode === "some" && down?.length ? ` (${down.join(", ")})` : "");

/** Whether steps being typed start containers with docker compose, and can take them down first. The server decides (app/composeup.py). */
export const usesCompose = (steps: { run: string }[]) => steps.some((s) => /^[^#\n]*\bdocker[- ]+compose\b[^\n#]*\sup(?![\w-])/m.test(s.run.replace(/\\\n/g, "  ")));

/** One service that can be picked to go down first. `needs`: what it depends on; `now`: how it is on the servers. */
interface Choice {
  name: string;
  needs: string[];
  now?: ComposeService;
}
export interface DownChoices {
  list: Choice[] | null; // null: still asking
  bad: string[]; // the ones that are down now
}

const worst = (rows: ComposeService[]) => rows.find((x) => x.state === "bad") ?? rows.find((x) => x.state === "wait") ?? rows[0];

/** The services to pick from: those of the compose file (as typed, or the job's saved one), with how each is on the servers now. */
export function useDownChoices(jobId: string | null, typed: { path: string; content?: string }[] | null, on = true): DownChoices {
  const [file, setFile] = useState<{ name: string; needs: string[]; optional: boolean }[] | null | undefined>(undefined);
  const [now, setNow] = useState<Omit<RunServices, "summary" | "changed"> | null | undefined>(jobId ? undefined : null);
  const body = typed?.length ? JSON.stringify(typed.map((f) => ({ path: f.path, content: f.content ?? "" }))) : "";
  useEffect(() => {
    if (!on) return;
    let live = true;
    const t = setTimeout(
      () =>
        (body ? api.post<typeof file>("/compose/services", { files: JSON.parse(body) }) : jobId ? api.get<typeof file>(`/jobs/${jobId}/compose-services`) : Promise.resolve(null)).then(
          (r) => live && setFile(r ?? null),
          () => live && setFile(null),
        ),
      body ? 300 : 0,
    );
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [jobId, body, on]);
  useEffect(() => {
    if (!on || !jobId) return;
    let live = true;
    api.get<Omit<RunServices, "summary" | "changed">>(`/jobs/${jobId}/services`).then(
      (r) => live && setNow(r),
      () => live && setNow(null), // the names are enough to go on
    );
    return () => {
      live = false;
    };
  }, [jobId, on]);
  const there = new Map<string, ComposeService[]>();
  for (const x of (now?.servers ?? []).flatMap((srv) => srv.services)) there.set(x.service, [...(there.get(x.service) ?? []), x]);
  const missing = (now?.servers ?? []).flatMap((srv) => srv.missing);
  if (file === undefined || (file === null && now === undefined)) return { list: null, bad: [] };
  const names = file ? file.filter((x) => !x.optional || there.has(x.name)) : [...new Set([...there.keys(), ...missing])].sort().map((name) => ({ name, needs: [] }));
  const list = names.map((x) => ({ name: x.name, needs: x.needs, now: there.has(x.name) ? worst(there.get(x.name)!) : undefined }));
  return { list, bad: list.filter((x) => x.now?.state === "bad").map((x) => x.name) };
}

const josa = (word: string, withEnd: string, without: string) => {
  const c = word.charCodeAt(word.length - 1) - 0xac00;
  return word + (c >= 0 && c < 11172 && c % 28 ? withEnd : without);
};

function PickServices({ choices, picked, onPick, disabled }: { choices: DownChoices; picked: string[]; onPick: (v: string[]) => void; disabled?: boolean }) {
  if (!choices.list) return <p className="m-0 text-[12.5px] text-muted">서비스 목록을 불러오고 있어요…</p>;
  const gone = picked.filter((n) => !choices.list!.some((x) => x.name === n));
  const rows: (Choice & { gone?: boolean })[] = [...choices.list, ...gone.map((name) => ({ name, needs: [], gone: true }))];
  if (!rows.length) return <p className="m-0 text-[12.5px] text-muted">고를 수 있는 서비스를 찾지 못했어요. compose 파일이 서버에만 있다면 한 번 배포한 뒤에 고를 수 있어요.</p>;
  // Compose leaves the services that depend on a picked one alone: it neither stops nor restarts them (app/composeup.py).
  const touched = picked.map((n) => ({ n, by: choices.list!.filter((x) => x.needs.includes(n) && !picked.includes(x.name)).map((x) => x.name) })).filter((x) => x.by.length);
  return (
    <div className="flex flex-col gap-2">
      <div role="group" aria-label="내릴 서비스" className="rounded-lg border border-line bg-surface divide-y divide-line overflow-hidden">
        {rows.map((x) => (
          <label key={x.name} className={cx("flex items-center gap-2.5 px-3 py-1.5 text-[13px]", !disabled && "cursor-pointer hover:bg-hover")}>
            <input
              type="checkbox"
              className="accent-(--accent) size-3.5"
              checked={picked.includes(x.name)}
              disabled={disabled}
              onChange={(e) => onPick(e.target.checked ? [...picked, x.name] : picked.filter((n) => n !== x.name))}
            />
            <span className="font-medium min-w-[72px] break-all">{x.name}</span>
            {x.gone ? <Dot tone="bad">compose 파일에 없어요. 체크를 풀어 주세요</Dot> : x.now && <Dot tone={TONE[x.now.state]}>{x.now.text}</Dot>}
          </label>
        ))}
      </div>
      {!picked.length && <p className="m-0 text-[12px] text-warn">내릴 서비스를 하나 이상 골라 주세요.</p>}
      {touched.map(({ n, by }) => (
        <p key={n} className="m-0 text-[12px] text-warn break-keep">
          {josa(by.join(", "), "은", "는")} {josa(n, "을", "를")} 쓰는 서비스예요. 꺼지지는 않지만, {josa(n, "이", "가")} 다시 뜰 때까지 연결이 끊겨 오류가 날 수 있어요. 저절로 다시 시작되지도 않으니, 함께 새로 시작하려면 같이 골라 주세요.
        </p>
      ))}
    </div>
  );
}

/** 배포할 서비스 / 자동 배포할 서비스: which services of the compose file go out. `picked` null: all of them. */
export function PickDeploy({ choices, picked, onPick, label, disabled }: {
  choices: DownChoices;
  picked: string[] | null;
  onPick: (v: string[] | null) => void;
  label: string;
  disabled?: boolean;
}) {
  if (!choices.list) return <p className="m-0 text-[12.5px] text-muted">서비스 목록을 불러오고 있어요…</p>;
  const names = choices.list.map((x) => x.name);
  const on = picked ?? names;
  const set = (next: string[]) => onPick(names.every((n) => next.includes(n)) ? null : names.filter((n) => next.includes(n)));
  // Started alone (--no-deps): what a picked one needs is left as it is, and must already be running.
  const needs = [...new Set(choices.list.filter((x) => on.includes(x.name)).flatMap((x) => x.needs).filter((n) => !on.includes(n)))];
  return (
    <div className="flex flex-col gap-1.5">
      <div role="group" aria-label={label} className="rounded-lg border border-line bg-surface divide-y divide-line overflow-hidden">
        {choices.list.map((x) => (
          <label key={x.name} className={cx("flex items-center gap-2.5 px-3 py-1.5 text-[13px]", !disabled && "cursor-pointer hover:bg-hover")}>
            <input
              type="checkbox"
              className="accent-(--accent) size-3.5"
              checked={on.includes(x.name)}
              disabled={disabled}
              onChange={(e) => set(e.target.checked ? [...on, x.name] : on.filter((n) => n !== x.name))}
            />
            <span className="font-medium min-w-[72px] break-all">{x.name}</span>
            {x.now && <Dot tone={TONE[x.now.state]}>{x.now.text}</Dot>}
          </label>
        ))}
      </div>
      {!on.length ? (
        <p className="m-0 text-[12px] text-warn">배포할 서비스를 하나 이상 골라 주세요.</p>
      ) : picked ? (
        <p className="m-0 text-[12px] text-muted break-keep">고르지 않은 서비스는 건드리지 않고 지금 그대로 둬요.</p>
      ) : null}
      {picked && needs.length > 0 && (
        <p className="m-0 text-[12px] text-warn break-keep">
          {josa(needs.join(", "), "은", "는")} 고른 서비스가 쓰는 서비스예요. 같이 고르지 않으면 지금 떠 있는 그대로 써요(꺼져 있으면 띄우지 않아요).
        </p>
      )}
    </div>
  );
}

export function UpModeField({ value, onChange, picked, onPick, choices, usual, disabled }: {
  value: UpMode;
  onChange: (v: UpMode) => void;
  /** The services "some" takes down first. */
  picked: string[];
  onPick: (v: string[]) => void;
  choices: DownChoices;
  /** The job's own way, when this is for one run. */
  usual?: UpMode;
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div role="radiogroup" aria-label="배포 방식" className="rounded-xl border border-line divide-y divide-line overflow-hidden">
        {(["replace", "some", "down"] as const).map((m) => (
          <div key={m} className={cx(value === m && "bg-surface-2")}>
            <label className={cx("flex items-start gap-2.5 px-3.5 py-2.5 text-[13px]", disabled ? "opacity-60" : "cursor-pointer hover:bg-hover")}>
              <input type="radio" className="mt-[3px] accent-(--accent) size-3.5" checked={value === m} disabled={disabled} onChange={() => onChange(m)} />
              <span className="min-w-0 flex-1 break-keep">
                <span className="flex items-center gap-x-2 gap-y-0.5 flex-wrap">
                  <span className="font-medium">{UP_MODES[m].label}</span>
                  {usual === m && <span className="text-muted text-[12px]">이 작업의 기본</span>}
                  <span className="ml-auto"><Chip tone={UP_MODES[m].tone}>{UP_MODES[m].stops}</Chip></span>
                </span>
                <span className="block text-[12px] text-muted mt-px">{UP_MODES[m].desc}</span>
              </span>
            </label>
            {m === "some" && value === "some" && (
              <div className="pl-[38px] pr-3.5 pb-3">
                <PickServices choices={choices} picked={picked} onPick={onPick} disabled={disabled} />
              </div>
            )}
          </div>
        ))}
      </div>
      {usual && value === "replace" && choices.bad.length > 0 && (
        <p className="m-0 text-[12px] text-warn break-keep">
          지금 {josa(choices.bad.join(", "), "이", "가")} 정상이 아니에요. ‘그대로 교체’는 버전이나 설정이 바뀌지 않은 서비스를 새로 만들지 않아요. 새로 만들려면 ‘고른 서비스만 내렸다가 올리기’를 골라 주세요.
        </p>
      )}
      <p className="m-0 text-[12px] text-muted">{UP_KEEPS}</p>
    </div>
  );
}

/* ---------- services ---------- */

const TONE = { ok: "ok", done: "neutral", wait: "warn", bad: "bad", old: "neutral" } as const;
const shortRef = (image: string) => image.split("/").pop() ?? image;

function Version({ x }: { x: ComposeService }) {
  return (
    <span className="inline-flex items-center gap-1.5 flex-wrap">
      <span className="font-mono text-[12px]">{shortRef(x.image)}</span>
      {x.fresh !== undefined && (x.fresh ? <Chip tone="accent">이번에 새로 띄움</Chip> : <Chip>배포 전 그대로</Chip>)}
    </span>
  );
}

/** What became of each service of a finished deploy: the ones that are down open with their log. */
export function ServicesPanel({ report }: { report: RunServices }) {
  const { toast } = useApp();
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const many = report.servers.length > 1;
  return (
    <div className="flex flex-col gap-4 px-5 py-4 text-[13px]">
      <p className="m-0 break-keep">
        <strong className="font-semibold">{report.summary}</strong>
        <span className="block text-[12px] text-muted mt-0.5">
          배포가 끝난 {stamp(report.at)}에 서버에서 본 모습이에요.{!report.changed && " 서비스를 바꾸기 전에 멈춰서, 서버는 배포 전 그대로예요."}
        </span>
      </p>
      {report.servers.map((srv) => (
        <section key={srv.host} aria-label={`${srv.host} 서비스`} className="flex flex-col gap-1.5">
          {many && <h4 className="m-0 text-[12px] font-semibold text-muted">{srv.host}</h4>}
          {srv.note && <p className="m-0 text-warn">{srv.note}</p>}
          {!srv.note && !srv.services.length && !srv.missing.length && <p className="m-0 text-muted">이 작업의 컨테이너가 없어요.</p>}
          <div className="rounded-xl border border-line divide-y divide-line overflow-hidden empty:hidden">
            {[...srv.services].sort((a, b) => Number(b.state === "bad") - Number(a.state === "bad")).map((x) => {
              const key = `${srv.host}/${x.name}`;
              const has = x.log !== undefined;
              const shown = has && (open[key] ?? x.state === "bad");
              return (
                <div key={key} className={cx(x.state === "bad" && "bg-bad-soft/40")}>
                  <div className="flex items-center gap-x-3 gap-y-1 flex-wrap px-3.5 py-2">
                    <strong className="font-semibold min-w-[56px]" title={x.name}>{x.service}</strong>
                    <Dot tone={TONE[x.state]}>{x.text}</Dot>
                    <span className="flex-1" />
                    <Version x={x} />
                    {has && (
                      <Button size="sm" variant="ghost" aria-expanded={shown} onClick={() => setOpen((o) => ({ ...o, [key]: !shown }))}>
                        {shown ? "로그 접기" : "로그 보기"}
                      </Button>
                    )}
                  </div>
                  {x.error && <p className="mx-3.5 mt-0 mb-2 font-mono text-[12px] text-bad break-all">{x.error}</p>}
                  {x.probe && x.health === "unhealthy" && <p className="mx-3.5 mt-0 mb-2 text-[12px] text-muted break-all">헬스체크의 마지막 답: <span className="font-mono">{x.probe}</span></p>}
                  {shown && (
                    <>
                      <LogBox text={x.log} mark className="max-h-[230px] px-3.5 py-2.5" />
                      <div className="flex items-center justify-between gap-3 px-3.5 py-1.5 text-[11.5px] text-muted">
                        <span>
                          이 서비스가 남긴 마지막 로그예요{x.cut && " (길어서 끝부분만 남겼어요)"}. {LOG_HIDDEN}
                        </span>
                        {!!x.log && (
                          <Button size="sm" variant="ghost" icon="copy" onClick={() => copyText(x.log!, toast)}>
                            복사
                          </Button>
                        )}
                      </div>
                    </>
                  )}
                  {x.hidden && x.state === "bad" && <p className="mx-3.5 mt-0 mb-2 text-[12px] text-muted">로그는 배포할 수 있는 사람만 볼 수 있어요.</p>}
                </div>
              );
            })}
            {srv.missing.map((n) => (
              <div key={n} className="flex items-center gap-3 px-3.5 py-2">
                <strong className="font-semibold min-w-[56px]">{n}</strong>
                <Dot tone="bad">컨테이너가 없어요</Dot>
                <span className="text-[12px] text-muted">한 번도 뜨지 못했거나 내려가 있어요.</span>
              </div>
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}

/** One container's last lines, asked from the server now. */
function ServiceLogModal({ job, host, x, onClose }: { job: Job; host: string; x: ComposeService; onClose: () => void }) {
  const { toast } = useApp();
  const [log, setLog] = useState<{ text: string; note: string } | null>(null);
  const [err, setErr] = useState("");
  const [again, setAgain] = useState(0);
  useEffect(() => {
    let live = true;
    setErr("");
    setLog(null);
    api.get<{ text: string; note: string }>(`/jobs/${job.id}/services/log?host=${encodeURIComponent(host)}&container=${encodeURIComponent(x.name)}`).then(
      (r) => live && setLog(r),
      (e) => live && setErr(errMsg(e)),
    );
    return () => {
      live = false;
    };
  }, [job.id, host, x.name, again]);
  return (
    <>
      <ModalHead title={`${x.service} 로그`} sub={<span className="font-mono">{host} · {x.name}</span>} onClose={onClose} border />
      <LogBox text={log?.text} note={log?.note} error={err} mark className="flex-1 min-h-[240px] px-5 py-3" />
      <ModalFoot between>
        <span className="text-[12px] text-muted">최근 200줄 · {LOG_HIDDEN}</span>
        <span className="flex gap-2">
          <Button icon="copy" disabled={!log?.text} onClick={() => copyText(log!.text, toast)}>
            복사
          </Button>
          <Button icon="refresh" onClick={() => setAgain((n) => n + 1)}>
            새로 고침
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}

/** The job page's 서비스: the containers on each server, looked at when the page opens, after a deploy and when asked. */
export function ServicesCard({ job }: { job: Job }) {
  const { can, openModal } = useApp();
  const [now, setNow] = useState<Omit<RunServices, "summary" | "changed"> | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const load = useCallback(() => {
    const n = ++seq.current;
    setBusy(true);
    api
      .get<Omit<RunServices, "summary" | "changed">>(`/jobs/${job.id}/services`)
      .then(
        (r) => n === seq.current && (setNow(r), setErr("")),
        (e) => n === seq.current && setErr(errMsg(e)),
      )
      .finally(() => n === seq.current && setBusy(false));
  }, [job.id]);
  useEffect(load, [load, job.last.status, job.last.at]);
  const all = (now?.servers ?? []).flatMap((srv) => srv.services.map((x) => ({ host: srv.host, x })));
  const bad = all.filter(({ x }) => x.state === "bad").length;
  const notes = (now?.servers ?? []).flatMap((srv) => [...(srv.note ? [`${srv.host}: ${srv.note}`] : []), ...(srv.missing.length ? [`${srv.host}: ${srv.missing.join(", ")} 컨테이너가 없어요. 아직 배포하지 않았거나 내려가 있어요.`] : [])]);
  return (
    <Card>
      <CardHeader title={<Term k="service">서비스</Term>} sub={!now ? "서버에서 지금 돌고 있는 것이에요" : bad ? `${bad}개가 떠 있지 않아요 · ${since(now.at)} 서버에서 본 상태예요` : `${since(now.at)} 서버에서 본 상태예요`}>
        <Button size="sm" variant="ghost" icon="refresh" disabled={busy} onClick={load}>
          {busy ? "보는 중…" : "새로 고침"}
        </Button>
      </CardHeader>
      {err ? (
        <Empty>{err}</Empty>
      ) : !now ? (
        <Empty>서버에 묻고 있어요…</Empty>
      ) : (
        <>
          {notes.length > 0 && <div className="px-5 py-3 text-[13px] text-warn flex flex-col gap-1">{notes.map((n) => <span key={n}>{n}</span>)}</div>}
          {!all.length && !notes.length && <Empty>떠 있는 서비스가 없어요.</Empty>}
          {all.length > 0 && (
            <TableWrap>
              <table className="tbl">
                <thead>
                  <tr>
                    <th>서비스</th>
                    <th>상태</th>
                    <th>버전</th>
                    <th>서버</th>
                    <th>다시 시작</th>
                    <th>시작</th>
                    {can("run") && (
                      <th>
                        <span className="sr-only">동작</span>
                      </th>
                    )}
                  </tr>
                </thead>
                <tbody>
                  {all.map(({ host, x }) => (
                    <tr key={`${host}/${x.name}`}>
                      <td title={x.name}>{x.service}</td>
                      <td className="!whitespace-normal">
                        <Dot tone={TONE[x.state]}>{x.text}</Dot>
                      </td>
                      <td className="font-mono text-[12.5px]">{shortRef(x.image)}</td>
                      <td className="text-muted">{host}</td>
                      <td className="tabular-nums text-muted">{x.restarts ? `${x.restarts}번` : "-"}</td>
                      <td className="text-muted" title={x.startedAt ? stamp(x.startedAt) : undefined}>
                        {x.startedAt ? since(x.startedAt) : "-"}
                      </td>
                      {can("run") && (
                        <td className="!text-right">
                          <Button size="sm" variant="ghost" icon="list" onClick={() => openModal((c) => <ServiceLogModal job={job} host={host} x={x} onClose={c} />, "wide")}>
                            로그
                          </Button>
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </TableWrap>
          )}
        </>
      )}
    </Card>
  );
}
