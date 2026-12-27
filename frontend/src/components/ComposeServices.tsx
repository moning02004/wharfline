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

/** Also in backend/app/composeup.py (LABELS). */
export const UP_MODES: Record<UpMode, { label: string; desc: string }> = {
  replace: { label: "그대로 교체", desc: "바뀐 서비스만 새로 시작해요. 멈추는 시간이 짧아요." },
  down: { label: "전부 내렸다가 다시 올리기", desc: "모든 서비스를 내린 뒤 처음부터 다시 띄워요. 그동안 서비스가 멈춰요. 꼬였을 때 깨끗하게 시작하고 싶으면 골라요. 저장된 데이터(볼륨)는 지우지 않아요." },
};

/** Whether steps being typed start containers with docker compose, and can take them down first. The server decides (app/composeup.py). */
export const usesCompose = (steps: { run: string }[]) => steps.some((s) => /^[^#\n]*\bdocker[- ]+compose\b[^\n#]*\sup(?![\w-])/m.test(s.run.replace(/\\\n/g, "  ")));

export function UpModeField({ value, onChange, usual, disabled }: { value: UpMode; onChange: (v: UpMode) => void; /** The job's own way, when this is for one run. */ usual?: UpMode; disabled?: boolean }) {
  return (
    <div role="radiogroup" aria-label="배포 방식" className="rounded-xl border border-line divide-y divide-line overflow-hidden">
      {(["replace", "down"] as const).map((m) => (
        <label key={m} className={cx("flex items-start gap-2.5 px-3.5 py-2.5 text-[13px]", disabled ? "opacity-60" : "cursor-pointer hover:bg-hover", value === m && "bg-surface-2")}>
          <input type="radio" className="mt-[3px] accent-(--accent) size-3.5" checked={value === m} disabled={disabled} onChange={() => onChange(m)} />
          <span className="min-w-0 break-keep">
            <span className="font-medium">{UP_MODES[m].label}</span>
            {usual === m && <span className="text-muted text-[12px]"> · 이 작업의 기본</span>}
            <span className="block text-[12px] text-muted mt-px">{UP_MODES[m].desc}</span>
          </span>
        </label>
      ))}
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
