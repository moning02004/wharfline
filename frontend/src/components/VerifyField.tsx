import type { JobVerify } from "../lib/types";
import { Input, Seg, Switch } from "./ui";
import { Term } from "./Term";

/** 배포 후 확인 as it is typed in the job form. */
export interface VerifyDraft {
  on: boolean;
  kind: "http" | "health";
  url: string;
  status: string;
  timeout: string;
}
const DEFAULT_WAIT = { http: 60, health: 120 };
/** Also in backend/app/composestate.py (WATCH). */
export const DEFAULT_WATCH = 30;

/** 올린 뒤 지켜보기 as it is typed; "0" is off, "" the default. */
export const watchError = (t: string) => (t && +t > 600 ? "올린 뒤 지켜보는 시간은 600초까지 정할 수 있어요." : "");

/** Part of 배포 후 확인 for docker compose jobs: `up -d` is content once a container has started. */
export function WatchField({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const on = value !== "0";
  return (
    <div>
      <div className="flex items-start gap-3 px-3.5 py-2.5">
        <div className="flex-1 min-w-0 text-[13px]">
          <div className="font-medium">
            <Term k="watch" />
          </div>
          <div className="text-[12px] text-muted mt-px break-keep">새 버전을 올린 뒤 꺼지거나 자꾸 다시 시작되는 서비스가 있는지 봐요. 있으면 배포를 실패로 끝내고 그 서비스의 로그를 보여 줘요.</div>
        </div>
        <span className="pt-0.5">
          <Switch checked={on} onChange={(v) => onChange(v ? "" : "0")} label="올린 뒤 지켜보기" />
        </span>
      </div>
      {on && (
        <div className="flex items-center gap-2 px-3.5 pb-3 text-[12px] text-muted">
          <Input
            mono
            inputMode="numeric"
            aria-label="지켜보는 시간(초)"
            className="!w-[90px]"
            value={value}
            placeholder={String(DEFAULT_WATCH)}
            onChange={(e) => onChange(e.target.value.replace(/\D/g, "").replace(/^0+(?=.)/, "").slice(0, 3))}
          />
          초 동안 지켜봐요. 켜지는 데 오래 걸리는 서비스가 있으면 늘려 주세요. 비우면 {DEFAULT_WATCH}초예요.
        </div>
      )}
    </div>
  );
}

export const verifyDraft = (v?: JobVerify | null): VerifyDraft => ({
  on: !!v,
  kind: v?.kind ?? "http",
  url: v?.kind === "http" ? v.url : "",
  status: v?.kind === "http" ? String(v.status) : "200",
  timeout: v ? String(v.timeout) : "",
});

export function verifyError(d: VerifyDraft): string {
  if (!d.on) return "";
  if (d.kind === "http") {
    if (!/^https?:\/\/[^\s/@\\]+(\/[^\s\\]*)?$/.test(d.url.trim())) return "배포 후 확인 주소를 http://나 https://로 시작하게 적어 주세요. 예: http://127.0.0.1:8080/health";
    if (!/^[1-5]\d\d$/.test(d.status)) return "기대하는 응답 코드는 100에서 599 사이예요. 보통 200이에요.";
  }
  if (d.timeout && (+d.timeout < 5 || +d.timeout > 600)) return "배포 후 확인은 5초에서 600초까지 기다릴 수 있어요.";
  return "";
}

export const verifyBody = (d: VerifyDraft) =>
  !d.on ? { kind: "off" } : { kind: d.kind, timeout: d.timeout ? +d.timeout : null, ...(d.kind === "http" ? { url: d.url.trim(), status: +d.status } : {}) };

/** "http://…이 200으로 응답하는지 확인 · 최대 60초" */
export const verifyText = (v: JobVerify) =>
  v.kind === "http" ? `${v.url} 주소가 ${v.status}으로 응답하는지 · 최대 ${v.timeout}초` : `컨테이너가 모두 정상인지 · 최대 ${v.timeout}초`;

export function VerifyField({ value: d, onChange }: { value: VerifyDraft; onChange: (d: VerifyDraft) => void }) {
  const set = (x: Partial<VerifyDraft>) => onChange({ ...d, ...x });
  const digits = (t: string) => t.replace(/\D/g, "").slice(0, 3);
  return (
    <div>
      <div className="flex items-start gap-3 px-3.5 py-2.5">
        <div className="flex-1 min-w-0 text-[13px]">
          <div className="font-medium">
            <Term k="verify" />
          </div>
          <div className="text-[12px] text-muted mt-px">새 버전을 올린 뒤 서비스가 정말 떴는지 서버마다 확인해요. 정상이 되지 않으면 배포를 실패로 끝내고, 자동 대응이 이어받을 수 있어요.</div>
        </div>
        <span className="pt-0.5">
          <Switch checked={d.on} onChange={(on) => set({ on })} label="배포 후 확인" />
        </span>
      </div>
      {d.on && (
        <div className="flex flex-col gap-2.5 px-3.5 pb-3">
          <span>
            <Seg
              options={[
                { value: "http", label: "주소로 확인" },
                { value: "health", label: "컨테이너 상태로 확인" },
              ]}
              value={d.kind}
              onChange={(kind) => set({ kind })}
            />
          </span>
          <div className="flex flex-wrap items-end gap-2.5">
            {d.kind === "http" && (
              <>
                <label className="flex flex-col gap-1 flex-1 min-w-[260px] text-[12px] text-muted">
                  확인할 주소
                  <Input mono value={d.url} onChange={(e) => set({ url: e.target.value })} placeholder="http://127.0.0.1:8080/health" autoComplete="off" spellCheck={false} />
                </label>
                <label className="flex flex-col gap-1 w-[110px] text-[12px] text-muted">
                  정상 응답 코드
                  <Input mono inputMode="numeric" value={d.status} onChange={(e) => set({ status: digits(e.target.value) })} placeholder="200" />
                </label>
              </>
            )}
            <label className="flex flex-col gap-1 w-[130px] text-[12px] text-muted">
              최대 대기 시간(초)
              <Input mono inputMode="numeric" value={d.timeout} onChange={(e) => set({ timeout: digits(e.target.value) })} placeholder={String(DEFAULT_WAIT[d.kind])} />
            </label>
          </div>
          <span className="text-[12px] text-muted">
            {d.kind === "http"
              ? "주소는 배포한 서버 안에서 열어 봐요. 127.0.0.1은 그 서버 자신이에요. 브라우저에서 서비스 주소를 열었을 때 화면이 나오면 보통 200이에요."
              : "이 작업이 띄운 컨테이너가 모두 켜져 있고 자꾸 다시 시작되지 않는지 봐요. 헬스체크가 있으면 그 결과까지 기다려요."}
          </span>
        </div>
      )}
    </div>
  );
}
