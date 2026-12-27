import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { api, errMsg } from "../lib/api";
import type { Preflight, PreflightCheck } from "../lib/types";
import { Icon, type IconName } from "./Icon";
import { Term, type TermId } from "./Term";
import { Button, cx } from "./ui";
import { verifyText } from "./VerifyField";

/** 배포 전 확인 for what is picked in the deploy dialog; asked again when that changes. */
export function usePreflight(jobId: string, body: { tag: string; groups: string[]; extraTags: Record<string, string> }, ready: boolean) {
  const key = JSON.stringify(body);
  const [got, setGot] = useState<{ key: string; data?: Preflight; error?: string } | null>(null);
  const seq = useRef(0);
  const load = useCallback(() => {
    if (!ready) return;
    const n = ++seq.current;
    setGot((g) => (g?.key === key ? { key, data: g.data } : { key }));
    api.post<Preflight>(`/jobs/${jobId}/preflight`, JSON.parse(key)).then(
      (data) => n === seq.current && setGot({ key, data }),
      (e) => n === seq.current && setGot({ key, error: errMsg(e) }),
    );
  }, [jobId, key, ready]);
  useEffect(() => {
    const t = setTimeout(load, 250);
    return () => clearTimeout(t);
  }, [load]);
  const now = ready && got?.key === key ? got : null;
  return { data: now?.data, error: now?.error, reload: load };
}

const LOOK: Record<PreflightCheck["state"], { icon: IconName; word: string; cls: string }> = {
  pass: { icon: "check", word: "통과", cls: "bg-ok-soft text-ok" },
  warn: { icon: "alert", word: "주의", cls: "bg-warn-soft text-warn" },
  block: { icon: "x", word: "막힘", cls: "bg-bad-soft text-bad" },
};

/** The word in each check that may need explaining. */
const CHECK_TERM: Record<string, TermId> = { image: "registry", servers: "agent", cluster: "cluster", workload: "workload", disk: "disk", failed: "rollback" };

function Row({ label, k, children }: { label: string; k?: TermId; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[72px_minmax(0,1fr)] gap-3 px-3.5 py-2 text-[13px]">
      <span className="text-muted">{k ? <Term k={k}>{label}</Term> : label}</span>
      <span className="min-w-0 break-keep">{children}</span>
    </div>
  );
}

export function PreflightPanel({ data, error, rollback, kube, onRetry }: { kube?: boolean; data?: Preflight; error?: string; rollback?: boolean; onRetry: () => void }) {
  if (error)
    return (
      <div className="rounded-xl border border-line px-3.5 py-3 flex items-center gap-3 text-[13px] text-muted">
        <span className="flex-1">배포 전 확인을 하지 못했어요. {error}</span>
        <Button size="sm" onClick={onRetry}>
          다시 확인
        </Button>
      </div>
    );
  const c = data?.changes;
  const bad = data?.checks.filter((x) => x.state === "block").length ?? 0;
  const warn = data?.checks.filter((x) => x.state === "warn").length ?? 0;
  return (
    <>
      <section className="flex flex-col gap-2" aria-busy={!data}>
        <h4 className="m-0 text-[12px] font-semibold text-muted">무엇이 바뀌나요</h4>
        <div className="rounded-xl border border-line divide-y divide-line">
          {!c ? (
            <div className="px-3.5 py-5 text-[13px] text-muted">지난 배포와 비교하는 중이에요…</div>
          ) : (
            <>
              {c.versions.map((v) => (
                <Row key={v.name + v.var} label={c.versions.length > 1 ? v.name : "버전"} k={c.versions.length > 1 ? undefined : "tag"}>
                  {v.from === null ? (
                    <>
                      <b className="font-mono font-semibold">{v.to}</b> 처음 배포해요
                    </>
                  ) : v.from === v.to ? (
                    <>
                      <b className="font-mono font-semibold">{v.to}</b> 그대로 다시 배포해요
                    </>
                  ) : (
                    <>
                      <span className="font-mono text-muted">{v.from}</span> <span aria-label="에서">→</span> <b className="font-mono font-semibold">{v.to}</b>
                      {rollback && " (되돌리기)"}
                    </>
                  )}
                </Row>
              ))}
              {c.kube && (
                <Row label="어디에" k="cluster">
                  {c.kube.cluster} 클러스터{" "}
                  <span className="text-muted">
                    · {c.kube.namespace} · {c.kube.kind} {c.kube.name}
                  </span>
                </Row>
              )}
              {c.kube?.path && (
                <Row label="설정" k="manifest">
                  {rollback ? "그 버전을 배포할 때 적용한 yaml을 그대로 다시 적용해요" : <>{c.kube.repo} 저장소의 <span className="font-mono">{c.kube.path}</span> 폴더를 새로 읽어 적용해요</>}
                </Row>
              )}
              {!c.kube && <Row label="서버" k="inventory">
                {c.servers.length ? (
                  <>
                    {c.inventory} 서버 {c.servers.length}대 <span className="text-muted">· {c.servers.slice(0, 4).join(", ")}{c.servers.length > 4 ? ` 외 ${c.servers.length - 4}대` : ""}</span>
                  </>
                ) : (
                  "배포할 수 있는 서버가 없어요"
                )}
              </Row>}
              {!c.kube && <Row label="환경 변수" k="env">
                <span className={c.env.state === "changed" ? "font-semibold" : undefined}>{c.env.text}</span>
                {c.env.names.length > 0 && <span className="block font-mono text-[12px] text-muted break-all">{c.env.names.join(", ")}</span>}
              </Row>}
              {c.also.map((t) => (
                <Row key={t} label="그 밖에">
                  {t}
                </Row>
              ))}
              <Row label="승인" k="protected">
                <span className={c.approval.needed ? "font-semibold" : undefined}>{c.approval.text}</span>
              </Row>
              {c.watch > 0 && (
                <Row label="올린 뒤" k="watch">
                  서비스가 꺼지지 않는지 {c.watch}초 동안 지켜봐요
                </Row>
              )}
              {c.verify && (
                <Row label="끝난 뒤" k="verify">
                  <span className="break-all">{verifyText(c.verify)} 확인해요</span>
                </Row>
              )}
            </>
          )}
        </div>
      </section>
      <section className="flex flex-col gap-2" aria-live="polite">
        <div className="flex items-center justify-between gap-2">
          <h4 className="m-0 text-[12px] font-semibold text-muted">
            배포 전 확인
            {data && (
              <span className={cx("font-medium", bad ? "text-bad" : warn ? "text-warn" : "text-ok")}>
                {" · "}
                {bad ? "지금은 배포할 수 없어요" : warn ? `배포할 수 있어요. 살펴볼 것 ${warn}개` : "모두 괜찮아요"}
              </span>
            )}
          </h4>
          {(bad > 0 || warn > 0) && (
            <Button size="sm" variant="ghost" icon="refresh" onClick={onRetry}>
              다시 확인
            </Button>
          )}
        </div>
        <ul className="m-0 p-0 list-none rounded-xl border border-line divide-y divide-line">
          {!data ? (
            <li className="px-3.5 py-5 text-[13px] text-muted">이미지와 {kube ? "클러스터를" : "서버를"} 확인하는 중이에요…</li>
          ) : (
            data.checks.map((x) => {
              const s = LOOK[x.state];
              return (
                <li key={x.key} className="flex items-start gap-2.5 px-3.5 py-2.5 text-[13px]">
                  <span className={cx("mt-px inline-flex items-center gap-1 h-5 px-1.5 rounded-[5px] text-[11.5px] font-semibold flex-none", s.cls)}>
                    <Icon name={s.icon} className="size-3" strokeWidth={2.6} />
                    {s.word}
                  </span>
                  <span className="min-w-0">
                    <span className="font-medium">{CHECK_TERM[x.key] ? <Term k={CHECK_TERM[x.key]}>{x.label}</Term> : x.label}</span> <span className="text-muted break-words">{x.reason}</span>
                    {x.todo && <span className="block mt-0.5 text-[12.5px] text-fg break-keep">→ {x.todo}</span>}
                  </span>
                </li>
              );
            })
          )}
        </ul>
      </section>
    </>
  );
}
